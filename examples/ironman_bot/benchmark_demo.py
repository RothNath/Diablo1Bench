#!/usr/bin/env python3
"""Standalone Example Bot benchmark runner exercising DAIT via CLI subprocesses.

Runs the single standalone `example-bot` across Warrior/Rogue/Sorcerer and procedural
seeds by spawning `dait sim-server` and `dait proxy --single-run` over live TCP sockets,
then verifying the committed SHA-256 ledger and exporting an HTML Class Leaderboard
(`dait leaderboard --verify --html`).

Contains ZERO internal imports of `dait.rules`, `dait.telemetry`, `dait.ledger`,
`dait.proxy`, or `dait.simulator`.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import click

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from examples.ironman_bot.run_bot import run_bot_async

VALID_CLASSES = ("warrior", "rogue", "sorcerer")


def _reserve_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _run_match(
    *,
    seed: int,
    hero_class: str,
    max_ticks: int,
    out_path: Path,
) -> dict:
    ledger_path = out_path / "ledger.sqlite"
    runs_dir = out_path / "runs"

    sim_proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "dait.cli",
            "sim-server",
            "--seed",
            str(seed),
            "--host",
            "127.0.0.1",
            "--port",
            "0",
            "--hero-class",
            hero_class,
            "--max-ticks",
            str(max_ticks),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    proxy_proc: subprocess.Popen[str] | None = None
    try:
        assert sim_proc.stdout is not None
        line = sim_proc.stdout.readline()
        m = re.search(r"listening on 127\.0\.0\.1:(\d+)", line)
        if not m:
            err = sim_proc.stderr.read() if sim_proc.stderr else ""
            raise RuntimeError(f"Failed to start sim-server (got {line!r}, err={err!r})")
        sim_port = int(m.group(1))

        proxy_port = _reserve_free_port()
        proxy_proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "dait.cli",
                "proxy",
                "--engine-host",
                "127.0.0.1",
                "--engine-port",
                str(sim_port),
                "--listen-host",
                "127.0.0.1",
                "--listen-port",
                str(proxy_port),
                "--ledger",
                str(ledger_path),
                "--out",
                str(runs_dir),
                "--agent-id",
                "example-bot",
                "--agent-version",
                "0.2",
                "--simulator",
                "--single-run",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        # Connect standalone bot over TCP and run until terminal frame
        t0 = time.perf_counter()
        bot_summary = asyncio.run(
            run_bot_async(
                host="127.0.0.1",
                port=proxy_port,
                max_ticks=max_ticks,
                connect_retries=60,
                devilutionx=True,
            )
        )
        stdout_p, stderr_p = proxy_proc.communicate(timeout=60)
        elapsed_s = max(1e-6, time.perf_counter() - t0)
        if proxy_proc.returncode != 0:
            raise RuntimeError(f"dait proxy failed ({proxy_proc.returncode}): {stderr_p}")

        # Parse run_id and artifacts directory from proxy output
        rm = re.search(
            r"Run (run-[a-f0-9]+) finished(?: \[[^\]]+\])*: "
            r"engine=(\S+)(?: track=\S+)? status=(\w+) depth=(\d+)/48 clvl=(\d+) xp=([\d,]+) "
            r"CAH=(\d+) cause=(\S+).*?artifacts=(.+)",
            stdout_p,
        )
        if not rm:
            raise RuntimeError(f"Unexpected proxy output: {stdout_p!r}")
        run_id, engine_name, status, depth, clvl, xp_str, cah, cause, art_dir = rm.groups()
        autopsy_data = json.loads((Path(art_dir.strip()) / "autopsy.json").read_text(encoding="utf-8"))
        ticks = int(bot_summary.get("ticks", 0))
        tps = ticks / elapsed_s
        return {
            "hero_class": hero_class,
            "seed": seed,
            "run_id": run_id,
            "engine_name": engine_name,
            "is_simulator": bool(autopsy_data.get("is_simulator", True)),
            "status": status,
            "depth": int(depth),
            "clvl": int(clvl),
            "xp": int(xp_str.replace(",", "")),
            "cah": int(cah),
            "cause": cause,
            "ticks": ticks,
            "elapsed_s": elapsed_s,
            "tps": tps,
            "realtime_x": tps / 20.0,
            "potion_eff": autopsy_data["potion_epsilon_efficiency"],
            "durability_eff": autopsy_data["durability_efficiency_index"],
            "poison_score": autopsy_data["irreversible_poisoning_score"],
            "drift": autopsy_data["strategic_drift_score"],
            "gate_flags": autopsy_data.get("difficulty_gate_flags", []),
        }
    finally:
        if proxy_proc is not None and proxy_proc.poll() is None:
            proxy_proc.terminate()
            proxy_proc.wait(timeout=5)
        if sim_proc.poll() is None:
            sim_proc.terminate()
            sim_proc.wait(timeout=5)


def _format_run_line(res: dict) -> str:
    sim_tag = "[SIMULATOR — UNOFFICIAL] " if res.get("is_simulator", True) else ""
    return (
        f"{sim_tag}[{res['hero_class']:<8} seed={res['seed']}] "
        f"engine={res.get('engine_name', 'DAIT-Simulator')} status={res['status']:<12} "
        f"depth={res['depth']:>2}/48 clvl={res.get('clvl', 1):>2} xp={res['xp']:>10,} "
        f"ticks={res['ticks']:>5} time={res['elapsed_s']:.2f}s "
        f"({res['tps']:.1f} TPS / {res['realtime_x']:.1f}x) "
        f"pot_eff={res['potion_eff']:.2%} dur_eff={res['durability_eff']:.2%} "
        f"poison={res['poison_score']:.3f} CAH={res['cah']} cause={res['cause']}"
    )


@click.command()
@click.option("--classes", default="warrior,rogue,sorcerer", show_default=True, help="Comma-separated hero classes.")
@click.option("--seeds", default="101,202,303", show_default=True, help="Comma-separated procedural dungeon seeds.")
@click.option("--workers", default=max(1, os.cpu_count() or 2), type=int, show_default=True, help="Parallel match worker threads.")
@click.option("--max-ticks", default=12000, type=int, show_default=True)
@click.option("--out", "out_dir", default="/tmp/dait_bot_bench", show_default=True)
def main(classes: str, seeds: str, workers: int, max_ticks: int, out_dir: str) -> None:
    """Evaluate the standalone `example-bot` across hero classes & procedural seeds (Simulator Practice)."""
    class_list = [c.strip().lower() for c in classes.split(",") if c.strip()]
    for c in class_list:
        if c not in VALID_CLASSES:
            raise click.BadParameter(f"Unsupported class {c!r}; choose from {VALID_CLASSES}", param_hint="--classes")

    seed_list = [int(s.strip()) for s in seeds.split(",") if s.strip()]

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    ledger_path = out_path / "ledger.sqlite"
    if ledger_path.exists():
        ledger_path.unlink()

    tasks = [(hero_class, seed) for hero_class in class_list for seed in seed_list]
    worker_count = max(1, min(workers, len(tasks) or 1))

    results: list[dict] = []
    wall_t0 = time.perf_counter()
    if worker_count == 1:
        for hero_class, seed in tasks:
            res = _run_match(
                seed=seed,
                hero_class=hero_class,
                max_ticks=max_ticks,
                out_path=out_path,
            )
            results.append(res)
            click.echo(_format_run_line(res))
    else:
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = {
                pool.submit(
                    _run_match,
                    seed=seed,
                    hero_class=hero_class,
                    max_ticks=max_ticks,
                    out_path=out_path,
                ): (hero_class, seed)
                for hero_class, seed in tasks
            }
            for fut in as_completed(futures):
                res = fut.result()
                results.append(res)
                click.echo(_format_run_line(res))

    wall_elapsed = max(1e-6, time.perf_counter() - wall_t0)
    total_ticks = sum(int(r["ticks"]) for r in results)
    sum_run_time = sum(float(r["elapsed_s"]) for r in results)
    agg_tps = total_ticks / wall_elapsed
    mean_run_tps = total_ticks / max(1e-6, sum_run_time)
    click.echo(
        f"\n[SIMULATOR — UNOFFICIAL] Completed {len(results)} runs ({total_ticks} ticks, workers={worker_count}) in {wall_elapsed:.2f}s wall "
        f"-> aggregate {agg_tps:.1f} TPS ({agg_tps / 20.0:.1f}x realtime) | "
        f"per-run avg {mean_run_tps:.1f} TPS ({mean_run_tps / 20.0:.1f}x realtime)"
    )

    lb_html = out_path / "leaderboard.html"
    sim_lb_out = subprocess.check_output(
        [
            sys.executable,
            "-m",
            "dait.cli",
            "leaderboard",
            "--db",
            str(ledger_path),
            "--mode",
            "simulator",
            "--verify",
            "--html",
            str(lb_html),
        ],
        text=True,
    )
    official_lb_out = subprocess.check_output(
        [
            sys.executable,
            "-m",
            "dait.cli",
            "leaderboard",
            "--db",
            str(ledger_path),
            "--mode",
            "official",
            "--verify",
        ],
        text=True,
    )
    click.echo("\n" + sim_lb_out.strip())
    click.echo("\nOfficial DevilutionX Standings Verification (must exclude simulator runs):")
    click.echo(official_lb_out.strip())


if __name__ == "__main__":
    main()
