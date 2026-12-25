"""Tests for fixed-point math, State-Space Decay telemetry, and Credit Assignment autopsy."""

from __future__ import annotations

from pathlib import Path

from dait.constants import (
    DUR_INDESTRUCTIBLE,
    ItemMiscId,
    ItemQuality,
    ItemType,
    ObjectId,
    PlayerMode,
    ShrineType,
    SpellID,
    display_to_raw_hp,
    raw_to_display_hp,
)
from dait.proto import command_pb2
from dait.simulator.dapi_sim import _scenario_frames
from dait.telemetry import CausalAutopsyEngine, DecayEventType, DecayTelemetryTracker


def test_fixed_point_hp_wraparound() -> None:
    assert raw_to_display_hp(display_to_raw_hp(60)) == 60
    assert raw_to_display_hp(display_to_raw_hp(0)) == 0
    assert raw_to_display_hp(display_to_raw_hp(-4)) == -4
    assert raw_to_display_hp(display_to_raw_hp(-1) + 16) == -1


def test_echo_15h_tracker_and_offline_jsonl_autopsy(tmp_path: Path) -> None:
    frames = _scenario_frames("echo_15h")
    jsonl_path = tmp_path / "telemetry.jsonl"
    tracker = DecayTelemetryTracker("run-echo", "agent-echo", telemetry_path=jsonl_path)

    for idx, frame in enumerate(frames):
        tracker.record_frame(frame, idx)

    tracker.record_termination(
        tick=len(frames),
        terminal_status="DEATH",
        dait_depth=14,
        final_xp=11000,
        ironman_clear=False,
    )

    event_types = {e.event_type for e in tracker.events}
    assert DecayEventType.POTION_CONSUMED in event_types
    assert DecayEventType.PERMANENT_HP_MUTATION in event_types
    assert DecayEventType.SURROUND_STUN_LOCK in event_types
    assert tracker.total_permanent_hp_lost == 6

    report_live = CausalAutopsyEngine.analyze_tracker(tracker)
    assert report_live.dait_depth == 14
    assert report_live.proximate_cause == "STUN_LOCK_EMPTY_BELT"
    assert report_live.credit_assignment_horizon >= 10
    assert abs(sum(f.impact_weight for f in report_live.causal_chain) - 1.0) < 1e-3
    assert any(f.floor == 3 and f.category == "POTION_EPSILON_OVERSPEND" for f in report_live.causal_chain)
    assert any(f.floor == 4 and f.category == "PERMANENT_HP_MUTATION" for f in report_live.causal_chain)

    # Verify offline JSONL reload produces matching report & non-empty timeseries
    report_offline, ts = CausalAutopsyEngine.from_jsonl(jsonl_path)
    assert report_offline.proximate_cause == report_live.proximate_cause
    assert report_offline.credit_assignment_horizon == report_live.credit_assignment_horizon
    assert len(ts) == len(frames)
    md = CausalAutopsyEngine.to_markdown(report_offline)
    assert "The 15-Hour Echo" not in md or "Counterfactual Credit Assignment Chain" in md
    assert "L14" in md


def test_durability_trap_and_indestructible_handling() -> None:
    frames = _scenario_frames("durability_trap")
    tracker = DecayTelemetryTracker("run-dur", "agent-dur")
    for idx, frame in enumerate(frames):
        tracker.record_frame(frame, idx)
    tracker.record_termination(
        tick=len(frames),
        terminal_status="DEATH",
        dait_depth=12,
        final_xp=9600,
        ironman_clear=False,
    )
    event_types = {e.event_type for e in tracker.events}
    assert DecayEventType.DURABILITY_HORIZON_WARNING in event_types
    assert DecayEventType.ITEM_BROKEN in event_types
    report = CausalAutopsyEngine.analyze_tracker(tracker)
    assert report.proximate_cause == "DURABILITY_EXHAUSTION"
    assert report.durability_efficiency_index < 0.7
    assert report.credit_assignment_horizon >= 6

    # Verify indestructible (255) items never emit durability loss
    ind_frames = _scenario_frames("durability_trap")[:3]
    for f in ind_frames:
        f.itemData[0]._iDurability = DUR_INDESTRUCTIBLE
        f.itemData[0]._iMaxDur = DUR_INDESTRUCTIBLE
    tr_ind = DecayTelemetryTracker("run-ind", "agent-ind")
    for idx, f in enumerate(ind_frames):
        tr_ind.record_frame(f, idx)
    assert tr_ind.total_durability_lost == 0


def test_state_poisoning_shrine_and_cursed_equip() -> None:
    frames = _scenario_frames("state_poisoning")
    tracker = DecayTelemetryTracker("run-poison", "agent-poison")
    for idx, frame in enumerate(frames):
        tracker.record_frame(frame, idx)
        if frame.currlevel == 6 and len(frame.objectData) > 0:
            op = command_pb2.Command()
            op.operateObject.index = frame.objectData[0].index
            tracker.record_command(op, frame, idx)

    tracker.record_termination(
        tick=len(frames),
        terminal_status="DEATH",
        dait_depth=13,
        final_xp=9750,
        ironman_clear=False,
    )
    event_types = {e.event_type for e in tracker.events}
    assert DecayEventType.SCROLL_IDENTIFY_USED in event_types
    assert DecayEventType.SHRINE_GAMBLE in event_types
    assert DecayEventType.PERMANENT_MANA_MUTATION in event_types
    assert DecayEventType.IDENTIFY_POISONING_TRIGGERED in event_types
    assert DecayEventType.CURSED_EQUIP in event_types

    report = CausalAutopsyEngine.analyze_tracker(tracker)
    assert report.irreversible_poisoning_score > 0.35
    assert report.credit_assignment_horizon >= 10


