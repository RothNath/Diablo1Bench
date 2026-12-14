"""Tests for DAIT Match Replay recording, cryptographic verification, anomaly audit, CLI, and HTML playback."""

from __future__ import annotations

import asyncio
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from click.testing import CliRunner

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from dait.cli import main
from dait.constants import Difficulty, HeroClass, MonsterMode, level_for_experience
from dait.ledger import LedgerStore
from dait.proto import game_pb2
from dait.proxy import IronmanEvaluatorProxy
from dait.replay import (
    ReplayFooter,
    ReplayHeader,
    ReplayRecorder,
    format_replay_ascii,
    read_replay,
    render_replay_html,
    verify_replay,
)
from dait.rules import EnforcementMode
from dait.simulator import InteractiveDAPIServer, SyntheticDAPIServer, drive_scenario_client
from examples.ironman_bot.run_bot import run_bot_async
from tests.test_rules import _make_valid_frame


@pytest.mark.asyncio
async def test_replay_record_verify_and_tamper_detection_official_clear(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.sqlite"
    runs_dir = tmp_path / "runs"

    async with SyntheticDAPIServer("ironman_clear", host="127.0.0.1", port=0) as sim:
        proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=sim.bound_port,
            listen_host="127.0.0.1",
            listen_port=0,
            ledger_path=ledger_path,
            artifacts_root=runs_dir,
            agent_id="clear-validator",
            mode=EnforcementMode.OFFICIAL,
        )
        proxy_task = asyncio.create_task(proxy.serve_one_run(timeout=15.0))
        while proxy.bound_port == 0:
            await asyncio.sleep(0.01)

        await drive_scenario_client("127.0.0.1", proxy.bound_port, "ironman_clear")
        res = await proxy_task

    assert res.status == "VICTORY"
    assert res.replay_path is not None and res.replay_path.exists()
    assert res.replay_sha256
    assert res.receipt is not None and res.receipt.replay_sha256 == res.replay_sha256
    replay_html_path = res.artifacts_dir / "replay.html"
    assert replay_html_path.exists()

    rep = verify_replay(res.replay_path, ledger_path=ledger_path)
    assert rep.verified is True
    assert rep.ledger_checked is True and rep.ledger_match is True
    assert rep.replayed_status == "VICTORY"
    assert rep.replayed_depth == 48
    assert rep.difficulties_beaten == 3
    assert rep.ironman_clear is True
    assert rep.anomalies == []
    assert rep.errors == []

    # Corrupt replay file on disk -> BOTH LedgerStore.verify_chain() and verify_replay() MUST catch tamper
    res.replay_path.write_bytes(b"corrupted-tampered-bytes")
    store = LedgerStore(ledger_path)
    ok_chain, errs_chain = store.verify_chain()
    assert not ok_chain
    assert any("replay" in err.lower() and "tamper" in err.lower() for err in errs_chain)

    tampered_rep = verify_replay(res.replay_path, ledger_path=ledger_path)
    assert tampered_rep.verified is False
    assert tampered_rep.ledger_match is False
    assert tampered_rep.errors


def test_replay_catches_forged_footer_vs_raw_frames(tmp_path: Path) -> None:
    replay_path = tmp_path / "forged.dait.gz"
    rec = ReplayRecorder(
        replay_path,
        ReplayHeader(
            run_id="run-forged-1",
            agent_id="cheater",
            engine_name="DevilutionX",
            mode=EnforcementMode.OFFICIAL.value,
            is_simulator=False,
            started_at=datetime.now(UTC).isoformat(),
        ),
    )

    f0 = _make_valid_frame(diff=Difficulty.NORMAL, currlevel=0, level=1, xp=0)
    rec.record_tick(0, f0)
    for lvl in range(1, 17):
        xp = lvl * 7_500
        fr = _make_valid_frame(
            diff=Difficulty.NORMAL,
            currlevel=lvl,
            level=level_for_experience(xp),
            xp=xp,
        )
        if lvl == 16:
            fr.monsterData.add(index=1, name="Diablo", x=26, y=25, mode=MonsterMode.DEATH)
        rec.record_tick(lvl, fr)

    # Forge a 48-floor Hell clear claim in the footer even though frames stopped at Normal L16
    rec.finalize(
        ReplayFooter(
            terminal_status="VICTORY",
            max_depth=48,
            difficulties_beaten=3,
            final_level=33,
            final_xp=35_000_000,
            ironman_clear=True,
            total_ticks=17,
            engine_name="DevilutionX",
            is_simulator=False,
            proximate_cause="VICTORY_IRONMAN_CLEAR",
        )
    )

    report = verify_replay(replay_path)
    assert report.verified is False
    assert report.replayed_depth == 16
    assert report.replayed_level == 12
    assert report.replayed_status == "GATE_BLOCKED"
    assert any("FRAME_INTEGRITY_MISMATCH" in e for e in report.errors)
    assert any("SUSPICIOUS_LOW_LEVEL_DIABLO_KILL" in a for a in report.anomalies)


