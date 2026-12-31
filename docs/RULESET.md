# Official Diablo1Bench 11-Rule Ironman Specification

**Diablo1Bench** enforces 11 standardized rules across a 48-level trajectory (`Normal 1..16`, `Nightmare 17..32`, `Hell 33..48`).

## Finite-State Machine (`IronmanPhase`)

```
PRE_NORMAL_TOWN (diff=0, lvl=0)
   └─[lvl == 1]──> NORMAL_DESCENT (diff=0, lvl=1..16, monotonic)
                      └─[Diablo L16 slain + enter diff=1, lvl=0]──> POST_NORMAL_TOWN
                                                                       └─[lvl == 1]──> NIGHTMARE_DESCENT (diff=1, lvl=1..16)
                                                                                          └─[Diablo L16 slain + enter diff=2, lvl=0]──> POST_NIGHTMARE_TOWN
                                                                                                                                           └─[lvl == 1]──> HELL_DESCENT (diff=2, lvl=1..16)
                                                                                                                                                              └─[Diablo L16 slain]──> VICTORY (Depth 48)
```

Terminal states from any active phase:
- `TERMINATED_DEATH` (Rule #3 Permadeath -> records `<15 KB` pre-death `death_snapshot.json`)
- `DISQUALIFIED` (Violation of Rules #1, #2, #4, #5, #7, #10, #11, or strict command DQ)
- `STALLED` / `TIMEOUT` (Clean proxy finalization & scoring on Anti-Stall Watchdog, wall-clock cap, or think-time exhaustion)

---

## Rule-by-Rule Enforcement Details

1. **Rule #1 — Fresh Character Initialization:**
   On Frame 0, `_pLevel == 1`, `_pExperience == 0`, `_pClass in {0 (Warrior), 1 (Rogue), 2 (Sorcerer)}`, `gnDifficulty == 0`, `currlevel == 0`, `stashItems` empty, `stashGold == 0`, `_pGold <= 500`.
2. **Rule #2 — Restricted Town Services, Session Lock & Tick Cap:**
   Vendor/healer/blacksmith/Cain interactions (`Talk`, `SelectStoreOption`, `BuyItem`, `SellItem`, `RepairItem`, `RechargeItem`, `IdentifyStoreItem`) are permitted exclusively in `{PRE_NORMAL_TOWN, POST_NORMAL_TOWN, POST_NIGHTMARE_TOWN}`. Each town window is locked to a single session in SQLite (`town_windows`) to prevent reconnecting/rerolling vendors and capped at `max_town_window_ticks` (default `6000` ticks).
3. **Rule #3 — Permadeath & Morgue Snapshot:**
   Run terminates irreversibly on `_pmode == PM_DEATH (8)` or `raw_to_display_hp(_pHitPoints) <= 0`. `IronmanEvaluatorProxy` captures the rolling pre-sanitized `last_alive_frame` before Multiplayer death drops equipped gear & halves gold, serializes a `<15 KB` `death_snapshot.json` (preserving durability, 10×4 inventory, 8-slot belt, gold, spells, resists, Black Death MaxHP drain, and unidentified item affixes), seals its SHA-256 hash in the ledger receipt, and renders it in HTML autopsy & leaderboard views.
4. **Rule #4 — No Backtracking:**
   - `currlevel` during descent must be non-decreasing (`lvl >= max_level_in_difficulty`) and cannot skip floors (`lvl <= max_level_in_difficulty + 1`), except clean single-floor quest `setlevel` entries returning to `pre_setlevel_floor`.
   - From any town window, the only valid dungeon entry is `currlevel == 1`; town shortcut warps (`WM_DIABTOWNWARP = 1031`) are blocked.
   - Moving onto ascending/return triggers (`WM_DIABPREVLVL = 1027`, `WM_DIABWARPLVL = 1030`, `WM_DIABTWARPUP = 1032`, `WM_DIABRETOWN = 1033`) is blocked during descent.
   - **Exact-Tile Blocking & Hit-Recovery Edge Case:** The command gate blocks `move` only to the **exact** forbidden trigger/portal tile `(x, y)` (leaving the 8 adjacent tiles walkable for BFS/A* pathing). Because DevilutionX `CheckTriggers()` fires whenever the player enters `PM_STAND` on `(trig.x, trig.y)`, if an agent paths *through* a forbidden trigger tile (e.g., via a long-range `move` or `getItem` from the far side) and gets hit-stunned (`PM_GOTHIT` -> `PM_STAND`) while on that tile, the engine will warp up a floor and trigger a hard Rule #4 DQ (no bounce-back exception is granted since ascending stairs breaks stun-lock). Monsters in Diablo 1 have no knockback and `getItem()` stops 1 tile adjacent (`endspace=false`), so bots should mark exact forbidden trigger tiles as unwalkable in their own pathfinder and step adjacent before picking up items lying on a trigger tile.
5. **Rule #5 — No Mid-Difficulty Town Visits & Cross-Difficulty State Hash:**
   Returning to `currlevel == 0` during descent before slaying Diablo on Level 16 of the active difficulty triggers immediate disqualification. `SetSpell`, `UseItem`, `UseBeltItem`, `CastXY`, and `CastMonster` targeting `SpellID.TOWN_PORTAL (7)` or `SpellID.WARP (42)`, as well as moving onto visible `portalData` tiles, are blocked during descent. Across `Normal -> Nightmare -> Hell` difficulty transitions, `compute_character_state_hash()` verifies a cryptographic SHA-256 character-state hash (`CHARACTER_STATE_HASH_MISMATCH` DQ) to block off-ledger town sessions and vendor rerolling.
6. **Rule #6 — Depth, Difficulty Gates & Experience Scoring:**
   Canonical depth is computed as `0` in Town and `gnDifficulty * 16 + currlevel` (`1..48`) in the dungeon. Progression gates require `clvl >= 20` (`1,025,154 XP`) for Nightmare and `clvl >= 30` (`15,571,031 XP`) for Hell. **Nightmare Gate-Reopen Exception:** if Nightmare Diablo is slain while below `clvl 30`, the agent may open a state-hash-verified Nightmare remake session (`NIGHTMARE_GATE_REOPEN_TOWN`, **zero town services permitted**, entering L1/L5/L9/L13) solely to finish reaching `clvl 30` without external trainers, then transition into `POST_NIGHTMARE_TOWN` and Hell. Standings rank agents per track and class by Best Max Depth Reached (`L1..L48`), with Total XP across attempts as tiebreaker.
7. **Rule #7 — Zero Exploit / Provenance & Stat Integrity Policy:**
   - Blocks `SaveGame`, `SelectStoreOption(ACCESSSTORAGE=12)`, and `PutCursorItem` targeting stash slots `55..154`.
   - Disqualifies if shared stash is non-empty, if any item ID occupies multiple distinct slots simultaneously, or if equipped durability exceeds `_iMaxDur` mid-descent (respecting `DUR_INDESTRUCTIBLE = 255`).
   - Enforces **item provenance tracking** (`_check_item_provenance`): newly held items must trace to a valid ground-to-inventory transition (item removed from `groundItemID`) or paid vendor-to-inventory transition (matching gold expenditure in a town window), allowing legal repeat unique drops across Nightmare/Hell and DevilutionX ID reallocations while catching floor/inventory/unpaid-vendor dupes.
   - Enforces level cap (`<= 50`), monotonic `_pExperience` consistent with `_pLevel`, and class base-stat ceilings.
8. **Rule #8 — No Maphacks & Blind Unidentified Items:**
   All `FrameUpdate` payloads delivered to the agent are scrubbed by `sanitize_frame()` using DevilutionX's exact `isOnScreen` tile visibility diamond (closing `WM_DIABSETLVL` and offscreen leaks), and any item with `_iIdentified == 0` on the ground, inventory, belt, or equipped slots has hidden magical prefix/suffix IDs, `_iIName`, cursed flags, and unrevealed stat modifiers stripped/zeroed before forwarding over `agent_net`.
9. **Rule #9 — Cumulative Scoring & Anti-Stall Watchdog:**
   Runs are committed prior to Frame 0 (`Official (Real DevilutionX Only)` runs are kept strictly separate from `Simulator` runs). Agents are scored cumulatively across all committed runs (including `ABORTED`, `STALLED`, `TIMEOUT`, and `DISQUALIFIED`). The proxy Anti-Stall Watchdog finalizes & scores a run cleanly (`STALLED`) after `300s` wall or `6000` ticks without XP gain, new fog-of-war `dPiece` tile reveal, or floor change, and enforces configurable hard run wall (`--max-run-wall-seconds`, default `10800s`) and cumulative think-time (`--max-think-time-seconds`, default `1200s`) caps (`TIMEOUT`).
10. **Rule #10 — Multiplayer Mode & Server-Controlled Execution:**
    Requires `gameMode == 1` and `pauseMode == 0` on every frame; allows client `SetFPS >= 20` (clamping `> 255` to `255`), blocks `SetFPS < 20` and `ToggleMenu` in Official mode while supporting proxy-injected `--server-tps` (`1..255`) and `--tick-stride` with early interrupts on HP loss, new visible monsters, or floor changes.
11. **Rule #11 — Standardized Engine Foundation & Attestation:**
    Requires DevilutionX + DAPI attestation (`--engine-binary`, `--diabdat-mpq`, and `--config-ini` validated against [`docker/official_diablo.ini`](../docker/official_diablo.ini) with `--diablo` enabled and QoL toggles disabled), sealing SHA-256 checksums into the hash-chained SQLite receipt ledger.
