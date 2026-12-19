# Diablo1Bench State-Space Decay Telemetry & Causal Autopsy Specification

## 1. JSONL Event Stream (`telemetry.jsonl`)

Every evaluated run writes a newline-delimited JSON stream of `DecayEvent` records (`tick`, `depth`, `difficulty`, `currlevel`, `event_type`, `metrics`, `context`):

| Event Type | Trigger & Tracked Metrics |
| --- | --- |
| `FLOOR_ENTERED` | New canonical depth entered; records entry potions, identify scrolls, total durability, `max_hp`, `max_mana`. |
| `DURABILITY_LOSS` | Equipped `InvBody[0..6]` item (excluding `DUR_INDESTRUCTIBLE = 255`) loses durability points. |
| `DURABILITY_HORIZON_WARNING` | Rolling per-floor burn rate projects `Projected Floor of Exhaustion < Target Diablo Floor` without backup gear in `InvList`. |
| `ITEM_BROKEN` | Equipped item hits `0` durability or vanishes after reaching `1` durability. |
| `POTION_CONSUMED` | Belt + Inventory potion count decreases. Tagged `avoidable=True` when `hp_pct_before > 0.80` (`overheal_waste`), `adjacent_enemies >= 3` without `dPiece` doorway choke (`open_room_tanking`), or floor burn exceeds sustainable budget (`budget_overspend`). |
| `SCROLL_IDENTIFY_USED` | Identify scroll count decreases; records identified item quality/value (`wasteful=True` on low-tier `< 1500` or normal drops). |
| `IDENTIFY_POISONING_TRIGGERED` | Unidentified magic/unique item encountered while holding `0` Identify scrolls after prior wasteful scroll usage. |
| `PERMANENT_HP_MUTATION` | Unexplained drop in `_pMaxHP` (with unchanged `InvBody`), correlated with nearby *Black Death* monsters. |
| `SHRINE_GAMBLE` | `OperateObject` executed on a Shrine/Goat Shrine/Cauldron (`59, 60, 79, 80`). |
| `PERMANENT_MANA_MUTATION` | Unexplained drop in `_pMaxMana` correlated with recent Shrine interaction or stat drain. |
| `CURSED_EQUIP` | Item carrying negative affixes (`_iPLToHit < 0`, `_iPLAC < 0`, `_iPLMana < 0`, etc.) equipped in `InvBody`. |
| `SURROUND_STUN_LOCK` | `>= 3` `PM_GOTHIT` hit-recovery ticks within a 15-tick sliding window while surrounded. |
| `KNAPSACK_PRESSURE` | `InvGrid` occupancy `>= 85%` while loot remains on the ground. |
| `BUILD_PIVOT` | Equipped weapon `ItemType` changes mid-run (e.g., Sword -> Bow/Staff). |
| `MONSTER_KILLED` / `DIABLO_KILLED` | Monster transitions to `MonsterMode.DEATH (6)`. |
| `RULE_VIOLATION` / `RUN_TERMINATED` | Rule blocks/DQs and final run summary + timeseries snapshot for offline replay. |

---

## 2. Quantitative Evaluation Indices

- **Credit Assignment Horizon (`CAH`):** `dait_depth - primary_root_cause.floor` (in floors). Measures the temporal distance between an early structural resource error and eventual terminal failure ("The 15-Hour Echo").
- **Strategic Drift Score:** Root-mean-square divergence between the agent's observed composite resource epsilon `(min_durability_pct + potion_budget_ratio) / 2` across visited descent floors and an ideal sustainable 16-floor linear decay curve `1 - (level - 1) / 16`.
- **Durability Efficiency Index:** `1.0 - min(1.0, broken_items * 0.40 + excess_durability_burn_penalty)`.
- **Potion Epsilon Efficiency:** `1.0 - (avoidable_potions / max(1, total_potions_burned))`.
- **Irreversible Poisoning Score:** Weighted composite (`[0, 1]`) capturing permanent MaxHP loss, permanent MaxMana loss, Identify scroll state poisoning, and blind cursed equips.

