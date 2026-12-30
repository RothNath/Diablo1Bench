# Diablo 1 Ironman as an AI Benchmark
### Long-Horizon Credit Assignment, Irreversible State-Space Decay, and Real-Time Tactical Control Under Extreme Scarcity

**Project:** Diablo1Bench (Command-Line Interface [CLI] / Software Development Kit [SDK] package: `dait`)  
**Engine Foundation:** DevilutionX + Diablo API (DAPI) Protocol & Calibrated High-Throughput Simulator  

---

## Abstract

Most widely used artificial intelligence (AI) benchmarks suffer from at least one of three structural limitations: **dataset contamination** (static problems memorized during pretraining), **short-horizon feedback** (errors manifest within seconds or a single turn), or **reversible state spaces** (agents can grind, heal, reload, or recover from poor macro-decisions). We propose **Diablo 1 Solo Ironman**—operationalized through **Diablo1Bench**—as a uniquely demanding, uncontaminable, human-calibrated benchmark for autonomous AI agents.

Under the classic *Diablo 1* Solo Ironman ruleset, an agent starts at character level 1 and must descend through **48 procedural dungeon floors** (canonical depth D1–D16 in Normal, D17–D32 in Nightmare, and D33–D48 in Hell; local floors L1–L16 per difficulty) in real-time Multiplayer (MP) mode (`20` frames per second [`FPS`] simulation physics, no in-game pause menu) with **permadeath**, **zero backtracking**, and **zero mid-difficulty town trips**. Without access to town vendors, blacksmith repairs, or Deckard Cain's identification service during each 16-floor descent, every hit point (HP), potion, scroll of Identify, and point of equipment durability becomes a finite, non-renewable resource. Across nearly three decades of play, only a tiny handful of humans have ever completed a full three-difficulty Solo Ironman run—and **only a small handful of completions are publicly verifiable on video**, even with humans able to pause, sleep, and resume across multi-day sessions. This makes *Diablo 1* Ironman a rare benchmark anchor: **provably possible, yet sitting at the absolute extreme of human capability**.

