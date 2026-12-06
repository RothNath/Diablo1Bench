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

