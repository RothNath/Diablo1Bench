"""DAIT Command-Line Interface (`dait`)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import click

from dait.dashboard.report import render_autopsy_html, render_leaderboard_html
from dait.ledger.store import LedgerStore
from dait.proxy.evaluator import IronmanEvaluatorProxy
from dait.rules.models import EnforcementMode
from dait.constants import HeroClass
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
@click.option(
    "--mode",
    type=click.Choice(["official", "local_dev"]),
    default="official",
    show_default=True,
    help="Rule enforcement strictness.",
)
@click.option("--strict-dq-commands", is_flag=True, help="Disqualify immediately on disallowed commands instead of blocking.")
@click.option("--single-run", is_flag=True, help="Evaluate a single run and exit.")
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
    mode: str,
    strict_dq_commands: bool,
    single_run: bool,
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
        mode=EnforcementMode(mode),
        strict_dq_on_command_violation=strict_dq_commands,
    )

    if single_run:
        click.echo(f"DAIT Ironman Evaluator listening on {listen_host}:{listen_port} (single-run mode)...")
        res = asyncio.run(ev_proxy.serve_one_run())
        click.echo(
            f"Run {res.run_id} finished: status={res.status} depth={res.max_depth}/48 "
            f"xp={res.final_xp} CAH={res.autopsy_report.credit_assignment_horizon} "
            f"cause={res.autopsy_report.proximate_cause} artifacts={res.artifacts_dir}"
        )
    else:
        click.echo(f"DAIT Ironman Evaluator listening on {listen_host}:{listen_port} -> engine {engine_host}:{engine_port}")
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
                    mode=EnforcementMode.OFFICIAL,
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
            f"[{sc}] run_id={res.run_id} status={res.status} depth={res.max_depth}/48 "
            f"xp={res.final_xp} clear={res.ironman_clear} CAH={res.autopsy_report.credit_assignment_horizon} "
            f"cause={res.autopsy_report.proximate_cause} leaks_stripped={res.sanitization_totals['total_leaks_stripped']} "
            f"blocked_cmds={res.blocked_commands_count} artifacts={res.artifacts_dir}"
        )

    store = LedgerStore(ledger_path)
    chain_ok, errs = store.verify_chain()
    lb = store.get_leaderboard(mode="official")
    recent = store.list_runs(mode="official")
    lb_html = render_leaderboard_html(lb, chain_valid=chain_ok, recent_runs=recent)
    (out_path / "leaderboard.html").write_text(lb_html, encoding="utf-8")
    click.echo(f"Ledger chain valid: {chain_ok} ({len(errs)} errors) | Leaderboard -> {out_path / 'leaderboard.html'}")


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
    if json_out is not None:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(CausalAutopsyEngine.to_json(report), encoding="utf-8")
    if md_out is not None:
        md_out.parent.mkdir(parents=True, exist_ok=True)
        md_out.write_text(CausalAutopsyEngine.to_markdown(report), encoding="utf-8")
    if html_out is not None:
        html_out.parent.mkdir(parents=True, exist_ok=True)
        html_out.write_text(render_autopsy_html(report, timeseries), encoding="utf-8")
    if json_out is None and md_out is None and html_out is None:
        click.echo(CausalAutopsyEngine.to_markdown(report))
    else:
        click.echo(
            f"Autopsy generated: run={report.run_id} depth={report.dait_depth}/48 "
            f"CAH={report.credit_assignment_horizon} cause={report.proximate_cause}"
        )


@main.command()
@click.option("--db", "db_path", default="dait_ledger.sqlite", show_default=True, help="SQLite ledger path.")
@click.option("--mode", default="official", show_default=True, help="Evaluation mode filter (`all` for all).")
@click.option(
    "--hero-class",
    default="all",
    show_default=True,
    help="Filter leaderboard by hero class (`all`, `warrior`, `rogue`, `sorcerer`).",
)
@click.option("--verify", is_flag=True, help="Verify cryptographic SHA-256 receipt hash chain.")
@click.option("--html", "html_out", type=click.Path(dir_okay=False, path_type=Path), default=None, help="Export leaderboard HTML.")
def leaderboard(db_path: str, mode: str, hero_class: str, verify: bool, html_out: Path | None) -> None:
    """Display simplified Depth-by-Class standings with Difficulty Crowns."""
    from dait.ledger.store import format_crowns

    store = LedgerStore(db_path)
    mode_filter = None if mode == "all" else mode
    class_filter = None if hero_class.lower() == "all" else hero_class
    entries = store.get_leaderboard(mode=mode_filter, hero_class=class_filter)
    chain_ok, errs = store.verify_chain()

    click.echo("DAIT Class Leaderboard (Best Depth Reached | Crowns per Difficulty Beaten | XP Tiebreaker)")
    click.echo("-" * 92)
    click.echo(f"{'Rank':<5} {'Agent':<28} {'Class':<10} {'Depth':>7} {'Crowns':<8} {'Best XP':>10} {'Runs':>5}")
    for e in entries:
        crowns = format_crowns(e.crowns)
        click.echo(
            f"#{e.rank:<4} {e.agent_id:<28} {e.hero_class:<10} "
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
        recent = store.list_runs(mode=mode_filter)
        html_out.parent.mkdir(parents=True, exist_ok=True)
        html_out.write_text(render_leaderboard_html(entries, chain_valid=chain_ok, recent_runs=recent), encoding="utf-8")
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
def sim_server(
    seed: int,
    host: str,
    port: int,
    hero_class: str,
    max_ticks: int,
    inject_leaks: bool,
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
        )
        bound = await srv.start()
        click.echo(f"InteractiveDAPIServer listening on {host}:{bound} (seed={seed}, class={hero_class})")
        assert srv._server is not None
        try:
            async with srv._server:
                await srv._server.serve_forever()
        finally:
            await srv.stop()

    asyncio.run(_serve())


if __name__ == "__main__":
    main()
