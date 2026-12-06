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
