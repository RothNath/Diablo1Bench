# Diablo 1 Ironman as an AI Benchmark
### Long-Horizon Credit Assignment, Irreversible State-Space Decay, and Real-Time Tactical Control Under Extreme Scarcity

**Project:** Diablo1Bench (CLI / SDK package: `dait`)  
**Engine Foundation:** DevilutionX + DAPI Protocol & Calibrated High-Throughput Simulator  

---

## Abstract

Most widely used AI benchmarks suffer from at least one of three structural limitations: **dataset contamination** (static problems memorized during pretraining), **short-horizon feedback** (errors manifest within seconds or a single turn), or **reversible state spaces** (agents can grind, heal, reload, or recover from poor macro-decisions). We propose **Diablo 1 Solo Ironman**—operationalized through **Diablo1Bench**—as a uniquely demanding, uncontaminable, human-calibrated benchmark for autonomous AI agents.

Under the classic *Diablo 1* Solo Ironman ruleset, an agent starts at Level 1 and must descend through **48 procedural dungeon floors** (Normal L1–L16, Nightmare D17–D32, Hell D33–D48) in real-time Multiplayer mode (`20 FPS`, no pausing) with **permadeath**, **zero backtracking**, and **zero mid-difficulty town trips**. Without access to town vendors, blacksmith repairs, or Deckard Cain's identification service during each 16-floor descent, every hit point, potion, scroll of Identify, and point of equipment durability becomes a finite, non-renewable resource. Across nearly three decades of play, only a tiny handful of humans have ever completed a full three-difficulty Solo Ironman run—and **only a small handful of completions are publicly verifiable on video**, even with humans able to pause, sleep, and resume across multi-day sessions. This makes *Diablo 1* Ironman a rare benchmark anchor: **provably possible, yet sitting at the absolute extreme of human capability**.

We detail the seven core AI capabilities stress-tested by this domain, describe the **Diablo1Bench** dual-backend architecture (pairing a `~35–70×` real-time calibrated simulator with tamper-evident live DevilutionX ground truth and automated Protocol v1 CI validation), and report empirical baselines across both tracks. On the realistic simulator (`60` runs, `20` per class), a strictly isolated, domain-engineered Track B heuristic agent (`examples/ironman_bot/`) achieves a median depth of only **D2.0–D3.0** and a maximum depth of **D5–D7** out of **D48**. On live **DevilutionX + DAPI** under Protocol v1, both the Track B Warrior baseline (`5` runs: **Best L2**, mean **1.80**, `34,266` total XP) and the first Track A Direct LLM Warrior baseline (`gemini-4-hydrogen` medium, `3` runs: **Best L2**, mean **1.33**, `4,627` total XP) stall or perish by **Cathedral Level 2**, leaving over 40 floors of unsolved headroom for LLM agents, hierarchical reinforcement learning, and world-model planners.

---

## 1. Introduction: The Missing Quadrant in Game AI Benchmarks

Games have historically served as the clearest yardsticks for artificial intelligence—from Deep Blue and AlphaGo to OpenAI Five, AlphaStar, and NetHack Learning Environment (NLE). Yet as frontier LLMs and RL agents rapidly saturate static evaluations and short-horizon environments, a notable gap remains in the benchmark landscape:

1. **Real-Time Micro Benchmarks (e.g., Atari/ALE, StarCraft II):** Test millisecond reaction, spatial positioning, and build-order optimization, but episodes are typically bounded to 5–30 minutes and lack multi-hour, non-renewable attrition across randomized dungeon campaigns.
2. **Long-Horizon Roguelike Benchmarks (e.g., NetHack / NLE):** Excel at procedural partial observability, deep item semantics, and permadeath, but are strictly **turn-based**—removing real-time projectile dodging, animation frame recovery, and latency-bounded decision making.
3. **Open-Ended Survival / RPG Benchmarks (e.g., Crafter, MineRL, Pokémon Red):** Test exploration and sub-goal decomposition, but allow grinding, resource regeneration, or reversible failure states that dampen the penalty of early strategic mistakes.

**Diablo 1 Ironman occupies the intersection of all three:** it is a **real-time (`20 FPS`), partially observable, procedurally generated, permadeath survival POMDP** governed by **irreversible state-space decay**.

