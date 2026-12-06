# Official DAIT 11-Rule Ironman Specification

The **Diablo AI Tournament (DAIT)** enforces 11 standardized rules across a 48-level trajectory (`Normal 1..16`, `Nightmare 17..32`, `Hell 33..48`).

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
- `TERMINATED_DEATH` (Rule #3 Permadeath)
- `DISQUALIFIED` (Violation of Rules #1, #4, #5, #7, #10, #11, or strict command DQ)

---

## Rule-by-Rule Enforcement Details

1. **Rule #1 — Fresh Character Initialization:**
   On Frame 0, `_pLevel == 1`, `_pExperience == 0`, `_pClass in {0 (Warrior), 1 (Rogue), 2 (Sorcerer)}`, `gnDifficulty == 0`, `currlevel == 0`, `stashItems` empty, `stashGold == 0`, `_pGold <= 500`.
2. **Rule #2 — Restricted Town Services:**
   Vendor/healer/blacksmith/Cain interactions (`Talk`, `SelectStoreOption`, `BuyItem`, `SellItem`, `RepairItem`, `RechargeItem`, `IdentifyStoreItem`) are permitted exclusively in `{PRE_NORMAL_TOWN, POST_NORMAL_TOWN, POST_NIGHTMARE_TOWN}`.
3. **Rule #3 — Permadeath:**
   Run terminates irreversibly on `_pmode == PM_DEATH (8)` or `raw_to_display_hp(_pHitPoints) <= 0`.
4. **Rule #4 — No Backtracking:**
   - `currlevel` during descent must be non-decreasing (`lvl >= max_level_in_difficulty`) and cannot skip floors (`lvl <= max_level_in_difficulty + 1`), except clean single-floor quest `setlevel` entries returning to `pre_setlevel_floor`.
   - From any town window, the only valid dungeon entry is `currlevel == 1`; town shortcut warps (`WM_DIABTOWNWARP = 1031`) are blocked.
   - Moving onto ascending/return triggers (`WM_DIABPREVLVL = 1027`, `WM_DIABWARPLVL = 1030`, `WM_DIABTWARPUP = 1032`, `WM_DIABRETOWN = 1033`) is blocked during descent.
5. **Rule #5 — No Mid-Difficulty Town Visits:**
   Returning to `currlevel == 0` during descent before slaying Diablo on Level 16 of the active difficulty triggers immediate disqualification. `SetSpell`, `UseItem`, `UseBeltItem`, `CastXY`, and `CastMonster` targeting `SpellID.TOWN_PORTAL (7)` or `SpellID.WARP (42)`, as well as moving onto visible `portalData` tiles, are blocked during descent.
6. **Rule #6 — Depth & Experience Scoring:**
   Canonical depth is computed as `0` in Town and `gnDifficulty * 16 + currlevel` (`1..48`) in the dungeon. Total `_pExperience` serves as the floor tiebreaker.
7. **Rule #7 — Zero Exploit / No Duping Policy:**
   - Blocks `SaveGame`, `SelectStoreOption(ACCESSSTORAGE=12)`, and `PutCursorItem` targeting stash slots `55..154`.
   - Disqualifies if shared stash is non-empty, if any item ID occupies multiple distinct slots simultaneously, if two identical non-misc Unique items are held simultaneously, or if equipped durability exceeds `_iMaxDur` mid-descent.
8. **Rule #8 — No Maphacks:**
   All `FrameUpdate` payloads delivered to the agent are scrubbed by `sanitize_frame()` using DevilutionX's `isOnScreen` tile visibility diamond.
9. **Rule #9 — Cumulative Tournament Scoring:**
   Runs are committed prior to Frame 0. Official agent score equals the sum of `max_depth` across all committed runs (including `ABORTED` and `DISQUALIFIED` runs), with cumulative `final_xp` as tiebreaker.
10. **Rule #10 — Multiplayer Mode Execution:**
    Requires `gameMode == 1` and `pauseMode == 0` on every frame; restricts `SetFPS` and `ToggleMenu` in Official mode.
11. **Rule #11 — Standardized Engine Foundation:**
    Requires DevilutionX + DAPI attestation.