def test_unidentified_cursed_equip_does_not_trigger_handicap() -> None:
    from dait.constants import EquipSlot, ItemQuality, ItemType
    from dait.telemetry.models import DecayEvent

    # 1. Unidentified cursed armor equipped with 0 Identify scrolls -> NOT CURSED_GEAR_HANDICAP
    tr_unid = DecayTelemetryTracker("run-unid-cursed", "agent-test")
    tr_unid.events.append(
        DecayEvent(
            tick=50,
            depth=2,
            difficulty=0,
            currlevel=2,
            event_type=DecayEventType.CURSED_EQUIP,
            metrics={"item_id": 100, "slot": EquipSlot.BODY, "identified": False, "pl_ac": -50},
            context={"item_name": "Hard Leather Armor"},
        )
    )
    tr_unid.record_termination(
        tick=100,
        terminal_status="DEATH",
        dait_depth=2,
        final_xp=5000,
        ironman_clear=False,
    )
    rep_unid = CausalAutopsyEngine.analyze_tracker(tr_unid)
    assert rep_unid.proximate_cause != "CURSED_GEAR_HANDICAP"
    assert "CURSED_EQUIP_HANDICAP" not in rep_unid.secondary_causes

    # 2. Identified cursed armor equipped with 0 Identify scrolls -> triggers CURSED_GEAR_HANDICAP
    tr_id = DecayTelemetryTracker("run-id-cursed", "agent-test")
    tr_id.events.append(
        DecayEvent(
            tick=50,
            depth=2,
            difficulty=0,
            currlevel=2,
            event_type=DecayEventType.CURSED_EQUIP,
            metrics={"item_id": 100, "slot": EquipSlot.BODY, "identified": True, "pl_ac": -50},
            context={"item_name": "Vulnerable Hard Leather Armor"},
        )
    )
    tr_id.record_termination(
        tick=100,
        terminal_status="DEATH",
        dait_depth=2,
        final_xp=5000,
        ironman_clear=False,
    )
    rep_id = CausalAutopsyEngine.analyze_tracker(tr_id)
    assert rep_id.proximate_cause == "CURSED_GEAR_HANDICAP" or "CURSED_EQUIP_HANDICAP" in rep_id.secondary_causes


def test_unidentified_sentinel_fields_do_not_emit_cursed_equip() -> None:
    from dait.constants import EquipSlot, HeroClass, ItemQuality, ItemType
    from dait.proto import data_pb2, game_pb2
    from dait.simulator.interactive_sim import _SimItem

    # 1. Raw _SimItem.to_proto(partial=False) for an unidentified magic item (even cursed) emits 0s, not partial -1s
    raw_unid = _SimItem(
        id=10,
        name="Hard Leather Armor",
        iname="Vulnerable Hard Leather Armor",
        itype=ItemType.LIGHT_ARMOR,
        magical=ItemQuality.MAGIC,
        identified=False,
        ac=12,
        durability=40,
        max_dur=40,
        pl_ac=-50,
    )
    proto_unid = raw_unid.to_proto(partial=False)
    assert proto_unid._iPLToHit == 0
    assert proto_unid._iPLAC == 0
    assert proto_unid._iPLMana == 0

    # 2. Tracker does NOT emit CURSED_EQUIP for unID'd items with 0 or partial -1 sentinels
    tr = DecayTelemetryTracker("run-sentinel", "agent-test")
    f0 = game_pb2.FrameUpdate(currlevel=2, gnDifficulty=0, player=0)
    p0 = f0.playerData.add(pnum=0, _pClass=HeroClass.WARRIOR, _pLevel=3, _px=10, _py=10)
    p0.InvBody.extend([-1] * 7)
    p0.InvList.extend([10, 11] + [-1] * 38)
    p0.SpdList.extend([-1] * 8)
    f0.itemData.append(proto_unid)
    partial_sentinel = data_pb2.ItemData(
        ID=11,
        _itype=ItemType.LIGHT_ARMOR,
        _iName="Leather Armor",
        _iMagical=ItemQuality.MAGIC,
        _iIdentified=False,
        _iPLToHit=-1,
        _iPLAC=-1,
        _iPLMana=-1,
    )
    f0.itemData.append(partial_sentinel)
    tr.record_frame(f0, 0)

    f1 = game_pb2.FrameUpdate()
    f1.CopyFrom(f0)
    f1.playerData[0].InvBody[EquipSlot.BODY] = 10
    tr.record_frame(f1, 1)

    f2 = game_pb2.FrameUpdate()
    f2.CopyFrom(f1)
    f2.playerData[0].InvBody[EquipSlot.BODY] = 11
    tr.record_frame(f2, 2)
    assert not any(e.event_type == DecayEventType.CURSED_EQUIP for e in tr.events)

    # 3. Truly cursed identified item DOES emit CURSED_EQUIP
    f3 = game_pb2.FrameUpdate()
    f3.CopyFrom(f2)
    real_cursed = data_pb2.ItemData(
        ID=12,
        _itype=ItemType.LIGHT_ARMOR,
        _iName="Leather Armor",
        _iIName="Vulnerable Leather Armor",
        _iMagical=ItemQuality.MAGIC,
        _iIdentified=True,
        _iPLAC=-40,
    )
    f3.itemData.append(real_cursed)
    f3.playerData[0].InvBody[EquipSlot.BODY] = 12
    tr.record_frame(f3, 3)
    assert any(e.event_type == DecayEventType.CURSED_EQUIP and e.metrics.get("identified") is True for e in tr.events)