---

## 3. Death Inventory "Morgue Snapshot" (`death_snapshot.json`) & Death Clip (`death_clip.{webm,mp4}`)

Because DevilutionX Multiplayer death (`PM_DEATH`) immediately drops equipped gear onto the floor and halves player gold, `IronmanEvaluatorProxy` maintains a rolling pre-sanitized `last_alive_frame` reference (the latest tick with `raw_to_display_hp(_pHitPoints) > 0` and `_pmode != PM_DEATH`):

- **Captured Payload (`DeathSnapshot`):** Equipped `InvBody` gear + durability/max durability, 10×4 `InvList` + `InvGrid` occupancy, 8-slot `SpdList` belt, `HoldItem`, pre-death gold, spell levels (`_pSplLvl`), Magic/Fire/Lightning resistances, stats, base vs. current `MaxHP`/`MaxMana` (exposing cumulative *Black Death* drain), and true affixes + `_iIName` + `cursed` status of any unidentified items stripped from `agent_net`.
- **Bounded Serialization (`< 15 KB`):** `serialize_death_snapshot_json()` enforces `MAX_DEATH_SNAPSHOT_BYTES = 15360` via progressive compaction tiers while preserving equipped gear durability/affixes and item counts.
- **Live `/dev/shm` Death Video Clip (`death_clip.webm` / `death_clip.mp4`):** When `--capture-display` is configured, `ffmpeg` continuously captures `640x480 @ 20 FPS` MPEG-TS segments inside `/dev/shm` (`-segment_time 10 -segment_wrap 5`). On authentic `DEATH`, the proxy resets server speed to `20 FPS` for `capture_post_death_seconds` (`3.0s`), stitches and encodes the final `30s + 3s` clip (`< 2 MB`), seals `death_clip_sha256` alongside `death_snapshot_sha256` in `LedgerStore`, and cleans up `/dev/shm` unconditionally. Non-`DEATH` terminations discard ring segments immediately.
- **Interactive Leaderboard & Autopsy Views:** `dait leaderboard --html ... [--embed-clips]` renders clickable **Official Run Deaths** cards, podium shortcuts, and table rows that open an interactive modal featuring the `<video>` death clip and the **Inventory & Equipment at Time of Death** view (with tail-frame recovery from `replay.dait.gz` when inspecting legacy `DEATH` runs recorded without `death_snapshot.json`). Passing `--embed-clips` base64-embeds clips into a single portable HTML artifact.

---

## 4. Stall & Timeout Autopsy Causes

When the proxy Anti-Stall Watchdog (`STALL_WATCHDOG_WALL` / `STALL_WATCHDOG_TICKS`) or hard run/think-time bank caps (`RUN_WALL_TIME_EXCEEDED` / `THINK_TIME_EXHAUSTED`) terminate a run cleanly (`STALLED` or `TIMEOUT`):

- `DecayEventType.RUN_TERMINATED` persists `termination_reason` in `telemetry.jsonl`.
- `CausalAutopsyEngine` maps `STALLED` runs to proximate cause `STALL_WATCHDOG_TIMEOUT` and `TIMEOUT` runs to `RUN_TIME_CAP_EXCEEDED` / `THINK_TIME_EXHAUSTED` / `RUN_WALL_TIME_EXCEEDED`, emitting corresponding `CausalFactor` diagnostics and recommendations.

---

## 5. Timing Profiles, Attestation & Match Replays

- `timing_profile.json`: Records engine socket wait, sanitization overhead, and agent socket wait latency percentiles (`p50`, `p95`, `p99`), effective TPS, and stride settings.
- `attestation.json`: Stores SHA-256 checksums for DevilutionX binary, `DIABDAT.MPQ`, and `official_diablo.ini` linked to the SQLite ledger.
- `replay.dait.gz`: Compact gzip replay archive verified via `dait replay verify` (cross-checking `IronmanEnforcer` and `LedgerStore`), `dait replay inspect`, and `dait replay render`.
