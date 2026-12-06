# Diablo1Bench (DAIT) — The Diablo 1 Ironman Evaluator

> **"DAPI for Safety"**: An authoritative, closed-loop AI Evaluation Harness for **Long-Horizon Credit Assignment**, **Irreversible State-Space Decay**, and **Stochastic Planning Under Extreme Scarcity**, built over the **DevilutionX + DAPI** protocol.

---

## Why Diablo 1 Ironman?

Standard AI benchmarks suffer from two structural flaws: **dataset contamination** and **short-horizon feedback**. Under the classic Diablo 1 Solo Ironman ruleset (48 procedural dungeon levels across Normal, Nightmare, and Hell in Multiplayer mode, with zero backtracking, zero mid-difficulty town trips, and permadeath), every run is an uncontaminable POMDP where early micro-decisions echo hours later:

- **Epsilon-Budgeting & State-Space Decay:** With Town repairs and vendors restricted to three discrete checkpoints (`Pre-Normal`, `Post-Normal`, `Post-Nightmare`), weapon durability, Healing Potions, and Scrolls of Identify behave like a finite **differential privacy epsilon budget** across each 16-floor descent.
- **Long-Horizon Credit Assignment ("The 15-Hour Echo"):** Tanking skeletons in an open room on Level 3 to burn 4 Healing Potions or trading hits with *Black Death* zombies on Level 4 (`-1` permanent MaxHP per hit) causes terminal failure on Level 14 against Blood Knights.
- **The Evaluator Wrapper ("DAPI for Safety"):** Instead of building another game-playing bot, **DAIT** wraps DevilutionX's Protobuf DAPI server in a strict, process-isolated evaluator proxy that enforces all 11 Ironman rules, seals real Fog-of-War information leaks in upstream DAPI, records irreversible state-space decay telemetry, computes counterfactual Credit Assignment autopsies, and commits every run to a tamper-evident SHA-256 ledger.

---

## System Architecture

```
+-------------------------------+       engine_net       +-----------------------------------+       agent_net       +-----------------------+
|   DevilutionX + DAPI Engine   | <====================> |   DAIT Ironman Evaluator Proxy    | <===================> |  Competing AI Agent   |
|  (NiteKat/devilutionX #7983)  |  Raw SFML TCP Protobuf |  1. Ledger Pre-Commit (Rule #9)   |  Sanitized DAPI Wire  |  (RL / LLM / Script)  |
+-------------------------------+                        |  2. 11-Rule FSM & Command Gate    |                       +-----------------------+
                                                         |  3. Fog-of-War Leak Sanitizer (#8)|
                                                         |  4. Decay Telemetry & Autopsy     |
                                                         +-----------------------------------+
                                                                           |
                                                                           v
                                                         +-----------------------------------+
                                                         |  Hash-Chained SQLite Ledger &     |
                                                         |  Self-Contained HTML Dashboards   |
                                                         +-----------------------------------+
```

For full technical architecture details, see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

---

## Official 11-Rule Enforcement Matrix

| # | Rule | Enforcement Mechanism in `dait` |
| --- | --- | --- |
| 1 | **Fresh Character Initialization** | Validates Frame 0: `Level=1`, `XP=0`, `Warrior/Rogue/Sorcerer` (`0..2`), `Normal` (`0`), `Town` (`0`), empty stash, `gold <= 500`. |
| 2 | **Restricted Town Services** | Blocks `Talk`, `SelectStoreOption`, `BuyItem`, `SellItem`, `RepairItem`, `RechargeItem`, `IdentifyStoreItem` outside the 3 town windows. |
| 3 | **Permadeath** | Immediately terminates run upon `_pmode == PM_DEATH (8)` or `raw_to_display_hp(_pHitPoints) <= 0` (handles signed 32-bit overkill wrap). |
| 4 | **No Backtracking** | Enforces monotonic floor progression; blocks town shortcut warps (`WM_DIABTOWNWARP`) and ascending triggers (`WM_DIABPREVLVL`, `WM_DIABTWARPUP`, `WM_DIABWARPLVL`, `WM_DIABRETOWN`). |
| 5 | **No Mid-Difficulty Town Visits** | Disqualifies on mid-descent `currlevel == 0`; blocks `TownPortal (7)` & `Warp (42)` spell/scroll/portal usage until Diablo on L16 is slain. |
| 6 | **Depth & XP Scoring** | Tracks canonical depth `1..48` (`Normal 1..16`, `Nightmare 17..32`, `Hell 33..48`) with `_pExperience` tiebreaker. |
| 7 | **Zero Exploit / No Duping Policy** | Blocks `SaveGame` & stash slots (`55..154`, `ACCESSSTORAGE=12`); disqualifies on duplicate item IDs across slots, duplicate held uniques, or non-empty stash. |
| 8 | **No Maphacks (Fog-of-War)** | `sanitize_frame()` enforces exact `Server::isOnScreen` diamond visibility and strips upstream DAPI leaks (`WM_DIABSETLVL=1029`, offscreen `emptyFillItemInfo`, stash state). |
| 9 | **Cumulative Tournament Scoring** | Commits runs in SQLite **before** Frame 0 (`IN_PROGRESS`); ranks agents by cumulative `SUM(max_depth)` across all committed runs (preventing seed cherry-picking). |
| 10 | **Multiplayer Mode Execution** | Enforces `gameMode == 1`, `pauseMode == 0`, and blocks `SetFPS` / `ToggleMenu` in Official mode. |
| 11 | **Standardized Engine Foundation** | Requires attested DevilutionX + exact upstream DAPI Protobuf schema (`NiteKat/devilutionX` PR `#7983`). |