We detail the seven core AI capabilities stress-tested by this domain, describe the **Diablo1Bench** dual-backend architecture (pairing a `~30–40×` real-time calibrated simulator with tamper-evident live DevilutionX ground truth and automated Protocol v1 continuous integration [CI] validation), and report an empirical simulator baseline across all three hero classes. On the current 16-room realistic simulator (`30` runs, `10` per class, Rule #8 sanitized), a strictly isolated, domain-engineered Track B heuristic agent (`examples/ironman_bot/`) achieves an overall median depth of only **D2.0** (mean **2.53**) and a maximum depth of **D6** (character level `clvl 11`) out of **D48**, with zero runs reaching the Caves (`D9+`) or beyond—leaving over 40 floors of unsolved headroom for Large Language Model (LLM) agents, hierarchical reinforcement learning (RL), and world-model planners. Live official DevilutionX standings across Track A (Direct LLM) and Track B (Expert Systems / RL) are published continuously at `https://rothnath.github.io/Diablo1Bench/`.

---

## 1. Introduction: The Missing Quadrant in Game AI Benchmarks

Games have historically served as the clearest yardsticks for artificial intelligence—from Deep Blue and AlphaGo to OpenAI Five, AlphaStar, and the NetHack Learning Environment (NLE). Yet as frontier LLMs and RL agents rapidly saturate static evaluations and short-horizon environments, a notable gap remains in the benchmark landscape:

1. **Real-Time Micro Benchmarks (e.g., Atari / Arcade Learning Environment [ALE], StarCraft II):** Test millisecond reaction, spatial positioning, and build-order optimization, but episodes are typically bounded to 5–30 minutes and lack multi-hour, non-renewable attrition across randomized dungeon campaigns.
2. **Long-Horizon Roguelike Benchmarks (e.g., NetHack / NLE):** Excel at procedural partial observability, deep item semantics, and permadeath, but are strictly **turn-based**—removing continuous projectile motion, animation hit-recovery frames, simultaneous multi-actor combat, and real-time spatial positioning.
3. **Open-Ended Survival / Role-Playing Game (RPG) Benchmarks (e.g., Crafter, MineRL, Pokémon Red):** Test exploration and sub-goal decomposition, but allow grinding, resource regeneration, or reversible failure states that dampen the penalty of early strategic mistakes.

**Diablo 1 Ironman occupies the intersection of all three:** it is a **real-time-physics (`20 FPS`), partially observable, procedurally generated, permadeath survival Partially Observable Markov Decision Process (POMDP)** governed by **irreversible state-space decay**. (In Protocol v1, Track A evaluates LLMs under synchronous lockstep stepping with a bounded chess clock rather than wall-clock `20 FPS` pressure—a deliberate accessibility tradeoff discussed in Section 5.)

Crucially, *Diablo 1* Ironman is **proven possible at the extreme edge of human ability**. It is not an artificially constructed puzzle or an impossible gauntlet; it is a beloved community challenge attempted by thousands of dedicated players since 1997 (codified by the [Realms Beyond Variant Ironman](https://www.realmsbeyond.net/diablo/vironman.html) ruleset). Yet only a handful of humans have ever conquered the full 48-floor descent—and **only a small handful of full clears are publicly verifiable on video**. Even among elite human players, class asymmetry is stark: **Xavier (`xavier_sb` / `@diablo_sb`)** documented a full 15-part Normal→Nightmare→Hell Solo Multiplayer **Rogue** clear (recorded with [DiabloPatch](https://diablopat.ch/), finishing Nightmare at `clvl 29` and requiring a level bump to `clvl 30` to enter Hell), whereas **Warrior** runs remain heavily To-Hit and random-number-generator (RNG)-gated—though **`baba_nim`** achieved a solo **Warrior** Triple Crown on Twitch ([VOD](https://www.twitch.tv/videos/2964649853)), and **Sorcerer** has not even been proven to reach the Normal Hell *area* (`L13–L16`) under Solo Multiplayer Ironman rules. Moreover, **DevilutionX** removes several vanilla 1.09 movement/AI quirks that classic Ironman runners rely on (south-walking, horizontal-walking, easier 4-tiling, and parking Diablo to clear the fourth cage), making DevilutionX Multiplayer Ironman strictly harder and cleaner than 1.09. Even elite human runs rely on the ability to pause, step away, sleep, and return with restored focus across multi-day sessions. By contrast, an autonomous AI agent evaluated in **Diablo1Bench** must sustain zero-error tactical discipline and long-horizon strategic coherence without human rest, making the human existence proof a uniquely compelling north star for general-purpose AI.

---

## 2. The Ironman Ruleset: Why Zero Town Trips Transform the Problem

In standard *Diablo 1*, returning to Tristram via Town Portal resets the player's economy: players can buy unlimited potions from Pepin and Adria, repair damaged gear at Griswold, identify every magic item at Cain, and farm gold safely.

The **Diablo1Bench 11-Rule Ironman Specification** ([RULESET.md](RULESET.md)) closely tracks the community Multiplayer Ironman ruleset (with optional full-clears so agents can weigh risk vs. reward, and an explicit state-hash-verified **Nightmare Gate-Reopen** rule so an agent that slays Nightmare Diablo below `clvl 30` can remake Nightmare with zero town services to reach `clvl 30` without external trainers):

- **Fresh Start (Rule #1):** Level 1, `0` experience points (XP), `<= 500` gold, empty stash, standard Warrior, Rogue, or Sorcerer.
- **Three Discrete Town Windows Only (Rules #2 & #5):** Town services are permitted exclusively *before* Normal (`PRE_NORMAL_TOWN`), *after* slaying Normal Diablo (`POST_NORMAL_TOWN`), and *after* slaying Nightmare Diablo (`POST_NIGHTMARE_TOWN`). Town Portals and Warp are blocked mid-descent; returning to town mid-difficulty is an immediate disqualification.
- **Monotonic Descent, Nightmare Gate-Reopen & Permadeath (Rules #3, #4, #6):** No ascending stairs, no backtracking, no town shortcut warps (except during a state-hash-verified Nightmare Gate-Reopen pass-through with zero town services if Nightmare Diablo is slain below `clvl 30`), and instant, irreversible run termination upon death (`PM_DEATH` or `HP <= 0`).
- **Blind Identification & Strict Fog-of-War (Rule #8):** Agents receive only tiles within DevilutionX's exact `isOnScreen` visibility diamond, and all hidden affixes, cursed flags, and item names of unidentified items (`_iIdentified == 0`) are deterministically stripped and zeroed from the agent's observation stream.
- **Real-Time Multiplayer Mode (Rule #10):** Executed in Multiplayer mode (`gameMode == 1`, `pauseMode == 0`), where monsters have authentic Multiplayer HP/scaling (2× Single Player HP, overpowered single-player quests removed), the game cannot be paused to think indefinitely, and death drops equipment on the floor.

```mermaid
flowchart LR
    T0["PRE_NORMAL_TOWN\n(Lvl 1, <=500g)"] --> N["NORMAL DESCENT\n(Depth D1-D16 / L1-L16\nZero Town Trips)"]
    N -->|"Diablo L16 Slain\n+ clvl >= 20"| T1["POST_NORMAL_TOWN\n(1 Locked Session)"]
    T1 --> NM["NIGHTMARE DESCENT\n(Depth D17-D32 / L1-L16\nZero Town Trips)"]
    NM -->|"Diablo L16 Slain\n+ clvl < 30"| NGR["NIGHTMARE GATE-REOPEN\n(Zero Town Services\nRemake to clvl 30)"]
    NGR --> NM
    NM -->|"Diablo L16 Slain\n+ clvl >= 30"| T2["POST_NIGHTMARE_TOWN\n(1 Locked Session)"]
    T2 --> H["HELL DESCENT\n(Depth D33-D48 / L1-L16\nZero Town Trips)"]
    H -->|"Diablo L16 Slain"| V["VICTORY\n(Depth D48)"]
    N -.->|"HP <= 0"| D["PERMADEATH\n(Morgue Snapshot + Autopsy)"]
    NM -.->|"HP <= 0"| D
    H -.->|"HP <= 0"| D
```

Removing Town converts *Diablo 1* from a forgiving loot-grinder into a **finite-budget control problem**. Analogous to a finite privacy budget $\epsilon$ tracked across queries, an Ironman agent manages a finite **survival $\epsilon$-budget** across 16 consecutive floors: every healing potion drank, every Identify scroll spent, and every point of weapon durability lost permanently narrows the reachable state space for the rest of the difficulty.

---

## 3. Seven Core AI Capabilities Stress-Tested

### 3.1 Extreme Long-Horizon Credit Assignment ("The 15-Hour Echo")
A single 16-floor difficulty spans roughly **50,000 to 250,000 simulation ticks** (`20 FPS`), and a full 48-floor run spans hours of continuous real-time control. Mistakes rarely kill an agent immediately; instead, they echo floors later:
- Tanking skeletons in an open room on L2–L3 and burning 4 Healing Potions leaves the agent dry on L14 against *Blood Knights*.
- Spending level-up stat points poorly (e.g., dumping into Vitality instead of meeting Strength/Dexterity/Magic thresholds for armor, bows, or spellbooks) locks the agent out of critical mid-game drops.
- Trading melee hits with *Black Death* zombies (L3–L5, spanning the lower Cathedral and upper Catacombs) permanently reduces `_pMaxHP` by `1` per hit—an irreversible debuff that compounds into fatal burst damage ten floors later.

Standard RL discount factors ($\gamma \in [0.99, 0.999]$) decay to near-zero long before the causal consequence arrives, while naive LLM context windows struggle to retain and synthesize causal resource budgets across tens of thousands of ticks.

### 3.2 Irreversible State-Space Decay & Durability Economics
Every melee swing, bow shot, and absorbed hit degrades equipped item durability (`InvBody`). Without Griswold available for repairs (save for the Warrior's *Repair* skill, which permanently lowers maximum durability, or rare *Hidden Shrines*), an agent that relies on a single high damage-per-second (DPS) weapon without carrying a backup risks shattering it mid-descent. Agents must continuously forecast their **durability exhaustion horizon** against the remaining floors to Diablo and proactively hoard backup weapons, shields, and armor.

### 3.3 2D Spatial Knapsack Under Epistemic Uncertainty
*Diablo 1*'s inventory is not a flat list—it is a strict **`10 × 4` 2D spatial grid**:
- Armor, bows, and staves occupy **`2 × 3`** (`6` cells),
- Shields, helms, and axes occupy **`2 × 2`** (`4` cells),
- Swords and maces occupy **`1 × 3`** (`3` cells),
- Potions, scrolls, rings, and amulets occupy **`1 × 1`** (`1` cell).

An agent with 10 free cells scattered in a checkerboard pattern cannot pick up a `2 × 3` breastplate or `2 × 2` shield without rearranging or sacrificing consumables. Compounding this geometric constraint is **epistemic uncertainty**: magic and unique items drop *unidentified*. Spending a scarce Scroll of Identify on a low-tier drop causes **Identify poisoning** (finding a high-tier weapon on L12 with `0` scrolls left), whereas blindly equipping an unidentified item risks locking into a **cursed affix** (`-Armor Class [AC]`, `-To-Hit`, `-All Attributes`). Similarly, interacting with *Goat Shrines*, *Cauldrons*, and *Mysterious Shrines* introduces high-variance permanent trade-offs (e.g., `+5` to one stat at the cost of `-1` to all others, or permanent MaxMana loss).

### 3.4 Real-Time 20 FPS Frame-Level Tactical Micro
Unlike turn-based roguelikes, survival in *Diablo 1* hinges on tight, frame-accurate spatial micro grounded in authentic *Jarulf's Guide* mechanics:
- **Doorway & Corner Choking:** Pulling enemies into a 1-tile doorway caps simultaneous melee attackers from `6–8` down to `1`, cutting incoming DPS and hit-recovery stunlock risk by an order of magnitude.
- **Hit-Recovery Stunlock (`PM_GOTHIT`):** Taking damage exceeding a character's threshold interrupts attacks and spells for class-dependent recovery frames (`6` ticks for Warrior, `7` for Rogue, `8` for Sorcerer—improvable with *Balance/Stability/Harmony* gear). Getting surrounded in an open room creates fatal stunlock loops.
- **Shield Blocking Mechanics:** Blocking (`PM_BLOCK`) only activates while standing or attacking—**never while moving**—and can block enemy arrows and most single-target projectiles (except *Fireball* splash damage). Kiting carelessly into a volley forfeits shield mitigation entirely.
- **Bow Range Accuracy Falloff:** Bow To-Hit drops steeply with target distance (modeled analytically in the simulator via a quadratic penalty approximating DevilutionX/1.09's `-1` per-travel-frame arrow decay):
  $$\text{ToHit}_{\text{bow}} = \operatorname{clamp}\!\left(50 + \text{DEX} + \text{pl\_hit} + \text{clvl} + B_{\text{class}} - \left\lfloor\frac{d^2}{2}\right\rfloor - \text{AC}_{\text{mob}},\; 5,\; 95\right)$$
  where $\text{DEX}$ is Dexterity, $\text{pl\_hit}$ is gear To-Hit bonus, $\text{clvl}$ is character level, $B_{\text{class}}$ is the class bow bonus, $d$ is tile distance, and $\text{AC}_{\text{mob}}$ is monster Armor Class—forcing ranged agents to balance kiting distance against steep accuracy collapse at long range.
- **Travelling Projectile Evasion:** *Skeleton Archers*, *Succubi* (Blood Stars), and *Advocates* (Fireballs) fire travelling missiles that must be dodged perpendicularly rather than face-tanked.
- **Weapon-Type vs. Monster-Class Modifiers:** Maces deal `+50%` damage to Undead and `-50%` to Animals; Swords deal `+50%` to Animals and `-50%` to Undead. Carrying and swapping situational weapons directly governs survival.

### 3.5 Asymmetric Class Dynamics & Hard Elemental Immunities
The three classes demand fundamentally different policies:
- **Warrior:** High HP, fastest hit recovery (`6` frames), native *Repair* skill, but low mana and melee exposure.
- **Rogue:** High Dexterity, bow To-Hit bonus, balanced stats, but fragile without armor/shield swaps and sensitive to bow range falloff and weapon drops.
- **Sorcerer:** Highest mana pool, `+20` spell To-Hit bonus, *Recharge Staff* skill, and devastating spell-level (*slvl*)-scaled spells (*Firebolt*, *Charged Bolt*, *Holy Bolt*, *Fireball*, *Chain Lightning*), but fragile (`8`-frame hit recovery) and gated by spellbook drops and elemental immunities.

Hard immunities punish one-dimensional strategies: *King Leoric* (L3) is **Immune to Magic** with `75%` Fire/Lightning resist and `100%` Life Steal (vulnerable to Maces and *Holy Bolt*); *Archbishop Lazarus* (L15) is **Immune to Fire, Magic, and Telekinesis** with `75%` Lightning resist (Immune in Hell); and *Diablo* (L16) is **Immune to Fire, Magic, and Stone Curse** with `75%` Lightning resist (Immune in Hell). Agents must plan multi-modal builds floors in advance.

### 3.6 Calibrated Risk Assessment & Boss Gating
Procedural dungeon layouts shift dramatically across acts—from door-rich Cathedral rooms (L1–L4) and Catacombs corridors (L5–L8) to wide-open, doorless Caves (L9–L12) and Hell (L13–L16). Along the descent, agents confront severe difficulty spikes:
- **The Butcher (L2, optional):** `220` HP, `6–12` damage, relentless fast attack cadence—a notorious run-ender for under-geared characters who blindly open his blood-stained chamber.
- **King Leoric (L3):** `240` HP (Multiplayer) surrounded by 8 Skeleton Captains, regenerating via `100%` Life Steal (unlike Single Player, Multiplayer Leoric does not raise fallen skeletons, but his `2×` MP health pool and `100%` Life Steal make him a brutal DPS/sustain wall).
- **Unique Packs:** `2×` HP Unique bosses (monster level `mlvl + 2`) accompanied by `4–6` same-type minions (~70% of spawns).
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
        E2["Fast Dev: Calibrated InteractiveSim\n(~30-40x real-time / worker)"]
    end

    subgraph Proxy["Diablo1Bench Evaluator Proxy"]
        P1["11-Rule Finite-State Machine (FSM)\n& Item Provenance"]
        P2["Fog-of-War (FoW) Diamond\n& Unidentified Sealing"]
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

    Engine <-->|"Raw TCP Protobuf"| Proxy
    Proxy <-->|"Sanitized DAPI Wire"| Agent
    Proxy --> Audit
```

### 4.1 Key Architectural Properties

1. **Dual-Backend Design (Speed + Ground Truth):**
   - **Calibrated Realistic Simulator (`src/dait/simulator/interactive_sim.py`):** A single-mode realistic training and development backend modeling 16-room (`~68 × 68`) procedural act-distinct floors with randomized outer-wing downstairs, *Jarulf's Guide* combat, spell, Faster Hit Recovery (FHR), blocking, and bow-range math, Chapter 3 loot/affix tables, Chapter 5 monster AI archetypes (*Gargoyle* stone form, *Scavenger* flee-and-heal, *Horned Demon* charge, *Mage* blink, *Fallen* scatter), 2D `10 × 4` inventory footprints, Bookshelves, **15 Shrine types**, typed chest traps (Arrow, Firebolt, Nova), explosive barrels, ray-blocked travelling projectiles, and authentic Boss/Unique packs. It runs at **`~30–40×` real-time per worker** (median `~630` ticks per second [`TPS`] end-to-end with Rule #8 sanitization and bot logic; `~780 TPS` raw simulator), enabling rapid RL training, sweeps, and ablations without requiring `DIABDAT.MPQ` (the original retail game data archive, MoPaQ format).
   - **Official Ground Truth (`DevilutionX + DAPI`):** Evaluates agents against the unmodified, real *Diablo 1* engine using official prebuilt Linux/Windows binaries (`engine-v1-dapi`) with Rule #11 SHA-256 cryptographic hash attestation of the binary, retail `DIABDAT.MPQ`, and `official_diablo.ini` (standardized game configuration file). Official and Simulator leaderboards are strictly segregated; only real DevilutionX runs are scored on the public Protocol v1 leaderboard.
2. **Leak-Free Sanitization & Anti-Cheat:**
   - Enforces exact `isOnScreen` Fog-of-War (FoW) diamond visibility via an authoritative finite-state machine (FSM), strips upstream DAPI information leaks (off-screen ground items, global quest triggers, shared stash), deterministically zeroes unidentified item affixes, tracks item provenance to block duping, and verifies cryptographic cross-difficulty character-state hashes (`CHARACTER_STATE_HASH_MISMATCH`) across Normal $\to$ Nightmare $\to$ Hell.
3. **Automated Protocol v1 Submission & Reproducibility Pipeline ([SUBMISSIONS.md](SUBMISSIONS.md)):**
   - Competitors package consecutive runs from a fresh official ledger (`dait submission package`), verify hashes, receipts, and telemetry locally (`dait submission validate`), and open a pull request. GitHub Actions automatically validates pinned engine/MPQ/INI/harness hashes and ledger chain integrity, auto-merges verified submissions, and republishes the dual-track live leaderboard at `https://rothnath.github.io/Diablo1Bench/`.
4. **Quantitative Process Metrics Beyond Depth ([TELEMETRY_SPEC.md](TELEMETRY_SPEC.md)):**
   - **Canonical Depth (`D1–D48`) & Total XP Tiebreaker:** Primary progression metric (`gnDifficulty * 16 + currlevel`).
   - **Credit Assignment Horizon (`CAH`):** Floors elapsed between the primary early structural mistake and eventual terminal death.
   - **Strategic Drift Score:** Root-mean-square (RMS) divergence of the agent's observed resource epsilon from a sustainable 16-floor decay curve.
   - **Durability Efficiency & Potion Epsilon Efficiency:** Quantifies avoidable resource burn (overheal waste, open-room tanking, broken gear).
   - **Irreversible Poisoning Score:** Captures permanent MaxHP/MaxMana mutations, Identify scroll poisoning, and blind cursed equips.
   - **Pre-Drop Morgue Snapshot (`<15 KB`):** Captures the exact pre-death equipment, 2D inventory, belt, spells, and hidden unidentified affixes before Multiplayer death scatters gear on the floor.

### 4.2 Observation & Action Space

Both tracks consume the exact same Rule #8 sanitized stream emitted by `IronmanEvaluatorProxy`:

- **Observations:**
  - *Spatial visibility:* Exact DevilutionX `isOnScreen` diamond of tile walkability/flags (`dPiece`), doors/shrines/containers/levers/stairs (`objectData`), visible monsters (`monsterData` with coordinates, mode, class, and unique flags), travelling missiles, and visible ground items (`itemData`).
  - *Character & Inventory state:* Player coordinates, mode (`_pmode`), vitals (HP, MaxHP, Mana, MaxMana, XP, `clvl`, resists, AC, damage, base/effective stats), equipped gear (`InvBody` with durability), `10 × 4` spatial inventory grid (`InvList` / `InvGrid`), 8-slot belt (`SpdList`), known/memorized spells, and cursor item. All hidden magical/cursed fields on unidentified items (`_iIdentified == 0`) are zeroed/masked.
  - *Track encoding:* **Track B** agents read raw `FrameUpdate` Protocol Buffers (Protobuf) messages over Transmission Control Protocol (`TCP`, via `dait.sdk.DAPIClient`); **Track A** agents read a lossless JavaScript Object Notation (JSON) + ASCII text viewport projection served over Hypertext Transfer Protocol (`HTTP`) by `DirectPlayHTTPBridge` (`GET /state` / `dait llm-cmd status`) with zero tactical hints.
- **Actions:**
  - *Primitive DAPI commands:* `move(x, y)`, `attack(monster | x, y)`, `cast(spell, monster | x, y)`, `operate(object)` (doors, chests, shrines, barrels, bookshelves, levers), `get(item)`, `use-belt(slot)`, `equip` / `unequip` / `drop`, `identify(item)`, `repair` (Warrior), `recharge` (Sorcerer), `stat(str|mag|dex|vit)`, town vendor commands (strictly gated to the three legal town windows), `wait`, and `quit`.
  - *Track A interruptible `batch`:* `POST /action` accepts up to `10` queued primitive actions per LLM turn, aborting immediately and returning control on any HP loss, newly spotted monster, or floor transition.

### 4.3 Trust Model, Protocol v1 Guarantees & Limitations

Protocol v1 is intentionally designed as a **low-friction, self-reported benchmark with automated cryptographic CI verification** so research groups can run official DevilutionX locally without waiting on centralized compute:

- **What Protocol v1 verifies automatically:** Exact SHA-256 allowlists for the retail `DIABDAT.MPQ`, official prebuilt `engine-v1-dapi` DevilutionX binary, `docker/official_diablo.ini`, and `dait` harness source (`dait.__version__` + source hash); contiguous hash-chained SQLite receipts (preventing selective omission of failed attempts within a ledger); sequential, non-overlapping timestamps within per-track wall/think-time caps; telemetry-to-receipt consistency (`RUN_TERMINATED`, floor depth, disqualification [DQ] status); and public telemetry archives for community inspection.
- **Honest limitations of self-reporting:** Because execution occurs on the submitter's machine, Protocol v1 cannot cryptographically prevent local engine memory tampering or running multiple independent off-ledger attempts before choosing which ledger to submit. Moreover, evaluating `3` (Track A) or `5` (Track B) hardware-random seeds per submission carries non-trivial seed variance—which is why the leaderboard reports **Mean Depth** and **Mean XP** alongside **Best Depth** and **Total XP**. **Protocol v2** (planned once the benchmark gains adoption) will add maintainer-executed evaluation on submitted agent containers to close the self-reporting gap.

---

## 5. Dual-Track Competition Design & Benchmark Governance

Comparing a foundation model reasoning directly from observations against a heavily engineered domain bot is apples-to-oranges—a lesson already demonstrated by the NetHack Challenge (symbolic vs. neural tracks) and the Abstraction and Reasoning Corpus (ARC-AGI). **Diablo1Bench** therefore separates standings into **two distinct competition tracks** (each independently segregated into `Official DevilutionX` vs. `Simulator` leaderboards):

| Track | Allowed Agent Paradigm | What It Measures |
| :--- | :--- | :--- |
| **Track A: Autonomous LLM Direct-Play** | Foundation models interacting directly with *Diablo 1* through a thin, standardized observation/action interface over `dait.sdk` (no hardcoded combat state machines, boss-readiness formulas, or hand-authored item-scoring heuristics). | Zero-shot and few-shot general intelligence: spatial reasoning, semantic item/shrine judgment, long-horizon resource budgeting, and real-time risk calibration. |
| **Track B: Expert Systems, RL & Hybrids** | Hand-crafted domain bots, reinforcement learning policies, planning/search engines, and hierarchical hybrids (e.g., an LLM macro-planner paired with a fast 20 FPS tactical controller). | Peak achievable Ironman mastery, sim-to-real transfer, and engineering/RL progress toward the human 48-floor ceiling. |

### Clock Model: Synchronous Lockstep & Chess-Clock Stepping for Track A
Although *Diablo 1*'s underlying simulation runs at `20 FPS` with continuous projectile travel, hit-recovery frames, and no in-game pause menu (`Rule #10`), DevilutionX's DAPI protocol is **synchronous lockstep**: the engine sends a `FrameUpdate` and waits for the client's `Command` batch before advancing to the next tick. Under Protocol v1, **Track A leverages this lockstep pause paired with a bounded chess clock** rather than enforcing wall-clock `20 FPS` deadlines ([PATHWAYS.md](PATHWAYS.md)):
- **Why Protocol v1 Makes This Tradeoff:** Frontier LLMs today typically require seconds per decision (far slower than human `~200–350 ms` reaction time and `50 ms` game ticks). Running pure LLMs under strict wall-clock `20 FPS` pressure would cause immediate deaths in early melee and restrict viable participation to hyperscale labs with dedicated ultra-low-latency inference stacks. Synchronous lockstep keeps Track A **reproducible, provider-neutral, and focused on reasoning and decision quality** rather than API network latency or serving budget.
- **What Remains Real-Time vs. What Is Relaxed:** The game mechanics remain authentic `20 FPS` physics (moving missiles, `PM_GOTHIT` stun-lock, standing-only shield blocking, simultaneous monster swings). However, because the proxy pauses between frames and wakes early on HP loss, newly spotted monsters, or floor changes (via `--tick-stride` and Track A's interruptible `batch` queue of up to `10` primitive actions), Track A agents receive more forgiving reaction timing than a human or true wall-clock bot. For this reason, **Track A standings are strictly segregated from Track B** and should not be compared apples-to-apples against real-time controllers.
- **Chess-Clock Think Bank & Per-Track Attempt Counts:** Protocol v1 requires **3 consecutive attempts** for Track A (versus **5 consecutive attempts** for Track B) and enforces a progress-scaled **chess-clock think bank**: **`2 hr` starting bank + `1 hr` per new floor descended**, bounded by a **`5 min` stall watchdog** (requiring XP gain, new Fog-of-War discovery, or floor change) and a `50 hr` outer wall cap—all transparently audited in `timing_profile.json`.
- **Long-Term Roadmap:** As LLM inference latency and throughput continue to improve, future protocol revisions may introduce a **fixed tick-commitment mode** (e.g., committing each turn to `K` ticks without free interrupts to simulate human reaction time) or a **true wall-clock real-time Track A mode**.

### Benchmark Neutrality & Strict Isolation
To keep `Diablo1Bench` neutral and prevent overfitting to bundled heuristics, the standalone Track B reference baseline in `examples/ironman_bot/` communicates strictly over TCP via the public `dait.sdk` contract—with zero imports of `dait.rules`, `dait.telemetry`, `dait.ledger`, `dait.replay`, or `dait.proxy` (verified continuously by `tests/test_example_bot_isolation.py`). Every external competitor—Track A or Track B—builds against the exact same sanitized wire interface.

---

## 6. Empirical Simulator Baseline & Unsolved Headroom

To establish a transparent engineering floor—and verify that *Diablo 1* Ironman is far from solved even by a domain-engineered heuristic bot—we evaluated the standalone Track B reference agent (`examples/ironman_bot/`) across all three hero classes on the current single-mode 16-room realistic simulator.

### 6.1 Realistic Simulator Sweep (Track B, 30 Episodes)
The standalone Track B bot ([`examples/ironman_bot/`](../examples/ironman_bot/README.md)) encodes substantial domain engineering: Fog-of-War exploration with L16 lever discovery, doorway ambush/choking and ranged kiting, class-aware healing sustain (`Book`/`Staff`/`Scroll of Healing`), Butcher readiness gating, and 2D `10 × 4` grid-aware loot pickup and Identify prioritization. Across **30 full episodes** (`10` runs per class, seeds `100..109`, `max_ticks=150,000`, `stall_ticks=2,500`, Rule #8 `sanitize_frame()` applied; **`1/30` stalls**, median **`628 TPS` ≈ `31×` real-time per worker** end-to-end):

| Class | Runs | Median Depth | Mean Depth | Mean XP | Max Depth (clvl) | Reached D2+ | Reached Catacombs (D5+) | Reached Caves (D9+) | Reached Hell (D13+) |
| :--- | :---: | :---: | :---: | ---: | :---: | :---: | :---: | :---: | :---: |
| **Warrior** | 10 | **D2.0** | 2.50 | 18,142 | D4 (`clvl 7`) | 10 / 10 (100%) | 0 / 10 (0%) | 0 / 10 (0%) | 0 / 10 (0%) |
| **Rogue** | 10 | **D2.0** | 2.70 | 22,088 | D6 (`clvl 11`) | 8 / 10 (80%) | 2 / 10 (20%) | 0 / 10 (0%) | 0 / 10 (0%) |
| **Sorcerer** | 10 | **D2.5** | 2.40 | 15,795 | D4 (`clvl 7`) | 7 / 10 (70%) | 0 / 10 (0%) | 0 / 10 (0%) | 0 / 10 (0%) |
| **Overall** | **30** | **D2.0** | **2.53** | **18,675** | **D6 (`clvl 11`)** | **25 / 30 (83%)** | **2 / 30 (7%)** | **0 / 30 (0%)** | **0 / 30 (0%)** |

### 6.2 Prior DevilutionX AI Work & Live Official Leaderboard
- **Contrast with `rouming/DevilutionX-AI`:** Prior RL work by [`rouming/DevilutionX-AI`](https://github.com/rouming/DevilutionX-AI) demonstrated a hybrid RL Warrior reaching Cathedral/Caves L9, but under a materially different harness: a custom memory-mapped (`mmap`) DevilutionX fork, **quests disabled** (removing *The Butcher* on L2 and *King Leoric* on L3), and 5,000-step per-floor step budgets. By contrast, **Diablo1Bench** evaluates agents over unmodified **DevilutionX + DAPI** under the full 11-Rule Multiplayer Ironman specification—with Multiplayer quest bosses intact, blind item identification, strict `isOnScreen` visibility, and zero-town-trip progression through D48.
- **Official Live DevilutionX Standings:** Simulator runs are strictly for training, diagnostics, and ablations and are never ranked on the official board. Verified Protocol v1 submissions on unmodified **DevilutionX + DAPI** (across both Track A Direct LLM and Track B Expert Systems / RL) are published continuously on the **[Live Leaderboard](https://rothnath.github.io/Diablo1Bench/)**.

### What the Simulator Baseline Reveals
1. **Massive Unsolved Headroom:** Even a domain-engineered heuristic bot reaches a median depth of only **D2.0** (mean **2.53**) and peaks at **D6 (`clvl 11`)** out of **D48**. Only `2/30` runs (`7%`) reach the Catacombs (`D5+`), and **zero runs** reach the Caves (`D9+`), Hell (`D13+`), Normal Diablo (`D16`), Nightmare (`D17–D32`), or Hell Diablo (`D48`).
2. **Authentic Class Asymmetry:** On the upgraded 16-room simulator (with *Jarulf's Guide* loot/affix tables, Chapter 5 monster AI archetypes, ray-blocked projectiles, typed traps, and 15 shrines), **Rogue** leads on mean depth (**2.70**), mean XP (**22,088**), and peak depth (**D6**), while **Sorcerer** shows the steepest early fragility (**70%** D2+, **15,795** mean XP)—echoing the human Solo Multiplayer Ironman hierarchy.
3. **Dominant Failure Modes:** Runs terminate primarily to early spike encounters (*The Butcher*, *King Leoric*, Unique packs), open-room stunlock (`PM_GOTHIT`) and ranged crossfire, durability exhaustion on primary armor/weapons, and 2D `10 × 4` inventory / Identify scroll bottlenecks—challenges that intensify further on live DevilutionX due to exact engine pathfinding, door/corner collision, and combat-timing nuances.

---

## 7. Comparison with Existing Game AI Benchmarks

| Benchmark | Real-Time Micro | Permadeath & Irreversible Decay | Episode Horizon | 2D Grid / Epistemic Gear | Dual Sim + Real Engine | Current AI Saturation |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **Atari / ALE** | Yes | No | Short (mins) | No | No | Saturated (superhuman) |
| **StarCraft II Learning Environment (SC2LE)** | Yes | No | Medium (15–30m) | No | No | Near-saturated (Grandmaster) |
| **Crafter** | Step-based | Soft | Short–Medium | No | No | Approaching human |
| **MineRL / MineDojo** | Yes | Reversible | Medium–Long | Flat slots | No | Active (high progress) |
| **Pokémon Red** | Turn-based | No (grindable) | Very Long | Flat list | No | Active (LLM/RL demos) |
| **NetHack (NLE / MiniHack)** | **No (turn-based)** | **Yes** | **Very Long** | Weight/letter | No | Unsolved (far below human) |
| **Diablo1Bench (Diablo 1 Ironman)** | **Yes (20 FPS physics; lockstep clock on Track A)** | **Yes (48 floors, zero town)** | **Very Long (hours)** | **Yes (`10×4` + blind ID)** | **Yes (30–40× sim + DevilutionX)** | **Unsolved (D6 sim max / 48; live board open)** |

*Diablo 1* Ironman complements **NetHack (NLE / MiniHack)** directly: while NLE tests deep encyclopedic semantics and turn-based roguelike survival, **Diablo1Bench** brings irreversible roguelike scarcity into a **real-time, frame-accurate, 2D-spatial action engine** with built-in causal autopsy telemetry and a fast calibrated simulator for iteration.

---

## 8. Open Research Directions

1. **Direct LLM Play & Memory Architectures (Track A):**  
   Testing how frontier LLMs manage multi-hour survival with only a thin action/observation adapter—exploring episodic scratchpads, spatial map summarization, and self-updating resource budgets without hand-coded tactical heuristics.
2. **Hierarchical LLM + Low-Latency Tactical Hybrids (Track B):**  
   Pairing a System 2 LLM macro-planner (evaluating Identify scroll economy, boss skips, and elemental build pivots) with a fast System 1 RL or heuristic micro-controller for `20 FPS` combat.
3. **Risk-Sensitive & Constrained Reinforcement Learning:**  
   Standard expected-return maximization encourages high-variance gambles that are fatal under permadeath. Ironman directly motivates **Conditional Value at Risk (CVaR) optimization**, **safe RL with resource-budget constraints**, and **survival-probability critics** trained against `telemetry.jsonl` decay curves.
4. **Long-Horizon World Models & Counterfactual Credit Assignment:**  
   Diablo1Bench's `CAH` (Credit Assignment Horizon) and `DecayEvent` stream provide structured supervision for studying how agents can learn to attribute an L14 stunlock death back to an L3 potion overspend or L4 *Black Death* hit.
5. **Zero-Shot Sim-to-Real Transfer:**  
   Training policies at `~30–40×` real-time in `InteractiveSim` and evaluating them without fine-tuning on live **DevilutionX + DAPI** tests whether learned representations transfer across subtle physics, pathfinding, and timing discrepancies.
6. **Toward Real-Time LLM Control (Long-Term Roadmap):**  
   Protocol v1 uses synchronous lockstep stepping with a bounded chess clock so Track A remains accessible beyond hyperscale low-latency deployments. As model inference speed drops toward human reaction times, future protocols can transition to fixed tick-commitment (e.g., committing actions for `K` ticks without free early interrupts) or true wall-clock `20 FPS` real-time LLM evaluation.

---

## 9. Conclusion

As AI systems outgrow static benchmarks and short-horizon games, evaluation must move toward environments where **mistakes compound irreversibly**, **information is genuinely hidden**, **resources cannot be regenerated**, and **real-time execution must align with multi-hour strategy**. *Diablo 1* Solo Ironman—provably possible at the extreme edge of human ability (with only a small handful of publicly verifiable full clears on video, even when humans can pause and sleep between sessions), yet holding a domain-engineered heuristic bot to a median depth of **D2.0** and a peak of **D6/48** on our realistic simulator—offers exactly that challenge. Through **Diablo1Bench**, researchers can iterate rapidly on a calibrated `~30–40×` real-time simulator, audit causal failure modes with pre-death Morgue Snapshots and decay telemetry, and validate breakthroughs against the authentic DevilutionX engine under tamper-evident Protocol v1 rules on the public leaderboard (`https://rothnath.github.io/Diablo1Bench/`).

---

## Acknowledgements

This project builds directly on **NiteKat's** Diablo API (**DAPI**) for DevilutionX ([`NiteKat/devilutionX`](https://github.com/NiteKat/devilutionX), `diasurgical/devilutionX` pull request `#7983`), which provides the Protobuf TCP interface and schemas that Diablo1Bench wraps. We also gratefully acknowledge prior *Diablo 1* Ironman harness and mod work — notably **[rouming's `DevilutionX-AI`](https://github.com/rouming/DevilutionX-AI)** (headless DevilutionX Gymnasium RL harness and hybrid Ironman agent) and **[sixcy's `devilutionX-ironman`](https://github.com/sixcy/devilutionX-ironman)** (in-engine Ironman rule enforcement) — the **Diasurgical / DevilutionX** maintainers, **Pedro Faria ("Jarulf")** for *Jarulf's Guide to Diablo and Hellfire*, **Blizzard North** for creating *Diablo* (1996), and above all **the entire *Diablo 1* Ironman community** — all the players, runners, theorycrafters, streamers, and veterans who invented, refined, documented, and kept the classic Ironman challenge alive for decades across forums, Discords, and communities (including the Realms Beyond Variant Ironman ruleset, everyone sharing strategies and runs, and **Xavier (`xavier_sb` / `@diablo_sb`)** for sharing primary-source Solo Multiplayer Ironman insights and permission to cite his Rogue clear).

---

## References & Internal Specifications

- **Diablo1Bench 11-Rule Ironman Specification:** [docs/RULESET.md](RULESET.md)
- **Diablo1Bench System Architecture:** [docs/ARCHITECTURE.md](ARCHITECTURE.md)
- **Dual-Track Competition Pathways (Track A & Track B):** [docs/PATHWAYS.md](PATHWAYS.md)
- **Protocol v1 Submission & CI Validation Guide:** [docs/SUBMISSIONS.md](SUBMISSIONS.md)
- **State-Space Decay Telemetry & Causal Autopsy Specification:** [docs/TELEMETRY_SPEC.md](TELEMETRY_SPEC.md)
- **DevilutionX + DAPI Setup Guide:** [docs/DEVILUTIONX_SETUP.md](DEVILUTIONX_SETUP.md)
- **Live Protocol v1 Leaderboard:** `https://rothnath.github.io/Diablo1Bench/`
- **Community Ironman Ruleset:** Realms Beyond *Diablo 1* Variant Ironman (`https://www.realmsbeyond.net/diablo/vironman.html`).
- **Human Solo MP Ironman Reference:** Xavier (`xavier_sb` / `@diablo_sb`), 15-part Rogue Normal→Nightmare→Hell Solo Multiplayer Ironman video-on-demand (VOD) archive (`https://www.youtube.com/@diablo_sb/videos`; recorded with DiabloPatch, `https://diablopat.ch/`).
- **Human Solo Warrior Triple Crown Reference:** `baba_nim`, Solo Warrior Normal→Nightmare→Hell Triple Crown VOD (`https://www.twitch.tv/videos/2964649853`).
- **Prior DevilutionX AI & Ironman Work:** `rouming/DevilutionX-AI` (`https://github.com/rouming/DevilutionX-AI`), headless DevilutionX RL environment and hybrid Ironman agent; `sixcy/devilutionX-ironman` (`https://github.com/sixcy/devilutionX-ironman`), in-engine Ironman rule enforcement.
- **Jarulf's Guide to Diablo and Hellfire (v1.62):** Pedro Faria ("Jarulf"), canonical technical reference for *Diablo 1* combat, To-Hit, FHR, blocking, spell scaling, loot tables, and monster AI.
- **DevilutionX DAPI Protocol:** `NiteKat/devilutionX` (`https://github.com/NiteKat/devilutionX`, `diasurgical/devilutionX` pull request `#7983`), Protobuf TCP interface for headless *Diablo 1* execution.
- **Related Benchmarks:** Küttler et al. (2020), *The NetHack Learning Environment*; Samvelyan et al. (2021), *MiniHack the Planet*; Hafner (2021), *Benchmarking the Spectrum of Agent Capabilities (Crafter)*; Vinyals et al. (2017), *StarCraft II: A New Challenge for Reinforcement Learning*; Fan et al. (2022), *MineDojo*.
