"""Strict 11-Rule Ironman Enforcer (`IronmanEnforcer`) for DAIT.

Implements the official Diablo AI Tournament (DAIT) Ironman ruleset as a
deterministic state machine (`IronmanPhase`) + per-tick invariant checker +
pre-forwarding command gate.
"""

from __future__ import annotations

from collections import Counter

from dait.constants import (
    CLASS_MAX_BASE_STATS,
    DIABLO_BOSS_NAME,
    DIFFICULTY_MIN_LEVEL,
    DIFFICULTY_MIN_XP,
    DIFFICULTY_NAMES,
    DUR_INDESTRUCTIBLE,
    EXPECTED_ENGINE_NAME,
    FORBIDDEN_DESCENT_SPELLS,
    FORBIDDEN_DESCENT_TRIGGERS,
    LEGAL_IRONMAN_CLASSES,
    LEVELS_PER_DIFFICULTY,
    MAX_EXPERIENCE,
    MAX_PLAYER_LEVEL,
    SIMULATOR_ENGINE_NAME,
    Difficulty,
    EquipSlot,
    ItemMiscId,
    ItemQuality,
    ItemType,
    MonsterMode,
    PlayerMode,
    StoreOption,
    TriggerType,
    canonical_depth,
    is_official_devilutionx_engine,
    min_xp_for_level,
    raw_to_display_hp,
)
from dait.proto import command_pb2, game_pb2
from dait.rules.models import (
    CommandGateResult,
    EnforcementMode,
    FrameValidationResult,
    IronmanPhase,
    RuleViolation,
)

# Town-service commands prohibited outside the 3 discrete town windows (Rule #2)
_TOWN_SERVICE_COMMANDS = frozenset(
    {
        "talk",
        "option",
        "buyItem",
        "sellItem",
        "rechargeItem",
        "repairItem",
        "identifyStoreItem",
    }
)