@pytest.mark.asyncio
async def test_replay_warrior_live_match_flags_low_level_diablo_and_renders_html_and_ascii(
    tmp_path: Path,
) -> None:
    ledger_path = tmp_path / "warrior_ledger.sqlite"
    runs_dir = tmp_path / "runs"

    async with InteractiveDAPIServer(
        seed=101,
        hero_class=HeroClass.WARRIOR,
        host="127.0.0.1",
        port=0,
        max_ticks=12000,
        inject_leaks=True,
        realistic=False,
    ) as sim:
        proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=sim.bound_port,
            listen_host="127.0.0.1",
            listen_port=0,
            ledger_path=ledger_path,
            artifacts_root=runs_dir,
            agent_id="example-bot",
            agent_version="0.2",
            is_simulator=True,
        )
        proxy_task = asyncio.create_task(proxy.serve_one_run(timeout=60.0))
        while proxy.bound_port == 0:
            await asyncio.sleep(0.01)

        await run_bot_async(host="127.0.0.1", port=proxy.bound_port, max_ticks=12000)
        res = await proxy_task

    assert res.status == "GATE_BLOCKED"
    assert res.replay_path is not None and res.replay_path.exists()
    assert res.receipt is not None and res.receipt.replay_sha256 == res.replay_sha256

    header, ticks, footer = read_replay(res.replay_path)
    assert header.is_simulator is True
    assert footer is not None and footer.total_ticks == len(ticks) and len(ticks) > 100

    report = verify_replay(res.replay_path, ledger_path=ledger_path)
    assert report.verified is True
    assert report.ledger_checked is True and report.ledger_match is True
    assert report.replayed_status == "GATE_BLOCKED"
    assert report.replayed_depth == 16
    assert report.replayed_level == 12
    assert any(a.startswith("SIMULATOR_ENGINE:") for a in report.anomalies)
    assert any(a.startswith("DIFFICULTY_GATE_ISSUE:") for a in report.anomalies)
    assert any(a.startswith("SUSPICIOUS_LOW_LEVEL_DIABLO_KILL:") for a in report.anomalies)

    html_path = res.artifacts_dir / "replay.html"
    assert html_path.exists()
    html_text = html_path.read_text(encoding="utf-8")
    assert len(html_text.encode("utf-8")) < 2_000_000
    assert '<canvas id="map-canvas"' in html_text
    assert 'id="replay-data"' in html_text
    assert "SUSPICIOUS_LOW_LEVEL_DIABLO_KILL" in html_text
    assert "[SIMULATOR — UNOFFICIAL]" in html_text
    m = re.search(r'<script[^>]+id="replay-data"[^>]*>(.*?)</script>', html_text, re.DOTALL)
    assert m is not None
    parsed = json.loads(m.group(1))
    assert "frameKeys" in parsed and "t" in parsed["frameKeys"]
    assert len(parsed["frames"]) > 100
    assert parsed["floors"]
    for fl in parsed["floors"].values():
        if fl["w"] > 0 and fl["h"] > 0:
            assert isinstance(fl["rle"], str) and len(fl["rle"]) > 0

    ascii_dump = format_replay_ascii(res.replay_path, floor=16)
    assert "@" in ascii_dump
    assert "Diablo" in ascii_dump
    assert "clvl 12" in ascii_dump


@pytest.mark.asyncio
async def test_replay_cli_verify_render_and_inspect(tmp_path: Path) -> None:
    ledger_path = tmp_path / "cli_ledger.sqlite"
    runs_dir = tmp_path / "runs"

    async with SyntheticDAPIServer("echo_15h", host="127.0.0.1", port=0) as sim:
        proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=sim.bound_port,
            listen_host="127.0.0.1",
            listen_port=0,
            ledger_path=ledger_path,
            artifacts_root=runs_dir,
            agent_id="cli-sim",
            is_simulator=True,
        )
        proxy_task = asyncio.create_task(proxy.serve_one_run(timeout=15.0))
        while proxy.bound_port == 0:
            await asyncio.sleep(0.01)
        await drive_scenario_client("127.0.0.1", proxy.bound_port, "echo_15h")
        res = await proxy_task

    assert res.replay_path is not None
    runner = CliRunner()

    json_out = tmp_path / "verify.json"
    v_res = runner.invoke(
        main,
        ["replay", "verify", str(res.replay_path), "--db", str(ledger_path), "--json-out", str(json_out)],
    )
    assert v_res.exit_code == 0, v_res.output
    assert "verified=True" in v_res.output
    assert "Ledger Match: True" in v_res.output
    assert json.loads(json_out.read_text(encoding="utf-8"))["verified"] is True

    out_html = tmp_path / "custom_replay.html"
    r_res = runner.invoke(
        main,
        ["replay", "render", str(res.replay_path), "--db", str(ledger_path), "--out", str(out_html)],
    )
    assert r_res.exit_code == 0, r_res.output
    assert out_html.exists() and '<canvas id="map-canvas"' in out_html.read_text(encoding="utf-8")

    i_res = runner.invoke(main, ["replay", "inspect", str(res.replay_path), "--floor", "14"])
    assert i_res.exit_code == 0, i_res.output
    assert "Key Moments:" in i_res.output
    assert "Blood Knight" in i_res.output
