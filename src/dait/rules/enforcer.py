"""Strict 11-Rule Ironman Enforcer (`IronmanEnforcer`) for DAIT.

Implements the official Diablo AI Tournament (DAIT) Ironman ruleset as a
deterministic state machine (`IronmanPhase`) + per-tick invariant checker +
pre-forwarding command gate.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from typing import Any

from dait.constants import (
    CLASS_MAX_BASE_STATS,
    DEFAULT_MAX_TOWN_WINDOW_TICKS,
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
    ItemType,
    MonsterMode,
    PlayerMode,
    StoreOption,
    TriggerType,
    canonical_depth,
    is_official_devilutionx_engine,
    min_xp_for_level,
    raw_to_display_hp,
    to_signed_int32,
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


def _item_base_sig(it: Any) -> tuple[int, int, int, str, int]:
    """Canonical base signature used to match ground/store items across runtime ID reallocation."""
    return (
        to_signed_int32(int(it._itype)),
        to_signed_int32(int(it._iMiscId)),
        to_signed_int32(int(it._iMagical)),
        str(it._iName or "").strip().lower(),
        to_signed_int32(int(it.IDidx)),
    )


def _canonical_item_tuple(it: Any) -> list[Any]:
    itype = to_signed_int32(int(it._itype))
    gold_val = to_signed_int32(int(it._iValue)) if itype == ItemType.GOLD else 0
    return [
        itype,
        to_signed_int32(int(it._iMiscId)),
        to_signed_int32(int(it._iMagical)),
        bool(it._iIdentified),
        str(it._iName or ""),
        str(it._iIName or ""),
        to_signed_int32(int(it.IDidx)),
        to_signed_int32(int(it._iMinDam)),
        to_signed_int32(int(it._iMaxDam)),
        to_signed_int32(int(it._iAC)),
        to_signed_int32(int(it._iDurability)),
        to_signed_int32(int(it._iMaxDur)),
        to_signed_int32(int(it._iCharges)),
        to_signed_int32(int(it._iMaxCharges)),
        to_signed_int32(int(it._iSpell)),
        gold_val,
        to_signed_int32(int(it._iPrePower)),
        to_signed_int32(int(it._iSufPower)),
        to_signed_int32(int(it._iFlags)),
        to_signed_int32(int(it._iPLDam)),
        to_signed_int32(int(it._iPLToHit)),
        to_signed_int32(int(it._iPLAC)),
        to_signed_int32(int(it._iPLStr)),
        to_signed_int32(int(it._iPLMag)),
        to_signed_int32(int(it._iPLDex)),
        to_signed_int32(int(it._iPLVit)),
        to_signed_int32(int(it._iPLFR)),
        to_signed_int32(int(it._iPLLR)),
        to_signed_int32(int(it._iPLMR)),
        to_signed_int32(int(it._iPLMana)),
        to_signed_int32(int(it._iPLHP)),
        to_signed_int32(int(it._iPLDamMod)),
        to_signed_int32(int(it._iPLGetHit)),
        to_signed_int32(int(it._iPLLight)),
        to_signed_int32(int(it._iSplLvlAdd)),
        to_signed_int32(int(it._iFMinDam)),
        to_signed_int32(int(it._iFMaxDam)),
        to_signed_int32(int(it._iLMinDam)),
        to_signed_int32(int(it._iLMaxDam)),
    ]


def compute_character_state_hash(frame: game_pb2.FrameUpdate) -> str:
    """Compute a deterministic SHA-256 hash of invariant local-player state across difficulty transitions."""
    player = None
    for p in frame.playerData:
        if p.pnum == frame.player:
            player = p
            break
    if player is None:
        return hashlib.sha256(b"missing-player").hexdigest()

    items_by_id = {int(it.ID): it for it in frame.itemData}
    inv_body = [
        [idx, _canonical_item_tuple(items_by_id[int(iid)])]
        for idx, iid in enumerate(player.InvBody)
        if int(iid) >= 0 and int(iid) in items_by_id
    ]
    inv_list = sorted(
        _canonical_item_tuple(items_by_id[int(iid)])
        for iid in player.InvList
        if int(iid) >= 0 and int(iid) in items_by_id
    )
    spd_list = sorted(
        _canonical_item_tuple(items_by_id[int(iid)])
        for iid in player.SpdList
        if int(iid) >= 0 and int(iid) in items_by_id
    )
    hold_item = (
        _canonical_item_tuple(items_by_id[int(player.HoldItem)])
        if int(player.HoldItem) >= 0 and int(player.HoldItem) in items_by_id
        else None
    )
    spl_lvl = [
        [idx, to_signed_int32(int(val))]
        for idx, val in enumerate(player._pSplLvl)
        if to_signed_int32(int(val)) > 0
    ]

    payload = {
        "hero_class": int(player._pClass),
        "name": str(player._pName or ""),
        "level": int(player._pLevel),
        "xp": int(player._pExperience),
        "gold": to_signed_int32(int(player._pGold)),
        "base_str": to_signed_int32(int(player._pBaseStr)),
        "base_mag": to_signed_int32(int(player._pBaseMag)),
        "base_dex": to_signed_int32(int(player._pBaseDex)),
        "base_vit": to_signed_int32(int(player._pBaseVit)),
        "stat_pts": to_signed_int32(int(player._pStatPts)),
        "max_hp": raw_to_display_hp(player._pMaxHP),
        "max_mana": raw_to_display_hp(player._pMaxMana),
        "mem_spells": int(player._pMemSpells),
        "spl_lvl": spl_lvl,
        "inv_body": inv_body,
        "inv_list": inv_list,
        "spd_list": spd_list,
        "hold_item": hold_item,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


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
        max_town_window_ticks: int | None = DEFAULT_MAX_TOWN_WINDOW_TICKS,
        resume_expected_state_hash: str | None = None,
        resume_closed_town_windows: set[IronmanPhase] | None = None,
        resume_town_window_sessions: dict[IronmanPhase, int] | None = None,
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
        self.nightmare_gate_reopens: int = 0
        self._last_repair_allowed: bool = resume_phase.is_town_window
        self._prev_durability_by_item_id: dict[int, int] = {}

        # P1 Town window single-session lock, tick cap, and cross-difficulty state hash
        self.max_town_window_ticks: int | None = (
            int(max_town_window_ticks)
            if (max_town_window_ticks is not None and int(max_town_window_ticks) > 0)
            else None
        )
        self.town_window_ticks: dict[IronmanPhase, int] = {}
        self.town_window_sessions: dict[IronmanPhase, int] = dict(resume_town_window_sessions or {})
        self.closed_town_windows: set[IronmanPhase] = set(resume_closed_town_windows or set())
        self._expected_transition_state_hash: str | None = resume_expected_state_hash
        self._last_descent_state_hash: str | None = None
        self.last_character_state_hash: str | None = None
        self.transition_hashes: list[dict[str, Any]] = []
        self._pending_resume_phase_check: bool = (
            resume_phase != IronmanPhase.PRE_NORMAL_TOWN
            or bool(resume_town_window_sessions)
            or bool(resume_closed_town_windows)
        )

        # P1 Item provenance tracking (ground-to-inventory and vendor-to-inventory)
        self._provenance_initialized: bool = False
        self._item_provenance: dict[int, dict[str, Any]] = {}
        self._prev_held_items: dict[int, tuple[int, int, int, str, int]] = {}
        self._prev_ground_items: dict[int, tuple[int, int, int, str, int]] = {}
        self._prev_store_items: dict[int, tuple[tuple[int, int, int, str, int], int]] = {}
        self._recent_store_items: dict[int, tuple[tuple[int, int, int, str, int], int]] = {}
        self._prev_gold: int = 0
        self._prev_was_town_window: bool = resume_phase.is_town_window

    @property
    def ironman_clear(self) -> bool:
        return self.phase == IronmanPhase.VICTORY

    @property
    def difficulties_beaten(self) -> int:
        return len(self.diablo_killed_difficulties)

    def export_transition_checkpoint(self) -> dict[str, Any]:
        """Export authoritative rule & character-state hash checkpoint for multi-session verification."""
        return {
            "phase": self.phase.value,
            "current_difficulty": self.current_difficulty,
            "max_depth_overall": self.max_depth_overall,
            "diablo_killed_difficulties": sorted(self.diablo_killed_difficulties),
            "expected_state_hash": self._last_descent_state_hash or self.last_character_state_hash,
            "closed_town_windows": [p.value for p in sorted(self.closed_town_windows, key=lambda x: x.value)],
            "town_window_sessions": {p.value: int(c) for p, c in self.town_window_sessions.items()},
        }

    def register_session_resume(self, target_phase: IronmanPhase, frame_index: int = 0) -> RuleViolation | None:
        """Enforce single-session lock when resuming into any town window phase."""
        self._pending_resume_phase_check = False
        if target_phase.is_town_window and (
            target_phase in self.closed_town_windows
            or self.town_window_sessions.get(target_phase, 0) >= 1
        ):
            return self._dq(
                2,
                "Restricted Town Services",
                frame_index,
                canonical_depth(self.current_difficulty, 0),
                f"Town window '{target_phase.value}' is locked to a single session; reconnecting/rerolling vendors is prohibited",
            )
        if target_phase.is_town_window:
            self.town_window_sessions[target_phase] = self.town_window_sessions.get(target_phase, 0) + 1
        return None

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

        if self._pending_resume_phase_check:
            viol = self.register_session_resume(self.phase, frame_index)
            if viol is not None:
                frame_violations.append(viol)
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
            self.town_window_sessions.setdefault(IronmanPhase.PRE_NORMAL_TOWN, 1)

        # Rule #7 static invariants (stash, duplicate slot IDs, descent durability, level/XP/stat caps)
        self._check_static_exploits(frame, player, frame_index, depth, frame_violations)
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

        # Check progression & Rules #2 / #4 / #5 / #6 (including single-session town lock & transition state hash)
        just_transitioned = self._validate_progression(frame, player, frame_index, depth, frame_violations)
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

        # Rule #7 item provenance check (allows cross-difficulty repeat Uniques via ground/vendor transitions)
        self._check_item_provenance(
            frame,
            player,
            frame_index,
            depth,
            frame_violations,
            reseed=just_transitioned,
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

        if self.phase.is_descent:
            h = compute_character_state_hash(frame)
            self.last_character_state_hash = h
            self._last_descent_state_hash = h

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

    def _check_static_exploits(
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

        items_by_id = {int(it.ID): it for it in frame.itemData}

        # 3. Check unexplainable durability overshoot during descent (Rule #2 / #7)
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

        # 4. Authentic Diablo 1 level cap (1..50), ExpLvlsTbl consistency, and class base-stat caps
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

    def _check_item_provenance(
        self,
        frame: game_pb2.FrameUpdate,
        player,
        frame_index: int,
        depth: int,
        out_violations: list[RuleViolation],
        *,
        reseed: bool = False,
    ) -> None:
        """Validate item creation/acquisition transitions (ground-to-inventory and paid vendor purchases)."""
        items_by_id = {int(it.ID): it for it in frame.itemData}

        curr_held: dict[int, tuple[int, int, int, str, int]] = {}
        held_raw_ids = list(player.InvBody) + list(player.InvList) + list(player.SpdList)
        if int(player.HoldItem) >= 0:
            held_raw_ids.append(int(player.HoldItem))
        for raw_iid in held_raw_ids:
            iid = int(raw_iid)
            if iid < 0:
                continue
            it = items_by_id.get(iid)
            if it is not None and to_signed_int32(int(it._itype)) == ItemType.GOLD:
                continue
            curr_held[iid] = _item_base_sig(it) if it is not None else (-1, -1, -1, "", -1)

        curr_ground: dict[int, tuple[int, int, int, str, int]] = {}
        for raw_gid in frame.groundItemID:
            gid = int(raw_gid)
            if gid < 0:
                continue
            it = items_by_id.get(gid)
            if it is not None and to_signed_int32(int(it._itype)) == ItemType.GOLD:
                continue
            curr_ground[gid] = _item_base_sig(it) if it is not None else (-1, -1, -1, "", -1)

        curr_store: dict[int, tuple[tuple[int, int, int, str, int], int]] = {}
        for raw_sid in frame.storeItems:
            sid = int(raw_sid)
            if sid < 0:
                continue
            it = items_by_id.get(sid)
            if it is not None:
                price = max(0, to_signed_int32(int(it._iValue)))
                curr_store[sid] = (_item_base_sig(it), price)

        gold_now = max(0, to_signed_int32(int(player._pGold)))

        if not self._provenance_initialized or reseed:
            self._provenance_initialized = True
            source_tag = f"carried_diff_{self.current_difficulty}" if reseed else "initial"
            for iid, sig in curr_held.items():
                self._item_provenance[iid] = {
                    "source": source_tag,
                    "difficulty": self.current_difficulty,
                    "currlevel": int(frame.currlevel),
                    "tick": frame_index,
                    "sig": sig,
                }
        else:
            new_held_ids = sorted(set(curr_held.keys()) - set(self._prev_held_items.keys()))
            if new_held_ids:
                removed_ground_ids = set(self._prev_ground_items.keys()) - set(curr_ground.keys())
                rem_gnd_sigs = Counter(self._prev_ground_items[gid] for gid in removed_ground_ids)
                added_ground_sigs = Counter(
                    curr_ground[gid] for gid in (set(curr_ground.keys()) - set(self._prev_ground_items.keys()))
                )
                removed_held_ids = set(self._prev_held_items.keys()) - set(curr_held.keys())
                internal_realloc_sigs = Counter(
                    self._prev_held_items[hid] for hid in removed_held_ids
                ) - added_ground_sigs

                gold_spent_remaining = max(0, self._prev_gold - gold_now)
                store_lookup: dict[int, tuple[tuple[int, int, int, str, int], int]] = {}
                if self.phase.is_town_window:
                    store_lookup.update(self._recent_store_items)
                store_lookup.update(self._prev_store_items)
                store_min_price_by_sig: dict[tuple[int, int, int, str, int], int] = {}
                for s_sig, s_price in store_lookup.values():
                    if s_sig not in store_min_price_by_sig or s_price < store_min_price_by_sig[s_sig]:
                        store_min_price_by_sig[s_sig] = s_price

                for iid in new_held_ids:
                    sig = curr_held[iid]
                    it = items_by_id.get(iid)
                    item_name = (it._iIName or it._iName) if it is not None else f"Item#{iid}"
                    matched_source: str | None = None

                    if iid in removed_ground_ids:
                        removed_ground_ids.discard(iid)
                        rem_gnd_sigs[sig] -= 1
                        matched_source = "ground_pickup"
                    elif rem_gnd_sigs[sig] > 0:
                        rem_gnd_sigs[sig] -= 1
                        matched_source = "ground_pickup_realloc"
                    elif (
                        (self.phase.is_town_window or self._prev_was_town_window)
                        and (iid in store_lookup or sig in store_min_price_by_sig)
                    ):
                        req_price = store_lookup[iid][1] if iid in store_lookup else store_min_price_by_sig[sig]
                        min_cost = max(1, req_price)
                        if gold_spent_remaining >= min_cost:
                            gold_spent_remaining -= min_cost
                            matched_source = "vendor_purchase"
                    if matched_source is None and internal_realloc_sigs[sig] > 0:
                        internal_realloc_sigs[sig] -= 1
                        matched_source = "internal_realloc"

                    if matched_source is None:
                        out_violations.append(
                            self._dq(
                                7,
                                "Zero Exploit / No Duping Policy",
                                frame_index,
                                depth,
                                (
                                    f"Item provenance violation: newly held item {iid} ({item_name}) "
                                    "lacks a valid ground-to-inventory or paid vendor-to-inventory transition"
                                ),
                            )
                        )
                        return

                    self._item_provenance[iid] = {
                        "source": matched_source,
                        "difficulty": self.current_difficulty,
                        "currlevel": int(frame.currlevel),
                        "tick": frame_index,
                        "sig": sig,
                    }

        self._prev_held_items = curr_held
        self._prev_ground_items = curr_ground
        self._prev_store_items = curr_store
        if self.phase.is_town_window and curr_store:
            self._recent_store_items.update(curr_store)
        elif not self.phase.is_town_window:
            self._recent_store_items.clear()
        self._prev_gold = gold_now
        self._prev_was_town_window = self.phase.is_town_window

    def _validate_progression(
        self,
        frame: game_pb2.FrameUpdate,
        player,
        frame_index: int,
        depth: int,
        out_violations: list[RuleViolation],
    ) -> bool:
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
                return False
            if not self.in_setlevel:
                self.in_setlevel = True
                self.pre_setlevel_floor = self.max_level_in_difficulty
            return False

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
            return False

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
                return False
            if lvl == 0:
                self.town_window_sessions.setdefault(self.phase, 1)
                ticks_in_win = self.town_window_ticks.get(self.phase, 0) + 1
                self.town_window_ticks[self.phase] = ticks_in_win
                if self.max_town_window_ticks is not None and ticks_in_win > self.max_town_window_ticks:
                    out_violations.append(
                        self._dq(
                            2,
                            "Restricted Town Services",
                            frame_index,
                            depth,
                            (
                                f"Town window '{self.phase.value}' exceeded tick cap "
                                f"({ticks_in_win} > {self.max_town_window_ticks})"
                            ),
                        )
                    )
                return False
            if lvl == 1:
                self.closed_town_windows.add(self.phase)
                self._recent_store_items.clear()
                if self.phase == IronmanPhase.PRE_NORMAL_TOWN:
                    self.phase = IronmanPhase.NORMAL_DESCENT
                elif self.phase == IronmanPhase.POST_NORMAL_TOWN:
                    self.phase = IronmanPhase.NIGHTMARE_DESCENT
                elif self.phase == IronmanPhase.POST_NIGHTMARE_TOWN:
                    self.phase = IronmanPhase.HELL_DESCENT
                self.max_level_in_difficulty = 1
                self.max_depth_overall = max(self.max_depth_overall, canonical_depth(diff, 1))
                return False
            out_violations.append(
                self._dq(
                    4,
                    "No Backtracking",
                    frame_index,
                    depth,
                    f"Town shortcut skip forbidden: entered currlevel={lvl} directly from Town (must enter Level 1)",
                )
            )
            return False

        # Nightmare Gate-Reopen town pass-through (no town services allowed; enter L1/L5/L9/L13 to reach clvl 30)
        if self.phase == IronmanPhase.NIGHTMARE_GATE_REOPEN_TOWN:
            if diff == Difficulty.NIGHTMARE and lvl == 0:
                ticks_in_win = self.town_window_ticks.get(self.phase, 0) + 1
                self.town_window_ticks[self.phase] = ticks_in_win
                if self.max_town_window_ticks is not None and ticks_in_win > self.max_town_window_ticks:
                    out_violations.append(
                        self._dq(
                            2,
                            "Restricted Town Services",
                            frame_index,
                            depth,
                            (
                                f"Town window '{self.phase.value}' exceeded tick cap "
                                f"({ticks_in_win} > {self.max_town_window_ticks})"
                            ),
                        )
                    )
                return False
            if diff == Difficulty.NIGHTMARE and lvl in {1, 5, 9, 13}:
                self.phase = IronmanPhase.NIGHTMARE_DESCENT
                self.max_level_in_difficulty = lvl
                self.max_depth_overall = max(self.max_depth_overall, canonical_depth(diff, lvl))
                return False
            out_violations.append(
                self._dq(
                    4,
                    "No Backtracking",
                    frame_index,
                    depth,
                    (
                        f"Illegal Nightmare Gate-Reopen dungeon entry: diff={diff}, currlevel={lvl} "
                        "(must enter Nightmare L1, L5, L9, or L13)"
                    ),
                )
            )
            return False

        # Currently in a *_DESCENT phase
        if diff == self.current_difficulty:
            if lvl == 0:
                # 3-Difficulty Ironman Nightmare Gate-Reopen exception:
                # If Nightmare Diablo has been slain below clvl 30 (Hell Multiplayer entry gate),
                # allow reopening Nightmare in a state-hash-verified session (no town services)
                # to finish reaching clvl 30 without external trainers.
                if (
                    diff == Difficulty.NIGHTMARE
                    and Difficulty.NIGHTMARE in self.diablo_killed_difficulties
                    and (
                        int(player._pLevel) < DIFFICULTY_MIN_LEVEL[Difficulty.HELL]
                        or int(player._pExperience) < DIFFICULTY_MIN_XP[Difficulty.HELL]
                    )
                ):
                    entry_hash = compute_character_state_hash(frame)
                    expected_hash = self._expected_transition_state_hash or self._last_descent_state_hash
                    if expected_hash is not None and entry_hash != expected_hash:
                        out_violations.append(
                            self._dq(
                                5,
                                "No Mid-Difficulty Town Visits",
                                frame_index,
                                depth,
                                (
                                    "CHARACTER_STATE_HASH_MISMATCH across Nightmare Gate-Reopen "
                                    f"(expected {expected_hash[:12]}, got {entry_hash[:12]}); "
                                    "off-ledger grinding or trainer editing detected"
                                ),
                            )
                        )
                        return False
                    self.nightmare_gate_reopens += 1
                    self.transition_hashes.append(
                        {
                            "from_difficulty": self.current_difficulty,
                            "to_difficulty": diff,
                            "town_window": IronmanPhase.NIGHTMARE_GATE_REOPEN_TOWN.value,
                            "frame_index": frame_index,
                            "state_hash": entry_hash,
                            "nightmare_gate_reopen": self.nightmare_gate_reopens,
                        }
                    )
                    self._expected_transition_state_hash = None
                    self.last_character_state_hash = entry_hash
                    self.max_level_in_difficulty = 0
                    self.phase = IronmanPhase.NIGHTMARE_GATE_REOPEN_TOWN
                    self.town_window_ticks[IronmanPhase.NIGHTMARE_GATE_REOPEN_TOWN] = 1
                    self._recent_store_items.clear()
                    return True

                out_violations.append(
                    self._dq(
                        5,
                        "No Mid-Difficulty Town Visits",
                        frame_index,
                        depth,
                        f"Returned to Town (currlevel=0) mid-descent during difficulty={diff} (max_level={self.max_level_in_difficulty})",
                    )
                )
                return False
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
                return False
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
                return False
            self.max_level_in_difficulty = lvl
            self.max_depth_overall = max(self.max_depth_overall, canonical_depth(diff, lvl))
            return False

        # Transitioning between difficulties after slaying Diablo on L16
        if (
            diff == self.current_difficulty + 1
            and lvl == 0
            and self.current_difficulty in self.diablo_killed_difficulties
        ):
            next_town = (
                IronmanPhase.POST_NORMAL_TOWN
                if diff == Difficulty.NIGHTMARE
                else IronmanPhase.POST_NIGHTMARE_TOWN
            )
            if next_town in self.closed_town_windows or self.town_window_sessions.get(next_town, 0) >= 1:
                out_violations.append(
                    self._dq(
                        2,
                        "Restricted Town Services",
                        frame_index,
                        depth,
                        f"Town window '{next_town.value}' is locked to a single session and cannot be re-entered",
                    )
                )
                return False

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
                return False

            entry_hash = compute_character_state_hash(frame)
            expected_hash = self._expected_transition_state_hash or self._last_descent_state_hash
            if expected_hash is not None and entry_hash != expected_hash:
                out_violations.append(
                    self._dq(
                        5,
                        "No Mid-Difficulty Town Visits",
                        frame_index,
                        depth,
                        (
                            f"CHARACTER_STATE_HASH_MISMATCH across difficulty transition "
                            f"{self.current_difficulty}->{diff} (expected {expected_hash[:12]}, "
                            f"got {entry_hash[:12]}); off-ledger town session or vendor rerolling detected"
                        ),
                    )
                )
                return False

            self.transition_hashes.append(
                {
                    "from_difficulty": self.current_difficulty,
                    "to_difficulty": diff,
                    "town_window": next_town.value,
                    "frame_index": frame_index,
                    "state_hash": entry_hash,
                }
            )
            self._expected_transition_state_hash = None
            self.last_character_state_hash = entry_hash
            self.current_difficulty = diff
            self.max_level_in_difficulty = 0
            self.phase = next_town
            self.town_window_sessions[next_town] = 1
            self.town_window_ticks[next_town] = 1
            self._recent_store_items.clear()
            return True

        out_violations.append(
            self._dq(
                5,
                "No Mid-Difficulty Town Visits",
                frame_index,
                depth,
                f"Illegal difficulty/level transition to diff={diff}, lvl={lvl} from phase={self.phase.value} (killed={sorted(self.diablo_killed_difficulties)})",
            )
        )
        return False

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

        # Rule #10: In official and simulator evaluation modes, allow safe SetFPS [20, 255]
        # (blocking <20 slow-mo and >255 uint8 wrap / SIGFPE crashes) and disallow pause-menu toggling
        if self.mode in {EnforcementMode.OFFICIAL, EnforcementMode.SIMULATOR}:
            if cmd_name == "setFPS":
                fps_val = int(cmd.setFPS.FPS)
                if fps_val < 20 or fps_val > 255:
                    return reject(
                        10,
                        "Multiplayer Mode Execution",
                        f"SetFPS({fps_val}) out of safe range [20, 255] in evaluation mode",
                    )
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
