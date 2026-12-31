# Diablo1Bench Dual-Track Pathways: Direct LLM Play vs. Expert Systems

Diablo1Bench enforces the exact same **11-Rule Ironman Evaluator Proxy** (`IronmanEvaluatorProxy`, Rule #8 Fog-of-War sanitization, cryptographic SHA-256 SQLite ledger, and `.dait.gz` verifiable replays) across **two distinct competition tracks** and **two backends**:

| | **Simulator (`--backend sim`)** *(Practice / Unofficial)* | **DevilutionX (`--backend devilutionx`)** *(Official Leaderboard)* |
|---|---|---|
| **Track A: Direct LLM Play (`track="llm"`)** | `dait play-llm --backend sim` | `dait play-llm --backend devilutionx` |
| **Track B: Expert Systems / RL (`track="expert"`)** | `dait play-expert --backend sim` | `dait play-expert --backend devilutionx` |

---

## Architecture

```
                         ┌──────────────────────────────────────────┐
  DevilutionX + DAPI ────┤                                          │
          OR             │  IronmanEvaluatorProxy (--track llm|exp) │
  dait sim-server ───────┤  • Rules #1–11 + Rule #8 FoW Sanitizer   │
                         │  • SHA-256 Ledger + .dait.gz Replay      │
                         └───────────────────┬──────────────────────┘
                                             │ Authentic TCP Protobuf (DAPIClient)
                     ┌───────────────────────┴───────────────────────┐
                     ▼                                               ▼
        [Track A: Direct LLM Play]                     [Track B: Expert Systems / RL]
        DirectPlayController (zero heuristics)         Programmatic Bot (decide(frame))
          ├── Python async API                         ├── Built-in / external TCP client
          └── DirectPlayHTTPBridge (HTTP+JSON)         └── e.g. examples/ironman_bot
                └── dait llm-cmd / Tool-Calling LLM
```

- **Separate Leaderboards:** `track` (`llm` vs. `expert`) is recorded in the SQLite ledger and sealed inside each run's SHA-256 receipt hash (reclassifying a run breaks `verify_chain()`).
- **Track-Appropriate Timeouts:** Track A (`--track llm`) uses a **chess-clock think bank** (`2 hr` starting bank on L1 + `1 hr` earned per new floor descended, `5 min` wall stall watchdog, `50h` outer wall cap) while enforcing all 11 Ironman rules identically.

---

## Track A: Direct LLM Play (`track="llm"`)

### 1. Against the Simulator (`--backend sim`)
Start a live session (spawns `InteractiveDAPIServer()` + `IronmanEvaluatorProxy(track="llm")` + `DirectPlayHTTPBridge`):

```bash
dait play-llm --backend sim --agent-id gemini-direct --hero-class warrior --seed 101 --bridge-port 8765
```

### 2. Against Official DevilutionX + DAPI (`--backend devilutionx`)
Start DevilutionX with DAPI enabled, then launch the exact same Track A bridge pointing at it (`--engine-port 0` auto-discovers via UDP):

```bash
dait play-llm --backend devilutionx \
  --agent-id gemini-direct \
  --engine-host 127.0.0.1 --engine-port 0 \
  --engine-binary /path/to/devilutionx \
  --diabdat-mpq /path/to/DIABDAT.MPQ \
  --config-ini docker/official_diablo.ini \
  --bridge-port 8765
```

### 3. Driving a Track A Session (CLI or HTTP+JSON)
Any tool-calling LLM, CLI operator, or model loop interacts with the bridge identically regardless of backend:

```bash
# CLI client
dait llm-cmd --url http://127.0.0.1:8765 status
dait llm-cmd --url http://127.0.0.1:8765 move 38 13 --ticks 35
dait llm-cmd --url http://127.0.0.1:8765 move 45 21 --force   # retreat through melee
dait llm-cmd --url http://127.0.0.1:8765 attack 6 --ticks 35 --stop-hp-pct 0.35
dait llm-cmd --url http://127.0.0.1:8765 operate 2
dait llm-cmd --url http://127.0.0.1:8765 get 110
dait llm-cmd --url http://127.0.0.1:8765 use-belt 0
dait llm-cmd --url http://127.0.0.1:8765 identify 112
dait llm-cmd --url http://127.0.0.1:8765 equip 112 BODY
dait llm-cmd --url http://127.0.0.1:8765 repair 100
dait llm-cmd --url http://127.0.0.1:8765 stat vit --count 5
dait llm-cmd --url http://127.0.0.1:8765 quit
```

Or via HTTP+JSON (`GET /health`, `GET /state`, `POST /action`, `POST /quit`):

Each response (and the `dait llm-cmd` text HUD) includes a live `clock` snapshot (`Clock: ...`) showing remaining chess-clock think time, outer run wall cap, anti-stall watchdog (wall time and ticks), and active town-window tick budget.

```json
POST http://127.0.0.1:8765/action
{"action": "attack", "params": {"idx": 6, "ticks": 35, "stop_hp_pct": 0.35}}
```

To minimize LLM round-trips during quiet exploration or looting without adding heuristics, `POST /action` also supports **interruptible primitive batching** (`"action": "batch"` or shorthand `{"actions": [...]}` — up to 10 primitives per turn; aborts immediately on HP drop, new monster spotted, or floor change):

```json
POST http://127.0.0.1:8765/action
{"actions": [{"action": "operate", "obj_idx": 2}, {"action": "move", "x": 38, "y": 13}, {"action": "get", "item_id": 110}]}
```

Or directly in Python via `dait.llm.DirectPlayController` (connects over TCP to `dait proxy --track llm`).

---

## Track B: Expert Systems / RL / Hybrid Bots (`track="expert"`)

### 1. Against the Simulator (`--backend sim`)
Run a Python bot runner directly:

```bash
dait play-expert --backend sim \
  --agent-id ironman-bot --hero-class warrior --seed 101 \
  --bot examples.ironman_bot.run_bot:run_bot_async
```

Or omit `--bot` to listen on `--listen-port 1026` for any external TCP `DAPIClient` bot (Python, C++, Rust, etc.).

### 2. Against Official DevilutionX + DAPI (`--backend devilutionx`)
```bash
dait play-expert --backend devilutionx \
  --agent-id ironman-bot \
  --engine-host 127.0.0.1 --engine-port 0 \
  --engine-binary /path/to/devilutionx \
  --diabdat-mpq /path/to/DIABDAT.MPQ \
  --config-ini docker/official_diablo.ini \
  --bot examples.ironman_bot.run_bot:run_bot_async
```

---

## Leaderboards (Filtered by Track & Backend)

```bash
# Official DevilutionX — Track A (Direct LLM)
dait leaderboard --mode official --track llm --verify

# Official DevilutionX — Track B (Expert Systems)
dait leaderboard --mode official --track expert --verify

# Simulator Practice — Track A vs. Track B
dait leaderboard --mode simulator --track llm
dait leaderboard --mode simulator --track expert
```
