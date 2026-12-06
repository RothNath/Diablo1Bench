#!/usr/bin/env python3
"""Head-to-head paired benchmark runner exercising DAIT via CLI subprocesses.

Runs `disciplined` vs `greedy_baseline` profiles across identical procedural seeds
by spawning `dait sim-server` and `dait proxy --single-run` over live TCP sockets,
then verifying the committed SHA-256 ledger and exporting a comparative HTML
Leaderboard (`dait leaderboard --verify --html`).

Contains ZERO internal imports of `dait.rules`, `dait.telemetry`, `dait.ledger`,
`dait.proxy`, or `dait.simulator`.
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
import subprocess
import sys
from pathlib import Path
from typing import Literal

import click

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from examples.ironman_bot.run_bot import run_bot_async


def _reserve_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _run_paired_match(
    *,
    seed: int,
    profile: Literal["disciplined", "greedy_baseline"],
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
        agent_id = f"example-bot-{profile}"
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
                agent_id,
                "--agent-version",
                "0.1",
                "--mode",
                "official",
                "--single-run",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        # Connect standalone bot over TCP and run until terminal frame
        asyncio.run(
            run_bot_async(
                host="127.0.0.1",
                port=proxy_port,
                profile=profile,
                max_ticks=max_ticks,
                connect_retries=60,
            )
        )
        stdout_p, stderr_p = proxy_proc.communicate(timeout=20)
        if proxy_proc.returncode != 0:
            raise RuntimeError(f"dait proxy failed ({proxy_proc.returncode}): {stderr_p}")

        # Parse run_id and artifacts directory from proxy output
        rm = re.search(r"Run (run-[a-f0-9]+) finished: status=(\w+) depth=(\d+)/48 xp=(\d+) CAH=(\d+) cause=(\S+) artifacts=(.+)", stdout_p)
        if not rm:
            raise RuntimeError(f"Unexpected proxy output: {stdout_p!r}")
        run_id, status, depth, xp, cah, cause, art_dir = rm.groups()
        autopsy_data = json.loads((Path(art_dir.strip()) / "autopsy.json").read_text(encoding="utf-8"))
        return {
            "seed": seed,
            "profile": profile,
            "run_id": run_id,
            "status": status,
            "depth": int(depth),
            "xp": int(xp),
            "cah": int(cah),
            "cause": cause,
            "potion_eff": autopsy_data["potion_epsilon_efficiency"],
            "durability_eff": autopsy_data["durability_efficiency_index"],
            "poison_score": autopsy_data["irreversible_poisoning_score"],
            "drift": autopsy_data["strategic_drift_score"],
        }
    finally:
        if proxy_proc is not None and proxy_proc.poll() is None:
            proxy_proc.terminate()
            proxy_proc.wait(timeout=5)
        if sim_proc.poll() is None:
            sim_proc.terminate()
            sim_proc.wait(timeout=5)


@click.command()
@click.option("--seeds", default="101,202,303", show_default=True, help="Comma-separated procedural dungeon seeds.")
@click.option("--hero-class", type=click.Choice(["warrior", "rogue", "sorcerer"]), default="warrior", show_default=True)
@click.option("--max-ticks", default=2500, type=int, show_default=True)
@click.option("--out", "out_dir", default="/tmp/dait_bot_bench", show_default=True)
def main(seeds: str, hero_class: str, max_ticks: int, out_dir: str) -> None:
    """Run paired head-to-head evaluation comparing disciplined vs greedy_baseline."""
    seed_list = [int(s.strip()) for s in seeds.split(",") if s.strip()]
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    ledger_path = out_path / "ledger.sqlite"
    if ledger_path.exists():
        ledger_path.unlink()

    results = []
    for seed in seed_list:
        for profile in ("disciplined", "greedy_baseline"):
            res = _run_paired_match(
                seed=seed,
                profile=profile,  # type: ignore[arg-type]
                hero_class=hero_class,
                max_ticks=max_ticks,
                out_path=out_path,
            )
            results.append(res)
            click.echo(
                f"[seed={seed} {profile:<15}] status={res['status']} depth={res['depth']:>2}/48 "
                f"xp={res['xp']:>6} pot_eff={res['potion_eff']:.2%} dur_eff={res['durability_eff']:.2%} "
                f"poison={res['poison_score']:.3f} CAH={res['cah']} cause={res['cause']}"
            )

    lb_html = out_path / "leaderboard.html"
    lb_out = subprocess.check_output(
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
            "--html",
            str(lb_html),
        ],
        text=True,
    )
    click.echo("\n" + lb_out.strip())


if __name__ == "__main__":
    main()
