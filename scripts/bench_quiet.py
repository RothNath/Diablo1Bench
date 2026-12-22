#!/usr/bin/env python3
"""Quiet, parallel simulator benchmark for examples/ironman_bot with compressed summary output."""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
src_dir = REPO_ROOT / "src"
if str(src_dir) not in sys.path:
    sys.path.insert(0, str(src_dir))

from dait.constants import (  # noqa: E402
    EquipSlot,
    HEALING_POTION_MISC_IDS,
    HeroClass,
    PlayerMode,
    raw_to_display_hp,
)
from dait.proxy import IronmanEvaluatorProxy  # noqa: E402
from dait.sdk import DAPIClient  # noqa: E402
from dait.simulator import InteractiveDAPIServer  # noqa: E402
from examples.ironman_bot.bot import IronmanExampleBot  # noqa: E402
from examples.ironman_bot.config import BotConfig  # noqa: E402

_CLASS_MAP = {
    "warrior": HeroClass.WARRIOR,
    "rogue": HeroClass.ROGUE,
    "sorcerer": HeroClass.SORCERER,
}


async def _run_one(
    seed: int,
    hero_class_name: str,
    max_ticks: int,
    out_dir: Path,
    *,
    stuck_ticks: int = 0,
    max_depth_cap: int = 8,
) -> dict:
    seed_dir = out_dir / f"s{seed}"
    seed_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = seed_dir / "ledger.sqlite"
    if ledger_path.exists():
        ledger_path.unlink()
    runs_dir = seed_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)

    sim_max_ticks = 2_000_000 if max_ticks <= 0 else max_ticks
    proxy_timeout = 3600.0 if max_ticks <= 0 else 300.0

    async with InteractiveDAPIServer(
        seed=seed,
        hero_class=_CLASS_MAP[hero_class_name],
        host="127.0.0.1",
        port=0,
        max_ticks=sim_max_ticks,
        max_depth_cap=max_depth_cap,
    ) as sim:
        proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=sim.bound_port,
            listen_host="127.0.0.1",
            listen_port=0,
            ledger_path=ledger_path,
            artifacts_root=runs_dir,
            agent_id="example-bot",
            agent_version="quiet",
            is_simulator=True,
        )
        proxy_task = asyncio.create_task(proxy.serve_one_run(timeout=proxy_timeout))
        while proxy.bound_port == 0:
            await asyncio.sleep(0.01)

        client = DAPIClient()
        await client.connect("127.0.0.1", proxy.bound_port)
        bot = IronmanExampleBot(BotConfig.for_devilutionx())

        prev_lvl = -1
        prev_pots = 0
        prev_weap = None
        drank_by_lvl: dict[int, int] = {0: 0, 1: 0, 2: 0, 3: 0, 4: 0}
        events: list[str] = []
        last_weapon = "none"
        ticks = 0
        visited_on_floor: set[tuple[int, int]] = set()
        last_xp = 0
        no_progress_ticks = 0
        stuck = False

        try:
            for t in range(sim_max_ticks):
                frame = await client.recv_frame()
                if frame is None:
                    break
                ticks = t + 1
                p = next((pl for pl in frame.playerData if pl.pnum == frame.player), None)
                if p is None:
                    continue
                lvl = int(frame.currlevel)
                xp_now = int(p._pExperience)
                pos_now = (int(p._px), int(p._py))
                its = {it.ID: it for it in frame.itemData}
                hpots = sum(
                    1
                    for iid in list(p.SpdList) + list(p.InvList) + ([p.HoldItem] if p.HoldItem >= 0 else [])
                    if iid >= 0 and iid in its and its[iid]._iMiscId in HEALING_POTION_MISC_IDS
                )
                lh_id = p.InvBody[EquipSlot.LEFTHAND] if len(p.InvBody) > EquipSlot.LEFTHAND else -1
                weap_name = its[lh_id]._iName if (lh_id >= 0 and lh_id in its) else "unarmed"
                last_weapon = weap_name
                if lvl != prev_lvl:
                    events.append(
                        f"t={t} enter L{lvl} clvl={p._pLevel} hp={raw_to_display_hp(p._pHitPoints)}/{raw_to_display_hp(p._pMaxHP)} pots={hpots} weap={weap_name}"
                    )
                    prev_lvl = lvl
                    drank_by_lvl.setdefault(lvl, 0)
                    visited_on_floor.clear()
                    visited_on_floor.add(pos_now)
                    last_xp = xp_now
                    no_progress_ticks = 0
                else:
                    if hpots < prev_pots:
                        drank_by_lvl[lvl] = drank_by_lvl.get(lvl, 0) + (prev_pots - hpots)
                        if hpots == 0:
                            events.append(f"t={t} L{lvl} out of healing pots")
                    if xp_now > last_xp or pos_now not in visited_on_floor:
                        if xp_now > last_xp:
                            last_xp = xp_now
                        visited_on_floor.add(pos_now)
                        no_progress_ticks = 0
                    else:
                        no_progress_ticks += 1
                if prev_weap is not None and weap_name != prev_weap:
                    events.append(f"t={t} L{lvl} weapon: {prev_weap} -> {weap_name}")
                prev_weap = weap_name
                prev_pots = hpots

                cmds = bot.decide(frame)
                await client.send_commands(cmds)
                if p._pmode == PlayerMode.PM_DEATH:
                    events.append(
                        f"t={t} DEATH L{lvl} pos=({p._px},{p._py}) clvl={p._pLevel} pots={hpots} weap={weap_name}"
                    )
                    break
                if stuck_ticks > 0 and no_progress_ticks >= stuck_ticks:
                    stuck = True
                    events.append(
                        f"t={t} STUCK L{lvl} pos=({p._px},{p._py}) clvl={p._pLevel} xp={xp_now} no_progress={no_progress_ticks}"
                    )
                    break
        finally:
            await client.close()

        res = await proxy_task
        log_file = seed_dir / "summary.log"
        log_file.write_text("\n".join(events) + "\n", encoding="utf-8")
        return {
            "seed": seed,
            "status": "STUCK" if stuck else res.status,
            "depth": res.max_depth,
            "clvl": res.final_level,
            "xp": res.final_xp,
            "ticks": ticks,
            "drank": drank_by_lvl,
            "weapon": last_weapon,
            "cause": "STUCK_NO_PROGRESS" if stuck else res.autopsy_report.proximate_cause,
            "events": events[-12:],
            "log_file": str(log_file),
        }


