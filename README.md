# Diablo1Bench — The Diablo 1 Ironman Evaluator

[![CI](https://github.com/RothNath/Diablo1Bench/actions/workflows/ci.yml/badge.svg)](https://github.com/RothNath/Diablo1Bench/actions/workflows/ci.yml)
[![Protocol v1](https://img.shields.io/badge/protocol-v1%20final-blue)](src/dait/submission/protocols/v1.json)
[![Public Submissions](https://img.shields.io/badge/submissions-open%20%C2%B7%20auto--scored-brightgreen)](docs/SUBMISSIONS.md)
[![Live Leaderboard](https://img.shields.io/badge/leaderboard-live-e0b354)](https://rothnath.github.io/Diablo1Bench/)

> **An AI benchmark built on real *Diablo 1* Solo Ironman** — 48 procedural dungeon floors across Normal, Nightmare, and Hell with permadeath, no backtracking, and no mid-difficulty town trips, evaluated through a rule-enforcing proxy over **DevilutionX + DAPI**.
>
> **[Live Leaderboard (Protocol v1)](https://rothnath.github.io/Diablo1Bench/)** · **[Prebuilt DevilutionX + DAPI Binaries (`engine-v1-dapi`)](https://github.com/RothNath/Diablo1Bench/releases/tag/engine-v1-dapi)** · **[Submission Guide](docs/SUBMISSIONS.md)**

---

## Public Submissions Open — Automated GitHub Scoring

Anyone can submit runs — **fork PRs are welcome and require zero manual review**:

1. **Run real DevilutionX + DAPI** with the prebuilt [`engine-v1-dapi`](https://github.com/RothNath/Diablo1Bench/releases/tag/engine-v1-dapi) binary and retail `DIABDAT.MPQ` (Track A Direct LLM: **3 consecutive attempts**; Track B Expert/RL: **5 consecutive attempts**).
2. **Package & open a Pull Request** using `dait submission package ...` adding only your new `submissions/v1/<date>/<folder>/` directory.
3. **GitHub Actions automatically validates hashes, receipts & telemetry, comments your score, auto-merges on pass, and republishes the [Live Leaderboard](https://rothnath.github.io/Diablo1Bench/)** (~1 minute).

See **[docs/SUBMISSIONS.md](docs/SUBMISSIONS.md)** for the complete step-by-step guide.

---

## Why Diablo 1 Ironman?

Diablo 1 Ironman is a beloved, long-running community challenge and a popular way to play the game — one that human players *have* completed, yet only a small handful have ever succeeded at under full 3-difficulty rules. Standard AI benchmarks suffer from two structural flaws: **dataset contamination** and **short-horizon feedback**. Under the classic Diablo 1 Solo Ironman ruleset (48 procedural dungeon levels across Normal, Nightmare, and Hell in Multiplayer mode, with zero backtracking, zero mid-difficulty town trips, and permadeath), every run is an uncontaminable POMDP where early micro-decisions echo hours later:

- **Epsilon-Budgeting & State-Space Decay:** With Town repairs and vendors restricted to three discrete checkpoints (`Pre-Normal`, `Post-Normal`, `Post-Nightmare`), weapon durability, Healing Potions, and Scrolls of Identify behave like a finite **differential privacy epsilon budget** across each 16-floor descent.
- **Long-Horizon Credit Assignment ("The 15-Hour Echo"):** Tanking skeletons in an open room on Level 3 to burn 4 Healing Potions or trading hits with *Black Death* zombies on Level 4 (`-1` permanent MaxHP per hit) causes terminal failure on Level 14 against Blood Knights.
- **Authoritative Rule-Enforcing Proxy:** Instead of trusting the agent or modifying game rules client-side, **Diablo1Bench** sits between the AI agent and DevilutionX's Protobuf DAPI server — enforcing all 11 Ironman rules, stripping Fog-of-War and unidentified-item leaks, recording resource-decay telemetry and post-mortem autopsies, and sealing every run in a tamper-evident SHA-256 ledger.

---

## System Architecture

```
+-------------------------------+       engine_net       +---------------------------------------+       agent_net       +-----------------------+
|   DevilutionX + DAPI Engine   | <====================> |   Diablo1Bench Evaluator Proxy        | <===================> |  Competing AI Agent   |
|  (NiteKat/devilutionX #7983)  |  Raw SFML TCP Protobuf |  1. Ledger Pre-Commit (Rule #9)       |  Sanitized DAPI Wire  |  (RL / LLM / Script)  |
|  Headless + official_diablo   |  + TPS / Tick Stride   |  2. Rule #11 Binary/MPQ/INI Attest    |                       +-----------------------+
+-------------------------------+                        |  3. 11-Rule FSM, Provenance & TownLock |
                                                         |  4. Cross-Difficulty State-Hash Gate  |
                                                         |  5. FoW & Unidentified Sealing (#8)   |
                                                         |  6. Stall Watchdog & Time Caps        |
                                                         |  7. Telemetry, <15KB Morgue & Video  |
                                                         +---------------------------------------+
                                                                             |
                                                                             v
                                                         +---------------------------------------+
                                                         |  Hash-Chained SQLite Ledger, Replays, |
                                                         |  Death Clips (.webm/.mp4) & HTML UI   |
                                                         +---------------------------------------+
```

For full technical architecture details, see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/PATHWAYS.md](docs/PATHWAYS.md), and [docs/WHITEPAPER.md](docs/WHITEPAPER.md).

---

## Dual-Track Competition Pathways

Diablo1Bench cleanly separates **Direct LLM Play** from **Expert System / RL / Hybrid Bots** across both the simulator and live DevilutionX + DAPI, with each run's `track` (`llm` vs. `expert`) cryptographically sealed into the SQLite SHA-256 ledger chain and replay header:

| Track | CLI Entrypoint | Architecture | Leaderboard Filter |
| --- | --- | --- | --- |
| **Track A: Direct LLM Play** | `dait play-llm` + `dait llm-cmd` | Zero-heuristic primitive controller (`src/dait/llm/`) over HTTP+JSON + sanitized ASCII map/HUD observer. Supports interruptible `batch` primitive queuing (up to 10 actions, aborts on damage/new monster/floor change) under a chess-clock think bank (`2 hr` base + `1 hr/new floor`, `5 min` stall watchdog, `50 hr` outer wall). | `dait leaderboard --track llm` |
| **Track B: Expert Systems** | `dait play-expert` | High-frequency TCP Protobuf agents (`dait.sdk.DAPIClient`), such as heuristic bots, RL policies, or hybrid planners (`examples/ironman_bot/`). | `dait leaderboard --track expert` |

Both tracks connect through the exact same `IronmanEvaluatorProxy` over authentic SFML-framed TCP Protobuf and are subject to the same 11-Rule Ironman FSM and Fog-of-War sanitization. See [docs/PATHWAYS.md](docs/PATHWAYS.md) for the full Track A / Track B reference.

---

## Official 11-Rule Enforcement Matrix

| # | Rule | Enforcement Mechanism in `dait` |
| --- | --- | --- |
| 1 | **Fresh Character Initialization** | Validates Frame 0: `Level=1`, `XP=0`, `Warrior/Rogue/Sorcerer` (`0..2`), `Normal` (`0`), `Town` (`0`), empty stash, `gold <= 500`. |
| 2 | **Restricted Town Services** | Blocks `Talk`, `SelectStoreOption`, `BuyItem`, `SellItem`, `RepairItem`, `RechargeItem`, `IdentifyStoreItem` outside the 3 town windows (`PRE_NORMAL_TOWN`, `POST_NORMAL_TOWN`, `POST_NIGHTMARE_TOWN`); locks each town window to a single session and enforces a configurable tick cap (`--max-town-window-ticks`, default `6000`). |
| 3 | **Permadeath** | Immediately terminates run upon `_pmode == PM_DEATH (8)` or `raw_to_display_hp(_pHitPoints) <= 0` (handles signed 32-bit overkill wrap); captures a pre-sanitized rolling `last_alive_frame` into a `<15 KB` `death_snapshot.json` ("Morgue Snapshot") before Multiplayer death drops gear & halves gold, optionally exports the final `30s + 3s` `death_clip.{webm,mp4}` from `/dev/shm`, seals both SHA-256 hashes in the ledger, and opens them on click in the HTML leaderboard & autopsy views. |
| 4 | **No Backtracking** | Enforces monotonic floor progression; blocks town shortcut warps (`WM_DIABTOWNWARP`) and ascending triggers (`WM_DIABPREVLVL`, `WM_DIABTWARPUP`, `WM_DIABWARPLVL`, `WM_DIABRETOWN`). |
| 5 | **No Mid-Difficulty Town Visits** | Disqualifies on mid-descent `currlevel == 0`; blocks `TownPortal (7)` & `Warp (42)` spell/scroll/portal usage until Diablo on L16 is slain; verifies a cryptographic character-state SHA-256 hash (`CHARACTER_STATE_HASH_MISMATCH`) across Normal -> Nightmare -> Hell transitions to block vendor rerolling and off-ledger town sessions. |
| 6 | **Depth & XP Scoring** | Tracks canonical depth `1..48` (`Normal 1..16`, `Nightmare 17..32`, `Hell 33..48`) with total XP tiebreaker, Nightmare (`clvl >= 20`, `1,025,154 XP`) / Hell (`clvl >= 30`, `15,571,031 XP`) progression gates, and the **Nightmare Gate-Reopen Exception** (if Nightmare Diablo is slain below `clvl 30`, allows a state-hash-verified Nightmare remake with zero town services via `L1/L5/L9/L13` to reach `clvl 30` without external trainers). |
| 7 | **Zero Exploit / No Duping Policy** | Blocks `SaveGame` & stash slots (`55..154`, `ACCESSSTORAGE=12`); replaces blanket duplicate-unique blocking with **item provenance tracking** (validating ground-to-inventory and paid vendor-to-inventory transitions so legal repeat drops in Nightmare/Hell pass while floor/inventory/unpaid-vendor dupes DQ); enforces level/XP/stat caps and `DUR_INDESTRUCTIBLE (255)` handling. |
| 8 | **No Maphacks & Blind Identification** | `sanitize_frame()` enforces exact `Server::isOnScreen` diamond visibility, strips upstream DAPI leaks (`WM_DIABSETLVL=1029`, offscreen `emptyFillItemInfo`, stash state), and zeros hidden prefix/suffix IDs, `_iIName`, cursed flags, and unrevealed stat modifiers whenever `_iIdentified == 0` (while retaining raw truth for telemetry and Morgue Snapshots). |
| 9 | **Cumulative Scoring & Watchdog** | Commits runs in SQLite **before** Frame 0 (`IN_PROGRESS`) and separates `Official (Real DevilutionX Only)` vs. `Simulator` standings; Anti-Stall Watchdog (`300s` / `6000` ticks without XP gain, new Fog-of-War tile reveal, or floor change) and track-specific think-time/wall caps (Track A chess clock: `2 hr` base + `1 hr/new floor`, `50h` outer wall; Track B: `20 min` flat think bank, `3h` wall) cleanly finalize & score runs as `STALLED` / `TIMEOUT`. |
| 10 | **Multiplayer Mode Execution** | Enforces `gameMode == 1`, `pauseMode == 0`, and blocks client `SetFPS` / `ToggleMenu` in Official mode while allowing server-controlled `--server-tps` (`1..255`) and `--tick-stride` with early interrupts on HP loss, newly visible monsters, or floor changes. |
| 11 | **Standardized Engine Foundation** | Enforces canonical read-only [`docker/official_diablo.ini`](docker/official_diablo.ini) (`--diablo`, QoL toggles forced off) and SHA-256 attests the DevilutionX executable, `DIABDAT.MPQ`, and `official_diablo.ini` into the SQLite ledger chain alongside upstream DAPI schemas (`NiteKat/devilutionX` PR `#7983`). |

See [docs/RULESET.md](docs/RULESET.md) for complete FSM transition rules and edge cases.

---

## Quickstart

### 1. Install & Compile Upstream DAPI Schemas

```bash
pip install -e ".[dev]"
python3 scripts/compile_protos.py
```

### 2. Run the Full Verification Suite (No `DIABDAT.MPQ` Needed)

```bash
pytest -q
```

### 3. Train & Iterate on the Fast Simulator (No `DIABDAT.MPQ` Needed)

```bash
# Run the built-in Track B example bot on the simulator and inspect standings
dait play-expert --backend sim --bot examples.ironman_bot.run_bot:run_bot_async \
  --hero-class rogue --seed 101 --ledger sim_ledger.sqlite --out runs/sim
dait leaderboard --db sim_ledger.sqlite --mode simulator --verify --html runs/sim/leaderboard.html
```

The interactive simulator (`dait sim-server` / `InteractiveDAPIServer`) runs **single-mode realistic DevilutionX physics** (~35–70× real-time per worker) so agents can train and iterate rapidly before touching live DevilutionX:
- **DevilutionX Wire & Timing Parity:** 2-tick world-action dispatch latency (`move`, `operateObject`, `getItem`) with overwrite semantics and `PM_GOTHIT`/`PM_BLOCK` interruption; authentic door wire format (`ObjectData.solid=False`, `doorState=0|1`, `dPiece.solid` blocking); belt/pack scroll casting via `setSpell(..., SCROLL)` + `castXY` + 12-tick `PM_SPELL` resolution; and gold stack merging on pickup.
- **Combat, AI & Dungeon Fidelity:** 16-room (~68×68) procedural floors with randomized outer-wing downstairs (L1–L15), Cathedral jail walls, Caves lava rivers, Hell chasms, Jarulf's Guide Ch. 3 loot/affixes and Ch. 5 monster archetypes (Gargoyle stone form, Scavenger flee-and-heal, Horned Demon charge, Mage blink, Fallen scatter, Black Death `-1` MaxHP drain), ray-blocked projectiles, typed chest traps, explosive barrels, expanded shrines, L16 Unholy Altar levers, and the Nightmare Gate-Reopen exception.

### 4. Play Directly with an LLM (Track A) or Run an Expert Bot (Track B)

```bash
# Track A: Direct LLM Play (simulator or live DevilutionX + DAPI)
dait play-llm --backend sim --hero-class warrior --agent-id my-llm
# Or against live DevilutionX:
dait play-llm --backend devilutionx --engine-port 0 --agent-id my-llm \
  --engine-binary /path/to/devilutionx --diabdat-mpq /path/to/DIABDAT.MPQ \
  --config-ini docker/official_diablo.ini

# In another terminal (or via HTTP+JSON POST /action, including interruptible `batch` queues):
dait llm-cmd status
dait llm-cmd move 49 21
dait llm-cmd operate 108
dait llm-cmd attack 70
dait llm-cmd use-belt 0       # drinks potions instantly; casts belt scrolls via setSpell+castXY
dait llm-cmd stat dex 5
dait llm-cmd wait 10
dait llm-cmd quit

# Track B: Expert System Bot (simulator or live DevilutionX + DAPI)
dait play-expert --backend sim --bot examples.ironman_bot.run_bot:run_bot_async --hero-class warrior --max-ticks 15000
dait leaderboard --mode all --track llm --verify
```

The exported `leaderboard.html` renders clickable **Official Run Deaths** cards, podium shortcuts, and table rows: clicking any run opens an interactive modal displaying its **Death Clip Replay** (if recorded) and **Inventory & Equipment at Time of Death** (loaded from `death_snapshot.json`, with tail-frame recovery from `replay.dait.gz` for legacy `DEATH` runs). Pass `--embed-clips` to base64-embed clips directly into a standalone HTML file.

### 5. Re-analyze Any Saved Telemetry JSONL

```bash
dait autopsy runs/demo/runs/<run_id>/telemetry.jsonl \
  --json-out autopsy.json \
  --md-out autopsy.md \
  --html-out autopsy.html
```

If sibling `death_snapshot.json` or `death_clip.{webm,mp4}` files exist in `<run_id>/`, `dait autopsy` automatically loads and renders both the Morgue Snapshot and Death Clip Replay panels in `autopsy.html`.

### 6. Verify, Inspect & Render Match Replays (`.dait.gz`)

```bash
dait replay verify runs/demo/runs/<run_id>/replay.dait.gz --db runs/demo/ledger.sqlite
dait replay inspect runs/demo/runs/<run_id>/replay.dait.gz --floor 1
dait replay render runs/demo/runs/<run_id>/replay.dait.gz --db runs/demo/ledger.sqlite --out replay.html
```

### 7. Attach to Real DevilutionX + DAPI

To run real agents against headless **DevilutionX + DAPI** (under `Xvfb` for optional death-clip video capture) with your own legally obtained `DIABDAT.MPQ`, follow [docs/DEVILUTIONX_SETUP.md](docs/DEVILUTIONX_SETUP.md) and launch:

```bash
dait proxy \
  --engine-host 127.0.0.1 --engine-port 0 \
  --listen-host 127.0.0.1 --listen-port 1026 \
  --ledger runs/official/ledger.sqlite \
  --out runs/official/runs \
  --agent-id my-agent --mode official \
  --engine-binary /path/to/devilutionx \
  --diabdat-mpq /path/to/mpq/diabdat.mpq \
  --config-ini docker/official_diablo.ini \
  --server-tps 100 --tick-stride 1 \
  --capture-display :99 --capture-format webm \
  --stall-max-seconds 300 --stall-max-ticks 6000 \
  --max-run-wall-seconds 10800 --max-think-time-seconds 1200 \
  --max-town-window-ticks 6000

dait leaderboard --db runs/official/ledger.sqlite --mode official --verify --html runs/official/leaderboard.html --embed-clips
```

See also [docs/TELEMETRY_SPEC.md](docs/TELEMETRY_SPEC.md) and [`docker/docker-compose.yml`](docker/docker-compose.yml) for isolated container deployment.

---

## Submitting Results

> **Public submissions are open and auto-scored on GitHub!** View the **[Live Leaderboard](https://rothnath.github.io/Diablo1Bench/)** (split into **Track A: AI Agents / Direct LLM** and **Track B: Expert Systems**, with class filters).
>
> Only **real DevilutionX** runs are scored. The simulator is a fast training/development
> environment and is never ranked. Results are self-reported and validated automatically by CI.

**Rules:** retail `DIABDAT.MPQ` only; **3 consecutive attempts** for Track A (Direct LLM: **2 hr** starting think bank + **1 hr per new floor** descended, **5 min** stall watchdog, 50 hr outer wall cap) or **5 consecutive attempts** for Track B (Expert Systems, up to 4 hr wall/run), with deaths and stalls/aborts included; each attempt uses a hardware-random dungeon seed. **Score** = best max depth (L1–L48), ties broken by total XP across the attempts; mean depth/XP are shown too.

**How to submit**

1. Train and iterate on the simulator (`dait play-llm` / `dait play-expert --backend sim`).
2. Download the official prebuilt **DevilutionX + DAPI** binary for Linux or Windows from the
   [`engine-v1-dapi`](https://github.com/RothNath/Diablo1Bench/releases/tag/engine-v1-dapi) release
   (see [`docs/DEVILUTIONX_SETUP.md`](docs/DEVILUTIONX_SETUP.md)) and run through `dait proxy` /
   `dait play-llm` / `dait play-expert` with `--engine-binary`, `--diabdat-mpq`, and
   `--config-ini docker/official_diablo.ini`, using a **fresh ledger** (one agent + class).
3. After finishing the required attempts (3 for Track A LLM, 5 for Track B Expert), package them:
   ```bash
   dait submission package --ledger dait_ledger.sqlite --class rogue \
     --agent-id my-agent --model "model-name" [--team my-team] [--code-url URL]
   ```
   `--model` is required for LLM-track agents; `--team` is optional (lowercase slug, defaults to `anonymous`).
4. Check locally first with `dait submission validate <folder> --layout-root submissions`.
5. Open a pull request (fork PRs welcome) adding only the generated `submissions/v1/<date>/<team>__<agent>__<id>/`
   folder. **GitHub Actions automatically validates versions, hashes, receipts, and telemetry, posts your
   score in a PR comment, auto-merges on pass, and republishes the [Live Leaderboard](https://rothnath.github.io/Diablo1Bench/)** (~1 minute).

Full details: [`docs/SUBMISSIONS.md`](docs/SUBMISSIONS.md).

## Per-Run Artifacts (`runs/<run_id>/`)

| Artifact | Purpose |
| --- | --- |
| `telemetry.jsonl` | Per-tick `DecayEvent` stream capturing durability, potion epsilon, Identify poisoning, shrines, mutations, kills, violations, and terminal metadata. |
| `death_snapshot.json` | Captured on `DEATH` from rolling pre-sanitized `last_alive_frame` (`< 15 KB`, SHA-256 sealed in ledger); preserves pre-drop equipped gear, 10×4 inventory, 8-slot belt, hold item, gold, spells, resists, MaxHP drain, and unidentified item affixes. |
| `death_clip.webm` / `death_clip.mp4` | Optional final `30s + 3s` post-death video captured in `/dev/shm` (`-segment_time 10 -segment_wrap 5`, `640x480` @ `20 FPS`) when `--capture-display` is enabled; SHA-256 sealed in ledger on `DEATH` and playable in the leaderboard & autopsy viewers. |
| `autopsy.json` / `autopsy.md` / `autopsy.html` | Quantitative Credit Assignment & Strategic Drift report with embedded SVG decay curves, Morgue Snapshot, and Death Clip Replay. |
| `replay.dait.gz` | Gzip-compressed raw + sanitized frame/command recording verifiable against `IronmanEnforcer` and `LedgerStore`, inspectable in ASCII or interactive HTML5. |
| `attestation.json` | Rule #11 SHA-256 attestation record for DevilutionX binary, `DIABDAT.MPQ`, and `official_diablo.ini`. |
| `timing_profile.json` | Engine wait, proxy sanitization, and agent socket think-time latency percentiles (p50/p95/p99). |

---

## Standalone Example Competitor Bot (`examples/ironman_bot/`)

To stress-test the evaluator end-to-end against both the simulator and live headless DevilutionX + DAPI without coupling agent logic into the benchmark harness, [`examples/ironman_bot/`](examples/ironman_bot/README.md) provides a standalone Track B heuristic Ironman agent that communicates strictly over TCP via `dait.sdk` (zero internal imports of `dait.rules`, `dait.telemetry`, `dait.ledger`, `dait.replay`, or `dait.proxy`, verified continuously by [`tests/test_example_bot_isolation.py`](tests/test_example_bot_isolation.py)). It includes Fog-of-War mapping with L16 lever discovery, doorway ambush/kiting tactics, equip-swap cooldowns, a 180-tick anti-stall watchdog, and class-aware healing sustain (`Book of Healing`, `Staff of Healing` with cast-interruption guard, and `Scroll of Healing` combat/belt fallback):

```bash
# Run the standalone Example Ironman Bot via Track B CLI on the simulator
dait play-expert --backend sim --class rogue --seed 101 --bot examples.ironman_bot.run_bot:run_bot_async
```

---

## TODO / Roadmap

- [x] **Protocol v1 Launch & Automated Leaderboard:** Pinned retail `DIABDAT.MPQ`, `official_diablo.ini`, and prebuilt Linux/Windows `engine-v1-dapi` hashes in `src/dait/submission/protocols/v1.json`, set `status` to `final`, enabled GitHub Actions PR auto-validation/auto-merge + dual-track GitHub Pages leaderboard, and published the first verified Track B Warrior baseline.
- [x] **Simulator Realism & Speed Upgrade + Test Cleanup:** Single-mode realistic simulator (~35–70× real-time/worker) with 16-room procedural floors, Jarulf Ch. 3/5 loot & monster AI, ray-blocked projectiles, traps/barrels/shrines, and a clean 93-test `pytest` suite.
- [x] **Track A Ergonomics & Chess-Clock Enforcement (`v0.2.0`–`v0.3.0`):** Per-track attempt counts (`3` LLM / `5` Expert), interruptible primitive `batch` action queuing (aborts on damage/new monster/floor change), and a Track A chess-clock think bank (`2 hr` base + `1 hr/new floor`, `5 min` stall watchdog).
- [x] **Official Enforcer Nightmare Gate-Reopen (`v0.4.0`):** Added state-hash-verified Nightmare remake pass-through (`NIGHTMARE_GATE_REOPEN_TOWN`, zero town services) when Nightmare Diablo is slain below `clvl 30`, matching the simulator and documented in `docs/WHITEPAPER.md`.
- [x] **First Verified Track A (Direct LLM) Baseline:** Published the 3-attempt live DevilutionX + DAPI Track A baseline submission (`gemini-4-hydrogen` medium, Warrior — Best L2, 4,627 XP) using `batch` actions and the `v0.4.0` chess clock.
- [ ] **Reference Track A Direct API Runner & Multi-Model Suite:** Lightweight zero-heuristic API runner (sliding window + LLM scratchpad + `batch`) to benchmark frontier LLMs head-to-head on Track A.
- [ ] **DAPI Audio Feedback Support (future protocol):** Adopt per-frame `(sfx_id, volume, pan)` cues once available in upstream DevilutionX + DAPI.
- [ ] **Vision-Only / Pixel-Input Mode:** Optional screen-frame observation track alongside structured sanitized DAPI observations.
- [ ] **Real-Time / Latency-Bounded Track A Mode (long-term):** Protocol v1 uses synchronous lockstep stepping with a bounded chess clock so Track A remains accessible beyond hyperscale low-latency deployments; revisit fixed tick-commitment or true wall-clock real-time play as AI inference speed improves.
- [ ] **Post–Triple-Crown Hell-to-50 Loop (future extension):** If bots crack the Triple Crown quickly, allow continuing to loop Hell difficulty up to `clvl 50` (with tick-count or similar efficiency scoring as a tiebreaker/endgame metric).
- [ ] **Protocol v2 (Maintainer-Run Evaluation):** Automated server-side evaluation on submitted agents if the benchmark gains traction.

---

## Acknowledgements

Diablo1Bench stands on the shoulders of decades of open-source engineering and community reverse-engineering. In particular, we gratefully acknowledge:

- **[NiteKat](https://github.com/NiteKat)** — creator of **DAPI** (the Diablo API Protobuf interface for DevilutionX, [`NiteKat/devilutionX`](https://github.com/NiteKat/devilutionX) / [`diasurgical/devilutionX#7983`](https://github.com/diasurgical/devilutionX/pull/7983)). Diablo1Bench's wire protocol, proxy architecture, and live-engine evaluation harness are built directly on NiteKat's DAPI server and `.proto` schemas; this benchmark would not exist without that work.
- **[Diasurgical & the DevilutionX contributors](https://github.com/diasurgical/devilutionX)** — for reverse-engineering, preserving, and maintaining the open-source *Diablo 1* engine.
- **[rouming / `DevilutionX-AI`](https://github.com/rouming/DevilutionX-AI)** — pioneering Gymnasium-based RL training harness and hybrid Ironman agent on headless DevilutionX.
- **[sixcy / `devilutionX-ironman`](https://github.com/sixcy/devilutionX-ironman)** — DevilutionX Ironman mod formalizing and enforcing *Diablo 1* Ironman rules in-engine.
- **Pedro Faria ("Jarulf")** — author of *Jarulf's Guide to Diablo and Hellfire*, whose exhaustive documentation of *Diablo 1* combat, drop tables, monster AI, and item mechanics underpins the training simulator.
- **The entire *Diablo 1* Ironman community** — a huge thank-you to all the players, runners, theorycrafters, streamers, and veterans who invented, refined, documented, and kept the classic Ironman challenge alive for decades across forums, Discords, and communities (including the [Realms Beyond Variant Ironman](https://www.realmsbeyond.net/diablo/vironman.html) ruleset, everyone sharing strategies and runs, and **[Xavier (`xavier_sb` / `@diablo_sb`)](https://www.youtube.com/@diablo_sb/videos)** and **[baba_nim](https://www.twitch.tv/videos/2964649853)** for human Solo Multiplayer Ironman Rogue and Warrior Triple Crown clears/insights). This benchmark exists because of the challenge and culture you built.
- **Blizzard North / Blizzard Entertainment** — creators of *Diablo* (1996). Diablo1Bench distributes zero copyrighted game assets; users must supply their own legally obtained `DIABDAT.MPQ`.

