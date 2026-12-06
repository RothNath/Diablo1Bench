# DAIT State-Space Decay Telemetry & Causal Autopsy Specification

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