Crucially, *Diablo 1* Ironman is **proven possible at the extreme edge of human ability**. It is not an artificially constructed puzzle or an impossible gauntlet; it is a beloved community challenge attempted by thousands of dedicated players since 1997 (codified by the [Realms Beyond Variant Ironman](https://www.realmsbeyond.net/diablo/vironman.html) ruleset). Yet only a handful of humans have ever conquered the full 48-floor descent—and **only a small handful of full clears are publicly verifiable on video**. Even among elite human players, class asymmetry is stark: **Xavier (`xavier_sb` / `@diablo_sb`)** documented a full 15-part Normal→Nightmare→Hell Solo Multiplayer **Rogue** clear (recorded with [DiabloPatch](https://diablopat.ch/), finishing Nightmare at `clvl 29` and requiring a level bump to `clvl 30` to enter Hell), whereas **Warrior** runs remain heavily To-Hit/RNG-gated (with near-triple-crown runs such as `baba_nim`'s), and **Sorcerer** has not even been proven to reach the Normal Hell *area* (`L13–L16`) under Solo Multiplayer Ironman rules. Moreover, **DevilutionX** removes several vanilla 1.09 movement/AI quirks that classic Ironman runners rely on (south-walking, horizontal-walking, easier 4-tiling, and parking Diablo to clear the fourth cage), making DevilutionX Multiplayer Ironman strictly harder and cleaner than 1.09. Even elite human runs rely on the ability to pause, step away, sleep, and return with restored focus across multi-day sessions. By contrast, an autonomous AI agent evaluated in **Diablo1Bench** must sustain zero-error tactical discipline and long-horizon strategic coherence without human rest, making the human existence proof a uniquely compelling north star for general-purpose AI.

---

## 2. The Ironman Ruleset: Why Zero Town Trips Transform the Problem

In standard *Diablo 1*, returning to Tristram via Town Portal resets the player's economy: players can buy unlimited potions from Pepin and Adria, repair damaged gear at Griswold, identify every magic item at Cain, and farm gold safely.

The **Diablo1Bench 11-Rule Ironman Specification** ([RULESET.md](RULESET.md)) closely tracks the community Multiplayer Ironman ruleset (with optional full-clears so agents can weigh risk vs. reward, and an explicit state-hash-verified **Nightmare Gate-Reopen** rule so an agent that slays Nightmare Diablo below `clvl 30` can remake Nightmare with zero town services to reach `clvl 30` without external trainers):

- **Fresh Start (Rule #1):** Level 1, 0 XP, `<= 500` gold, empty stash, standard Warrior, Rogue, or Sorcerer.
- **Three Discrete Town Windows Only (Rules #2 & #5):** Town services are permitted exclusively *before* Normal (`PRE_NORMAL_TOWN`), *after* slaying Normal Diablo (`POST_NORMAL_TOWN`), and *after* slaying Nightmare Diablo (`POST_NIGHTMARE_TOWN`). Town Portals and Warp are blocked mid-descent; returning to town mid-difficulty is an immediate disqualification.
- **Monotonic Descent, Nightmare Gate-Reopen & Permadeath (Rules #3, #4, #6):** No ascending stairs, no backtracking, no town shortcut warps (except during a state-hash-verified Nightmare Gate-Reopen pass-through with zero town services if Nightmare Diablo is slain below `clvl 30`), and instant, irreversible run termination upon death (`PM_DEATH` or `HP <= 0`).
- **Blind Identification & Strict Fog-of-War (Rule #8):** Agents receive only tiles within DevilutionX's exact `isOnScreen` visibility diamond, and all hidden affixes, cursed flags, and item names of unidentified items (`_iIdentified == 0`) are cryptographically scrubbed from the agent's observation stream.
- **Real-Time Multiplayer Mode (Rule #10):** Executed in Multiplayer mode (`gameMode == 1`, `pauseMode == 0`), where monsters have authentic Multiplayer HP/scaling (2× Single Player HP, OP single-player quests removed), the game cannot be paused to think indefinitely, and death drops equipment on the floor.

```mermaid
flowchart LR
    T0["PRE_NORMAL_TOWN\n(Lvl 1, <=500g)"] --> N["NORMAL DESCENT\n(Floors D1-D16\nZero Town Trips)"]
    N -->|"Diablo L16 Slain\n+ clvl >= 20"| T1["POST_NORMAL_TOWN\n(1 Locked Session)"]
    T1 --> NM["NIGHTMARE DESCENT\n(Floors D17-D32\nZero Town Trips)"]
    NM -->|"Diablo L16 Slain\n+ clvl < 30"| NGR["NIGHTMARE GATE-REOPEN\n(Zero Town Services\nRemake to clvl 30)"]
    NGR --> NM
    NM -->|"Diablo L16 Slain\n+ clvl >= 30"| T2["POST_NIGHTMARE_TOWN\n(1 Locked Session)"]
    T2 --> H["HELL DESCENT\n(Floors D33-D48\nZero Town Trips)"]
    H -->|"Diablo L16 Slain"| V["VICTORY\n(Depth 48)"]
    N -.->|"HP <= 0"| D["PERMADEATH\n(Morgue Snapshot + Autopsy)"]
    NM -.->|"HP <= 0"| D
    H -.->|"HP <= 0"| D
```

Removing Town converts *Diablo 1* from a forgiving loot-grinder into a **finite-budget control problem**. Just as differential privacy tracks a finite privacy budget $\epsilon$ across queries, an Ironman agent manages a finite **survival $\epsilon$-budget** across 16 consecutive floors: every healing potion drank, every Identify scroll spent, and every point of weapon durability lost permanently narrows the reachable state space for the rest of the difficulty.

---

## 3. Seven Core AI Capabilities Stress-Tested

### 3.1 Extreme Long-Horizon Credit Assignment ("The 15-Hour Echo")
A single 16-floor difficulty spans roughly **50,000 to 250,000 simulation ticks** (`20 FPS`), and a full 48-floor run spans hours of continuous real-time control. Mistakes rarely kill an agent immediately; instead, they echo floors later:
- Tanking skeletons in an open room on L2–L3 and burning 4 Healing Potions leaves the agent dry on L14 against *Blood Knights*.
- Spending level-up stat points poorly (e.g., dumping into Vitality instead of meeting Strength/Dexterity/Magic thresholds for armor, bows, or spellbooks) locks the agent out of critical mid-game drops.
- Trading melee hits with *Black Death* zombies in the Cathedral permanently reduces `_pMaxHP` by `1` per hit—an irreversible debuff that compounds into fatal burst damage ten floors later.

Standard RL discount factors ($\gamma \in [0.99, 0.999]$) decay to near-zero long before the causal consequence arrives, while naive LLM context windows struggle to retain and synthesize causal resource budgets across tens of thousands of ticks.

### 3.2 Irreversible State-Space Decay & Durability Economics
Every melee swing, bow shot, and absorbed hit degrades equipped item durability (`InvBody`). Without Griswold available for repairs (save for the Warrior's *Repair* skill, which permanently lowers maximum durability, or rare *Hidden Shrines*), an agent that relies on a single high-DPS weapon without carrying a backup risks shattering it mid-descent. Agents must continuously forecast their **durability exhaustion horizon** against the remaining floors to Diablo and proactively hoard backup weapons, shields, and armor.

### 3.3 2D Spatial Knapsack Under Epistemic Uncertainty
*Diablo 1*'s inventory is not a flat list—it is a strict **`10 × 4` 2D spatial grid**:
- Armor, bows, and staves occupy **`2 × 3`** (`6` cells),
- Shields, helms, and axes occupy **`2 × 2`** (`4` cells),
- Swords and maces occupy **`1 × 3`** (`3` cells),
- Potions, scrolls, rings, and amulets occupy **`1 × 1`** (`1` cell).

An agent with 10 free cells scattered in a checkerboard pattern cannot pick up a `2 × 3` breastplate or `2 × 2` shield without rearranging or sacrificing consumables. Compounding this geometric constraint is **epistemic uncertainty**: magic and unique items drop *unidentified*. Spending a scarce Scroll of Identify on a low-tier drop causes **Identify poisoning** (finding a high-tier weapon on L12 with `0` scrolls left), whereas blindly equipping an unidentified item risks locking into a **cursed affix** (`-AC`, `-To-Hit`, `-All Attributes`). Similarly, interacting with *Goat Shrines*, *Cauldrons*, and *Mysterious Shrines* introduces high-variance permanent trade-offs (e.g., `+5` to one stat at the cost of `-1` to all others, or permanent MaxMana loss).

### 3.4 Real-Time 20 FPS Frame-Level Tactical Micro
Unlike turn-based roguelikes, survival in *Diablo 1* hinges on tight, frame-accurate spatial micro grounded in authentic *Jarulf's Guide* mechanics:
- **Doorway & Corner Choking:** Pulling enemies into a 1-tile doorway caps simultaneous melee attackers from `6–8` down to `1`, cutting incoming DPS and hit-recovery stunlock risk by an order of magnitude.
- **Hit-Recovery Stunlock (`PM_GOTHIT`):** Taking damage exceeding a character's threshold interrupts attacks and spells for class-dependent recovery frames (`6` ticks for Warrior, `7` for Rogue, `8` for Sorcerer—improvable with *Balance/Stability/Harmony* gear). Getting surrounded in an open room creates fatal stunlock loops.
- **Shield Blocking Mechanics:** Blocking (`PM_BLOCK`) only activates while standing or attacking—**never while moving**—and can even block `0%`-resist enemy projectiles (except *Fireball* splash damage). Kiting carelessly into a volley forfeits shield mitigation entirely.
- **Quadratic Bow Range Falloff:** Bow To-Hit is not constant with range; it obeys:
  $$\text{ToHit}_{\text{bow}} = \operatorname{clamp}\!\left(50 + \text{DEX} + \text{pl\_hit} + \text{clvl} + B_{\text{class}} - \left\lfloor\frac{d^2}{2}\right\rfloor - \text{AC}_{\text{mob}},\; 5,\; 95\right)$$
  Forcing ranged agents to balance kiting distance against steep accuracy collapse at long range.
- **Travelling Projectile Evasion:** *Skeleton Archers*, *Succubi* (Blood Stars), and *Advocates* (Fireballs) fire travelling missiles that must be dodged perpendicularly rather than face-tanked.
- **Weapon-Type vs. Monster-Class Modifiers:** Maces deal `+50%` damage to Undead and `-50%` to Animals; Swords deal `+50%` to Animals and `-50%` to Undead. Carrying and swapping situational weapons directly governs survival.

### 3.5 Asymmetric Class Dynamics & Hard Elemental Immunities
The three classes demand fundamentally different policies:
- **Warrior:** High HP, fastest hit recovery (`6` frames), native *Repair* skill, but low mana and melee exposure.
- **Rogue:** High Dexterity, bow To-Hit bonus, balanced stats, but fragile without armor/shield swaps and sensitive to bow range falloff and weapon drops.
- **Sorcerer:** Highest mana pool, `+20` spell To-Hit bonus, *Recharge Staff* skill, and devastating *slvl*-scaled spells (*Firebolt*, *Charged Bolt*, *Holy Bolt*, *Fireball*, *Chain Lightning*), but fragile (`8`-frame hit recovery) and gated by spellbook drops and elemental immunities.

Hard immunities punish one-dimensional strategies: *King Leoric* (L3) is **Immune to Magic** with `75%` Fire/Lightning resist and `100%` Life Steal (vulnerable to Maces and *Holy Bolt*); *Archbishop Lazarus* (L15) and *Diablo* (L16) are **Immune to Fire, Magic, and Stone Curse** with `75%` Lightning resist (Immune in Hell). Agents must plan multi-modal builds floors in advance.

### 3.6 Calibrated Risk Assessment & Boss Gating
Procedural dungeon layouts shift dramatically across acts—from door-rich Cathedral rooms (L1–L4) and Catacombs corridors (L5–L8) to wide-open, doorless Caves (L9–L12) and Hell (L13–L16). Along the descent, agents confront severe difficulty spikes:
- **The Butcher (L2, optional):** `220` HP, `6–12` damage, relentless fast attack cadence—a notorious run-ender for under-geared characters who blindly open his blood-stained chamber.
- **King Leoric (L3):** `240` HP surrounded by 8 Skeleton Captains, regenerating via `100%` Life Steal while raising fallen skeletons.
- **Unique Packs:** `2×` HP Unique bosses (`mlvl + 2`) accompanied by `4–6` same-type minions (~70% of spawns).
- **Lazarus + Blackjade & Red Vex (L15) and Diablo (L16):** `1,666`-HP Diablo guarded by *Blood Knights* and *Advocates* behind Unholy Altar levers.

An agent must accurately estimate *whether its current HP, AC, resistances, DPS, and potion reserves can win an engagement*—and know when to skip, kite, or disengage.

### 3.7 Zero-Contamination & Sim-to-Real Generalization
Every run generates fresh dungeon geometry, monster compositions, shrine placements, and drop tables. Memorizing a fixed walkthrough is impossible; agents must generalize tactical and strategic principles across high-variance stochastic seeds.

---

## 4. The Diablo1Bench Architecture

To turn *Diablo 1* Ironman into a rigorous scientific benchmark rather than an ad-hoc bot harness, **Diablo1Bench** implements an **authoritative, process-isolated evaluator proxy** sitting between the game engine and the competing AI agent ([ARCHITECTURE.md](ARCHITECTURE.md)).

```mermaid
flowchart LR
    subgraph Engine["Dual-Backend Engine (engine_net)"]
        E1["Official: Headless DevilutionX + DAPI\n(SHA-256 Attested Binary/MPQ/INI)"]
        E2["Fast Dev: Calibrated InteractiveSim\n(~35-70x real-time / worker)"]
    end

    subgraph Proxy["Diablo1Bench Evaluator Proxy"]
        P1["11-Rule FSM & Item Provenance"]
        P2["FoW Diamond & Unidentified Sealing"]
        P3["Stall Watchdog & Chess-Clock Caps"]
        P4["Decay Telemetry & <15KB Morgue Snapshot"]
    end

    subgraph Agent["Competing AI Agent (agent_net)"]
        A1["Track A (Direct LLM) / Track B (RL/Bot)\n(Strict TCP / HTTP Isolation)"]
    end

    subgraph Audit["Tamper-Evident Audit & Protocol v1 CI"]
        L1["Hash-Chained SQLite Ledger"]
        L2["Causal Autopsy (CAH, Drift, Epsilon)"]
        L3["Replays (.dait.gz), Clips & Live Board"]
    end

    Engine <-->|"Raw SFML TCP Protobuf"| Proxy
    Proxy <-->|"Sanitized DAPI Wire"| Agent
    Proxy --> Audit
```

### Key Architectural Properties

1. **Dual-Backend Design (Speed + Ground Truth):**
   - **Calibrated Realistic Simulator (`src/dait/simulator/interactive_sim.py`):** Models authentic *Jarulf's Guide* combat/spell/FHR/block/bow-range math, 2D `10 × 4` inventory footprints, Bookshelves, all 7 Shrine effects, travelling enemy projectiles, act-distinct map topologies, and authentic Boss/Unique packs. It runs at **`~35–70×` real-time (`~700–1,400 TPS`) per worker**, enabling rapid RL training, hyperparameter sweeps, and ablation studies without requiring `DIABDAT.MPQ`.
   - **Official Ground Truth (`DevilutionX + DAPI`):** Evaluates agents against the unmodified, real *Diablo 1* engine using official prebuilt Linux/Windows binaries (`engine-v1-dapi`) with Rule #11 SHA-256 attestation of the binary, retail `DIABDAT.MPQ`, and `official_diablo.ini`. Official and Simulator leaderboards are strictly segregated in the ledger.
2. **Leak-Free Sanitization & Anti-Cheat:**
   - Enforces exact `isOnScreen` diamond visibility, strips upstream DAPI information leaks, scrubs unidentified item affixes, tracks item provenance to block duping, and verifies cryptographic cross-difficulty character-state hashes (`CHARACTER_STATE_HASH_MISMATCH`) across Normal $\to$ Nightmare $\to$ Hell.
3. **Automated Protocol v1 Submission & Reproducibility Pipeline ([SUBMISSIONS.md](SUBMISSIONS.md)):**
   - Competitors package consecutive runs from a fresh official ledger (`dait submission package`), verify hashes, receipts, and telemetry locally (`dait submission validate`), and open a pull request. GitHub Actions automatically validates pinned engine/MPQ/INI hashes and ledger chain integrity, auto-merges verified submissions, and republishes the dual-track live leaderboard.
4. **Quantitative Process Metrics Beyond Depth ([TELEMETRY_SPEC.md](TELEMETRY_SPEC.md)):**
   - **Canonical Depth (`1..48`) & XP Tiebreaker:** Primary progression metric.
   - **Credit Assignment Horizon (`CAH`):** Floors elapsed between the primary early structural mistake and eventual terminal death.
   - **Strategic Drift Score:** RMS divergence of the agent's observed resource epsilon from a sustainable 16-floor decay curve.
   - **Durability Efficiency & Potion Epsilon Efficiency:** Quantifies avoidable resource burn (overheal waste, open-room tanking, broken gear).
   - **Irreversible Poisoning Score:** Captures permanent MaxHP/MaxMana mutations, Identify scroll poisoning, and blind cursed equips.
   - **Pre-Drop Morgue Snapshot (`<15 KB`):** Captures the exact pre-death equipment, 2D inventory, belt, spells, and hidden unidentified affixes before Multiplayer death scatters gear on the floor.

---

## 5. Dual-Track Competition Design & Benchmark Governance

Comparing a foundation model reasoning directly from observations against a heavily engineered domain bot is apples-to-oranges—a lesson already demonstrated by the NetHack Challenge (symbolic vs. neural tracks) and ARC-AGI. **Diablo1Bench** therefore separates standings into **two distinct competition tracks** (each independently segregated into `Official DevilutionX` vs. `Simulator` leaderboards):

| Track | Allowed Agent Paradigm | What It Measures |
| :--- | :--- | :--- |
| **Track A: Autonomous LLM Direct-Play** | Foundation models interacting directly with *Diablo 1* through a thin, standardized observation/action interface over `dait.sdk` (no hardcoded combat state machines, boss-readiness formulas, or hand-authored item-scoring heuristics). | Zero-shot and few-shot general intelligence: spatial reasoning, semantic item/shrine judgment, long-horizon resource budgeting, and real-time risk calibration. |
| **Track B: Expert Systems, RL & Hybrids** | Hand-crafted domain bots, reinforcement learning policies, planning/search engines, and hierarchical hybrids (e.g., an LLM macro-planner paired with a fast 20 FPS tactical controller). | Peak achievable Ironman mastery, sim-to-real transfer, and engineering/RL progress toward the human 48-floor ceiling. |

### Making Direct LLM Play Fair Under Real-Time Rules
*Diablo 1* runs at `20 FPS` with no pausing (`Rule #10`), which would normally penalize LLM inference latency. Diablo1Bench solves this natively at the proxy and Track A controller layers ([PATHWAYS.md](PATHWAYS.md)):
- **Reactive Early Interrupts & Interruptible Primitive `batch` Queuing:** Server-controlled `--tick-stride` wakes the agent immediately on HP loss, newly visible monsters, or floor changes. On Track A (`dait play-llm`), the zero-heuristic controller also supports interruptible `batch` queues of up to `10` primitive actions per LLM turn (automatically aborting and returning control on damage, a newly spotted monster, or a floor transition), cutting routine exploration/looting round-trips by `3–5×` without introducing any bot heuristics.
- **Chess-Clock Think Bank & Per-Track Attempt Counts:** Protocol v1 requires **3 consecutive attempts** for Track A (versus **5 consecutive attempts** for Track B) and enforces a progress-scaled **chess-clock think bank**: **`20 min` starting bank + `10 min` per new floor descended**, bounded by a **`5 min` stall watchdog** (requiring XP gain, new Fog-of-War discovery, or floor change) and a `12 hr` outer wall cap—all transparently audited in `timing_profile.json`.

### Benchmark Neutrality & Strict Isolation
To keep `Diablo1Bench` neutral and prevent overfitting to bundled heuristics, the standalone Track B reference baseline in `examples/ironman_bot/` communicates strictly over TCP via the public `dait.sdk` contract—with zero imports of `dait.rules`, `dait.telemetry`, `dait.ledger`, `dait.replay`, or `dait.proxy` (verified continuously by `tests/test_example_bot_isolation.py`). Every external competitor—Track A or Track B—builds against the exact same sanitized wire interface.

---

## 6. Empirical Baselines (Track A & Track B): Sim-to-Real & Unsolved Headroom

To establish transparent floors across both tracks—and verify that *Diablo 1* Ironman is neither trivially solved by hand-crafted heuristics nor by frontier reasoning models—we evaluated both the standalone Track B reference bot (`examples/ironman_bot/`) and a live Track A Direct LLM agent.

### 6.1 Simulator Sweep (Track B, 60 Episodes)
The standalone Track B bot ([`examples/ironman_bot/`](../examples/ironman_bot/README.md)) encodes substantial domain engineering: Fog-of-War exploration with L16 lever discovery, doorway ambush/choking and ranged kiting, class-aware healing sustain (`Book`/`Staff`/`Scroll of Healing`), Butcher readiness gating, and 2D `10 × 4` grid-aware loot pickup and Identify prioritization. Across **60 full episodes** (`20` runs per class, seeds `100..119`) on the calibrated realistic simulator (**`0/60` stalls**):

| Class | Runs | Median Depth | Mean Depth | Max Depth (clvl) | Reached L2+ | Reached Catacombs (D5+) | Reached Caves (D9+) | Reached Hell (D13+) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Warrior** | 20 | **D2.0** | 2.35 | D5 (`clvl 8`) | 20 / 20 (100%) | 1 / 20 (5%) | 0 / 20 (0%) | 0 / 20 (0%) |
| **Rogue** | 20 | **D2.0** | 2.90 | D7 (`clvl 12`) | 19 / 20 (95%) | 4 / 20 (20%) | 0 / 20 (0%) | 0 / 20 (0%) |
| **Sorcerer** | 20 | **D3.0** | 3.55 | D6 (`clvl 10`) | 20 / 20 (100%) | 6 / 20 (30%) | 0 / 20 (0%) | 0 / 20 (0%) |
| **Overall** | **60** | **D2.0** | **2.93** | **D7 (`clvl 12`)** | **59 / 60 (98%)** | **11 / 60 (18%)** | **0 / 60 (0%)** | **0 / 60 (0%)** |

### 6.2 Live DevilutionX Ground-Truth Baselines (Protocol v1, `trust=pinned`)
Both inaugural Protocol v1 submissions were executed on unmodified live **DevilutionX + DAPI** with retail `DIABDAT.MPQ`, `docker/official_diablo.ini`, and automated CI validation:

| Track | Agent / Model | Class | Attempts | Best Depth | Mean Depth | Total XP | Outcome Breakdown |
| :--- | :--- | :---: | :---: | :---: | :---: | ---: | :--- |
| **Track B (Expert)** | `ironman-bot` (`v0.1.0`) | Warrior | 5 | **L2 / 48** | 1.80 | 34,266 | `4×` L2 `DEATH`, `1×` L1 `DEATH` |
| **Track A (Direct LLM)** | `gemini-4-hydrogen (medium)` (`v0.4.0`) | Warrior | 3 | **L2 / 48** | 1.33 | 4,627 | `1×` L1 `STALLED` (931 XP), `1×` L1 `TIMEOUT` (932 XP), `1×` L2 `DEATH` (2,764 XP, *The Butcher*) |

### What the Baselines Reveal
1. **Massive Unsolved Headroom:** Even a clean, stall-free heuristic bot reaches at most **D7/48** on the simulator and **L2/48** on live DevilutionX; the inaugural Direct LLM baseline also peaks at **L2/48**. Zero runs across either track reach the Caves (D9+), Hell (D13+), Normal Diablo (D16), Nightmare (D17–D32), or Hell Diablo (D48).
2. **A Real Sim-to-Real Gap:** The same Track B Warrior bot drops from **2.35** mean depth (`D5` max) on the simulator to **1.80** mean depth (`L2` max) on live DevilutionX, reflecting subtle live-engine pathfinding, door/corner collision, and combat-timing nuances.
3. **Distinct Failure Modes Across Paradigms:**
   - **Track B (Heuristics):** Fails to early spike encounters (*The Butcher*, *King Leoric*, Unique packs), 2D inventory/Identify bottlenecks, and tactical rigidity around bow falloff, missile dodging, and standing-to-block timing.
   - **Track A (Direct LLM):** Exhibits strong ad-hoc tactical reasoning (e.g., pulling monsters into 1-tile doorway chokes and retreating from archer crossfire), yet struggles with **temporal pacing** under the 20-minute L1 chess clock and 5-minute stall watchdog (2 of 3 attempts), and suffered a fatal **spatial trap** on L2—fleeing a 16-monster pack straight through an uninspected door into *The Butcher*'s chamber, where `PM_GOTHIT` stun-lock prevented escape.

---

## 7. Comparison with Existing Game AI Benchmarks

| Benchmark | Real-Time Micro | Permadeath & Irreversible Decay | Episode Horizon | 2D Grid / Epistemic Gear | Dual Sim + Real Engine | Current AI Saturation |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **Atari / ALE** | Yes | No | Short (mins) | No | No | Saturated (superhuman) |
| **StarCraft II (SC2LE)** | Yes | No | Medium (15–30m) | No | No | Near-saturated (Grandmaster) |
| **Crafter** | Step-based | Soft | Short–Medium | No | No | Approaching human |
| **MineRL / MineDojo** | Yes | Reversible | Medium–Long | Flat slots | No | Active (high progress) |
| **Pokémon Red** | Turn-based | No (grindable) | Very Long | Flat list | No | Active (LLM/RL demos) |
| **NetHack (NLE)** | **No (turn-based)** | **Yes** | **Very Long** | Weight/letter | No | Unsolved (far below human) |
| **Diablo1Bench (Diablo 1 Ironman)** | **Yes (20 FPS)** | **Yes (48 floors, zero town)** | **Very Long (hours)** | **Yes (`10×4` + blind ID)** | **Yes (35–70× sim + DevilutionX)** | **Unsolved (L2 live / D7 sim)** |

*Diablo 1* Ironman complements **NetHack (NLE)** directly: while NLE tests deep encyclopedic semantics and turn-based roguelike survival, **Diablo1Bench** brings irreversible roguelike scarcity into a **real-time, frame-accurate, 2D-spatial action engine** with built-in causal autopsy telemetry and a fast calibrated simulator for iteration.

---

## 8. Open Research Directions

1. **Direct LLM Play & Memory Architectures (Track A):**  
   Testing how frontier LLMs manage multi-hour survival with only a thin action/observation adapter—exploring episodic scratchpads, spatial map summarization, and self-updating resource budgets without hand-coded tactical heuristics.
2. **Hierarchical LLM + Low-Latency Tactical Hybrids (Track B):**  
   Pairing a System 2 LLM macro-planner (evaluating Identify scroll economy, boss skips, and elemental build pivots) with a fast System 1 RL or heuristic micro-controller for `20 FPS` combat.
3. **Risk-Sensitive & Constrained Reinforcement Learning:**  
   Standard expected-return maximization encourages high-variance gambles that are fatal under permadeath. Ironman directly motivates **CVaR optimization**, **safe RL with resource-budget constraints**, and **survival-probability critics** trained against `telemetry.jsonl` decay curves.
4. **Long-Horizon World Models & Counterfactual Credit Assignment:**  
   Diablo1Bench's `CAH` (Credit Assignment Horizon) and `DecayEvent` stream provide structured supervision for studying how agents can learn to attribute an L14 stunlock death back to an L3 potion overspend or L4 *Black Death* hit.
5. **Zero-Shot Sim-to-Real Transfer:**  
   Training policies at `~35–70×` real-time in `InteractiveSim` and evaluating them without fine-tuning on live **DevilutionX + DAPI** tests whether learned representations transfer across subtle physics, pathfinding, and timing discrepancies.

---

## 9. Conclusion

As AI systems outgrow static benchmarks and short-horizon games, evaluation must move toward environments where **mistakes compound irreversibly**, **information is genuinely hidden**, **resources cannot be regenerated**, and **real-time execution must align with multi-hour strategy**. *Diablo 1* Solo Ironman—provably possible at the extreme edge of human ability (with only a small handful of publicly verifiable full clears on video, even when humans can pause and sleep between sessions), yet holding both our inaugural Direct LLM baseline and a domain-engineered heuristic bot to **L2/48** on live DevilutionX (**D2–D3** median on the simulator)—offers exactly that challenge. Through **Diablo1Bench**, researchers can iterate rapidly on a calibrated `~35–70×` real-time simulator, audit causal failure modes with pre-death Morgue Snapshots and decay telemetry, and validate breakthroughs against the authentic DevilutionX engine under tamper-evident Protocol v1 rules.

---

## Acknowledgements

This project builds directly on **NiteKat's** Diablo API (**DAPI**) for DevilutionX ([`NiteKat/devilutionX`](https://github.com/NiteKat/devilutionX), `diasurgical/devilutionX` PR `#7983`), which provides the Protobuf TCP interface and schemas that Diablo1Bench wraps. We also gratefully acknowledge prior *Diablo 1* Ironman harness and mod work — notably **[rouming's `DevilutionX-AI`](https://github.com/rouming/DevilutionX-AI)** (headless DevilutionX Gymnasium RL harness and hybrid Ironman agent) and **[sixcy's `devilutionX-ironman`](https://github.com/sixcy/devilutionX-ironman)** (in-engine Ironman rule enforcement) — the **Diasurgical / DevilutionX** maintainers, **Pedro Faria ("Jarulf")** for *Jarulf's Guide to Diablo and Hellfire*, **Blizzard North** for creating *Diablo* (1996), and above all **the entire *Diablo 1* Ironman community** — all the players, runners, theorycrafters, streamers, and veterans who invented, refined, documented, and kept the classic Ironman challenge alive for decades across forums, Discords, and communities (including the Realms Beyond Variant Ironman ruleset, everyone sharing strategies and runs, and **Xavier (`xavier_sb` / `@diablo_sb`)** for sharing primary-source Solo Multiplayer Ironman insights and permission to cite his Rogue clear).

---

## References & Internal Specifications

- **Diablo1Bench 11-Rule Ironman Specification:** [docs/RULESET.md](RULESET.md)
- **Diablo1Bench System Architecture:** [docs/ARCHITECTURE.md](ARCHITECTURE.md)
- **Dual-Track Competition Pathways (Track A & Track B):** [docs/PATHWAYS.md](PATHWAYS.md)
- **Protocol v1 Submission & CI Validation Guide:** [docs/SUBMISSIONS.md](SUBMISSIONS.md)
- **State-Space Decay Telemetry & Causal Autopsy Specification:** [docs/TELEMETRY_SPEC.md](TELEMETRY_SPEC.md)
- **DevilutionX + DAPI Setup Guide:** [docs/DEVILUTIONX_SETUP.md](DEVILUTIONX_SETUP.md)
- **Community Ironman Ruleset:** Realms Beyond *Diablo 1* Variant Ironman (`https://www.realmsbeyond.net/diablo/vironman.html`).
- **Human Solo MP Ironman Reference:** Xavier (`xavier_sb` / `@diablo_sb`), 15-part Rogue Normal→Nightmare→Hell Solo Multiplayer Ironman VOD archive (`https://www.youtube.com/@diablo_sb/videos`; recorded with DiabloPatch, `https://diablopat.ch/`).
- **Jarulf's Guide to Diablo and Hellfire (v1.62):** Canonical reference for *Diablo 1* combat, To-Hit, FHR, blocking, spell scaling, and monster tables.
- **DevilutionX DAPI Protocol:** `NiteKat/devilutionX` PR `#7983` (Protobuf TCP interface for headless *Diablo 1* execution).
- **Related Benchmarks:** Küttler et al. (2020), *The NetHack Learning Environment*; Hafner (2021), *Benchmarking the Spectrum of Agent Capabilities (Crafter)*; Vinyals et al. (2017), *StarCraft II: A New Challenge for Reinforcement Learning*; Fan et al. (2022), *MineDojo*.