See [docs/RULESET.md](docs/RULESET.md) for complete FSM transition rules and edge cases.

---

## Quickstart

### 1. Install & Compile Upstream DAPI Schemas

```bash
pip install -e ".[dev]"
python3 scripts/compile_protos.py
```

### 2. Run the Full 5-Scenario Wire Verification Suite (No `DIABDAT.MPQ` Needed)

```bash
pytest -v
```

### 3. Run End-to-End Simulations & Generate Dashboards

```bash
dait simulate --scenario all --out runs/demo
dait leaderboard --db runs/demo/ledger.sqlite --verify --html runs/demo/leaderboard.html
```

This runs 5 deterministic scenarios over live SFML-framed TCP sockets through `IronmanEvaluatorProxy`:
- `echo_15h`: L3 avoidable potion burn + L4 *Black Death* permanent MaxHP drain -> L14 stun-lock death (`CAH >= 10` floors).
- `durability_trap`: L2-L6 heavy weapon durability burn without backup -> L11 shatter -> L12 death.
- `state_poisoning`: L2 wasteful Identify scroll -> L6 blind *Goat Shrine* `-MaxMana` -> L12 Identify poisoning & cursed equip -> L13 death.
- `rule_violations`: Fog-of-War leak sanitization + command blocking + L3 mid-descent town DQ.
- `ironman_clear`: Full 3-difficulty 48-level Normal -> Nightmare -> Hell clear (`VICTORY`).

### 4. Re-analyze Any Saved Telemetry JSONL

```bash
dait autopsy runs/demo/runs/<run_id>/telemetry.jsonl \
  --json-out autopsy.json \
  --md-out autopsy.md \
  --html-out autopsy.html
```

### 5. Attach to Real DevilutionX + DAPI

To run real agents against **DevilutionX + DAPI** with your own legally obtained `DIABDAT.MPQ`, follow [docs/DEVILUTIONX_SETUP.md](docs/DEVILUTIONX_SETUP.md) and launch:

```bash
dait proxy \
  --engine-host 127.0.0.1 --engine-port 1025 \
  --listen-host 127.0.0.1 --listen-port 1026 \
  --agent-id my-agent --mode official
```

See also [docs/TELEMETRY_SPEC.md](docs/TELEMETRY_SPEC.md) and [`docker/docker-compose.yml`](docker/docker-compose.yml) for isolated deployment.

---

## Standalone Example Competitor Bot (`examples/ironman_bot/`)

To stress-test the evaluator end-to-end without coupling agent logic into the benchmark harness, [`examples/ironman_bot/`](examples/ironman_bot/README.md) provides a standalone, moderately competitive Ironman agent that communicates strictly over TCP via `dait.sdk` (zero internal imports of `dait.rules`, `dait.telemetry`, `dait.ledger`, or `dait.proxy`):

```bash
# Run the standalone Example Ironman Bot across Warrior/Rogue/Sorcerer over live TCP proxies
python3 examples/ironman_bot/benchmark_demo.py --classes warrior,rogue,sorcerer --seeds 101,202,303 --out /tmp/dait_bot_bench
```