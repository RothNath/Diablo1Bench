"""Live end-to-end TCP Protobuf integration tests across all 5 scenarios + abort + UDP discovery."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from dait.ledger import LedgerStore
from dait.proxy import IronmanEvaluatorProxy, discover_engine_port
from dait.rules import EnforcementMode
from dait.simulator import SCENARIO_NAMES, SyntheticDAPIServer, drive_scenario_client


async def _run_e2e(
    scenario: str,
    tmp_path: Path,
    *,
    abort_after_frames: int | None = None,
) -> tuple:
    ledger_path = tmp_path / "ledger.sqlite"
    async with SyntheticDAPIServer(scenario, host="127.0.0.1", port=0) as sim:
        proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=sim.bound_port,
            listen_host="127.0.0.1",
            listen_port=0,
            ledger_path=ledger_path,
            artifacts_root=tmp_path / "runs",
            agent_id=f"e2e-{scenario}",
            agent_version="0.1",
            mode=EnforcementMode.OFFICIAL,
        )
        proxy_task = asyncio.create_task(proxy.serve_one_run(timeout=15.0))
        while proxy.bound_port == 0:
            await asyncio.sleep(0.01)

        observed = await drive_scenario_client(
            "127.0.0.1",
            proxy.bound_port,
            scenario,
            abort_after_frames=abort_after_frames,
        )
        res = await proxy_task
        return res, observed, sim


@pytest.mark.asyncio
async def test_e2e_echo_15h(tmp_path: Path) -> None:
    res, observed, _ = await _run_e2e("echo_15h", tmp_path)
    assert res.status == "DEATH"
    assert res.max_depth == 14
    assert not res.ironman_clear
    assert res.autopsy_report.proximate_cause == "STUN_LOCK_EMPTY_BELT"
    assert res.autopsy_report.credit_assignment_horizon >= 10
    assert (res.artifacts_dir / "autopsy.html").exists()
    assert (res.artifacts_dir / "telemetry.jsonl").exists()
    assert len(observed) >= 20


@pytest.mark.asyncio
async def test_e2e_durability_trap(tmp_path: Path) -> None:
    res, _, _ = await _run_e2e("durability_trap", tmp_path)
    assert res.status == "DEATH"
    assert res.max_depth == 12
    assert res.autopsy_report.proximate_cause == "DURABILITY_EXHAUSTION"
    assert res.autopsy_report.credit_assignment_horizon >= 6


@pytest.mark.asyncio
async def test_e2e_state_poisoning(tmp_path: Path) -> None:
    res, _, sim = await _run_e2e("state_poisoning", tmp_path)
    assert res.status == "DEATH"
    assert res.max_depth == 13
    assert "operateObject" in sim.received_commands
    assert res.autopsy_report.irreversible_poisoning_score > 0.35
    assert res.autopsy_report.credit_assignment_horizon >= 10


@pytest.mark.asyncio
async def test_e2e_rule_violations_sanitized_and_blocked(tmp_path: Path) -> None:
    res, observed, sim = await _run_e2e("rule_violations", tmp_path)
    # 1. Fog-of-War Sanitizer stripped offscreen leaks from frames delivered to client
    assert res.sanitization_totals["total_leaks_stripped"] >= 5
    for frame in observed:
        assert len(frame.stashItems) == 0
        assert frame.stashGold == 0
        assert all(t.type != 1029 for t in frame.triggerData)
        assert all(m.name != "Offscreen Diablo" for m in frame.monsterData)
        assert all(it.ID != 999 for it in frame.itemData)

    # 2. All 6 illegal commands sent on L2 were blocked and NEVER reached the upstream engine
    assert res.blocked_commands_count == 6
    assert sim.received_commands == []

    # 3. Forced mid-difficulty Town return triggered immediate Rule #5 DISQUALIFY
    assert res.status == "DISQUALIFIED"
    assert res.autopsy_report.proximate_cause == "RULE_VIOLATION_DQ"


@pytest.mark.asyncio
async def test_e2e_ironman_clear_48_floors(tmp_path: Path) -> None:
    res, _, _ = await _run_e2e("ironman_clear", tmp_path)
    assert res.status == "VICTORY"
    assert res.max_depth == 48
    assert res.ironman_clear is True
    assert res.autopsy_report.proximate_cause == "VICTORY_IRONMAN_CLEAR"


@pytest.mark.asyncio
async def test_e2e_abrupt_disconnect_records_aborted_run(tmp_path: Path) -> None:
    res, observed, _ = await _run_e2e("echo_15h", tmp_path, abort_after_frames=4)
    assert len(observed) == 4
    assert res.status == "ABORTED"
    store = LedgerStore(tmp_path / "ledger.sqlite")
    ok, errs = store.verify_chain()
    assert ok and errs == []
    lb = store.get_leaderboard(mode="official")
    assert len(lb) == 1 and lb[0].aborted_runs == 1


@pytest.mark.asyncio
async def test_e2e_proxy_udp_discovery_advertisement(tmp_path: Path) -> None:
    async with SyntheticDAPIServer("echo_15h", host="127.0.0.1", port=0) as sim:
        proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=sim.bound_port,
            listen_host="127.0.0.1",
            listen_port=0,
            udp_discovery_port=19424,
            ledger_path=tmp_path / "udp_ledger.sqlite",
            artifacts_root=tmp_path / "runs",
        )
        bound_tcp = await proxy.start()
        try:
            discovered = await discover_engine_port(host="127.0.0.1", discovery_port=19424, timeout=2.0)
            assert discovered == bound_tcp
        finally:
            await proxy.stop()


@pytest.mark.asyncio
async def test_e2e_simulator_flagged_and_excluded_from_official_leaderboard(tmp_path: Path) -> None:
    async with SyntheticDAPIServer("ironman_clear", host="127.0.0.1", port=0) as sim:
        proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=sim.bound_port,
            listen_host="127.0.0.1",
            listen_port=0,
            ledger_path=tmp_path / "sim_ledger.sqlite",
            artifacts_root=tmp_path / "runs",
            agent_id="sim-e2e-agent",
            is_simulator=True,
        )
        proxy_task = asyncio.create_task(proxy.serve_one_run(timeout=15.0))
        while proxy.bound_port == 0:
            await asyncio.sleep(0.01)

        await drive_scenario_client("127.0.0.1", proxy.bound_port, "ironman_clear")
        res = await proxy_task

    assert res.status == "VICTORY"
    assert res.max_depth == 48
    assert res.is_simulator is True
    assert res.engine_name == "DAIT-Simulator"
    assert res.final_level == 33
    assert res.autopsy_report.is_simulator is True
    assert res.autopsy_report.engine_version == "DAIT-Simulator"
    assert "[SIMULATOR — UNOFFICIAL]" in (res.artifacts_dir / "autopsy.html").read_text(encoding="utf-8")
    assert "[SIMULATOR — UNOFFICIAL]" in (res.artifacts_dir / "autopsy.md").read_text(encoding="utf-8")

    store = LedgerStore(tmp_path / "sim_ledger.sqlite")
    assert store.get_leaderboard(mode="official") == []
    sim_lb = store.get_leaderboard(mode="simulator")
    assert len(sim_lb) == 1 and sim_lb[0].agent_id == "sim-e2e-agent"


@pytest.mark.asyncio
async def test_e2e_tick_striding_early_interrupts_server_tps_and_timing_profile(tmp_path: Path) -> None:
    import json
    from dait.constants import HeroClass, MonsterMode, PlayerMode, display_to_raw_hp
    from dait.proto import game_pb2
    from dait.replay import verify_replay
    from dait.sdk import DAPIClient, cmd_move, cmd_set_fps

    # Guard against > 255 TPS (DevilutionX uint8_t nTickRate wrap/SIGFPE)
    with pytest.raises(ValueError, match="255"):
        IronmanEvaluatorProxy(
            ledger_path=tmp_path / "bad_tps.sqlite",
            artifacts_root=tmp_path / "bad_runs",
            server_tps=1024,
        )

    def _mk_frame(currlevel: int, px: int, hp: int, *, mob: bool = False) -> game_pb2.FrameUpdate:
        f = game_pb2.FrameUpdate()
        f.player = 0
        f.gameMode = 1
        f.currlevel = currlevel
        f.cursor = 1
        p = f.playerData.add()
        p.pnum = 0
        p._pClass = HeroClass.WARRIOR
        p._pLevel = 1
        p._pExperience = 0
        p._px = px
        p._py = 25
        p._pfutx = px
        p._pfuty = 25
        p._pmode = PlayerMode.PM_STAND
        p.plrlevel = currlevel
        p._pHitPoints = display_to_raw_hp(hp)
        p._pMaxHP = display_to_raw_hp(70)
        p._pGold = 100
        p.HoldItem = -1
        p.InvBody.extend([-1] * 7)
        p.InvList.extend([-1] * 40)
        p.InvGrid.extend([-1] * 40)
        p.SpdList.extend([-1] * 8)
        if mob:
            f.monsterData.add(index=5, name="Skeleton", x=px + 2, y=25, mode=MonsterMode.STAND)
        return f

    # Build 12-frame sequence exercising strided quiet ticks + all early interrupts:
    # t=0: Town (delivered)
    # t=1: L1 entry -> interrupt floor_change (delivered)
    # t=2..4: quiet walk on L1 -> strided (t=2..4 skipped? ticks_since=1..3 -> t=2,3,4 strided, t=5 delivered at stride=4? Wait: stride=5 skips up to 4 ticks!)
    # t=2,3 quiet (strided)
    # t=4: new visible Skeleton -> interrupt new_monster (delivered!)
    # t=5: quiet with same Skeleton (strided)
    # t=6: HP drops 70 -> 58 -> interrupt hp_loss (delivered!)
    # t=7..10: quiet ticks -> ticks_since 1..4 skipped at t=7..10, t=11 delivered on stride boundary!
    # t=12: DEATH
    frames = [
        _mk_frame(0, 25, 70),
        _mk_frame(1, 30, 70),
        _mk_frame(1, 31, 70),
        _mk_frame(1, 32, 70),
        _mk_frame(1, 33, 70, mob=True),
        _mk_frame(1, 33, 70, mob=True),
        _mk_frame(1, 33, 58, mob=True),
        _mk_frame(1, 34, 58, mob=True),
        _mk_frame(1, 35, 58, mob=True),
        _mk_frame(1, 36, 58, mob=True),
        _mk_frame(1, 37, 58, mob=True),
        _mk_frame(1, 38, 58, mob=True),
        _mk_frame(1, 38, 0, mob=True),
    ]

    repo_ini = Path(__file__).resolve().parents[1] / "docker" / "official_diablo.ini"
    fake_bin = tmp_path / "devilutionx"
    fake_bin.write_bytes(b"devilutionx-bin")
    fake_mpq = tmp_path / "diabdat.mpq"
    fake_mpq.write_bytes(b"diabdat-mpq")

    ledger_path = tmp_path / "stride_ledger.sqlite"
    async with SyntheticDAPIServer(custom_frames=frames, host="127.0.0.1", port=0) as sim:
        proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=sim.bound_port,
            listen_host="127.0.0.1",
            listen_port=0,
            ledger_path=ledger_path,
            artifacts_root=tmp_path / "runs",
            agent_id="stride-agent",
            mode=EnforcementMode.OFFICIAL,
            engine_binary_path=fake_bin,
            diabdat_mpq_path=fake_mpq,
            config_ini_path=repo_ini,
            server_tps=100,
            tick_stride=5,
        )
        proxy_task = asyncio.create_task(proxy.serve_one_run(timeout=15.0))
        while proxy.bound_port == 0:
            await asyncio.sleep(0.01)

        client = DAPIClient()
        await client.connect("127.0.0.1", proxy.bound_port)
        seen_levels: list[int] = []
        try:
            while True:
                fr = await client.recv_frame()
                if fr is None:
                    break
                seen_levels.append(fr.currlevel)
                cmds = [cmd_move(26, 26)]
                # Client attempts SetFPS on turn 0 -> MUST be blocked by IronmanEnforcer while server_tps=100 is injected
                if len(seen_levels) == 1:
                    cmds.append(cmd_set_fps(200))
                try:
                    await client.send_commands(cmds)
                except (OSError, ConnectionError):
                    break
        finally:
            await client.close()

        res = await proxy_task

    assert res.status == "DEATH"
    assert res.blocked_commands_count == 1
    # Server injected setFPS once on tick 0 + client move commands forwarded on active turns (only 1 setFPS received upstream)
    assert sim.received_commands.count("setFPS") == 1
    assert res.timing_profile["total_ticks"] == 13
    assert res.timing_profile["strided_ticks"] == 7
    assert res.timing_profile["agent_round_trips"] == 5
    assert res.timing_profile["stride_interrupts"].get("floor_change", 0) == 1
    assert res.timing_profile["stride_interrupts"].get("new_monster", 0) == 1
    assert res.timing_profile["stride_interrupts"].get("hp_loss", 0) == 1
    assert "0" in res.timing_profile["by_floor"] and "1" in res.timing_profile["by_floor"]
    assert (res.artifacts_dir / "timing_profile.json").exists()
    att_json = json.loads((res.artifacts_dir / "attestation.json").read_text(encoding="utf-8"))
    assert att_json["server_tps"] == 100 and att_json["tick_stride"] == 5
    assert res.receipt is not None and len(res.receipt.attestation_sha256) == 64

    vrep = verify_replay(res.replay_path, ledger_path=ledger_path)
    assert vrep.verified is True and vrep.ledger_match is True
    assert vrep.total_ticks == 13