def _worker(args: tuple[int, str, int, str, int, int]) -> dict:
    seed, hero_class_name, max_ticks, out_dir, stuck_ticks, max_depth_cap = args
    return asyncio.run(
        _run_one(
            seed,
            hero_class_name,
            max_ticks,
            Path(out_dir),
            stuck_ticks=stuck_ticks,
            max_depth_cap=max_depth_cap,
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Quiet parallel realistic-sim benchmark.")
    parser.add_argument("--seeds", default="101,202,303,404,505", help="Comma-separated seeds.")
    parser.add_argument("--hero-class", default="warrior", choices=sorted(_CLASS_MAP))
    parser.add_argument("--max-ticks", type=int, default=25000, help="0 = uncapped (quit on death/stuck/cap).")
    parser.add_argument("--stuck-ticks", type=int, default=0, help="Quit if no floor/XP/tile progress for N ticks.")
    parser.add_argument("--max-depth-cap", type=int, default=8, help="Simulator max depth cap.")
    parser.add_argument("--workers", type=int, default=min(2, os.cpu_count() or 1))
    parser.add_argument("--diagnose", action="store_true", help="Print compressed events for <L4 runs.")
    parser.add_argument("--out-dir", default="/tmp/dait_bench_quiet")
    ns = parser.parse_args()

    seeds = [int(s.strip()) for s in ns.seeds.split(",") if s.strip()]
    out_dir = Path(ns.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    rows: list[dict] = []
    with concurrent.futures.ProcessPoolExecutor(max_workers=max(1, ns.workers)) as pool:
        futs = [
            pool.submit(
                _worker,
                (s, ns.hero_class, ns.max_ticks, str(out_dir), ns.stuck_ticks, ns.max_depth_cap),
            )
            for s in seeds
        ]
        for fut in concurrent.futures.as_completed(futs):
            rows.append(fut.result())

    rows.sort(key=lambda r: r["seed"])
    print("seed | status  | depth | clvl | xp    | ticks | pots(1/2/3) | weapon       | cause")
    for r in rows:
        pots = f"{r['drank'].get(1, 0)}/{r['drank'].get(2, 0)}/{r['drank'].get(3, 0)}"
        print(
            f"{r['seed']:<4} | {r['status']:<7} | L{r['depth']:<4} | {r['clvl']:<4} | "
            f"{r['xp']:<5} | {r['ticks']:<5} | {pots:<11} | {r['weapon']:<12} | {r['cause']}"
        )
        if ns.diagnose and (r["depth"] < 4 or r["clvl"] < 4):
            for ev in r["events"]:
                print(f"  [{r['seed']}] {ev}")

    ok = sum(1 for r in rows if r["depth"] >= 4 and r["clvl"] >= 4)
    print(f"SUMMARY: L4+ & clvl>=4: {ok}/{len(rows)} (logs: {out_dir})")


if __name__ == "__main__":
    main()
