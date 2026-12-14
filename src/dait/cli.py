"""DAIT Command-Line Interface (`dait`)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import click

from dait.dashboard.report import render_autopsy_html, render_leaderboard_html
from dait.ledger.store import LedgerStore
from dait.proxy.evaluator import IronmanEvaluatorProxy
from dait.replay import format_replay_ascii, render_replay_html, verify_replay
from dait.rules.models import EnforcementMode
from dait.constants import (
    DEFAULT_DEATH_CLIP_POST_SECONDS,
    DEFAULT_MAX_RUN_WALL_SECONDS,
    DEFAULT_MAX_THINK_TIME_SECONDS,
    DEFAULT_MAX_TOWN_WINDOW_TICKS,
    DEFAULT_RING_SEGMENT_SECONDS,
    DEFAULT_RING_SEGMENT_WRAP,
    DEFAULT_SHM_RING_ROOT,
    DEFAULT_STALL_MAX_SECONDS,
    DEFAULT_STALL_MAX_TICKS,
    EXPECTED_ENGINE_NAME,
    CompetitionTrack,
    HeroClass,
)
from dait.llm.bridge import DirectPlayHTTPBridge, fetch_bridge_state, send_bridge_action
from dait.llm.controller import DirectPlayController
from dait.simulator.dapi_sim import (
    SCENARIO_NAMES,
    SyntheticDAPIServer,
    drive_scenario_client,
)
from dait.simulator.interactive_sim import InteractiveDAPIServer
from dait.telemetry.autopsy import CausalAutopsyEngine


@click.group()
def main() -> None:
    """DAIT — The Diablo 1 Ironman Benchmark & Evaluator ('DAPI for Safety')."""


@main.command()
@click.option("--engine-host", default="127.0.0.1", show_default=True, help="DevilutionX DAPI host.")
@click.option("--engine-port", default=1025, type=int, show_default=True, help="DevilutionX DAPI TCP port (or 0 to auto-discover via UDP).")
@click.option("--listen-host", default="127.0.0.1", show_default=True, help="Proxy listen host.")
@click.option("--listen-port", default=1026, type=int, show_default=True, help="Proxy listen TCP port.")
@click.option("--udp-discovery-port", default=None, type=int, help="Optional UDP port to answer agent DAPI discovery broadcasts.")
@click.option("--ledger", "ledger_path", default="dait_ledger.sqlite", show_default=True, help="SQLite ledger file path.")
@click.option("--out", "artifacts_root", default="runs", show_default=True, help="Output directory for run telemetry & autopsies.")
@click.option("--agent-id", default="agent-0", show_default=True, help="Agent identifier recorded in committed ledger.")
@click.option("--agent-version", default="0.1.0", show_default=True, help="Agent version.")
@click.option("--engine-name", default=EXPECTED_ENGINE_NAME, show_default=True, help="Engine identifier reported by upstream DAPI host.")
@click.option(
    "--mode",
    type=click.Choice(["official", "simulator", "local_dev"]),
    default="official",
    show_default=True,
    help="Rule enforcement strictness.",
)
@click.option(
    "--track",
    type=click.Choice(["expert", "llm"]),
    default="expert",
    show_default=True,
    help="Competition track (`llm` = Track A Direct LLM Play, `expert` = Track B Expert Systems/RL).",
)
@click.option(
    "--simulator",
    is_flag=True,
    help="Flag run as DAIT-Simulator (unofficial; excluded from Official leaderboard).",
)
@click.option("--strict-dq-commands", is_flag=True, help="Disqualify immediately on disallowed commands instead of blocking.")
@click.option("--single-run", is_flag=True, help="Evaluate a single run and exit.")
@click.option("--engine-binary", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None, help="DevilutionX executable to SHA-256 attest in SQLite ledger (Rule #11).")
@click.option("--diabdat-mpq", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None, help="DIABDAT.MPQ archive to SHA-256 attest in SQLite ledger (Rule #11).")
@click.option("--config-ini", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None, help="Official diablo.ini file to validate against Rule #11 & SHA-256 attest.")
@click.option("--server-tps", type=int, default=None, help="Server-injected DevilutionX tick rate in [1..255] TPS (client SetFPS remains blocked).")
@click.option("--tick-stride", type=int, default=1, show_default=True, help="Forward 1 of N ordinary ticks to agent (interrupts early on HP loss, new monster, or floor change).")
@click.option("--stall-max-seconds", type=float, default=None, help="Anti-stall wall timeout (0 disables; defaults to track preset).")
@click.option("--stall-max-ticks", type=int, default=DEFAULT_STALL_MAX_TICKS, show_default=True, help="Anti-stall tick timeout (0 disables).")
@click.option("--max-run-wall-seconds", type=float, default=None, help="Max total run wall duration in seconds (0 disables; defaults to track preset).")
@click.option("--max-think-time-seconds", type=float, default=None, help="Cumulative agent socket wait think-time bank in seconds (0 disables; defaults to track preset).")
@click.option("--max-town-window-ticks", type=int, default=DEFAULT_MAX_TOWN_WINDOW_TICKS, show_default=True, help="Per-town-window tick cap (0 disables).")
@click.option("--capture-display", default=None, help="Optional Xvfb DISPLAY (e.g. :98) to capture via live /dev/shm ffmpeg ring buffer.")
@click.option("--capture-format", type=click.Choice(["webm", "mp4"]), default="webm", show_default=True, help="Death clip video container format.")
@click.option("--capture-shm-dir", default=DEFAULT_SHM_RING_ROOT, show_default=True, help="RAM-backed root directory for rolling ffmpeg segments.")
@click.option("--capture-segment-time", type=int, default=DEFAULT_RING_SEGMENT_SECONDS, show_default=True, help="Rolling ffmpeg segment duration in seconds.")
@click.option("--capture-segment-wrap", type=int, default=DEFAULT_RING_SEGMENT_WRAP, show_default=True, help="Number of rolling ffmpeg ring segments before wrap.")
@click.option("--capture-post-death-seconds", type=float, default=DEFAULT_DEATH_CLIP_POST_SECONDS, show_default=True, help="Seconds of post-death video to capture after PM_DEATH.")
def proxy(
    engine_host: str,
    engine_port: int,
    listen_host: str,
    listen_port: int,
    udp_discovery_port: int | None,
    ledger_path: str,
    artifacts_root: str,
    agent_id: str,
    agent_version: str,
    engine_name: str,
    mode: str,
    track: str,
    simulator: bool,
    strict_dq_commands: bool,
    single_run: bool,
    engine_binary: Path | None,
    diabdat_mpq: Path | None,
    config_ini: Path | None,
    server_tps: int | None,
    tick_stride: int,
    stall_max_seconds: float | None,
    stall_max_ticks: int,
    max_run_wall_seconds: float | None,
    max_think_time_seconds: float | None,
    max_town_window_ticks: int,
    capture_display: str | None,
    capture_format: str,
    capture_shm_dir: str,
    capture_segment_time: int,
    capture_segment_wrap: int,
    capture_post_death_seconds: float,
) -> None:
    """Run the live Ironman Evaluator Proxy in front of DevilutionX + DAPI."""
    resolved_engine_port = None if engine_port == 0 else engine_port
    ev_proxy = IronmanEvaluatorProxy(
        engine_host=engine_host,
        engine_port=resolved_engine_port,
        listen_host=listen_host,
        listen_port=listen_port,
        udp_discovery_port=udp_discovery_port,
        ledger_path=ledger_path,
        artifacts_root=artifacts_root,
        agent_id=agent_id,
        agent_version=agent_version,
        engine_name=engine_name,
        mode=EnforcementMode(mode),
        track=track,
        strict_dq_on_command_violation=strict_dq_commands,
        is_simulator=simulator,
        engine_binary_path=engine_binary,
        diabdat_mpq_path=diabdat_mpq,
        config_ini_path=config_ini,
        server_tps=server_tps,
        tick_stride=tick_stride,
        stall_max_seconds=stall_max_seconds,
        stall_max_ticks=stall_max_ticks,
        max_run_wall_seconds=max_run_wall_seconds,
        max_think_time_seconds=max_think_time_seconds,
        max_town_window_ticks=max_town_window_ticks,
        capture_display=capture_display,
        capture_shm_root=capture_shm_dir,
        capture_format=capture_format,
        capture_segment_time=capture_segment_time,
        capture_segment_wrap=capture_segment_wrap,
        capture_post_death_seconds=capture_post_death_seconds,
    )

    sim_tag = " [SIMULATOR — UNOFFICIAL]" if ev_proxy.is_simulator else ""
    track_tag = " [TRACK A: DIRECT LLM]" if ev_proxy.track == CompetitionTrack.LLM.value else " [TRACK B: EXPERT]"
    if single_run:
        click.echo(f"DAIT Ironman Evaluator{track_tag}{sim_tag} listening on {listen_host}:{listen_port} (single-run mode)...")
        res = asyncio.run(ev_proxy.serve_one_run())
        att_short = res.attestation.attestation_sha256[:12] if (res.attestation and res.attestation.attestation_sha256) else "none"
        tp = res.timing_profile or {}
        click.echo(
            f"Run {res.run_id} finished{track_tag}{sim_tag}: engine={res.engine_name} track={res.track} status={res.status} "
            f"depth={res.max_depth}/48 clvl={res.final_level} xp={res.final_xp:,} "
            f"CAH={res.autopsy_report.credit_assignment_horizon} "
            f"cause={res.autopsy_report.proximate_cause} "
            f"wall={tp.get('wall_s', 0.0):.2f}s eff_tps={tp.get('effective_tps', 0.0):.1f} "
            f"strided={tp.get('strided_ticks', 0)} att={att_short} artifacts={res.artifacts_dir}"
        )
        if res.replay_path is not None:
            click.echo(f"Replay saved -> {res.replay_path} (sha256={res.replay_sha256[:12]})")
        if res.death_clip_path is not None:
            click.echo(f"Death clip saved -> {res.death_clip_path} (sha256={res.death_clip_sha256[:12]})")
    else:
        click.echo(f"DAIT Ironman Evaluator{track_tag}{sim_tag} listening on {listen_host}:{listen_port} -> engine {engine_host}:{engine_port}")
        asyncio.run(ev_proxy.serve_forever())


@main.command()
@click.option(
    "--scenario",
    type=click.Choice([*SCENARIO_NAMES, "all"]),
    default="all",
    show_default=True,
    help="Deterministic wire-level scenario to simulate.",
)
@click.option("--out", "out_dir", default="runs/sim", show_default=True, help="Output directory for ledger & reports.")
@click.option("--agent-prefix", default="sim-agent", show_default=True, help="Agent ID prefix for simulated runs.")
def simulate(scenario: str, out_dir: str, agent_prefix: str) -> None:
    """Run deterministic end-to-end wire simulations through the live Ironman Evaluator."""
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    ledger_path = out_path / "ledger.sqlite"
    scenarios = list(SCENARIO_NAMES) if scenario == "all" else [scenario]

    async def _run_all():
        results = []
        for sc in scenarios:
            agent_id = f"{agent_prefix}-{sc}" if len(scenarios) > 1 else agent_prefix
            async with SyntheticDAPIServer(sc, host="127.0.0.1", port=0) as sim:
                ev_proxy = IronmanEvaluatorProxy(
                    engine_host="127.0.0.1",
                    engine_port=sim.bound_port,
                    listen_host="127.0.0.1",
                    listen_port=0,
                    ledger_path=ledger_path,
                    artifacts_root=out_path / "runs",
                    agent_id=agent_id,
                    agent_version="sim-0.1",
                    is_simulator=True,
                )
                proxy_task = asyncio.create_task(ev_proxy.serve_one_run(timeout=15.0))
                while ev_proxy.bound_port == 0:
                    if proxy_task.done():
                        await proxy_task
                    await asyncio.sleep(0.01)
                await drive_scenario_client("127.0.0.1", ev_proxy.bound_port, sc)
                res = await proxy_task
                results.append((sc, res))
        return results

    results = asyncio.run(_run_all())
    for sc, res in results:
        click.echo(
            f"[{sc}] [SIMULATOR — UNOFFICIAL] run_id={res.run_id} status={res.status} depth={res.max_depth}/48 "
            f"clvl={res.final_level} xp={res.final_xp:,} clear={res.ironman_clear} "
            f"CAH={res.autopsy_report.credit_assignment_horizon} "
            f"cause={res.autopsy_report.proximate_cause} leaks_stripped={res.sanitization_totals['total_leaks_stripped']} "
            f"blocked_cmds={res.blocked_commands_count} artifacts={res.artifacts_dir}"
        )

    store = LedgerStore(ledger_path)
    chain_ok, errs = store.verify_chain()
    official_lb = store.get_leaderboard(mode="official")
    sim_lb = store.get_leaderboard(mode="simulator")
    recent = store.list_runs(mode="simulator")
    lb_html = render_leaderboard_html(
        sim_lb,
        chain_valid=chain_ok,
        recent_runs=recent,
        mode_label="Simulator Practice (Unofficial — excluded from Official DevilutionX standings)",
        output_dir=out_path,
    )
    (out_path / "leaderboard.html").write_text(lb_html, encoding="utf-8")
    click.echo(
        f"Ledger chain valid: {chain_ok} ({len(errs)} errors) | "
        f"Official entries={len(official_lb)} (simulator runs excluded) | "
        f"Simulator Leaderboard -> {out_path / 'leaderboard.html'}"
    )


@main.command()
@click.argument("telemetry_jsonl", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--json-out", type=click.Path(dir_okay=False, path_type=Path), default=None)
@click.option("--md-out", type=click.Path(dir_okay=False, path_type=Path), default=None)
@click.option("--html-out", type=click.Path(dir_okay=False, path_type=Path), default=None)
def autopsy(
    telemetry_jsonl: Path,
    json_out: Path | None,
    md_out: Path | None,
    html_out: Path | None,
) -> None:
    """Recompute Causal Autopsy JSON/Markdown/HTML from a saved `telemetry.jsonl`."""
    report, timeseries = CausalAutopsyEngine.from_jsonl(telemetry_jsonl)
    ds_path = telemetry_jsonl.parent / "death_snapshot.json"
    death_snapshot = None
    if ds_path.exists() and ds_path.is_file():
        try:
            death_snapshot = json.loads(ds_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            death_snapshot = None
    death_clip_path = None
    for clip_name in ("death_clip.webm", "death_clip.mp4"):
        cand = telemetry_jsonl.parent / clip_name
        if cand.exists() and cand.is_file() and cand.stat().st_size > 0:
            death_clip_path = cand
            break
    if json_out is not None:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(CausalAutopsyEngine.to_json(report), encoding="utf-8")
    if md_out is not None:
        md_out.parent.mkdir(parents=True, exist_ok=True)
        md_out.write_text(CausalAutopsyEngine.to_markdown(report), encoding="utf-8")
    if html_out is not None:
        html_out.parent.mkdir(parents=True, exist_ok=True)
        html_out.write_text(
            render_autopsy_html(
                report,
                timeseries,
                death_snapshot=death_snapshot,
                death_clip_path=death_clip_path,
                output_dir=html_out.parent,
            ),
            encoding="utf-8",
        )
    if json_out is None and md_out is None and html_out is None:
        click.echo(CausalAutopsyEngine.to_markdown(report))
    else:
        click.echo(
            f"Autopsy generated: run={report.run_id} depth={report.dait_depth}/48 "
            f"CAH={report.credit_assignment_horizon} cause={report.proximate_cause}"
        )


@main.command()
@click.option("--db", "db_path", default="dait_ledger.sqlite", show_default=True, help="SQLite ledger path.")
@click.option(
    "--mode",
    default="official",
    show_default=True,
    help="Evaluation mode filter (`official` = DevilutionX only, `simulator`, or `all`).",
)
@click.option(
    "--hero-class",
    default="all",
    show_default=True,
    help="Filter leaderboard by hero class (`all`, `warrior`, `rogue`, `sorcerer`).",
)
@click.option(
    "--track",
    type=click.Choice(["all", "llm", "expert"]),
    default="all",
    show_default=True,
    help="Filter leaderboard by track (`llm` = Track A Direct LLM, `expert` = Track B Expert Systems, or `all`).",
)
@click.option("--verify", is_flag=True, help="Verify cryptographic SHA-256 receipt hash chain.")
@click.option("--html", "html_out", type=click.Path(dir_okay=False, path_type=Path), default=None, help="Export leaderboard HTML.")
@click.option(
    "--embed-clips",
    is_flag=True,
    default=False,
    help="Base64-embed death video clips into the exported HTML for standalone viewing.",
)
def leaderboard(
    db_path: str,
    mode: str,
    hero_class: str,
    track: str,
    verify: bool,
    html_out: Path | None,
    embed_clips: bool,
) -> None:
    """Display simplified Depth-by-Class standings with Difficulty Crowns."""
    from dait.ledger.store import format_crowns

    store = LedgerStore(db_path)
    mode_filter = None if mode == "all" else mode
    class_filter = None if hero_class.lower() == "all" else hero_class
    track_filter = None if track == "all" else track
    entries = store.get_leaderboard(mode=mode_filter, hero_class=class_filter, track=track_filter)
    chain_ok, errs = store.verify_chain()

    mode_banner = {
        "official": "Official (Real DevilutionX Only)",
        "simulator": "Simulator Practice (Unofficial)",
        "all": "All Runs (Official + Unofficial Simulator)",
    }.get(mode, mode)
    track_banner = {
        "llm": "Track A: Direct LLM",
        "expert": "Track B: Expert Systems",
        "all": "All Tracks",
    }.get(track, track)
    click.echo(f"DAIT Class Leaderboard [{mode_banner} | {track_banner}] (Best Depth Reached | Crowns | XP Tiebreaker)")
    click.echo("-" * 102)
    click.echo(f"{'Rank':<5} {'Agent':<26} {'Track':<8} {'Class':<10} {'Depth':>7} {'Crowns':<8} {'Best XP':>10} {'Runs':>5}")
    for e in entries:
        crowns = format_crowns(e.crowns)
        click.echo(
            f"#{e.rank:<4} {e.agent_id:<26} {e.track:<8} {e.hero_class:<10} "
            f"{f'L{e.best_depth}/48':>7} {crowns:<8} {e.best_xp:>10,} {e.total_runs:>5}"
        )

    if verify:
        if chain_ok:
            click.echo("SHA-256 Ledger Chain: VALID")
        else:
            click.echo(f"SHA-256 Ledger Chain: INVALID ({len(errs)} error(s))")
            for err in errs:
                click.echo(f"  - {err}")
            raise SystemExit(1)

    if html_out is not None:
        recent = store.list_runs(mode=mode_filter, track=track_filter)
        if class_filter is not None:
            recent = [r for r in recent if r.hero_class.lower() == class_filter.lower()]
        html_out.parent.mkdir(parents=True, exist_ok=True)
        html_out.write_text(
            render_leaderboard_html(
                entries,
                chain_valid=chain_ok,
                recent_runs=recent,
                mode_label=f"{mode_banner} — {track_banner}",
                output_dir=html_out.parent,
                embed_clips=embed_clips,
            ),
            encoding="utf-8",
        )
        click.echo(f"Exported leaderboard HTML -> {html_out}")


@main.command("sim-server")
@click.option("--seed", default=42, type=int, show_default=True, help="Procedural dungeon seed.")
@click.option("--host", default="127.0.0.1", show_default=True, help="Bind host.")
@click.option("--port", default=1025, type=int, show_default=True, help="Bind TCP port.")
@click.option(
    "--hero-class",
    type=click.Choice(["warrior", "rogue", "sorcerer"]),
    default="warrior",
    show_default=True,
    help="Starting Ironman class.",
)
@click.option("--max-ticks", default=2500, type=int, show_default=True, help="Max simulation ticks.")
@click.option("--inject-leaks", is_flag=True, help="Inject synthetic Fog-of-War leaks to test Sanitizer.")
@click.option("--realistic/--fast", default=True, show_default=True, help="Realistic DevilutionX multi-tick animations, Cathedral L1-L4, and Tristram.")
def sim_server(
    seed: int,
    host: str,
    port: int,
    hero_class: str,
    max_ticks: int,
    inject_leaks: bool,
    realistic: bool,
) -> None:
    """Run an interactive procedural DAPI dungeon server (no MPQ required)."""
    class_map = {
        "warrior": HeroClass.WARRIOR,
        "rogue": HeroClass.ROGUE,
        "sorcerer": HeroClass.SORCERER,
    }

    async def _serve() -> None:
        srv = InteractiveDAPIServer(
            seed=seed,
            hero_class=class_map[hero_class],
            host=host,
            port=port,
            max_ticks=max_ticks,
            inject_leaks=inject_leaks,
            realistic=realistic,
        )
        bound = await srv.start()
        click.echo(
            f"InteractiveDAPIServer [SIMULATOR — UNOFFICIAL] listening on {host}:{bound} "
            f"(seed={seed}, class={hero_class})"
        )
        assert srv._server is not None
        try:
            async with srv._server:
                await srv._server.serve_forever()
        finally:
            await srv.stop()

    asyncio.run(_serve())


@main.group()
def replay() -> None:
    """Verify, inspect, and render interactive HTML players for `.dait.gz` match replays."""


@replay.command("verify")
@click.argument("replay_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--db", "ledger_path", type=click.Path(dir_okay=False, path_type=Path), default=None, help="Optional SQLite ledger to cross-verify.")
@click.option("--json-out", type=click.Path(dir_okay=False, path_type=Path), default=None, help="Write JSON verification report.")
def replay_verify(replay_path: Path, ledger_path: Path | None, json_out: Path | None) -> None:
    """Re-verify every frame/command in a replay against IronmanEnforcer & LedgerStore."""
    report = verify_replay(replay_path, ledger_path=ledger_path)
    if json_out is not None:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(report.model_dump(), indent=2), encoding="utf-8")

    sim_tag = " [SIMULATOR — UNOFFICIAL]" if report.is_simulator else " [Official DevilutionX]"
    click.echo(
        f"Replay {report.run_id}{sim_tag}: verified={report.verified} "
        f"engine={report.engine_name} status={report.replayed_status} "
        f"depth={report.replayed_depth}/48 crowns={report.difficulties_beaten} "
        f"clvl={report.replayed_level} xp={report.replayed_xp:,} ticks={report.total_ticks} "
        f"sha256={report.replay_sha256[:12]}"
    )
    if report.ledger_checked:
        click.echo(f"Ledger Match: {report.ledger_match}")
    for anom in report.anomalies:
        click.echo(f"  [ANOMALY] {anom}")
    for err in report.errors:
        click.echo(f"  [ERROR]   {err}")
    if not report.verified:
        raise SystemExit(1)


@replay.command("render")
@click.argument("replay_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--db", "ledger_path", type=click.Path(dir_okay=False, path_type=Path), default=None, help="Optional SQLite ledger.")
@click.option("--out", "out_html", type=click.Path(dir_okay=False, path_type=Path), default=None, help="Output HTML path.")
@click.option("--stride", default=1, type=int, show_default=True, help="Keep 1 of N ordinary frames (keyframes preserved).")
@click.option("--max-frames", default=3000, type=int, show_default=True, help="Max rendered frames.")
def replay_render(
    replay_path: Path,
    ledger_path: Path | None,
    out_html: Path | None,
    stride: int,
    max_frames: int,
) -> None:
    """Render a standalone interactive HTML5 Match Replay Player."""
    target = out_html if out_html is not None else (replay_path.parent / "replay.html")
    target.parent.mkdir(parents=True, exist_ok=True)
    html_text = render_replay_html(
        replay_path,
        ledger_path=ledger_path,
        stride=stride,
        max_frames=max_frames,
    )
    target.write_text(html_text, encoding="utf-8")
    click.echo(f"Rendered HTML replay -> {target} ({len(html_text):,} bytes)")


@replay.command("inspect")
@click.argument("replay_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--floor", type=int, default=None, help="Inspect key snapshots on canonical DAIT floor depth (0..48).")
@click.option("--tick", type=int, default=None, help="Inspect one specific tick.")
@click.option("--from-tick", type=int, default=None, help="Start tick for slice.")
@click.option("--to-tick", type=int, default=None, help="End tick for slice.")
def replay_inspect(
    replay_path: Path,
    floor: int | None,
    tick: int | None,
    from_tick: int | None,
    to_tick: int | None,
) -> None:
    """Print key moments and ASCII tactical map frames for quick terminal validation."""
    click.echo(
        format_replay_ascii(
            replay_path,
            tick=tick,
            from_tick=from_tick,
            to_tick=to_tick,
            floor=floor,
        )
    )


# ---------------------------------------------------------------------------
# Distinct Track A (Direct LLM) & Track B (Expert Systems) Pathways
# ---------------------------------------------------------------------------


@main.command("play-llm")
@click.option(
    "--backend",
    type=click.Choice(["sim", "devilutionx"]),
    default="sim",
    show_default=True,
    help="Game backend: `sim` (DAIT Simulator) or `devilutionx` (Official DevilutionX + DAPI).",
)
@click.option("--agent-id", default="llm-agent", show_default=True, help="LLM agent identifier recorded in ledger.")
@click.option("--agent-version", default="0.1.0", show_default=True, help="LLM agent/model version.")
@click.option("--bridge-host", default="127.0.0.1", show_default=True, help="Local HTTP+JSON bridge bind host.")
@click.option("--bridge-port", default=8765, type=int, show_default=True, help="Local HTTP+JSON bridge bind port.")
@click.option("--ledger", "ledger_path", default="dait_ledger.sqlite", show_default=True, help="SQLite ledger path.")
@click.option("--out", "artifacts_root", default="runs", show_default=True, help="Output directory for run artifacts.")
# Simulator-only options
@click.option("--seed", default=101, type=int, show_default=True, help="[sim] Procedural dungeon seed.")
@click.option(
    "--hero-class",
    type=click.Choice(["warrior", "rogue", "sorcerer"]),
    default="warrior",
    show_default=True,
    help="[sim] Starting Ironman class.",
)
@click.option("--max-ticks", default=15000, type=int, show_default=True, help="[sim] Max simulation ticks.")
@click.option("--realistic/--fast", default=True, show_default=True, help="[sim] Realistic DevilutionX multi-tick physics.")
# DevilutionX-only options
@click.option("--engine-host", default="127.0.0.1", show_default=True, help="[devilutionx] DevilutionX DAPI host.")
@click.option("--engine-port", default=1025, type=int, show_default=True, help="[devilutionx] DevilutionX DAPI port (0 = UDP auto-discover).")
@click.option("--engine-binary", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None, help="[devilutionx] Rule #11 binary attestation.")
@click.option("--diabdat-mpq", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None, help="[devilutionx] Rule #11 MPQ attestation.")
@click.option("--config-ini", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None, help="[devilutionx] Rule #11 diablo.ini attestation.")
@click.option("--server-tps", type=int, default=None, help="[devilutionx] Optional server-injected tick rate [1..255].")
@click.option("--tick-stride", type=int, default=1, show_default=True, help="Forward 1 of N ordinary ticks (early-interrupts on events).")
def play_llm(
    backend: str,
    agent_id: str,
    agent_version: str,
    bridge_host: str,
    bridge_port: int,
    ledger_path: str,
    artifacts_root: str,
    seed: int,
    hero_class: str,
    max_ticks: int,
    realistic: bool,
    engine_host: str,
    engine_port: int,
    engine_binary: Path | None,
    diabdat_mpq: Path | None,
    config_ini: Path | None,
    server_tps: int | None,
    tick_stride: int,
) -> None:
    """[Track A] Launch a Direct LLM Play session over HTTP+JSON for Simulator or DevilutionX."""
    class_map = {
        "warrior": HeroClass.WARRIOR,
        "rogue": HeroClass.ROGUE,
        "sorcerer": HeroClass.SORCERER,
    }
    is_sim = backend == "sim"

    async def _run() -> None:
        sim_srv: InteractiveDAPIServer | None = None
        if is_sim:
            sim_srv = InteractiveDAPIServer(
                seed=seed,
                hero_class=class_map[hero_class],
                host="127.0.0.1",
                port=0,
                max_ticks=max_ticks,
                realistic=realistic,
            )
            upstream_host = "127.0.0.1"
            upstream_port: int | None = await sim_srv.start()
        else:
            upstream_host = engine_host
            upstream_port = None if engine_port == 0 else engine_port

        ev_proxy = IronmanEvaluatorProxy(
            engine_host=upstream_host,
            engine_port=upstream_port,
            listen_host="127.0.0.1",
            listen_port=0,
            ledger_path=ledger_path,
            artifacts_root=artifacts_root,
            agent_id=agent_id,
            agent_version=agent_version,
            mode=EnforcementMode.SIMULATOR if is_sim else EnforcementMode.OFFICIAL,
            track=CompetitionTrack.LLM,
            is_simulator=is_sim,
            engine_binary_path=engine_binary,
            diabdat_mpq_path=diabdat_mpq,
            config_ini_path=config_ini,
            server_tps=server_tps,
            tick_stride=tick_stride,
        )

        proxy_task = asyncio.create_task(ev_proxy.serve_one_run())
        while ev_proxy.bound_port == 0:
            if proxy_task.done():
                await proxy_task
            await asyncio.sleep(0.01)

        controller = DirectPlayController(host="127.0.0.1", port=ev_proxy.bound_port)
        bridge = DirectPlayHTTPBridge(
            controller,
            host=bridge_host,
            port=bridge_port,
            backend_label="simulator" if is_sim else "devilutionx",
        )
        try:
            init_obs = await controller.connect()
            bport = await bridge.start()
            tag = "[SIMULATOR — UNOFFICIAL]" if is_sim else "[Official DevilutionX]"
            click.echo(f"DAIT Track A (Direct LLM Play) {tag} READY")
            click.echo(f"  HTTP Bridge : http://{bridge_host}:{bport}  (GET /state, POST /action, POST /quit)")
            click.echo(f"  CLI Client  : dait llm-cmd --url http://{bridge_host}:{bport} status")
            click.echo("-" * 78)
            click.echo(init_obs.get("text", ""))
            click.echo("-" * 78)

            # Wait until either the run ends (death / quit) or proxy finishes
            done_waiter = asyncio.create_task(bridge.shutdown_event.wait())
            await asyncio.wait({done_waiter, proxy_task}, return_when=asyncio.FIRST_COMPLETED)
            done_waiter.cancel()
        finally:
            await bridge.stop()
            await controller.close()
            if not proxy_task.done():
                try:
                    await asyncio.wait_for(proxy_task, timeout=10.0)
                except asyncio.TimeoutError:
                    proxy_task.cancel()
            if sim_srv is not None:
                await sim_srv.stop()

        if proxy_task.done() and not proxy_task.cancelled():
            res = proxy_task.result()
            click.echo(
                f"Track A Run {res.run_id} finished: engine={res.engine_name} track={res.track} "
                f"status={res.status} depth={res.max_depth}/48 clvl={res.final_level} xp={res.final_xp:,} "
                f"cause={res.autopsy_report.proximate_cause} artifacts={res.artifacts_dir}"
            )

    asyncio.run(_run())


@main.group("llm-cmd")
@click.option("--url", default="http://127.0.0.1:8765", show_default=True, help="URL of running `dait play-llm` bridge.")
@click.option("--json", "as_json", is_flag=True, help="Print raw JSON observation instead of formatted text.")
@click.pass_context
def llm_cmd(ctx: click.Context, url: str, as_json: bool) -> None:
    """[Track A] Send primitive commands to a running `dait play-llm` session."""
    ctx.ensure_object(dict)
    ctx.obj["url"] = url
    ctx.obj["as_json"] = as_json


def _emit_llm_obs(ctx: click.Context, obs: dict) -> None:
    if ctx.obj.get("as_json"):
        click.echo(json.dumps(obs, indent=2))
    elif not obs.get("ok", True):
        click.echo(f"ERROR: {obs.get('error', 'unknown error')}", err=True)
        raise SystemExit(1)
    else:
        click.echo(obs.get("text", ""))


@llm_cmd.command("status")
@click.pass_context
def llm_status(ctx: click.Context) -> None:
    """Fetch current sanitized ASCII map & hero state."""
    _emit_llm_obs(ctx, fetch_bridge_state(ctx.obj["url"]))


@llm_cmd.command("move")
@click.argument("x", type=int)
@click.argument("y", type=int)
@click.option("--ticks", default=120, type=int, show_default=True)
@click.option("--force", is_flag=True, help="Ignore HP-drop / new-monster interrupts (for retreating out of melee).")
@click.pass_context
def llm_move(ctx: click.Context, x: int, y: int, ticks: int, force: bool) -> None:
    """Walk toward tile (X, Y)."""
    _emit_llm_obs(ctx, send_bridge_action("move", {"x": x, "y": y, "ticks": ticks, "force": force}, url=ctx.obj["url"]))


@llm_cmd.command("attack")
@click.argument("idx", type=int)
@click.option("--ticks", default=100, type=int, show_default=True)
@click.option("--stop-hp-pct", default=0.35, type=float, show_default=True)
@click.pass_context
def llm_attack(ctx: click.Context, idx: int, ticks: int, stop_hp_pct: float) -> None:
    """Melee-attack monster IDX."""
    _emit_llm_obs(
        ctx,
        send_bridge_action("attack", {"idx": idx, "ticks": ticks, "stop_hp_pct": stop_hp_pct}, url=ctx.obj["url"]),
    )


@llm_cmd.command("operate")
@click.argument("obj_idx", type=int)
@click.option("--ticks", default=45, type=int, show_default=True)
@click.pass_context
def llm_operate(ctx: click.Context, obj_idx: int, ticks: int) -> None:
    """Operate a door, chest, shrine, or bookshelf."""
    _emit_llm_obs(ctx, send_bridge_action("operate", {"obj_idx": obj_idx, "ticks": ticks}, url=ctx.obj["url"]))


@llm_cmd.command("get")
@click.argument("item_id", type=int)
@click.option("--ticks", default=45, type=int, show_default=True)
@click.pass_context
def llm_get(ctx: click.Context, item_id: int, ticks: int) -> None:
    """Pick up ground item ITEM_ID."""
    _emit_llm_obs(ctx, send_bridge_action("get", {"item_id": item_id, "ticks": ticks}, url=ctx.obj["url"]))


@llm_cmd.command("use-belt")
@click.argument("slot", type=int)
@click.pass_context
def llm_use_belt(ctx: click.Context, slot: int) -> None:
    """Drink/use belt slot SLOT (0..7)."""
    _emit_llm_obs(ctx, send_bridge_action("use-belt", {"slot": slot}, url=ctx.obj["url"]))


@llm_cmd.command("use-item")
@click.argument("item_id", type=int)
@click.pass_context
def llm_use_item(ctx: click.Context, item_id: int) -> None:
    """Use inventory item ITEM_ID (potion, scroll, book)."""
    _emit_llm_obs(ctx, send_bridge_action("use-item", {"item_id": item_id}, url=ctx.obj["url"]))


@llm_cmd.command("equip")
@click.argument("item_id", type=int)
@click.argument("slot", type=click.Choice(["HEAD", "RING_L", "RING_R", "AMULET", "HAND_L", "HAND_R", "BODY"], case_sensitive=False))
@click.pass_context
def llm_equip(ctx: click.Context, item_id: int, slot: str) -> None:
    """Equip pack item ITEM_ID into body slot SLOT."""
    _emit_llm_obs(ctx, send_bridge_action("equip", {"item_id": item_id, "slot": slot.upper()}, url=ctx.obj["url"]))


@llm_cmd.command("drop")
@click.argument("item_id", type=int)
@click.pass_context
def llm_drop(ctx: click.Context, item_id: int) -> None:
    """Drop item ITEM_ID onto the dungeon floor."""
    _emit_llm_obs(ctx, send_bridge_action("drop", {"item_id": item_id}, url=ctx.obj["url"]))


@llm_cmd.command("identify")
@click.argument("item_id", type=int)
@click.pass_context
def llm_identify(ctx: click.Context, item_id: int) -> None:
    """Identify item ITEM_ID using a Scroll of Identify."""
    _emit_llm_obs(ctx, send_bridge_action("identify", {"item_id": item_id}, url=ctx.obj["url"]))


@llm_cmd.command("repair")
@click.argument("item_id", type=int)
@click.pass_context
def llm_repair(ctx: click.Context, item_id: int) -> None:
    """Use Warrior Repair skill on ITEM_ID."""
    _emit_llm_obs(ctx, send_bridge_action("repair", {"item_id": item_id}, url=ctx.obj["url"]))


@llm_cmd.command("recharge")
@click.argument("item_id", type=int)
@click.pass_context
def llm_recharge(ctx: click.Context, item_id: int) -> None:
    """Use Sorcerer Staff Recharge skill on ITEM_ID."""
    _emit_llm_obs(ctx, send_bridge_action("recharge", {"item_id": item_id}, url=ctx.obj["url"]))


@llm_cmd.command("stat")
@click.argument("which", type=click.Choice(["str", "mag", "dex", "vit"], case_sensitive=False))
@click.argument("count_arg", required=False, type=int)
@click.option("--count", default=None, type=int, help="Number of points to allocate (default 1).")
@click.pass_context
def llm_stat(ctx: click.Context, which: str, count_arg: int | None, count: int | None) -> None:
    """Allocate level-up stat point(s)."""
    n = count if count is not None else (count_arg if count_arg is not None else 1)
    _emit_llm_obs(ctx, send_bridge_action("stat", {"which": which.lower(), "count": n}, url=ctx.obj["url"]))


@llm_cmd.command("cast-monster")
@click.argument("spell")
@click.argument("idx", type=int)
@click.option("--spell-type", default=1, type=int, show_default=True)
@click.pass_context
def llm_cast_monster(ctx: click.Context, spell: str, idx: int, spell_type: int) -> None:
    """Cast SPELL (name or ID) on monster IDX."""
    _emit_llm_obs(
        ctx,
        send_bridge_action("cast-monster", {"spell": spell, "idx": idx, "spell_type": spell_type}, url=ctx.obj["url"]),
    )


@llm_cmd.command("cast-xy")
@click.argument("spell")
@click.argument("x", type=int)
@click.argument("y", type=int)
@click.option("--spell-type", default=1, type=int, show_default=True)
@click.pass_context
def llm_cast_xy(ctx: click.Context, spell: str, x: int, y: int, spell_type: int) -> None:
    """Cast SPELL (name or ID) at tile (X, Y)."""
    _emit_llm_obs(
        ctx,
        send_bridge_action("cast-xy", {"spell": spell, "x": x, "y": y, "spell_type": spell_type}, url=ctx.obj["url"]),
    )


@llm_cmd.command("wait")
@click.argument("ticks_arg", required=False, type=int)
@click.option("--ticks", default=None, type=int, help="Ticks to wait (default 10).")
@click.pass_context
def llm_wait(ctx: click.Context, ticks_arg: int | None, ticks: int | None) -> None:
    """Wait N ticks (interrupts on HP loss, new monster, or melee approach)."""
    n = ticks if ticks is not None else (ticks_arg if ticks_arg is not None else 10)
    _emit_llm_obs(ctx, send_bridge_action("wait", {"ticks": n}, url=ctx.obj["url"]))


@llm_cmd.command("quit")
@click.pass_context
def llm_quit(ctx: click.Context) -> None:
    """Quit and finalize the active Track A session."""
    _emit_llm_obs(ctx, send_bridge_action("quit", {}, url=ctx.obj["url"]))


@main.command("play-expert")
@click.option(
    "--backend",
    type=click.Choice(["sim", "devilutionx"]),
    default="sim",
    show_default=True,
    help="Game backend: `sim` (DAIT Simulator) or `devilutionx` (Official DevilutionX + DAPI).",
)
@click.option(
    "--bot",
    "bot_spec",
    default=None,
    help="Optional async bot runner `module:callable` (e.g. `examples.ironman_bot.run_bot:run_bot_async`). If omitted, listens on --listen-port for an external bot.",
)
@click.option("--agent-id", default="expert-bot", show_default=True, help="Bot identifier recorded in ledger.")
@click.option("--agent-version", default="0.1.0", show_default=True, help="Bot version.")
@click.option("--listen-host", default="127.0.0.1", show_default=True, help="Proxy listen host.")
@click.option("--listen-port", default=1026, type=int, show_default=True, help="Proxy listen TCP port (0 = ephemeral when --bot is provided).")
@click.option("--ledger", "ledger_path", default="dait_ledger.sqlite", show_default=True, help="SQLite ledger path.")
@click.option("--out", "artifacts_root", default="runs", show_default=True, help="Output directory for run artifacts.")
# Simulator-only options
@click.option("--seed", default=101, type=int, show_default=True, help="[sim] Procedural dungeon seed.")
@click.option(
    "--hero-class",
    type=click.Choice(["warrior", "rogue", "sorcerer"]),
    default="warrior",
    show_default=True,
    help="[sim] Starting Ironman class.",
)
@click.option("--max-ticks", default=15000, type=int, show_default=True, help="[sim] Max simulation ticks.")
@click.option("--realistic/--fast", default=True, show_default=True, help="[sim] Realistic DevilutionX multi-tick physics.")
# DevilutionX-only options
@click.option("--engine-host", default="127.0.0.1", show_default=True, help="[devilutionx] DevilutionX DAPI host.")
@click.option("--engine-port", default=1025, type=int, show_default=True, help="[devilutionx] DevilutionX DAPI port (0 = UDP auto-discover).")
@click.option("--engine-binary", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None, help="[devilutionx] Rule #11 binary attestation.")
@click.option("--diabdat-mpq", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None, help="[devilutionx] Rule #11 MPQ attestation.")
@click.option("--config-ini", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None, help="[devilutionx] Rule #11 diablo.ini attestation.")
@click.option("--server-tps", type=int, default=None, help="[devilutionx] Optional server-injected tick rate [1..255].")
@click.option("--tick-stride", type=int, default=1, show_default=True, help="Forward 1 of N ordinary ticks.")
@click.option("--verbose", is_flag=True, help="Pass verbose=True to --bot runner when supported.")
def play_expert(
    backend: str,
    bot_spec: str | None,
    agent_id: str,
    agent_version: str,
    listen_host: str,
    listen_port: int,
    ledger_path: str,
    artifacts_root: str,
    seed: int,
    hero_class: str,
    max_ticks: int,
    realistic: bool,
    engine_host: str,
    engine_port: int,
    engine_binary: Path | None,
    diabdat_mpq: Path | None,
    config_ini: Path | None,
    server_tps: int | None,
    tick_stride: int,
    verbose: bool,
) -> None:
    """[Track B] Launch an Expert System / RL / Hybrid Bot run for Simulator or DevilutionX."""
    import importlib
    import inspect

    class_map = {
        "warrior": HeroClass.WARRIOR,
        "rogue": HeroClass.ROGUE,
        "sorcerer": HeroClass.SORCERER,
    }
    is_sim = backend == "sim"
    bot_fn = None
    if bot_spec:
        if ":" not in bot_spec:
            raise click.BadParameter("Expected `module.path:callable_name`", param_hint="--bot")
        import sys

        cwd_str = str(Path.cwd())
        if cwd_str not in sys.path:
            sys.path.insert(0, cwd_str)
        mod_name, fn_name = bot_spec.split(":", 1)
        mod = importlib.import_module(mod_name)
        bot_fn = getattr(mod, fn_name)

    async def _run() -> None:
        sim_srv: InteractiveDAPIServer | None = None
        if is_sim:
            sim_srv = InteractiveDAPIServer(
                seed=seed,
                hero_class=class_map[hero_class],
                host="127.0.0.1",
                port=0,
                max_ticks=max_ticks,
                realistic=realistic,
            )
            upstream_host = "127.0.0.1"
            upstream_port: int | None = await sim_srv.start()
        else:
            upstream_host = engine_host
            upstream_port = None if engine_port == 0 else engine_port

        effective_listen_port = 0 if (bot_fn is not None and listen_port == 1026) else listen_port
        ev_proxy = IronmanEvaluatorProxy(
            engine_host=upstream_host,
            engine_port=upstream_port,
            listen_host=listen_host,
            listen_port=effective_listen_port,
            ledger_path=ledger_path,
            artifacts_root=artifacts_root,
            agent_id=agent_id,
            agent_version=agent_version,
            mode=EnforcementMode.SIMULATOR if is_sim else EnforcementMode.OFFICIAL,
            track=CompetitionTrack.EXPERT,
            is_simulator=is_sim,
            engine_binary_path=engine_binary,
            diabdat_mpq_path=diabdat_mpq,
            config_ini_path=config_ini,
            server_tps=server_tps,
            tick_stride=tick_stride,
        )

        proxy_task = asyncio.create_task(ev_proxy.serve_one_run())
        while ev_proxy.bound_port == 0:
            if proxy_task.done():
                await proxy_task
            await asyncio.sleep(0.01)

        tag = "[SIMULATOR — UNOFFICIAL]" if is_sim else "[Official DevilutionX]"
        click.echo(f"DAIT Track B (Expert Systems) {tag} listening on {listen_host}:{ev_proxy.bound_port}")
        try:
            if bot_fn is not None:
                sig = inspect.signature(bot_fn)
                kwargs: dict = {"host": listen_host, "port": ev_proxy.bound_port}
                if "max_ticks" in sig.parameters:
                    kwargs["max_ticks"] = max_ticks
                if "devilutionx" in sig.parameters:
                    kwargs["devilutionx"] = (not is_sim) or realistic
                if "verbose" in sig.parameters:
                    kwargs["verbose"] = verbose
                await bot_fn(**kwargs)
            res = await proxy_task
        finally:
            if sim_srv is not None:
                await sim_srv.stop()

        click.echo(
            f"Track B Run {res.run_id} finished: engine={res.engine_name} track={res.track} "
            f"status={res.status} depth={res.max_depth}/48 clvl={res.final_level} xp={res.final_xp:,} "
            f"cause={res.autopsy_report.proximate_cause} artifacts={res.artifacts_dir}"
        )

    asyncio.run(_run())


if __name__ == "__main__":
    main()