class IronmanEnforcer:
    """Enforces all 11 official DAIT Ironman rules over live DAPI streams."""

    def __init__(
        self,
        *,
        mode: EnforcementMode = EnforcementMode.OFFICIAL,
        strict_dq_on_command_violation: bool = False,
        engine_name: str = EXPECTED_ENGINE_NAME,
        resume_phase: IronmanPhase = IronmanPhase.PRE_NORMAL_TOWN,
        resume_difficulty: int = Difficulty.NORMAL,
        resume_max_depth: int = 0,
        resume_killed_difficulties: set[int] | None = None,
    ) -> None:
        self.mode = mode
        self.strict_dq_on_command_violation = strict_dq_on_command_violation
        self.engine_name = engine_name

        self.phase: IronmanPhase = resume_phase
        self.current_difficulty: int = resume_difficulty
        self.max_level_in_difficulty: int = (
            0
            if resume_phase.is_town_window
            else (resume_max_depth - resume_difficulty * LEVELS_PER_DIFFICULTY)
        )
        self.max_depth_overall: int = resume_max_depth
        self.diablo_killed_difficulties: set[int] = set(resume_killed_difficulties or set())
        self.final_xp: int = 0
        self.final_level: int = 1
        self.initial_validated: bool = resume_phase != IronmanPhase.PRE_NORMAL_TOWN
        self.in_setlevel: bool = False
        self.pre_setlevel_floor: int = 0
        self.violations: list[RuleViolation] = []
        self.difficulty_gate_flags: list[str] = []
        self._flagged_gate_kills: set[int] = set()
        self._last_repair_allowed: bool = resume_phase.is_town_window
        self._prev_durability_by_item_id: dict[int, int] = {}

    @property
    def ironman_clear(self) -> bool:
        return self.phase == IronmanPhase.VICTORY

    @property
    def difficulties_beaten(self) -> int:
        return len(self.diablo_killed_difficulties)

    def _warn(
        self,
        rule_id: int,
        rule_name: str,
        frame_index: int,
        depth: int,
        detail: str,
        command_type: str | None = None,
    ) -> RuleViolation:
        v = RuleViolation(
            rule_id=rule_id,
            rule_name=rule_name,
            severity="WARNING",
            frame_index=frame_index,
            depth=depth,
            detail=detail,
            command_type=command_type,
        )
        self.violations.append(v)
        return v

    def _dq(
        self,
        rule_id: int,
        rule_name: str,
        frame_index: int,
        depth: int,
        detail: str,
        command_type: str | None = None,
    ) -> RuleViolation:
        v = RuleViolation(
            rule_id=rule_id,
            rule_name=rule_name,
            severity="DISQUALIFY",
            frame_index=frame_index,
            depth=depth,
            detail=detail,
            command_type=command_type,
        )
        self.violations.append(v)
        self.phase = IronmanPhase.DISQUALIFIED
        return v

    def _local_player(self, frame: game_pb2.FrameUpdate):
        for p in frame.playerData:
            if p.pnum == frame.player:
                return p
        return None

    def validate_frame(
        self,
        frame: game_pb2.FrameUpdate,
        frame_index: int,
    ) -> FrameValidationResult:
        """Validate all state invariants (Rules #1-#11) on an authoritative `FrameUpdate`."""
        if self.phase.is_terminal:
            return FrameValidationResult(
                valid=self.phase != IronmanPhase.DISQUALIFIED,
                phase=self.phase,
                depth=self.max_depth_overall,
                xp=self.final_xp,
                terminal=True,
                ironman_clear=self.ironman_clear,
                difficulty_gate_flags=list(self.difficulty_gate_flags),
            )

        frame_violations: list[RuleViolation] = []
        player = self._local_player(frame)
        depth = 0 if frame.setlevel else canonical_depth(frame.gnDifficulty, frame.currlevel)

        if player is None:
            v = self._dq(
                11,
                "Standardized Engine Foundation",
                frame_index,
                self.max_depth_overall,
                "FrameUpdate missing local player record",
            )
            frame_violations.append(v)
            return FrameValidationResult(
                valid=False,
                phase=self.phase,
                depth=self.max_depth_overall,
                xp=self.final_xp,
                violations=frame_violations,
                terminal=True,
                ironman_clear=False,
                difficulty_gate_flags=list(self.difficulty_gate_flags),
            )

        self.final_xp = max(self.final_xp, int(player._pExperience))
        self.final_level = max(self.final_level, int(player._pLevel))

        # Rule #10: Multiplayer Mode Execution & No Pause Exploit
        if frame.gameMode != 1:
            frame_violations.append(
                self._dq(
                    10,
                    "Multiplayer Mode Execution",
                    frame_index,
                    depth,
                    f"Expected Multiplayer gameMode=1, observed gameMode={frame.gameMode}",
                )
            )
        if frame.pauseMode != 0:
            frame_violations.append(
                self._dq(
                    10,
                    "Multiplayer Mode Execution",
                    frame_index,
                    depth,
                    f"Game pausing is prohibited in Ironman (pauseMode={frame.pauseMode})",
                )
            )

        # Rule #11: Standardized Engine Foundation (Real DevilutionX required for Official mode)
        if self.mode == EnforcementMode.OFFICIAL:
            if not is_official_devilutionx_engine(self.engine_name):
                frame_violations.append(
                    self._dq(
                        11,
                        "Standardized Engine Foundation",
                        frame_index,
                        depth,
                        (
                            f"Engine '{self.engine_name}' rejected in OFFICIAL mode; "
                            f"real {EXPECTED_ENGINE_NAME} required (simulator runs do not count)"
                        ),
                    )
                )
        else:
            lower_eng = (self.engine_name or "").strip().lower()
            if not (
                is_official_devilutionx_engine(self.engine_name)
                or lower_eng == SIMULATOR_ENGINE_NAME.lower()
                or "simulator" in lower_eng
            ):
                frame_violations.append(
                    self._dq(
                        11,
                        "Standardized Engine Foundation",
                        frame_index,
                        depth,
                        f"Unrecognized engine '{self.engine_name}'; {EXPECTED_ENGINE_NAME} or {SIMULATOR_ENGINE_NAME} required",
                    )
                )

        if self.phase == IronmanPhase.DISQUALIFIED:
            return FrameValidationResult(
                valid=False,
                phase=self.phase,
                depth=self.max_depth_overall,
                xp=self.final_xp,
                violations=frame_violations,
                terminal=True,
                ironman_clear=False,
                difficulty_gate_flags=list(self.difficulty_gate_flags),
            )

        # Rule #1: Fresh Character Initialization on frame 0
        if not self.initial_validated:
            bad_reasons: list[str] = []
            if player._pLevel != 1:
                bad_reasons.append(f"_pLevel={player._pLevel} (expected 1)")
            if player._pExperience != 0:
                bad_reasons.append(f"_pExperience={player._pExperience} (expected 0)")
            if player._pClass not in LEGAL_IRONMAN_CLASSES:
                bad_reasons.append(f"_pClass={player._pClass} (must be Warrior/Rogue/Sorcerer 0..2)")
            if frame.gnDifficulty != Difficulty.NORMAL:
                bad_reasons.append(f"gnDifficulty={frame.gnDifficulty} (must start on Normal=0)")
            if frame.currlevel != 0:
                bad_reasons.append(f"currlevel={frame.currlevel} (must start in Town=0)")
            if len(frame.stashItems) > 0 or frame.stashGold > 0:
                bad_reasons.append("shared stash must be empty at fresh character start")
            if player._pGold > 500:
                bad_reasons.append(f"starting gold={player._pGold} exceeds fresh character limit (500)")

            if bad_reasons:
                frame_violations.append(
                    self._dq(
                        1,
                        "Fresh Character Initialization",
                        frame_index,
                        depth,
                        "Invalid starting character state: " + "; ".join(bad_reasons),
                    )
                )
                return FrameValidationResult(
                    valid=False,
                    phase=self.phase,
                    depth=self.max_depth_overall,
                    xp=self.final_xp,
                    violations=frame_violations,
                    terminal=True,
                    ironman_clear=False,
                    difficulty_gate_flags=list(self.difficulty_gate_flags),
                )
            self.initial_validated = True

        # Rule #7: Zero Exploit / No Duping Policy
        self._check_zero_exploit(frame, player, frame_index, depth, frame_violations)
        if self.phase == IronmanPhase.DISQUALIFIED:
            return FrameValidationResult(
                valid=False,
                phase=self.phase,
                depth=self.max_depth_overall,
                xp=self.final_xp,
                violations=frame_violations,
                terminal=True,
                ironman_clear=False,
                difficulty_gate_flags=list(self.difficulty_gate_flags),
            )

        # Rule #3: Permadeath check
        display_hp = raw_to_display_hp(player._pHitPoints)
        if player._pmode == PlayerMode.PM_DEATH or display_hp <= 0:
            self.phase = IronmanPhase.TERMINATED_DEATH
            return FrameValidationResult(
                valid=True,
                phase=self.phase,
                depth=self.max_depth_overall,
                xp=self.final_xp,
                violations=frame_violations,
                terminal=True,
                ironman_clear=False,
                difficulty_gate_flags=list(self.difficulty_gate_flags),
            )

        # Check progression & Rules #4 / #5 / #6
        self._validate_progression(frame, player, frame_index, depth, frame_violations)
        if self.phase == IronmanPhase.DISQUALIFIED:
            return FrameValidationResult(
                valid=False,
                phase=self.phase,
                depth=self.max_depth_overall,
                xp=self.final_xp,
                violations=frame_violations,
                terminal=True,
                ironman_clear=False,
                difficulty_gate_flags=list(self.difficulty_gate_flags),
            )

        # Check Diablo slain on floor 16 of the current difficulty (Rules #2, #5, #6)
        if not frame.setlevel and frame.currlevel == LEVELS_PER_DIFFICULTY:
            for m in frame.monsterData:
                if DIABLO_BOSS_NAME in m.name.lower() and m.mode == MonsterMode.DEATH:
                    diff_killed = int(frame.gnDifficulty)
                    newly_killed = diff_killed not in self.diablo_killed_difficulties
                    self.diablo_killed_difficulties.add(diff_killed)
                    if diff_killed == Difficulty.HELL:
                        self.phase = IronmanPhase.VICTORY
                        self.max_depth_overall = 48
                        return FrameValidationResult(
                            valid=True,
                            phase=self.phase,
                            depth=self.max_depth_overall,
                            xp=self.final_xp,
                            violations=frame_violations,
                            terminal=True,
                            ironman_clear=True,
                            difficulty_gate_flags=list(self.difficulty_gate_flags),
                        )
                    if (
                        newly_killed
                        and diff_killed in (Difficulty.NORMAL, Difficulty.NIGHTMARE)
                        and diff_killed not in self._flagged_gate_kills
                    ):
                        next_diff = diff_killed + 1
                        min_lvl = DIFFICULTY_MIN_LEVEL[next_diff]
                        min_xp = DIFFICULTY_MIN_XP[next_diff]
                        plvl = int(player._pLevel)
                        pxp = int(player._pExperience)
                        if plvl < min_lvl or pxp < min_xp:
                            self._flagged_gate_kills.add(diff_killed)
                            diff_name = DIFFICULTY_NAMES.get(diff_killed, str(diff_killed))
                            next_name = DIFFICULTY_NAMES.get(next_diff, str(next_diff))
                            flag_msg = (
                                f"DIFFICULTY_GATE_ISSUE: {diff_name} Diablo slain at clvl {plvl} "
                                f"({pxp:,} XP), below Multiplayer {next_name} entry gate "
                                f"(requires clvl {min_lvl} / {min_xp:,} XP)"
                            )
                            self.difficulty_gate_flags.append(flag_msg)
                            frame_violations.append(
                                self._warn(
                                    6,
                                    "Difficulty Entry Gates",
                                    frame_index,
                                    depth,
                                    flag_msg,
                                )
                            )
                    break

        return FrameValidationResult(
            valid=True,
            phase=self.phase,
            depth=self.max_depth_overall,
            xp=self.final_xp,
            violations=frame_violations,
            terminal=False,
            ironman_clear=False,
            difficulty_gate_flags=list(self.difficulty_gate_flags),
        )

    def _check_zero_exploit(
        self,
        frame: game_pb2.FrameUpdate,
        player,
        frame_index: int,
        depth: int,
        out_violations: list[RuleViolation],
    ) -> None:
        # 1. Shared stash must NEVER hold items or gold in Ironman
        if len(frame.stashItems) > 0 or frame.stashGold > 0:
            out_violations.append(
                self._dq(
                    7,
                    "Zero Exploit / No Duping Policy",
                    frame_index,
                    depth,
                    f"Shared stash accessed/non-empty mid-run (stashItems={len(frame.stashItems)}, stashGold={frame.stashGold})",
                )
            )
            return

        # 2. Check duplicate item IDs across local player slots and ground
        slot_ids: list[tuple[str, int]] = []
        for idx, item_id in enumerate(player.InvBody):
            if item_id >= 0:
                slot_ids.append((f"InvBody[{idx}]", item_id))
        for idx, item_id in enumerate(player.InvList):
            if item_id >= 0:
                slot_ids.append((f"InvList[{idx}]", item_id))
        for idx, item_id in enumerate(player.SpdList):
            if item_id >= 0:
                slot_ids.append((f"SpdList[{idx}]", item_id))
        if player.HoldItem >= 0:
            slot_ids.append(("HoldItem", player.HoldItem))
        for item_id in frame.groundItemID:
            if item_id >= 0:
                slot_ids.append(("Ground", item_id))

        id_counts = Counter(item_id for _, item_id in slot_ids)
        duped_ids = [iid for iid, count in id_counts.items() if count > 1]
        if duped_ids:
            locations = [loc for loc, iid in slot_ids if iid in duped_ids]
            out_violations.append(
                self._dq(
                    7,
                    "Zero Exploit / No Duping Policy",
                    frame_index,
                    depth,
                    f"Duplicate item ID(s) {duped_ids} detected across slots {locations}",
                )
            )
            return

        # 3. Check duplicate unique items held by the player (unique items cannot duplicate in one run)
        items_by_id = {it.ID: it for it in frame.itemData}
        held_ids = [iid for loc, iid in slot_ids if loc != "Ground"]
        unique_names: Counter[str] = Counter()
        for iid in held_ids:
            it = items_by_id.get(iid)
            if (
                it is not None
                and it._iMagical == ItemQuality.UNIQUE
                and it._itype != ItemType.MISC
                and (it._iIName or it._iName)
            ):
                uname = it._iIName or it._iName
                unique_names[uname] += 1
        duped_uniques = [name for name, c in unique_names.items() if c > 1]
        if duped_uniques:
            out_violations.append(
                self._dq(
                    7,
                    "Zero Exploit / No Duping Policy",
                    frame_index,
                    depth,
                    f"Duplicate unique item(s) held simultaneously (duping exploit): {duped_uniques}",
                )
            )
            return

        # 4. Check unexplainable durability restoration during descent (Rule #2 / #7)
        if self.phase.is_descent:
            for loc, iid in slot_ids:
                if not loc.startswith("InvBody"):
                    continue
                it = items_by_id.get(iid)
                if it is None or it._iMaxDur == DUR_INDESTRUCTIBLE or it._iDurability == DUR_INDESTRUCTIBLE:
                    continue
                if it._iDurability > it._iMaxDur and it._iMaxDur > 0:
                    out_violations.append(
                        self._dq(
                            7,
                            "Zero Exploit / No Duping Policy",
                            frame_index,
                            depth,
                            f"Item {iid} ({it._iName}) durability {it._iDurability} exceeds max {it._iMaxDur}",
                        )
                    )
                    return

        # 5. Authentic Diablo 1 level cap (1..50), ExpLvlsTbl consistency, and class base-stat caps
        plvl = int(player._pLevel)
        pxp = int(player._pExperience)
        if plvl < 1 or plvl > MAX_PLAYER_LEVEL:
            out_violations.append(
                self._dq(
                    7,
                    "Zero Exploit / No Duping Policy",
                    frame_index,
                    depth,
                    f"Illegal character level _pLevel={plvl} (Diablo 1 valid range is 1..{MAX_PLAYER_LEVEL})",
                )
            )
            return
        if pxp < 0 or pxp > MAX_EXPERIENCE:
            out_violations.append(
                self._dq(
                    7,
                    "Zero Exploit / No Duping Policy",
                    frame_index,
                    depth,
                    f"Illegal character XP _pExperience={pxp:,} (Diablo 1 cap is {MAX_EXPERIENCE:,})",
                )
            )
            return
        req_xp = min_xp_for_level(plvl)
        if pxp < req_xp:
            out_violations.append(
                self._dq(
                    7,
                    "Zero Exploit / No Duping Policy",
                    frame_index,
                    depth,
                    f"Level/XP inconsistency: _pLevel={plvl} requires >= {req_xp:,} XP, observed {pxp:,}",
                )
            )
            return

        caps = CLASS_MAX_BASE_STATS.get(int(player._pClass))
        if caps is not None:
            stat_checks = (
                ("_pBaseStr", int(player._pBaseStr), caps["str"]),
                ("_pBaseMag", int(player._pBaseMag), caps["mag"]),
                ("_pBaseDex", int(player._pBaseDex), caps["dex"]),
                ("_pBaseVit", int(player._pBaseVit), caps["vit"]),
            )
            exceeded = [
                f"{stat_name}={val} (cap {cap})"
                for stat_name, val, cap in stat_checks
                if val < 0 or val > cap
            ]
            if exceeded:
                out_violations.append(
                    self._dq(
                        7,
                        "Zero Exploit / No Duping Policy",
                        frame_index,
                        depth,
                        f"Base attribute(s) exceed Diablo 1 class cap (class={player._pClass}): "
                        + ", ".join(exceeded),
                    )
                )
                return

    def _validate_progression(
        self,
        frame: game_pb2.FrameUpdate,
        player,
        frame_index: int,
        depth: int,
        out_violations: list[RuleViolation],
    ) -> None:
        diff = int(frame.gnDifficulty)
        lvl = int(frame.currlevel)

        # Handle optional single-floor quest setlevels (e.g., Skeleton King's Tomb, Chamber of Bone)
        if frame.setlevel:
            if self.phase.is_town_window:
                out_violations.append(
                    self._dq(
                        4,
                        "No Backtracking",
                        frame_index,
                        depth,
                        f"Illegal transition directly from Town to setlevel={lvl}",
                    )
                )
                return
            if not self.in_setlevel:
                self.in_setlevel = True
                self.pre_setlevel_floor = self.max_level_in_difficulty
            return

        if self.in_setlevel:
            # Exiting a setlevel must return to the exact floor from which it was entered
            self.in_setlevel = False
            if diff != self.current_difficulty or lvl != self.pre_setlevel_floor:
                out_violations.append(
                    self._dq(
                        4,
                        "No Backtracking",
                        frame_index,
                        depth,
                        f"Exited setlevel onto diff={diff} lvl={lvl} (expected diff={self.current_difficulty} lvl={self.pre_setlevel_floor})",
                    )
                )
            return

        # Normal state transitions
        if self.phase.is_town_window:
            if diff != self.current_difficulty:
                out_violations.append(
                    self._dq(
                        4,
                        "No Backtracking",
                        frame_index,
                        depth,
                        f"Unexpected difficulty jump from {self.current_difficulty} to {diff} while in {self.phase.value}",
                    )
                )
                return
            if lvl == 0:
                return
            if lvl == 1:
                if self.phase == IronmanPhase.PRE_NORMAL_TOWN:
                    self.phase = IronmanPhase.NORMAL_DESCENT
                elif self.phase == IronmanPhase.POST_NORMAL_TOWN:
                    self.phase = IronmanPhase.NIGHTMARE_DESCENT
                elif self.phase == IronmanPhase.POST_NIGHTMARE_TOWN:
                    self.phase = IronmanPhase.HELL_DESCENT
                self.max_level_in_difficulty = 1
                self.max_depth_overall = max(self.max_depth_overall, canonical_depth(diff, 1))
                return
            out_violations.append(
                self._dq(
                    4,
                    "No Backtracking",
                    frame_index,
                    depth,
                    f"Town shortcut skip forbidden: entered currlevel={lvl} directly from Town (must enter Level 1)",
                )
            )
            return

        # Currently in a *_DESCENT phase
        if diff == self.current_difficulty:
            if lvl == 0:
                out_violations.append(
                    self._dq(
                        5,
                        "No Mid-Difficulty Town Visits",
                        frame_index,
                        depth,
                        f"Returned to Town (currlevel=0) mid-descent during difficulty={diff} (max_level={self.max_level_in_difficulty})",
                    )
                )
                return
            if lvl < self.max_level_in_difficulty:
                out_violations.append(
                    self._dq(
                        4,
                        "No Backtracking",
                        frame_index,
                        depth,
                        f"Backtracked from level {self.max_level_in_difficulty} to {lvl} on difficulty={diff}",
                    )
                )
                return
            if lvl > self.max_level_in_difficulty + 1:
                out_violations.append(
                    self._dq(
                        4,
                        "No Backtracking",
                        frame_index,
                        depth,
                        f"Illegal floor skip from level {self.max_level_in_difficulty} to {lvl}",
                    )
                )
                return
            self.max_level_in_difficulty = lvl
            self.max_depth_overall = max(self.max_depth_overall, canonical_depth(diff, lvl))
            return

        # Transitioning between difficulties after slaying Diablo on L16
        if (
            diff == self.current_difficulty + 1
            and lvl == 0
            and self.current_difficulty in self.diablo_killed_difficulties
        ):
            min_lvl = DIFFICULTY_MIN_LEVEL.get(diff, 1)
            min_xp = DIFFICULTY_MIN_XP.get(diff, 0)
            plvl = int(player._pLevel)
            pxp = int(player._pExperience)
            if plvl < min_lvl or pxp < min_xp:
                diff_name = DIFFICULTY_NAMES.get(diff, str(diff))
                gate_msg = (
                    f"DIFFICULTY_GATE_ISSUE: Attempted {diff_name} entry at clvl {plvl} "
                    f"({pxp:,} XP); Diablo 1 Multiplayer requires clvl {min_lvl} / {min_xp:,} XP"
                )
                if gate_msg not in self.difficulty_gate_flags:
                    self.difficulty_gate_flags.append(gate_msg)
                out_violations.append(
                    self._dq(
                        6,
                        "Difficulty Entry Gates",
                        frame_index,
                        depth,
                        gate_msg,
                    )
                )
                return
            self.current_difficulty = diff
            self.max_level_in_difficulty = 0
            if diff == Difficulty.NIGHTMARE:
                self.phase = IronmanPhase.POST_NORMAL_TOWN
            elif diff == Difficulty.HELL:
                self.phase = IronmanPhase.POST_NIGHTMARE_TOWN
            return

        out_violations.append(
            self._dq(
                5,
                "No Mid-Difficulty Town Visits",
                frame_index,
                depth,
                f"Illegal difficulty/level transition to diff={diff}, lvl={lvl} from phase={self.phase.value} (killed={sorted(self.diablo_killed_difficulties)})",
            )
        )

    def gate_command(
        self,
        cmd: command_pb2.Command,
        frame: game_pb2.FrameUpdate,
        frame_index: int,
    ) -> CommandGateResult:
        """Inspect and enforce Rules #2, #4, #5, #7, #10 on an outgoing agent `Command`."""
        cmd_name = cmd.WhichOneof("command")
        if cmd_name is None:
            return CommandGateResult(allowed=True)

        player = self._local_player(frame)
        depth = 0 if frame.setlevel else canonical_depth(frame.gnDifficulty, frame.currlevel)
        items_by_id = {it.ID: it for it in frame.itemData}

        def reject(rule_id: int, rule_name: str, detail: str) -> CommandGateResult:
            severity = "DISQUALIFY" if self.strict_dq_on_command_violation else "BLOCK"
            v = RuleViolation(
                rule_id=rule_id,
                rule_name=rule_name,
                severity=severity,
                frame_index=frame_index,
                depth=depth,
                detail=detail,
                command_type=cmd_name,
            )
            self.violations.append(v)
            if self.strict_dq_on_command_violation:
                self.phase = IronmanPhase.DISQUALIFIED
                return CommandGateResult(allowed=False, disqualified=True, violation=v)
            return CommandGateResult(allowed=False, disqualified=False, violation=v)

        # Rule #7: Never allow SaveGame or Stash interaction
        if cmd_name == "saveGame":
            return reject(7, "Zero Exploit / No Duping Policy", "SaveGame is prohibited in Ironman")

        if cmd_name == "option" and cmd.option.option == StoreOption.ACCESSSTORAGE:
            return reject(7, "Zero Exploit / No Duping Policy", "Stash access (ACCESSSTORAGE) is prohibited")

        if cmd_name == "putCursorItem" and cmd.putCursorItem.target >= EquipSlot.STASH1:
            return reject(
                7,
                "Zero Exploit / No Duping Policy",
                f"Placing items into Stash slot {cmd.putCursorItem.target} is prohibited",
            )

        # Rule #10: In official and simulator evaluation modes, disallow engine FPS tampering or pause-menu toggling
        if self.mode in {EnforcementMode.OFFICIAL, EnforcementMode.SIMULATOR}:
            if cmd_name == "setFPS":
                return reject(10, "Multiplayer Mode Execution", "SetFPS is restricted in evaluation mode")
            if cmd_name == "toggleMenu":
                return reject(10, "Multiplayer Mode Execution", "ToggleMenu is prohibited in evaluation mode")

        # Rule #2: Town Services allowed ONLY during the 3 discrete town windows
        if cmd_name in _TOWN_SERVICE_COMMANDS and not self.phase.is_town_window:
            return reject(
                2,
                "Restricted Town Services",
                f"Town service command '{cmd_name}' blocked in phase {self.phase.value}",
            )

        # Rules #4 & #5 during descent
        if self.phase.is_descent:
            if cmd_name == "setSpell" and cmd.setSpell.spellID in FORBIDDEN_DESCENT_SPELLS:
                return reject(
                    5,
                    "No Mid-Difficulty Town Visits",
                    f"Readying forbidden Town Portal/Warp spell ({cmd.setSpell.spellID}) is blocked",
                )

            if cmd_name in {"useItem", "useBeltItem"}:
                item_id = -1
                if cmd_name == "useItem":
                    item_id = cmd.useItem.ID
                elif player is not None and 0 <= cmd.useBeltItem.slot < len(player.SpdList):
                    item_id = player.SpdList[cmd.useBeltItem.slot]
                it = items_by_id.get(item_id)
                if it is not None and (
                    it._iSpell in FORBIDDEN_DESCENT_SPELLS
                    or (it._iMiscId in {ItemMiscId.IMISC_SCROLL, ItemMiscId.IMISC_SCROLLT} and it._iSpell in FORBIDDEN_DESCENT_SPELLS)
                ):
                    return reject(
                        5,
                        "No Mid-Difficulty Town Visits",
                        f"Using Town Portal scroll/staff (item_id={item_id}) is blocked mid-descent",
                    )

            if cmd_name in {"castXY", "castMonster"} and player is not None and player._pRSpell in FORBIDDEN_DESCENT_SPELLS:
                return reject(
                    5,
                    "No Mid-Difficulty Town Visits",
                    f"Casting Town Portal/Warp spell ({player._pRSpell}) is blocked mid-descent",
                )

            if cmd_name == "move":
                tx, ty = int(cmd.move.targetX), int(cmd.move.targetY)
                # Block walking into open town portals
                for pt in frame.portalData:
                    if max(abs(tx - pt.x), abs(ty - pt.y)) <= 1:
                        return reject(
                            5,
                            "No Mid-Difficulty Town Visits",
                            f"Moving onto Town Portal at ({pt.x}, {pt.y}) is blocked mid-descent",
                        )
                # Block walking into ascending stairs or upward warps
                for trig in frame.triggerData:
                    if trig.type in FORBIDDEN_DESCENT_TRIGGERS and max(abs(tx - trig.x), abs(ty - trig.y)) <= 1:
                        return reject(
                            4,
                            "No Backtracking",
                            f"Moving toward ascending trigger type={trig.type} at ({trig.x}, {trig.y}) is blocked",
                        )

        # Rule #4 during town windows: block town shortcut warps (Catacombs/Caves/Hell)
        if self.phase.is_town_window and cmd_name == "move":
            tx, ty = int(cmd.move.targetX), int(cmd.move.targetY)
            for trig in frame.triggerData:
                if trig.type == TriggerType.WM_DIABTOWNWARP and max(abs(tx - trig.x), abs(ty - trig.y)) <= 1:
                    return reject(
                        4,
                        "No Backtracking",
                        f"Town shortcut warp at ({trig.x}, {trig.y}) is blocked; must enter Cathedral Level 1",
                    )

        return CommandGateResult(allowed=True)
