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
