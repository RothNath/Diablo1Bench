#!/usr/bin/env python3
"""Standalone CLI runner for the DAIT Example Ironman Bot (`IronmanExampleBot`).

Connects over TCP Protobuf via `dait.sdk.DAPIClient` to any DAIT Evaluator Proxy
(either live DevilutionX + DAPI or `dait sim-server`). Contains ZERO core evaluator
imports.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import click

# Allow running directly as `python3 examples/ironman_bot/run_bot.py` without PYTHONPATH tweaks
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from dait.constants import canonical_depth, raw_to_display_hp
from dait.sdk import DAPIClient
from examples.ironman_bot.bot import IronmanExampleBot
from examples.ironman_bot.config import BotConfig


def _bot_percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 4)
    idx = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(idx)
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = idx - lo
    return round(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac, 4)


async def run_bot_async(
    *,
    host: str,
    port: int,
    max_ticks: int = 12000,
    verbose: bool = False,
    connect_retries: int = 40,
    devilutionx: bool = False,
) -> dict[str, float | int]:
    """Run `IronmanExampleBot` over TCP until terminal state or `max_ticks`."""
    client = DAPIClient()
    last_exc: Exception | None = None
    for _ in range(max(1, connect_retries)):
        try:
            await client.connect(host, port)
            last_exc = None
            break
        except OSError as exc:
            last_exc = exc
            await asyncio.sleep(0.05)
    if last_exc is not None:
        raise last_exc

    cfg = BotConfig.for_devilutionx() if devilutionx else BotConfig()
    bot = IronmanExampleBot(cfg)
    ticks = 0
    max_depth = 0
    prev_depth: int | None = None
    final_xp = 0
    last_hp = 0

    wall_start = time.perf_counter()
    recv_wait_total_ms = 0.0
    decide_samples_ms: list[float] = []
    send_total_ms = 0.0

    try:
        while ticks < max_ticks:
            t_r0 = time.perf_counter_ns()
            frame = await client.recv_frame()
            t_r1 = time.perf_counter_ns()
            recv_wait_total_ms += (t_r1 - t_r0) / 1e6
            if frame is None:
                break
            depth = 0 if frame.setlevel else canonical_depth(frame.gnDifficulty, frame.currlevel)
            if depth > max_depth:
                max_depth = depth
            px, py, pmode, clvl, max_hp = 0, 0, 0, 1, 0
            for p in frame.playerData:
                if p.pnum == frame.player:
                    final_xp = int(p._pExperience)
                    last_hp = raw_to_display_hp(p._pHitPoints)
                    max_hp = raw_to_display_hp(p._pMaxHP)
                    px, py = int(p._px), int(p._py)
                    pmode = int(p._pmode)
                    clvl = int(p._pLevel)
                    break

            t_d0 = time.perf_counter_ns()
            cmds = bot.decide(frame)
            t_d1 = time.perf_counter_ns()
            decide_samples_ms.append((t_d1 - t_d0) / 1e6)

            log_stride = 100 if devilutionx else 25
            if verbose and (ticks % log_stride == 0 or depth != prev_depth):
                cname = cmds[0].WhichOneof("command") if cmds else "idle"
                click.echo(
                    f"[tick={ticks} diff={frame.gnDifficulty} lvl={frame.currlevel} depth={depth} "
                    f"pos=({px},{py}) pmode={pmode} hp={last_hp}/{max_hp} clvl={clvl} xp={final_xp} "
                    f"mobs={len(frame.monsterData)}] -> {cname}"
                )
            prev_depth = depth

            t_s0 = time.perf_counter_ns()
            try:
                await client.send_commands(cmds)
            except (OSError, ConnectionError):
                break
            t_s1 = time.perf_counter_ns()
            send_total_ms += (t_s1 - t_s0) / 1e6
            ticks += 1
    finally:
        await client.close()

    wall_s = max(1e-6, time.perf_counter() - wall_start)
    sorted_dec = sorted(decide_samples_ms)
    decide_total_ms = sum(sorted_dec)
    decide_mean_ms = decide_total_ms / len(sorted_dec) if sorted_dec else 0.0
    decide_p95_ms = _bot_percentile(sorted_dec, 95.0)

    return {
        "ticks": ticks,
        "max_depth": max_depth,
        "final_xp": final_xp,
        "final_hp": last_hp,
        "wall_s": round(wall_s, 4),
        "effective_tps": round(ticks / wall_s, 2),
        "decide_total_ms": round(decide_total_ms, 3),
        "decide_mean_ms": round(decide_mean_ms, 4),
        "decide_p95_ms": round(decide_p95_ms, 4),
        "recv_wait_total_ms": round(recv_wait_total_ms, 3),
        "send_total_ms": round(send_total_ms, 3),
    }


@click.command()
@click.option("--host", default="127.0.0.1", show_default=True, help="DAIT Evaluator Proxy host.")
@click.option("--port", default=1026, type=int, show_default=True, help="DAIT Evaluator Proxy TCP port.")
@click.option("--max-ticks", default=12000, type=int, show_default=True, help="Maximum tick loop iterations.")
@click.option("--devilutionx", is_flag=True, help="Use real-time DevilutionX timing and cursor-skill presets.")
@click.option("--verbose", is_flag=True, help="Print periodic tick telemetry.")
@click.option("--profile", is_flag=True, help="Print per-stage client timing breakdown.")
def main(host: str, port: int, max_ticks: int, devilutionx: bool, verbose: bool, profile: bool) -> None:
    """Connect the standalone Example Ironman Bot to a running DAIT Evaluator Proxy."""
    summary = asyncio.run(
        run_bot_async(
            host=host,
            port=port,
            max_ticks=max_ticks,
            verbose=verbose,
            devilutionx=devilutionx,
        )
    )
    click.echo(
        f"Bot finished: ticks={summary['ticks']} "
        f"max_depth={summary['max_depth']} xp={summary['final_xp']} hp={summary['final_hp']}"
    )
    if profile:
        click.echo("BOT_PROFILE=" + json.dumps(summary, sort_keys=True))


if __name__ == "__main__":
    main()
