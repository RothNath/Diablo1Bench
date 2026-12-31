"""Tests for Track A (Direct LLM Play) vs. Track B (Expert Systems) pathways."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest

from dait.constants import (
    DEFAULT_MAX_THINK_TIME_SECONDS,
    DEFAULT_STALL_MAX_SECONDS,
    LLM_DEFAULT_MAX_THINK_TIME_SECONDS,
    LLM_DEFAULT_STALL_MAX_SECONDS,
    CompetitionTrack,
    HeroClass,
)
from dait.ledger.store import LedgerStore
from dait.llm import (
    DirectPlayController,
    DirectPlayHTTPBridge,
    fetch_bridge_state,
    send_bridge_action,
)
from dait.proxy.evaluator import IronmanEvaluatorProxy
from dait.replay import read_replay
from dait.rules.models import EnforcementMode
from dait.simulator.interactive_sim import InteractiveDAPIServer


def test_ledger_dual_track_separation_and_tamper_detection(tmp_path: Path) -> None:
    db = tmp_path / "ledger.sqlite"
    store = LedgerStore(db)

    r_llm = store.commit_run_start(
        agent_id="gemini-direct",
        agent_version="1.0",
        hero_class="Warrior",
        engine_version="DevilutionX",
        mode="official",
        track=CompetitionTrack.LLM.value,
    )
    store.finalize_run(
        run_id=r_llm.run_id,
        status="PLAYER_DEATH",
        max_depth=4,
        final_xp=4200,
        ironman_clear=False,
    )

    r_exp = store.commit_run_start(
        agent_id="ironman-bot",
        agent_version="2.0",
        hero_class="Warrior",
        engine_version="DevilutionX",
        mode="official",
        track=CompetitionTrack.EXPERT.value,
    )
    store.finalize_run(
        run_id=r_exp.run_id,
        status="PLAYER_DEATH",
        max_depth=12,
        final_xp=55000,
        ironman_clear=False,
    )

    ok, errs = store.verify_chain()
    assert ok, f"Unexpected chain errors: {errs}"

    lb_llm = store.get_leaderboard(mode="official", track="llm")
    lb_exp = store.get_leaderboard(mode="official", track="expert")
    lb_all = store.get_leaderboard(mode="official", track=None)

    assert len(lb_llm) == 1
    assert lb_llm[0].agent_id == "gemini-direct"
    assert lb_llm[0].track == "llm"

    assert len(lb_exp) == 1
    assert lb_exp[0].agent_id == "ironman-bot"
    assert lb_exp[0].track == "expert"

    assert len(lb_all) == 2

    # Tamper attempt: reclassify an expert run as Track A LLM -> hash chain must fail
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE runs SET track = 'llm' WHERE run_id = ?", (r_exp.run_id,))
    conn.commit()
    conn.close()

    ok_after, errs_after = store.verify_chain()
    assert not ok_after
    assert any("tamper" in e.lower() for e in errs_after)


def test_proxy_track_defaults(tmp_path: Path) -> None:
    p_llm = IronmanEvaluatorProxy(
        ledger_path=tmp_path / "l1.sqlite",
        artifacts_root=tmp_path / "r1",
        track=CompetitionTrack.LLM,
        is_simulator=True,
    )
    assert p_llm.track == "llm"
    assert p_llm.max_think_time_seconds == LLM_DEFAULT_MAX_THINK_TIME_SECONDS
    assert p_llm.stall_max_seconds == LLM_DEFAULT_STALL_MAX_SECONDS
    assert p_llm.effective_think_time_budget(0) == 7200.0
    assert p_llm.effective_think_time_budget(1) == 7200.0
    assert p_llm.effective_think_time_budget(2) == 10800.0
    assert p_llm.effective_think_time_budget(16) == 7200.0 + 15 * 3600.0

    p_exp = IronmanEvaluatorProxy(
        ledger_path=tmp_path / "l2.sqlite",
        artifacts_root=tmp_path / "r2",
        track=CompetitionTrack.EXPERT,
        is_simulator=True,
    )
    assert p_exp.track == "expert"
    assert p_exp.max_think_time_seconds == DEFAULT_MAX_THINK_TIME_SECONDS
    assert p_exp.stall_max_seconds == DEFAULT_STALL_MAX_SECONDS
    assert p_exp.effective_think_time_budget(16) == p_exp.max_think_time_seconds


@pytest.mark.asyncio
async def test_direct_play_controller_and_http_bridge_e2e(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.sqlite"
    runs_dir = tmp_path / "runs"

    sim = InteractiveDAPIServer(
        seed=101,
        hero_class=HeroClass.WARRIOR,
        host="127.0.0.1",
        port=0,
        max_ticks=500,
    )
    sim_port = await sim.start()
    try:
        ev_proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=sim_port,
            listen_host="127.0.0.1",
            listen_port=0,
            ledger_path=ledger_path,
            artifacts_root=runs_dir,
            agent_id="test-llm-warrior",
            agent_version="0.1.0",
            mode=EnforcementMode.SIMULATOR,
            track=CompetitionTrack.LLM,
            is_simulator=True,
        )
        proxy_task = asyncio.create_task(ev_proxy.serve_one_run(timeout=20.0))
        while ev_proxy.bound_port == 0:
            if proxy_task.done():
                await proxy_task
            await asyncio.sleep(0.01)

        ctrl = DirectPlayController(
            host="127.0.0.1",
            port=ev_proxy.bound_port,
            clock_provider=ev_proxy.get_clock_snapshot,
        )
        bridge = DirectPlayHTTPBridge(ctrl, host="127.0.0.1", port=0, backend_label="simulator")
        try:
            init_obs = await ctrl.connect()
            assert init_obs["ok"] is True
            assert init_obs["state"]["hero"]["class"] == "Warrior"
            assert init_obs["clock"] is not None
            assert "Clock: " in init_obs["text"]
            bport = await bridge.start()
            base_url = f"http://127.0.0.1:{bport}"

            # 0) GET /health includes live clock snapshot
            import json as _json
            import urllib.request as _urllib_req

            def _fetch_health() -> dict:
                opener = _urllib_req.build_opener(_urllib_req.ProxyHandler({}))
                with opener.open(f"{base_url}/health", timeout=10.0) as hresp:
                    return _json.loads(hresp.read().decode("utf-8"))

            health = await asyncio.to_thread(_fetch_health)
            assert health["ok"] is True
            assert health["clock"]["think_budget_s"] == 7200.0
            assert health["clock"]["think_remaining_s"] > 0
            assert health["clock"]["wall_budget_s"] > 0
            assert health["clock"]["stall_wall_remaining_s"] > 0
            assert health["clock"]["stall_ticks_remaining"] > 0

            # 1) GET /state via HTTP client + verify live think clock ticks while waiting on agent
            st = await asyncio.to_thread(fetch_bridge_state, base_url)
            assert st["ok"] is True
            assert st["track"] == "llm"
            assert st["backend"] == "simulator"
            assert st["clock"]["think_budget_s"] == 7200.0
            assert st["state"]["clock"]["think_budget_s"] == 7200.0
            assert "Clock: " in st["text"]
            first_think_used = st["clock"]["think_used_s"]
            await asyncio.sleep(0.06)
            st2 = await asyncio.to_thread(fetch_bridge_state, base_url)
            assert st2["clock"]["think_used_s"] > first_think_used
            px = st["state"]["hero"]["x"]
            py = st["state"]["hero"]["y"]

            # 2) POST /action: wait 3 ticks
            w_res = await asyncio.to_thread(send_bridge_action, "wait", {"ticks": 3}, url=base_url)
            assert w_res["ok"] is True
            assert w_res["ticks"] >= 3
            assert w_res["clock"] is not None
            assert w_res["state"]["clock"] is not None
            assert "Clock: " in w_res["text"]

            # 3) Damage Warrior's Short Sword directly in sim to verify Warrior Repair skill sequence
            sword_id = st["state"]["equipped"]["HAND_L"]["id"]
            sim.items[sword_id].durability = 5
            rep_res = await asyncio.to_thread(
                send_bridge_action, "repair", {"item_id": sword_id}, url=base_url
            )
            assert rep_res["ok"] is True
            repaired_sword = rep_res["state"]["equipped"]["HAND_L"]
            assert repaired_sword["durability"] == repaired_sword["max_dur"]
            assert repaired_sword["durability"] > 5

            # 4) Verify move --force works cleanly
            mv_res = await asyncio.to_thread(
                send_bridge_action, "move", {"x": px + 1, "y": py, "ticks": 15, "force": True}, url=base_url
            )
            assert mv_res["ok"] is True

            # 5) Quit cleanly via HTTP bridge
            q_res = await asyncio.to_thread(send_bridge_action, "quit", {}, url=base_url)
            assert q_res["ok"] is True
            assert q_res["done"] is True
        finally:
            await bridge.stop()
            await ctrl.close()

        proxy_res = await proxy_task
        assert proxy_res.track == "llm"
        assert proxy_res.replay_path is not None and proxy_res.replay_path.exists()

        # Verify replay header carries track="llm"
        header, _ticks, _footer = read_replay(proxy_res.replay_path)
        assert header.track == "llm"

        # Verify ledger recorded run under track="llm" and NOT track="expert"
        store = LedgerStore(ledger_path)
        chain_ok, errs = store.verify_chain()
        assert chain_ok, f"Chain errors: {errs}"
        assert len(store.get_leaderboard(mode="simulator", track="llm")) == 1
        assert len(store.get_leaderboard(mode="simulator", track="expert")) == 0
    finally:
        await sim.stop()


def _make_frame(
    px: int = 50,
    py: int = 50,
    pmode: int = 0,
    hp: int = 50,
    max_hp: int = 50,
) -> "game_pb2.FrameUpdate":
    from dait.proto import game_pb2

    frame = game_pb2.FrameUpdate(currlevel=1)
    p = frame.playerData.add()
    p._px = px
    p._py = py
    p._pmode = pmode
    p._pHitPoints = hp << 6
    p._pMaxHP = max_hp << 6
    p._pMaxMana = 10 << 6
    p._pMana = 10 << 6
    p._pLevel = 1
    p._pName = "Hero"
    p.SpdList.extend([-1] * 8)
    return frame


def test_observer_closed_vs_open_door_devilutionx_wire() -> None:
    from dait.llm.observer import DirectPlayMemory, build_observation_dict

    frame = _make_frame(px=65, py=53)
    d_closed = frame.objectData.add()
    d_closed.index = 108
    d_closed.type = 1
    d_closed.x = 66
    d_closed.y = 53
    d_closed.solid = False  # DevilutionX sends solid=False on doors
    d_closed.doorState = 0
    d_closed.selectable = True

    d_open = frame.objectData.add()
    d_open.index = 109
    d_open.type = 2
    d_open.x = 64
    d_open.y = 53
    d_open.solid = False
    d_open.doorState = 1
    d_open.selectable = True

    mem = DirectPlayMemory()
    mem.update(frame)
    obs = build_observation_dict(frame, mem)
    by_idx = {o["index"]: o for o in obs["objects"]}
    assert by_idx[108]["kind"] == "ClosedDoor"
    assert by_idx[108]["solid"] is True
    assert by_idx[108]["door_state"] == 0
    assert by_idx[109]["kind"] == "Door"
    assert by_idx[109]["solid"] is False
    assert by_idx[109]["door_state"] == 1


def test_observer_ac_and_item_durability() -> None:
    from dait.constants import DUR_INDESTRUCTIBLE, ItemType
    from dait.llm.observer import DirectPlayMemory, build_observation_dict, fmt_item
    from dait.proto import data_pb2
    from dait.simulator.interactive_sim import _SimItem

    # Simulator sets total AC in _pArmorClass and leaves _pIAC = 0
    f_sim = _make_frame(px=65, py=53)
    f_sim.playerData[0]._pArmorClass = 7
    f_sim.playerData[0]._pIAC = 0
    mem_sim = DirectPlayMemory()
    mem_sim.update(f_sim)
    assert build_observation_dict(f_sim, mem_sim)["hero"]["ac"] == 7

    # Live DevilutionX splits base AC (_pArmorClass) and item AC (_pIAC)
    f_dx = _make_frame(px=65, py=53)
    f_dx.playerData[0]._pArmorClass = 4
    f_dx.playerData[0]._pIAC = 3
    mem_dx = DirectPlayMemory()
    mem_dx.update(f_dx)
    assert build_observation_dict(f_dx, mem_dx)["hero"]["ac"] == 7

    # fmt_item omits durability for MISC/GOLD/RING/AMULET, shows normal & IND otherwise
    pot = data_pb2.ItemData(ID=1, _iName="Potion of Healing", _itype=ItemType.MISC, _iDurability=30, _iMaxDur=30)
    gold = data_pb2.ItemData(ID=2, _iName="Gold", _itype=ItemType.GOLD, _iValue=100, _iDurability=30, _iMaxDur=30)
    ring = data_pb2.ItemData(ID=3, _iName="Ring", _itype=ItemType.RING, _iDurability=30, _iMaxDur=30)
    amulet = data_pb2.ItemData(ID=4, _iName="Amulet", _itype=ItemType.AMULET, _iDurability=30, _iMaxDur=30)
    shield = data_pb2.ItemData(ID=5, _iName="Buckler", _itype=ItemType.SHIELD, _iAC=3, _iDurability=16, _iMaxDur=16)
    ind_sword = data_pb2.ItemData(
        ID=6, _iName="Sword", _itype=ItemType.SWORD, _iDurability=DUR_INDESTRUCTIBLE, _iMaxDur=DUR_INDESTRUCTIBLE
    )

    for non_dur in (pot, gold, ring, amulet):
        assert "dur=" not in fmt_item(non_dur)
    assert "dur=16/16" in fmt_item(shield)
    assert "dur=IND" in fmt_item(ind_sword)

    # Simulator items zero durability on non-durable types
    sim_pot = _SimItem(id=1, name="Potion of Healing", itype=ItemType.MISC)
    sim_gold = _SimItem(id=2, name="Gold", itype=ItemType.GOLD)
    assert sim_pot.durability == 0 and sim_pot.max_dur == 0
    assert sim_gold.durability == 0 and sim_gold.max_dur == 0


def test_controller_spell_aliases() -> None:
    from dait.constants import SpellID
    from dait.llm.controller import _resolve_spell_id

    assert _resolve_spell_id("heal") == int(SpellID.HEALING)
    assert _resolve_spell_id("SPL_HEALING") == int(SpellID.HEALING)
    assert _resolve_spell_id("tp") == int(SpellID.TOWN_PORTAL)
    assert _resolve_spell_id("town-portal") == int(SpellID.TOWN_PORTAL)
    assert _resolve_spell_id("ident") == int(SpellID.IDENTIFY)
    assert _resolve_spell_id("repair") == int(SpellID.ITEM_REPAIR)
    assert _resolve_spell_id("2") == 2


@pytest.mark.asyncio
async def test_controller_operate_devilutionx_door_waits_for_doorstate() -> None:
    ctrl = DirectPlayController()
    frame = _make_frame(px=65, py=53)
    d = frame.objectData.add()
    d.index = 108
    d.type = 1
    d.x = 66
    d.y = 53
    d.solid = False
    d.doorState = 0
    d.selectable = True
    ctrl.frame = frame

    sent: list[list[str]] = []

    async def fake_step(cmds):
        sent.append([c.WhichOneof("command") for c in cmds])
        ctrl.ticks += 1
        # Simulate DevilutionX 3-tick command latency before door opens
        if ctrl.ticks >= 3:
            ctrl.frame.objectData[0].doorState = 1
        return ctrl.frame

    ctrl._step = fake_step  # type: ignore[method-assign]
    res = await ctrl.execute_action("operate", {"obj_idx": 108, "ticks": 15})
    assert res["ok"] is True
    assert ctrl.ticks == 3
    assert sent[0] == ["operateObject"]
    assert any("Operated door obj=108 in 3t" in e for e in res["events"])


@pytest.mark.asyncio
async def test_controller_use_belt_scroll_and_potion() -> None:
    from dait.constants import ItemMiscId, SpellID, SpellType

    ctrl = DirectPlayController()
    frame = _make_frame(px=49, py=34, hp=9, max_hp=70)
    frame.playerData[0].SpdList[0] = 75
    frame.playerData[0].SpdList[1] = 76

    scroll = frame.itemData.add()
    scroll.ID = 75
    scroll._iMiscId = int(ItemMiscId.IMISC_SCROLL)
    scroll._iSpell = int(SpellID.HEALING)
    scroll._iName = "Scroll of Healing"

    pot = frame.itemData.add()
    pot.ID = 76
    pot._iMiscId = int(ItemMiscId.IMISC_HEAL)
    pot._iName = "Potion of Healing"
    ctrl.frame = frame

    recorded_cmds = []

    async def fake_step(cmds):
        recorded_cmds.append(cmds)
        ctrl.ticks += 1
        # Scroll resolves after 4 ticks
        if ctrl.ticks == 4:
            ctrl.frame.playerData[0].SpdList[0] = -1
            ctrl.frame.playerData[0]._pHitPoints = 39 << 6
        return ctrl.frame

    ctrl._step = fake_step  # type: ignore[method-assign]

    res_scroll = await ctrl.execute_action("use-belt", {"slot": 0})
    assert res_scroll["ok"] is True
    assert recorded_cmds[0][0].WhichOneof("command") == "setSpell"
    assert recorded_cmds[0][0].setSpell.spellID == int(SpellID.HEALING)
    assert recorded_cmds[0][0].setSpell.spellType == int(SpellType.SCROLL)
    assert recorded_cmds[1][0].WhichOneof("command") == "castXY"
    assert ctrl.frame.playerData[0].SpdList[0] == -1
    assert any("Scroll of Healing" in e for e in res_scroll["events"])

    # Normal healing potion should still send instant useBeltItem
    recorded_cmds.clear()
    res_pot = await ctrl.execute_action("use-belt", {"slot": 1})
    assert res_pot["ok"] is True
    assert len(recorded_cmds) == 1
    assert recorded_cmds[0][0].WhichOneof("command") == "useBeltItem"
    assert recorded_cmds[0][0].useBeltItem.slot == 1


@pytest.mark.asyncio
async def test_controller_move_force_recovers_from_gothit() -> None:
    from dait.constants import PlayerMode

    ctrl = DirectPlayController()
    ctrl.frame = _make_frame(px=52, py=37, pmode=int(PlayerMode.PM_GOTHIT), hp=25, max_hp=70)
    move_cmds = 0

    async def fake_step(cmds):
        nonlocal move_cmds
        if any(c.WhichOneof("command") == "move" for c in cmds):
            move_cmds += 1
        ctrl.ticks += 1
        # Stay in PM_GOTHIT for 13 ticks (past the old 12-tick abort limit), then recover and step
        if ctrl.ticks == 14:
            ctrl.frame.playerData[0]._pmode = int(PlayerMode.PM_STAND)
        elif ctrl.ticks >= 15:
            ctrl.frame.playerData[0]._px = 52
            ctrl.frame.playerData[0]._py = 36
        return ctrl.frame

    ctrl._step = fake_step  # type: ignore[method-assign]
    res = await ctrl.execute_action("move", {"x": 52, "y": 36, "ticks": 30, "force": True})
    assert res["ok"] is True
    assert move_cmds >= 3
    assert any("Arrived (52,36)" in e for e in res["events"])


@pytest.mark.asyncio
async def test_controller_get_detects_gold_stack_merge() -> None:
    ctrl = DirectPlayController()
    frame = _make_frame(px=50, py=50)
    frame.groundItemID.append(99)
    ctrl.frame = frame

    async def fake_step(cmds):
        ctrl.ticks += 1
        # Gold merges into existing stack on tick 2 -> disappears from groundItemID, not added to InvList
        if ctrl.ticks >= 2:
            del ctrl.frame.groundItemID[:]
        return ctrl.frame

    ctrl._step = fake_step  # type: ignore[method-assign]
    res = await ctrl.execute_action("get", {"item_id": 99, "ticks": 45})
    assert res["ok"] is True
    assert ctrl.ticks == 2
    assert any("Picked up item 99 in 2t" in e for e in res["events"])


@pytest.mark.asyncio
async def test_controller_batch_executes_and_interrupts_on_damage() -> None:
    ctrl = DirectPlayController()
    ctrl.frame = _make_frame(px=50, py=50)

    steps_run = 0

    async def fake_step(cmds):
        nonlocal steps_run
        steps_run += 1
        ctrl.ticks += 1
        # Simulate taking damage on the 2nd step
        if steps_run == 2:
            ctrl.frame.playerData[0]._pHitPoints -= 64 * 5
        return ctrl.frame

    ctrl._step = fake_step  # type: ignore[method-assign]
    res = await ctrl.execute_action(
        "batch",
        {
            "actions": [
                {"action": "wait", "ticks": 1},
                {"action": "wait", "ticks": 1},
                {"action": "wait", "ticks": 1},
            ]
        },
    )
    assert res["ok"] is True
    assert steps_run == 2
    assert any("Batch interrupted after step 2/3: took damage" in e for e in res["events"])

    with pytest.raises(ValueError, match="not allowed inside a batch"):
        await ctrl.execute_action("batch", {"actions": [{"action": "batch", "actions": []}]})


def test_observer_clock_formatting() -> None:
    from dait.llm.observer import (
        DirectPlayMemory,
        build_observation_dict,
        format_clock_line,
        render_observation_text,
    )

    frame = _make_frame(px=50, py=50)
    mem = DirectPlayMemory()
    mem.update(frame)

    full_clock = {
        "think_used_s": 0.0,
        "think_budget_s": 7200.0,
        "think_remaining_s": 7200.0,
        "think_per_floor_s": 3600.0,
        "max_depth": 1,
        "wall_used_s": 0.0,
        "wall_budget_s": 180000.0,
        "wall_remaining_s": 180000.0,
        "stall_wall_budget_s": 300.0,
        "stall_wall_remaining_s": 300.0,
        "stall_ticks_budget": 6000,
        "stall_ticks_remaining": 6000,
        "in_town_window": False,
        "town_ticks_used": None,
        "town_ticks_budget": None,
        "town_ticks_remaining": None,
    }
    assert (
        format_clock_line(full_clock)
        == "Clock: think=2h00m/2h00m (+1h/floor) | wall=50h00m/50h00m | stall=5m00s|6000t"
    )
    obs_full = build_observation_dict(frame, mem, clock=full_clock)
    assert obs_full["clock"] == full_clock
    txt_full = render_observation_text(frame, mem, clock=full_clock)
    assert "Clock: think=2h00m/2h00m (+1h/floor) | wall=50h00m/50h00m | stall=5m00s|6000t" in txt_full
    assert "town=" not in txt_full

    # Sub-hour/sub-minute durations + active town window
    town_clock = {
        "think_used_s": 65.0,
        "think_budget_s": 180.0,
        "think_remaining_s": 115.0,
        "think_per_floor_s": 0.0,
        "wall_remaining_s": 42.0,
        "wall_budget_s": 300.0,
        "stall_wall_remaining_s": 59.0,
        "stall_ticks_remaining": 1200,
        "in_town_window": True,
        "town_ticks_used": 250,
        "town_ticks_budget": 6000,
        "town_ticks_remaining": 5750,
    }
    assert (
        format_clock_line(town_clock)
        == "Clock: think=1m55s/3m00s | wall=42s/5m00s | stall=59s|1200t | town=5750/6000t"
    )
    txt_town = render_observation_text(frame, mem, clock=town_clock)
    assert "town=5750/6000t" in txt_town

    # clock=None omits both dict key and text line
    obs_none = build_observation_dict(frame, mem, clock=None)
    assert "clock" not in obs_none
    txt_none = render_observation_text(frame, mem, clock=None)
    assert "Clock:" not in txt_none


