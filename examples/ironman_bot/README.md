# Standalone DAIT Example Ironman Bot (`examples/ironman_bot/`)

A **moderately competitive, heuristic Diablo 1 Ironman reference bot** built solely to stress-test the DAIT Ironman Evaluator (`src/dait/`) over live DAPI TCP sockets.

## Strict Architectural Isolation

This directory is **not integrated into `src/dait/`**:
- `src/dait/` never imports `examples/ironman_bot/`.
- `examples/ironman_bot/` imports **only** public DAPI wire/SDK modules (`dait.sdk`, `dait.constants`, `dait.proto`, `dait.protocol.adapter`) — zero imports of `dait.rules`, `dait.telemetry`, `dait.ledger`, `dait.proxy`, or `dait.simulator`.
- Verified automatically by `tests/test_example_bot_isolation.py`.

## Modules

- [`config.py`](config.py): Single unified `BotConfig` defining epsilon-budgeted survival, doorway kiting, Identify rarity gating, and Town stocking thresholds.
- [`mapper.py`](mapper.py): Persistent Fog-of-War `dPiece` tile memory, A\* navigation strictly avoiding forbidden triggers (`WM_DIABPREVLVL`, `WM_DIABTOWNWARP`, `WM_DIABTWARPUP`, portals), and 1-tile doorway choke detection.
- [`resources.py`](resources.py): Dynamic potion reserve thresholds, durability reserve & multi-tick cursor weapon swap / Warrior `SkillRepair`, Identify scroll rarity gating, and Shrine risk gating.
- [`combat.py`](combat.py): Doorway kiting on multi-enemy surround / hit-recovery and *Black Death* threat-asymmetry prioritization.
- [`inventory.py`](inventory.py): 2D knapsack loot scoring & level-up `IncreaseStat` allocation.
- [`town.py`](town.py): Legal Town window handler (`Griswold` repair, `Cain` identify, `Pepin` heal/potions) before descending to Cathedral L1.
- [`bot.py`](bot.py): Hierarchical 1-command-per-tick `IronmanExampleBot.decide(frame)`.

## Quickstart

### Simulator Quickstart (No `DIABDAT.MPQ` Needed)

```bash
dait play-expert --backend sim --class rogue --seed 101 --bot examples.ironman_bot.run_bot:run_bot_async
# Or run a parallel multi-seed sweep:
python3 scripts/bench_quiet.py --class rogue --seeds 1-10
```

### Connect to Any Running DAIT Proxy (Including Live DevilutionX + DAPI)

```bash
# Terminal 1: engine (or `dait sim-server --seed 101 --port 1025`)
# Terminal 2: dait proxy --engine-port 1025 --listen-port 1026 --agent-id example-bot
python3 examples/ironman_bot/run_bot.py --host 127.0.0.1 --port 1026 --verbose
```

## Rogue Simulator Progress Log

Benchmark: `python3 scripts/bench_quiet.py --hero-class rogue --seeds 100,101,102,103,104,105,106,107 --max-ticks 0 --max-depth-cap 16 --stuck-ticks 5000 --workers 4` (bow durability wear `1/40` per arrow enabled from v4 onward). Goal: **10/48**.

> **Best Rogue progress so far: v8** (avg depth 2.25, avg XP ~11,600–12,900, peak `s101` L3 clvl 6 / 22,567 XP).
> The code currently on `main` (commit `0034e72`, v12) is a **regression** vs v8 (avg XP ~7,660, two seeds die on L1). v8 was never committed on its own; use this table as the reference when comparing future versions.

| Version | Avg Depth | Avg XP | Peak Run | Notes |
|---|---:|---:|---|---|
| v0 (`a507b3d`, no bow wear) | 1.62 | 7,382 | s101 L2 11,690 | Pure Bow |
| v5 | 2.25 | 11,688 | s104 L3 19,961 | Hybrid Bow / Shield+1H |
| **v8 (BEST)** | **2.25** | **~11,600–12,900** | **s101 L3 clvl 6 22,567** | Pre-melee & doorway spell sniping, Griswold Robe-before-Buckler, Rogue AC delta 1.2, potion cap 0.50 |
| v9 | 2.00 | 10,026 | s102 L3 21,271 | Regressed (removed `in_funnel` from Shaman pullback, dropped L1 shield AC check) |
| v10 | 2.12 | 10,610 | s107 L3 22,106 | Pre-engage swaps wired into `bot.py`; s107 hit 87 Fallen resurrections on L2 |
| v11 | 1.00 | 847 | s104 L1 | Broken: Bow stutter-kite abandoned doorways (reverted in v12) |
| v12 (`0034e72`) | ~1.9 | ~7,660 | s100 L3 19,771 | Fallen-flee Shaman rush + Euclidean Shaman pullback; regressed vs v8 |
