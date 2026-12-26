"""Hierarchical Ironman Example Bot (`IronmanExampleBot`).

Strictly consumes only `FrameUpdate` observations via `dait.sdk` / `dait.constants`
and emits at most 1 `Command` per game tick. Zero core evaluator imports.
"""

from __future__ import annotations

from collections import deque

from dait.constants import (
    DUR_INDESTRUCTIBLE,
    CursorId,
    EquipSlot,
    HEALING_POTION_MISC_IDS,
    HeroClass,
    ItemMiscId,
    ItemQuality,
    ItemType,
    MonsterMode,
    ObjectId,
    PlayerMode,
    ShrineType,
    SpellID,
    SpellType,
    TRAPPABLE_CONTAINER_OBJECT_IDS,
    raw_to_display_hp,
)
from dait.proto import command_pb2, game_pb2
from dait.sdk import (
    cmd_cancel_qtext,
    cmd_cast_xy,
    cmd_clear_cursor,
    cmd_disarm_trap,
    cmd_move,
    cmd_operate_object,
    cmd_set_spell,
    cmd_toggle_inventory,
)
from examples.ironman_bot.combat import TacticalCombatController
from examples.ironman_bot.config import BotConfig
from examples.ironman_bot.inventory import KnapsackManager
from examples.ironman_bot.mapper import FogOfWarMapper
from examples.ironman_bot.resources import (
    EpsilonResourceManager,
    _est_raw_item_stats,
    is_two_handed_weapon,
)
from examples.ironman_bot.town import TownWindowController


class IronmanExampleBot:
    """Moderately competitive standalone Diablo 1 Ironman example agent."""

    def __init__(self, config: BotConfig | None = None) -> None:
        self.config = config or BotConfig()
        self.mapper = FogOfWarMapper()
        self.resources = EpsilonResourceManager()
        self.combat = TacticalCombatController()
        self.knapsack = KnapsackManager()
        self.town = TownWindowController()
        self._last_pos: tuple[int, int] | None = None
        self._last_goal: tuple[int, int] | None = None
        self._stalled_ticks: int = 0
        self._tick: int = 0
        self._last_move_tick: int = -100
        self._recent_positions: deque[tuple[int, int]] = deque(maxlen=80)
        self._no_progress_ticks: int = 0
        self._last_xp_seen: int = 0
        self._last_level_seen: int = -1
        self._last_action_sig: tuple | None = None
        self._last_action_tick: int = -100
        self._door_attempts: dict[tuple[int, int], int] = {}
        self._door_pos_by_idx: dict[int, tuple[int, int]] = {}
        self._active_mem = None
        self._leoric_slain_floors: set[tuple[int, int]] = set()
        self._leoric_skipped_floors: set[tuple[int, int]] = set()
        self._leoric_engage_ticks: dict[tuple[int, int], int] = {}
        self._watchdog_floor_key: tuple[int, int] | None = None
        self._watchdog_xp: int = 0
        self._watchdog_seen: int = 0
        self._watchdog_anchor: tuple[int, int] | None = None
        self._watchdog_ticks: int = 0
        self._force_descend_ticks: int = 0
        self._kickout_frontier_ticks: int = 0
        self._committed_frontier: tuple[int, int] | None = None
        self._committed_frontier_ticks: int = 0
        self._pending_disarm_obj: tuple[int, tuple[int, int]] | None = None
        self._disarmed_containers: set[tuple[int, int]] = set()
        self._disarm_attempts: dict[tuple[int, int], int] = {}
        self._fountain_clicks: dict[tuple[int, int], int] = {}
        self._container_attempts: dict[tuple[int, int], int] = {}
        self._butcher_skipped_floors: set[tuple[int, int]] = set()
        self._butcher_pos_by_floor: dict[tuple[int, int], tuple[int, int]] = {}
        self._leoric_pos_by_floor: dict[tuple[int, int], tuple[int, int]] = {}
        self._door_peek_stepback: tuple[tuple[int, int], int, tuple[int, int] | None] | None = None
        self._committed_loot_id: int | None = None
        self._loot_pursuit_ticks: dict[int, int] = {}
        self._loot_get_attempts: dict[int, int] = {}
        self._ignored_ground_ids: set[int] = set()
        self._macro_xp: int = 0
        self._macro_seen: int = 0
        self._macro_stall_ticks: int = 0
        self._commit_descend_floor: tuple[int, int] | None = None

    def _cmd_signature(self, cmd: command_pb2.Command) -> tuple | None:
        kind = cmd.WhichOneof("command")
        if kind == "move":
            return ("move", int(cmd.move.targetX), int(cmd.move.targetY))
        if kind == "attackMonster":
            return ("attackMonster", int(cmd.attackMonster.index))
        if kind == "operateObject":
            return ("operateObject", int(cmd.operateObject.index))
        if kind == "getItem":
            return ("getItem", int(cmd.getItem.ID))
        return None

    def _has_strength_for_butcher(
        self,
        frame: game_pb2.FrameUpdate,
        p,
        items_by_id: dict[int, object],
    ) -> bool:
        heals = self.resources.count_healing_potions(frame)
        has_heal_spell = bool(int(p._pMemSpells) & (1 << (SpellID.HEALING - 1)))
        lh_id = p.InvBody[EquipSlot.LEFTHAND] if len(p.InvBody) > EquipSlot.LEFTHAND else -1
        lh = items_by_id.get(lh_id)
        if p._pClass == HeroClass.WARRIOR:
            rh_id = p.InvBody[EquipSlot.RIGHTHAND] if len(p.InvBody) > EquipSlot.RIGHTHAND else -1
            rh = items_by_id.get(rh_id)
            has_shield = (
                rh is not None
                and rh._itype == ItemType.SHIELD
                and (rh._iMaxDur == DUR_INDESTRUCTIBLE or rh._iMaxDur <= 0 or rh._iDurability > 0)
            )
            if lh is not None:
                bmin, bmax, _, _ = _est_raw_item_stats(lh)
                if int(lh._iMagical) == ItemQuality.NORMAL or bool(lh._iIdentified):
                    pl_dam = int(lh._iPLDam)
                    bmin = max(1, bmin + (bmin * pl_dam) // 100)
                    bmax = max(bmin, bmax + (bmax * pl_dam) // 100)
                eff_weap_avg = (bmin + bmax) / 2.0
            else:
                eff_weap_avg = 1.0
            return (
                has_shield
                and eff_weap_avg >= 6.5
                and int(p._pArmorClass) >= 28
                and (int(p._pLevel) >= 6 or raw_to_display_hp(p._pMaxHP) >= 82)
                and (heals >= 8 or (has_heal_spell and heals >= 6))
            )
        if p._pClass == HeroClass.ROGUE:
            has_real_bow = lh is not None and lh._itype == ItemType.BOW and int(lh._iMaxDam) >= 8
            return has_real_bow and p._pLevel >= 5 and p._pArmorClass >= 15 and heals >= 4
        mana_disp = raw_to_display_hp(p._pMana)
        has_ms_or_sc = bool(int(p._pMemSpells) & ((1 << (SpellID.MANA_SHIELD - 1)) | (1 << (SpellID.STONE_CURSE - 1))))
        has_staff_chg = (
            lh is not None
            and lh._itype == ItemType.STAFF
            and int(lh._iSpell) not in {int(SpellID.HEALING), int(SpellID.HEAL_OTHER), 0}
            and int(lh._iCharges) >= 12
        )
        return (
            (has_ms_or_sc and p._pLevel >= 4 and heals >= 3 and (mana_disp >= 40 or has_staff_chg))
            or (p._pLevel >= 5 and p._pArmorClass >= 25 and heals >= 5 and (mana_disp >= 45 or has_staff_chg))
        )

    def _has_strength_for_leoric(
        self,
        frame: game_pb2.FrameUpdate,
        p,
        items_by_id: dict[int, object],
    ) -> bool:
        heals = self.resources.count_healing_potions(frame)
        lh_id = p.InvBody[EquipSlot.LEFTHAND] if len(p.InvBody) > EquipSlot.LEFTHAND else -1
        lh = items_by_id.get(lh_id)
        if p._pClass == HeroClass.SORCERER:
            has_holy_bolt = bool(int(p._pMemSpells) & (1 << (SpellID.HOLY_BOLT - 1))) or any(
                iid >= 0
                and iid in items_by_id
                and items_by_id[iid]._itype == ItemType.STAFF
                and int(items_by_id[iid]._iSpell) == int(SpellID.HOLY_BOLT)
                and int(items_by_id[iid]._iCharges) >= 12
                for iid in list(p.InvBody) + list(p.InvList)
            )
            mana_disp = raw_to_display_hp(p._pMana)
            return has_holy_bolt and p._pLevel >= 6 and heals >= 3 and mana_disp >= 40
        if p._pClass == HeroClass.ROGUE:
            has_heal_spell = bool(int(p._pMemSpells) & (1 << (SpellID.HEALING - 1)))
            has_real_bow = lh is not None and lh._itype == ItemType.BOW and int(lh._iMaxDam) >= 5
            floor_k = (int(frame.gnDifficulty), int(frame.currlevel))
            already_engaged = self._leoric_engage_ticks.get(floor_k, 0) > 0
            if already_engaged and has_real_bow:
                return True
            down_unknown = self._active_mem is not None and self._active_mem.down_stairs is None
            return (
                has_real_bow
                and p._pLevel >= (4 if down_unknown else 5)
                and (
                    heals >= 2
                    or (has_heal_spell and raw_to_display_hp(p._pMana) >= 12)
                    or down_unknown
                )
            )
        has_blunt_wep = False
        if lh is not None and lh._itype == ItemType.MACE:
            _, bmax, _, _ = _est_raw_item_stats(lh)
            lname = (lh._iName or "").strip().lower()
            is_id = int(lh._iMagical) == ItemQuality.NORMAL or bool(lh._iIdentified)
            has_blunt_wep = (
                bmax >= 9
                or (is_id and int(lh._iPLDam) > 0)
                or lname in {"morning star", "war hammer", "flail", "maul"}
            )
        floor_k = (int(frame.gnDifficulty), int(frame.currlevel))
        already_engaged = self._leoric_engage_ticks.get(floor_k, 0) > 0
        has_heal_spell = bool(int(p._pMemSpells) & (1 << (SpellID.HEALING - 1)))
        if already_engaged and has_blunt_wep and (heals >= 2 or has_heal_spell):
            return True
        return (
            has_blunt_wep
            and int(p._pLevel) >= 6
            and int(p._pArmorClass) >= 24
            and (heals >= 5 or (has_heal_spell and heals >= 3))
        )

    def _clear_non_boss_ignored_monsters(self, active_monsters: list) -> None:
        boss_substrs = ("butcher", "leoric", "skeleton king")
        boss_ids = {
            m.index
            for m in active_monsters
            if any(sub in (m.name or "").lower() for sub in boss_substrs)
        }
        for mid in list(self.combat._ignored_monsters):
            if mid not in boss_ids:
                self.combat._ignored_monsters.pop(mid, None)

    def _emit_cmd(
        self,
        cmd: command_pb2.Command,
        *,
        pmode: int | None = None,
    ) -> list[command_pb2.Command]:
        kind = cmd.WhichOneof("command")
        sig = self._cmd_signature(cmd)
        if self.config.wait_while_busy and sig is not None and sig == self._last_action_sig:
            if kind == "attackMonster" and pmode == PlayerMode.PM_STAND:
                pass
            else:
                cd = (
                    self.config.operate_throttle_ticks
                    if kind in {"operateObject", "getItem"}
                    else 3
                )
                if (self._tick - self._last_action_tick) < cd:
                    return []

        if kind == "operateObject":
            dpos = self._door_pos_by_idx.get(int(cmd.operateObject.index))
            if dpos is not None:
                self._last_goal = dpos
                cnt = self._door_attempts.get(dpos, 0) + 1
                self._door_attempts[dpos] = cnt
                door_limit = 8 if self.config.wait_while_busy else 5
                if cnt >= door_limit:
                    self.mapper.blacklisted_targets[dpos] = 80
                    self._door_attempts.pop(dpos, None)
                    if self._active_mem is not None:
                        self._active_mem.cached_path_goal = None
                        self._active_mem.cached_path = []
                    return []

        self._last_action_sig = sig
        self._last_action_tick = self._tick
        if kind in {"move", "operateObject", "getItem"}:
            self._last_move_tick = self._tick
        return [cmd]

    def decide(self, frame: game_pb2.FrameUpdate) -> list[command_pb2.Command]:
        """Choose 0 or 1 DAPI `Command` for the current frame."""
        self._tick += 1
        p = next((pl for pl in frame.playerData if pl.pnum == frame.player), None)
        if p is None or p._pmode == PlayerMode.PM_DEATH:
            return []

        mem = self.mapper.update(frame)
        self._active_mem = mem
        cur_pos = (int(p._px), int(p._py))
        pmode_now = int(p._pmode)
        if cur_pos == self._last_pos:
            self._stalled_ticks += 1
        else:
            self._stalled_ticks = 0
        self._last_pos = cur_pos

        if (
            self._stalled_ticks >= self.config.stall_blacklist_ticks
            and self._last_goal is not None
            and self._last_goal != cur_pos
        ):
            self.mapper.blacklisted_targets[self._last_goal] = max(12, self.config.stall_blacklist_ticks * 2)
            mem.cached_path_goal = None
            mem.cached_path = []
            self._stalled_ticks = 0

        # 1. Drain multi-tick action sequences (e.g., cursor weapon swaps / drops)
        if self.resources.pending_actions:
            self._stalled_ticks = 0
            return [self.resources.pending_actions.popleft()]

        # 2. Clear blocking NPC dialogue text
        if frame.qtextflag:
            return [cmd_cancel_qtext()]

        items_by_id = {it.ID: it for it in frame.itemData}
        active_monsters = [m for m in frame.monsterData if m.mode != MonsterMode.DEATH]
        self.resources.observe_monsters(frame, active_monsters)

        cur_lvl = int(frame.currlevel)
        diff_now = int(frame.gnDifficulty)
        if cur_lvl != self._last_level_seen:
            self._last_level_seen = cur_lvl
            self._recent_positions.clear()
            self._no_progress_ticks = 0
            self._last_action_sig = None
            self._door_attempts.clear()
            self._committed_frontier = None
            self._committed_frontier_ticks = 0

        if (diff_now, cur_lvl) != self._watchdog_floor_key:
            self._watchdog_floor_key = (diff_now, cur_lvl)
            self._watchdog_xp = int(p._pExperience)
            self._watchdog_seen = len(mem.seen)
            self._watchdog_anchor = cur_pos
            self._watchdog_ticks = 0
            self._force_descend_ticks = 0
            self._kickout_frontier_ticks = 0
            self._committed_loot_id = None
            self._loot_pursuit_ticks.clear()
            self._loot_get_attempts.clear()
            self._ignored_ground_ids.clear()
            self._macro_xp = int(p._pExperience)
            self._macro_seen = len(mem.seen)
            self._macro_stall_ticks = 0
            if self._commit_descend_floor != (diff_now, cur_lvl):
                self._commit_descend_floor = None

        self._force_descend_ticks = max(0, self._force_descend_ticks - 1)
        self._kickout_frontier_ticks = max(0, self._kickout_frontier_ticks - 1)
        self._committed_frontier_ticks = max(0, self._committed_frontier_ticks - 1)

        self._door_pos_by_idx = {
            int(v[0]): pos for pos, v in mem.doors.items() if v[1] == 0
        }
        for dpos in list(self._door_attempts):
            door_entry = mem.doors.get(dpos)
            if door_entry is None or door_entry[1] != 0:
                self._door_attempts.pop(dpos, None)

        xp_now = int(p._pExperience)
        has_engaged_mob = any(
            m.index not in self.combat._ignored_monsters
            and max(abs(int(m.x) - cur_pos[0]), abs(int(m.y) - cur_pos[1])) <= 7
            for m in active_monsters
        )
        if (
            cur_pos not in self._recent_positions
            or xp_now > self._last_xp_seen
            or has_engaged_mob
            or frame.stextflag > 0
        ):
            self._no_progress_ticks = 0
        else:
            self._no_progress_ticks += 1
        self._last_xp_seen = max(self._last_xp_seen, xp_now)
        self._recent_positions.append(cur_pos)

        if (
            self._no_progress_ticks >= max(120, self.config.stall_blacklist_ticks * 4)
            and self._last_goal is not None
            and self._last_goal != cur_pos
        ):
            self.mapper.blacklisted_targets[self._last_goal] = 200
            mem.cached_path_goal = None
            mem.cached_path = []
            self._no_progress_ticks = 0

        # Global anti-stall watchdog: kick out if no macro progress (XP, >=4 tiles seen, or >8 tiles traveled)
        if cur_lvl > 0 and frame.stextflag == 0:
            if (
                xp_now > self._watchdog_xp
                or len(mem.seen) >= self._watchdog_seen + 4
                or self._watchdog_anchor is None
                or max(abs(cur_pos[0] - self._watchdog_anchor[0]), abs(cur_pos[1] - self._watchdog_anchor[1])) > 8
            ):
                self._watchdog_xp = xp_now
                self._watchdog_seen = len(mem.seen)
                self._watchdog_anchor = cur_pos
                self._watchdog_ticks = 0
            elif not (self.combat.holding_choke and self.combat._choke_stall_ticks < 20):
                self._watchdog_ticks += 1

            if self._watchdog_ticks >= 180:
                if self._macro_stall_ticks < 360 and self.mapper.open_neighbor_count(mem, cur_pos[0], cur_pos[1]) <= 3 and any(
                    max(abs(int(m.x) - cur_pos[0]), abs(int(m.y) - cur_pos[1])) <= 4
                    for m in active_monsters
                ):
                    self._watchdog_ticks = 170
                else:
                    self._watchdog_ticks = 0
                    self._watchdog_anchor = cur_pos
                    self._watchdog_seen = len(mem.seen)
                    self.resources.pending_actions.clear()
                    self.combat._reset_combat_timers()
                    mem.cached_path_goal = None
                    mem.cached_path = []
                    self._committed_frontier = None
                    self._committed_frontier_ticks = 0
                    if (
                        self._last_goal is not None
                        and self._last_goal != cur_pos
                        and self._last_goal != mem.down_stairs
                    ):
                        self.mapper.blacklisted_targets[self._last_goal] = 250
                    for dpos in list(mem.doors):
                        self.mapper.blacklisted_targets.pop(dpos, None)
                    self._door_attempts.clear()
                    for m in active_monsters:
                        if max(abs(int(m.x) - cur_pos[0]), abs(int(m.y) - cur_pos[1])) > 3:
                            self.combat._ignored_monsters[m.index] = max(
                                self.combat._ignored_monsters.get(m.index, 0), 150
                            )
                    self._kickout_frontier_ticks = 140
                    descend_watchdog_ticks = (
                        self.config.quick_descend_ticks
                        if diff_now >= 2
                        else max(self.config.quick_descend_ticks, int(self.config.max_ticks_per_floor * 0.65))
                    )
                    if mem.down_stairs is not None and mem.ticks_on_floor >= descend_watchdog_ticks:
                        self._force_descend_ticks = 220

            # Strict macro-progress watchdog: never reset merely for oscillating across >8 tiles
            if xp_now > self._macro_xp or len(mem.seen) >= self._macro_seen + 4:
                self._macro_xp = max(self._macro_xp, xp_now)
                self._macro_seen = max(self._macro_seen, len(mem.seen))
                self._macro_stall_ticks = 0
            else:
                self._macro_stall_ticks += 1

            macro_stall_limit = 900 if self.config.wait_while_busy else 80
            if self._macro_stall_ticks >= macro_stall_limit:
                if mem.down_stairs is not None:
                    self._commit_descend_floor = (diff_now, cur_lvl)
                else:
                    for dpos in list(mem.doors):
                        self.mapper.blacklisted_targets.pop(dpos, None)
                    self._door_attempts.clear()
                    self._kickout_frontier_ticks = 200
                    self._macro_stall_ticks = 0
        elif frame.stextflag > 0:
            self._macro_stall_ticks = 0

        # 3. Emergency potion / mana epsilon management (runs even while busy)
        pot_cmd = self.resources.maybe_drink_potion(
            frame,
            self.config,
            items_by_id=items_by_id,
            active_monsters=active_monsters,
        )
        if pot_cmd is not None:
            return [pot_cmd]

        # 3b. Complete or clear any active DevilutionX skill/scroll cursor before acting
        if self.config.use_cursor_skill_protocol:
            if frame.cursor in {CursorId.CURSOR_REPAIR, CursorId.CURSOR_RECHARGE}:
                self._stalled_ticks = 0
                eq_cmd = self.resources.maybe_maintain_equipment(
                    frame, self.config, in_combat=False, items_by_id=items_by_id
                )
                return [eq_cmd] if eq_cmd is not None else [cmd_clear_cursor()]
            if frame.cursor == CursorId.CURSOR_IDENTIFY:
                self._stalled_ticks = 0
                id_cmd = self.resources.maybe_use_identify_scroll(
                    frame, self.config, items_by_id=items_by_id
                )
                return [id_cmd] if id_cmd is not None else [cmd_clear_cursor()]
            if frame.cursor == CursorId.CURSOR_DISARM:
                self._stalled_ticks = 0
                if self._pending_disarm_obj is not None:
                    cidx, cpos = self._pending_disarm_obj
                    self._pending_disarm_obj = None
                    self._disarmed_containers.add(cpos)
                    return [cmd_disarm_trap(cidx)]
                return [cmd_clear_cursor()]
            if (
                frame.invflag
                and p.HoldItem < 0
                and frame.cursor == CursorId.CURSOR_HAND
                and frame.stextflag == 0
            ):
                self._stalled_ticks = 0
                return [cmd_toggle_inventory()]

        adj_mob_count = sum(
            1
            for m in active_monsters
            if max(abs(int(m.x) - cur_pos[0]), abs(int(m.y) - cur_pos[1])) <= 1
        )
        monster_positions = {(int(m.x), int(m.y)) for m in active_monsters}

        # 3c. Respect real-time DevilutionX action/walk animations (move/attack are dropped during hit recovery)
        if self.config.wait_while_busy and frame.stextflag == 0:
            if p._pmode in {PlayerMode.PM_GOTHIT, PlayerMode.PM_BLOCK}:
                self._stalled_ticks = 0
                return []
            elif p._pmode in {
                PlayerMode.PM_ATTACK,
                PlayerMode.PM_RATTACK,
                PlayerMode.PM_SPELL,
            }:
                self._stalled_ticks = 0
                return []
            if p._pmode in {
                PlayerMode.PM_WALK_NORTHWARDS,
                PlayerMode.PM_WALK_SOUTHWARDS,
                PlayerMode.PM_WALK_SIDEWAYS,
            }:
                self._stalled_ticks = 0
                fut = (int(p._pfutx), int(p._pfuty))
                fut_blocked = fut == cur_pos or fut in monster_positions or fut in mem.forbidden_tiles
                if not fut_blocked:
                    # Never interrupt an active doorway/surround retreat step mid-walk
                    if self.combat._active_choke_goal is not None or self.combat.is_retreating:
                        return []
                    near_mob = any(
                        m.index not in self.combat._ignored_monsters
                        and max(abs(int(m.x) - cur_pos[0]), abs(int(m.y) - cur_pos[1]))
                        <= (8 if self.combat._last_target_index is None else 1)
                        for m in active_monsters
                    )
                    if not near_mob and (self._tick - self._last_action_tick) < 14:
                        return []

        # 3d. Protect 2-tick queued operateObject / getItem / active combat retreat move from immediate overwrite
        if (
            self.config.wait_while_busy
            and frame.currlevel > 0
            and frame.stextflag == 0
            and pmode_now == PlayerMode.PM_STAND
            and self._last_action_sig is not None
            and 0 < (self._tick - self._last_action_tick) <= 2
            and (
                (adj_mob_count == 0 and self._last_action_sig[0] in {"operateObject", "getItem"})
                or (
                    self._last_action_sig[0] == "move"
                    and (self.combat.is_retreating or self.combat._active_choke_goal is not None)
                )
            )
        ):
            self._stalled_ticks = 0
            return []

        # 4. Town window handler (strictly currlevel == 0)
        if frame.currlevel == 0:
            if (
                not self.config.wait_while_busy
                or frame.stextflag > 0
                or (mem.down_stairs is not None and cur_pos == mem.down_stairs)
            ):
                self._stalled_ticks = 0
            if frame.stextflag == 0:
                stat_cmd = self.knapsack.maybe_allocate_stat(frame, items_by_id=items_by_id)
                if stat_cmd is not None:
                    return [stat_cmd]
                eq_cmd = self.resources.maybe_maintain_equipment(
                    frame, self.config, in_combat=False, items_by_id=items_by_id
                )
                if eq_cmd is not None:
                    return [eq_cmd]
            town_cmd = self.town.decide_town(frame, self.mapper, mem, self.config)
            if town_cmd is not None:
                if town_cmd.WhichOneof("command") == "move":
                    self._last_goal = (int(town_cmd.move.targetX), int(town_cmd.move.targetY))
                return self._emit_cmd(town_cmd, pmode=pmode_now)
            return []

        in_immediate_melee = any(
            max(abs(int(m.x) - cur_pos[0]), abs(int(m.y) - cur_pos[1])) <= 2 for m in active_monsters
        )
        near_repair_threat = any(
            max(abs(int(m.x) - cur_pos[0]), abs(int(m.y) - cur_pos[1])) <= 3 for m in active_monsters
        )
        _ranged_bot_substrs = (
            "archer", "bow", "spitter", "acid", "succub", "witch",
            "advocate", "mage", "cabalist", "magistrate", "counsellor",
            "shaman", "lightning demon",
        )
        ranged_threat_vis = any(
            max(abs(int(m.x) - cur_pos[0]), abs(int(m.y) - cur_pos[1])) <= 9
            and any(sub in (m.name or "").lower() for sub in _ranged_bot_substrs)
            and (
                max(abs(int(m.x) - cur_pos[0]), abs(int(m.y) - cur_pos[1])) <= 4
                or self.mapper.has_missile_los(mem, cur_pos, (int(m.x), int(m.y)))
            )
            for m in active_monsters
        )

        # 5. Emergency gear repair (<= 5 dur), broken-weapon swap, or staff switch in combat
        lh_id = p.InvBody[EquipSlot.LEFTHAND] if len(p.InvBody) > EquipSlot.LEFTHAND else -1
        lh_it = items_by_id.get(lh_id)
        holding_non_sorc_staff = (
            p._pClass != HeroClass.SORCERER and lh_it is not None and lh_it._itype == ItemType.STAFF
        )
        warrior_pre_engage_repair = (
            p._pClass == HeroClass.WARRIOR
            and not near_repair_threat
            and not ranged_threat_vis
            and any(
                (sl < len(p.InvBody) and p.InvBody[sl] >= 0 and p.InvBody[sl] in items_by_id
                 and items_by_id[p.InvBody[sl]]._iMaxDur not in {0, DUR_INDESTRUCTIBLE}
                 and items_by_id[p.InvBody[sl]]._iMaxDur > 2
                 and not (sl == EquipSlot.HEAD and int(items_by_id[p.InvBody[sl]]._iAC) <= 2)
                 and (items_by_id[p.InvBody[sl]]._iMaxDur - items_by_id[p.InvBody[sl]]._iDurability) >= 3
                 and 0 < items_by_id[p.InvBody[sl]]._iDurability <= min(5, max(1, items_by_id[p.InvBody[sl]]._iMaxDur // 2)))
                for sl in (EquipSlot.LEFTHAND, EquipSlot.RIGHTHAND, EquipSlot.BODY, EquipSlot.HEAD)
            )
        )
        any_broken_def = any(
            sl < len(p.InvBody)
            and p.InvBody[sl] >= 0
            and p.InvBody[sl] in items_by_id
            and items_by_id[p.InvBody[sl]]._iMaxDur not in {0, DUR_INDESTRUCTIBLE}
            and items_by_id[p.InvBody[sl]]._iDurability <= 0
            for sl in (EquipSlot.LEFTHAND, EquipSlot.HEAD, EquipSlot.BODY, EquipSlot.RIGHTHAND)
        )
        warrior_pre_engage_swap = (
            p._pClass in {HeroClass.WARRIOR, HeroClass.ROGUE}
            and not in_immediate_melee
            and bool(active_monsters)
            and p.HoldItem < 0
            and self.resources.has_warrior_type_mismatch(frame, items_by_id, active_monsters)
        )
        rh_id_pe = p.InvBody[EquipSlot.RIGHTHAND] if len(p.InvBody) > EquipSlot.RIGHTHAND else -1
        rh_it_pe = items_by_id.get(rh_id_pe)
        rogue_missing_shield = (
            p._pClass == HeroClass.ROGUE
            and lh_it is not None
            and lh_it._itype in {ItemType.SWORD, ItemType.MACE}
            and not is_two_handed_weapon(lh_it)
            and (rh_it_pe is None or rh_it_pe._itype != ItemType.SHIELD)
            and any(
                iid >= 0 and iid in items_by_id and items_by_id[iid]._itype == ItemType.SHIELD
                for iid in p.InvList
            )
        )
        rogue_needs_ms = (
            p._pClass == HeroClass.ROGUE
            and not bool(p.pManaShield)
            and bool(int(p._pMemSpells) & (1 << (SpellID.MANA_SHIELD - 1)))
            and raw_to_display_hp(p._pMana) >= 20
            and self.resources._heal_cast_cooldown == 0
        )
        rogue_belt_low = (
            p._pClass == HeroClass.ROGUE
            and self.config.restock_belt_from_inventory
            and sum(
                1
                for v in p.SpdList
                if v >= 0 and v in items_by_id and items_by_id[v]._iMiscId in HEALING_POTION_MISC_IDS
            ) < 2
            and any(
                iid >= 0 and iid in items_by_id and items_by_id[iid]._iMiscId in HEALING_POTION_MISC_IDS
                for iid in p.InvList
            )
        )
        _rogue_has_both_modes = (
            p._pClass == HeroClass.ROGUE
            and (
                (lh_it is not None and lh_it._itype == ItemType.BOW)
                or any(
                    iid >= 0 and iid in items_by_id and items_by_id[iid]._itype == ItemType.BOW
                    for iid in p.InvList
                )
            )
            and (
                (rh_it_pe is not None and rh_it_pe._itype == ItemType.SHIELD)
                or any(
                    iid >= 0 and iid in items_by_id and items_by_id[iid]._itype == ItemType.SHIELD
                    for iid in p.InvList
                )
            )
            and (
                (lh_it is not None and lh_it._itype in {ItemType.SWORD, ItemType.MACE} and not is_two_handed_weapon(lh_it))
                or any(
                    iid >= 0
                    and iid in items_by_id
                    and items_by_id[iid]._itype in {ItemType.SWORD, ItemType.MACE}
                    and not is_two_handed_weapon(items_by_id[iid])
                    for iid in p.InvList
                )
            )
        )
        rogue_tactical_swap_check = (
            _rogue_has_both_modes
            and (
                self.resources._rogue_mode_swap_cd == 0
                or any(
                    any(k in (m.name or "").lower() for k in ("black death", "shaman", "archer", "bow", "viper", "acid", "spitter", "succub", "witch"))
                    for m in active_monsters
                )
            )
        )
        rogue_pre_engage_maint = (
            p._pClass == HeroClass.ROGUE
            and not in_immediate_melee
            and bool(active_monsters)
            and p.HoldItem < 0
            and (rogue_missing_shield or rogue_needs_ms or rogue_belt_low or rogue_tactical_swap_check)
        )
        if in_immediate_melee or warrior_pre_engage_repair or warrior_pre_engage_swap or rogue_pre_engage_maint or any_broken_def or ((p._pClass == HeroClass.SORCERER or holding_non_sorc_staff) and bool(active_monsters)):
            emerg_eq = self.resources.maybe_maintain_equipment(
                frame,
                self.config,
                in_combat=(in_immediate_melee or bool(near_repair_threat) or ranged_threat_vis or rogue_pre_engage_maint),
                items_by_id=items_by_id,
                active_monsters=active_monsters,
            )
            if emerg_eq is not None:
                self._stalled_ticks = 0
                return [emerg_eq]

        mana_disp = raw_to_display_hp(p._pMana)
        max_mana_disp = max(1, raw_to_display_hp(p._pMaxMana))
        mana_pct = mana_disp / float(max_mana_disp)
        has_adj_monster = any(
            max(abs(int(m.x) - cur_pos[0]), abs(int(m.y) - cur_pos[1])) <= 1 for m in active_monsters
        )
        if (
            p._pClass == HeroClass.SORCERER
            and mana_disp < 6
            and not has_adj_monster
            and self._kickout_frontier_ticks == 0
            and self._force_descend_ticks == 0
        ):
            for spos, (oidx, otype, stype) in list(mem.shrines.items()):
                if (
                    stype == ShrineType.DIVINE
                    and spos not in mem.visited_shrines
                    and spos not in self.mapper.blacklisted_targets
                    and max(abs(spos[0] - cur_pos[0]), abs(spos[1] - cur_pos[1])) <= 6
                ):
                    if max(abs(spos[0] - cur_pos[0]), abs(spos[1] - cur_pos[1])) <= 2:
                        mem.visited_shrines.add(spos)
                        return self._emit_cmd(cmd_operate_object(oidx), pmode=pmode_now)
                    nxt = self.mapper.next_step_cached(
                        mem,
                        cur_pos,
                        spos,
                        monster_positions=monster_positions,
                        max_stride=self.config.move_step_stride,
                    )
                    if nxt is not None:
                        self._last_goal = spos
                        return self._emit_cmd(cmd_move(nxt[0], nxt[1]), pmode=pmode_now)

        # Pre-boss stat dump on currlevel >= 15 before engaging distant monsters
        if frame.currlevel >= 15 and not in_immediate_melee and p._pStatPts > 0:
            stat_cmd = self.knapsack.maybe_allocate_stat(frame, items_by_id=items_by_id)
            if stat_cmd is not None:
                return [stat_cmd]

        floor_key_b = (int(frame.gnDifficulty), int(frame.currlevel))
        butcher_mob = next(
            (m for m in active_monsters if "butcher" in (m.name or "").lower()),
            None,
        )
        if butcher_mob is not None:
            bpos = (int(butcher_mob.x), int(butcher_mob.y))
            self._butcher_pos_by_floor[floor_key_b] = bpos
        known_bpos = self._butcher_pos_by_floor.get(floor_key_b)
        if known_bpos is not None:
            butcher_behind_closed_door = any(
                dstate == 0 and max(abs(dpos[0] - known_bpos[0]), abs(dpos[1] - known_bpos[1])) <= 10
                for dpos, (_, dstate) in mem.doors.items()
            )
            non_butcher_mobs = [
                m for m in active_monsters if "butcher" not in (m.name or "").lower()
            ]
            outside_butcher_mobs = [
                m for m in non_butcher_mobs
                if max(abs(int(m.x) - known_bpos[0]), abs(int(m.y) - known_bpos[1])) > 10
            ]
            outside_butcher_frontiers = [
                ft for ft in mem.frontier_candidates
                if max(abs(ft[0] - known_bpos[0]), abs(ft[1] - known_bpos[1])) > 12
            ]
            rest_of_l2_pending = (
                len(outside_butcher_mobs) > 0
                or len(outside_butcher_frontiers) > 4
                or mem.down_stairs is None
                or len(mem.seen) < 480
            )
            strong_enough_butcher = self._has_strength_for_butcher(frame, p, items_by_id)
            if butcher_behind_closed_door and (rest_of_l2_pending or not strong_enough_butcher):
                if not rest_of_l2_pending and not strong_enough_butcher:
                    self._butcher_skipped_floors.add(floor_key_b)
                self.mapper.blacklisted_targets[known_bpos] = max(
                    self.mapper.blacklisted_targets.get(known_bpos, 0), 50
                )
                for dpos, (_, dstate) in list(mem.doors.items()):
                    if dstate == 0 and max(abs(dpos[0] - known_bpos[0]), abs(dpos[1] - known_bpos[1])) <= 10:
                        self.mapper.blacklisted_targets[dpos] = max(
                            self.mapper.blacklisted_targets.get(dpos, 0), 50
                        )
                for fpos_b in list(mem.frontier_candidates):
                    if max(abs(fpos_b[0] - known_bpos[0]), abs(fpos_b[1] - known_bpos[1])) <= 12:
                        self.mapper.blacklisted_targets[fpos_b] = max(
                            self.mapper.blacklisted_targets.get(fpos_b, 0), 50
                        )
                if butcher_mob is not None:
                    self.combat._ignored_monsters[butcher_mob.index] = max(
                        self.combat._ignored_monsters.get(butcher_mob.index, 0), 50
                    )
                active_monsters = non_butcher_mobs
            elif butcher_behind_closed_door and not rest_of_l2_pending and strong_enough_butcher:
                # Rest of L2 is cleared and we ARE strong enough: un-blacklist Butcher's door and engage!
                self.mapper.blacklisted_targets.pop(known_bpos, None)
                for dpos in list(mem.doors):
                    if max(abs(dpos[0] - known_bpos[0]), abs(dpos[1] - known_bpos[1])) <= 10:
                        self.mapper.blacklisted_targets.pop(dpos, None)
                for fpos_b in list(mem.frontier_candidates):
                    if max(abs(fpos_b[0] - known_bpos[0]), abs(fpos_b[1] - known_bpos[1])) <= 12:
                        self.mapper.blacklisted_targets.pop(fpos_b, None)
                if butcher_mob is not None:
                    self.combat._ignored_monsters.pop(butcher_mob.index, None)
            elif butcher_mob is not None and not strong_enough_butcher and mem.down_stairs is not None:
                # Butcher is already loose and we're undergeared: bolt to down_stairs if known
                self._butcher_skipped_floors.add(floor_key_b)
                self.combat._ignored_monsters[butcher_mob.index] = max(
                    self.combat._ignored_monsters.get(butcher_mob.index, 0), 120
                )
                active_monsters = non_butcher_mobs
                bdist = max(abs(known_bpos[0] - cur_pos[0]), abs(known_bpos[1] - cur_pos[1]))
                if bdist <= 5 and mem.down_stairs != cur_pos:
                    nxt = self.mapper.next_step_cached(
                        mem,
                        cur_pos,
                        mem.down_stairs,
                        monster_positions={(known_bpos[0], known_bpos[1])},
                        max_stride=self.config.move_step_stride,
                    )
                    if nxt is not None:
                        self._last_goal = mem.down_stairs
                        return self._emit_cmd(cmd_move(nxt[0], nxt[1]), pmode=pmode_now)

        # King Leoric (L3) readiness & skip gate: optional boss with 75% Fire/Light res + 100% Life Steal
        base_lvl_b = ((int(frame.currlevel) - 1) % 16) + 1 if frame.currlevel > 0 else 0
        leoric_mob = next(
            (
                m
                for m in active_monsters
                if "leoric" in (m.name or "").lower() or "skeleton king" in (m.name or "").lower()
            ),
            None,
        )
        if leoric_mob is not None:
            self._leoric_pos_by_floor[floor_key_b] = (int(leoric_mob.x), int(leoric_mob.y))
        if leoric_mob is not None and floor_key_b not in self._leoric_skipped_floors:
            self._leoric_engage_ticks[floor_key_b] = self._leoric_engage_ticks.get(floor_key_b, 0) + 1
        cur_open_l = self.mapper.open_neighbor_count(mem, cur_pos[0], cur_pos[1])
        ldist_now = (
            max(abs(int(leoric_mob.x) - cur_pos[0]), abs(int(leoric_mob.y) - cur_pos[1]))
            if leoric_mob is not None
            else 999
        )
        warrior_holding_leoric_corridor = (
            p._pClass == HeroClass.WARRIOR
            and leoric_mob is not None
            and cur_open_l <= 2
            and ldist_now <= 4
            and self.resources.count_healing_potions(frame) >= 2
        )
        leoric_engage_limit = 1200 if mem.down_stairs is not None else 2600
        leoric_timed_out = (not warrior_holding_leoric_corridor) and (
            self._leoric_engage_ticks.get(floor_key_b, 0) >= leoric_engage_limit
            or (
                self.config.wait_while_busy
                and base_lvl_b == 3
                and self._leoric_pos_by_floor.get(floor_key_b) is not None
                and mem.ticks_on_floor >= 16000
                and mem.down_stairs is not None
                and p._pLevel >= 5
                and floor_key_b not in self._leoric_slain_floors
            )
        )
        if leoric_timed_out:
            self._leoric_skipped_floors.add(floor_key_b)
        leoric_bolt_move = None
        leoric_avoid: set[tuple[int, int]] = set()
        if leoric_mob is not None and (
            not self._has_strength_for_leoric(frame, p, items_by_id)
            or floor_key_b in self._leoric_skipped_floors
        ):
            lpos = (int(leoric_mob.x), int(leoric_mob.y))
            ldist = max(abs(lpos[0] - cur_pos[0]), abs(lpos[1] - cur_pos[1]))
            trapped_with_leoric = cur_open_l <= 2 and ldist <= 3
            if not trapped_with_leoric:
                self._leoric_skipped_floors.add(floor_key_b)
                self.combat._ignored_monsters[leoric_mob.index] = max(
                    self.combat._ignored_monsters.get(leoric_mob.index, 0), 120
                )
                for ox_l in (-1, 0, 1):
                    for oy_l in (-1, 0, 1):
                        ap_l = (lpos[0] + ox_l, lpos[1] + oy_l)
                        if ap_l != cur_pos and ap_l != mem.down_stairs:
                            leoric_avoid.add(ap_l)
                active_monsters = [m for m in active_monsters if m.index != leoric_mob.index]
            hp_pct_l = raw_to_display_hp(p._pHitPoints) / float(max(1, raw_to_display_hp(p._pMaxHP)))
            total_heals_l = self.resources.count_healing_potions(frame)
            known_lpos_pre = self._leoric_pos_by_floor.get(floor_key_b)
            non_leoric_frontiers_pre = (
                [
                    ft for ft in mem.frontier_candidates
                    if max(abs(ft[0] - known_lpos_pre[0]), abs(ft[1] - known_lpos_pre[1])) > 10
                    and ft not in self.mapper.blacklisted_targets
                ]
                if known_lpos_pre is not None
                else []
            )
            leoric_exceptional_escape = (
                not non_leoric_frontiers_pre
                or (ldist <= 6 and (hp_pct_l < 0.35 or total_heals_l <= 1))
            )
            if mem.down_stairs is not None and ldist <= 10 and mem.down_stairs != cur_pos and leoric_exceptional_escape:
                nxt = self.mapper.next_step_cached(
                    mem,
                    cur_pos,
                    mem.down_stairs,
                    monster_positions=monster_positions | leoric_avoid,
                    allow_closed_doors=True,
                    max_stride=self.config.move_step_stride,
                )
                if nxt is None:
                    nxt = self.mapper.next_step_cached(
                        mem,
                        cur_pos,
                        mem.down_stairs,
                        monster_positions=monster_positions | {lpos},
                        allow_closed_doors=True,
                        max_stride=self.config.move_step_stride,
                    )
                if nxt is not None:
                    door_lb = mem.doors.get(nxt)
                    if door_lb is not None and door_lb[1] == 0:
                        self._clear_non_boss_ignored_monsters(active_monsters)
                        return self._emit_cmd(cmd_operate_object(door_lb[0]), pmode=pmode_now)
                    bolt_into_open = (
                        cur_open_l <= 2
                        and (
                            ldist <= 4
                            or any(
                                max(abs(int(m.x) - cur_pos[0]), abs(int(m.y) - cur_pos[1])) <= 2
                                for m in active_monsters
                            )
                        )
                        and self.mapper.open_neighbor_count(mem, nxt[0], nxt[1]) >= 4
                    )
                    if not bolt_into_open:
                        leoric_bolt_move = nxt
            elif ldist <= 2:
                # Step away from blocking Leoric strictly into visited cleared tiles;
                # never abandon a 1:1 choke to flee into unexplored/open rooms.
                cur_open = self.mapper.open_neighbor_count(mem, cur_pos[0], cur_pos[1])
                in_choke_now = self.mapper.is_doorway_choke(mem, cur_pos[0], cur_pos[1])
                ux_l, uy_l = mem.up_stairs if mem.up_stairs is not None else cur_pos
                evade_cands: list[tuple[tuple[int, int, int, int, int], tuple[int, int]]] = []
                for ox_b in range(-3, 4):
                    for oy_b in range(-3, 4):
                        cand_l = (cur_pos[0] + ox_b, cur_pos[1] + oy_b)
                        if (
                            cand_l == cur_pos
                            or cand_l not in mem.visited_tiles
                            or cand_l in monster_positions
                            or not self.mapper.is_safe_walkable(mem, cand_l)
                        ):
                            continue
                        d_lpos = max(abs(cand_l[0] - lpos[0]), abs(cand_l[1] - lpos[1]))
                        if d_lpos < 2 or d_lpos <= ldist:
                            continue
                        cand_open = self.mapper.open_neighbor_count(mem, cand_l[0], cand_l[1])
                        if in_choke_now and cur_open <= 3 and cand_open >= 5:
                            continue
                        cand_adj = sum(
                            1 for mx_l, my_l in monster_positions
                            if max(abs(mx_l - cand_l[0]), abs(my_l - cand_l[1])) <= 1
                        )
                        if cand_adj >= 1:
                            continue
                        p_evade = self.mapper.astar_path(
                            mem, cur_pos, cand_l, monster_positions=monster_positions | {lpos}
                        )
                        if p_evade is None or len(p_evade) < 2:
                            continue
                        is_chk_c = 1 if self.mapper.is_doorway_choke(mem, cand_l[0], cand_l[1]) else 0
                        d_up_c = max(abs(cand_l[0] - ux_l), abs(cand_l[1] - uy_l))
                        evade_cands.append(((is_chk_c, -cand_open, -d_up_c, d_lpos, -len(p_evade)), cand_l))
                if evade_cands:
                    evade_cands.sort(reverse=True)
                    evade_goal = evade_cands[0][1]
                    nxt_ev = self.mapper.next_step_cached(
                        mem,
                        cur_pos,
                        evade_goal,
                        monster_positions=monster_positions | {lpos},
                        max_stride=1 if in_choke_now else min(3, self.config.move_step_stride),
                    )
                    if nxt_ev is not None:
                        self._last_goal = evade_goal
                        return self._emit_cmd(cmd_move(nxt_ev[0], nxt_ev[1]), pmode=pmode_now)
        if floor_key_b in self._leoric_skipped_floors:
            known_lpos = self._leoric_pos_by_floor.get(floor_key_b)
            if known_lpos is not None:
                self.mapper.blacklisted_targets[known_lpos] = max(
                    self.mapper.blacklisted_targets.get(known_lpos, 0), 50
                )
                if mem.down_stairs is not None:
                    for dpos, (_, dstate) in list(mem.doors.items()):
                        if dstate == 0 and max(abs(dpos[0] - known_lpos[0]), abs(dpos[1] - known_lpos[1])) <= 9:
                            self.mapper.blacklisted_targets[dpos] = max(
                                self.mapper.blacklisted_targets.get(dpos, 0), 50
                            )
                    for fpos_l in list(mem.frontier_candidates):
                        if max(abs(fpos_l[0] - known_lpos[0]), abs(fpos_l[1] - known_lpos[1])) <= 10:
                            self.mapper.blacklisted_targets[fpos_l] = max(
                                self.mapper.blacklisted_targets.get(fpos_l, 0), 50
                            )
                filtered_mobs = []
                for m in active_monsters:
                    mname_l = (m.name or "").lower()
                    if (
                        "skeleton" in mname_l
                        and max(abs(int(m.x) - known_lpos[0]), abs(int(m.y) - known_lpos[1])) <= 7
                        and max(abs(int(m.x) - cur_pos[0]), abs(int(m.y) - cur_pos[1])) > 1
                    ):
                        self.combat._ignored_monsters[m.index] = max(
                            self.combat._ignored_monsters.get(m.index, 0), 40
                        )
                    else:
                        filtered_mobs.append(m)
                active_monsters = filtered_mobs
                non_leoric_frontiers = [
                    ft for ft in mem.frontier_candidates
                    if max(abs(ft[0] - known_lpos[0]), abs(ft[1] - known_lpos[1])) > 10
                    and ft not in self.mapper.blacklisted_targets
                ]
                if mem.down_stairs is not None and p._pLevel >= 4 and (
                    not non_leoric_frontiers
                    or (
                        leoric_mob is not None
                        and ldist_now <= 6
                        and (hp_pct_l < 0.35 or total_heals_l <= 1)
                    )
                ):
                    self._commit_descend_floor = floor_key_b
        nav_monster_positions = monster_positions | leoric_avoid
        if leoric_bolt_move is not None and mem.down_stairs is not None:
            self._last_goal = mem.down_stairs
            return self._emit_cmd(cmd_move(leoric_bolt_move[0], leoric_bolt_move[1]), pmode=pmode_now)

        # Open-Door Step-Back: pull back 1 cleared tile after opening a door and wait out 2-tick dispatch latency
        if self._door_peek_stepback is not None:
            dpos_p, ticks_p, target_back = self._door_peek_stepback
            door_info = mem.doors.get(dpos_p)
            if (
                ticks_p <= 1
                or in_immediate_melee
                or max(abs(cur_pos[0] - dpos_p[0]), abs(cur_pos[1] - dpos_p[1])) >= 2
            ):
                self._door_peek_stepback = None
            elif door_info is not None and door_info[1] == 0:
                self._door_peek_stepback = (dpos_p, ticks_p - 1, target_back)
            elif target_back is not None:
                if cur_pos == target_back:
                    self._door_peek_stepback = None
                else:
                    self._door_peek_stepback = (dpos_p, ticks_p - 1, target_back)
                    return []
            else:
                self._door_peek_stepback = (dpos_p, ticks_p - 1, None)
                best_back: tuple[int, int] | None = None
                best_key_b = (-1, -99)
                cur_d_b = max(abs(cur_pos[0] - dpos_p[0]), abs(cur_pos[1] - dpos_p[1]))
                for dx_b, dy_b in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                    cand_b = (cur_pos[0] + dx_b, cur_pos[1] + dy_b)
                    if (
                        cand_b in mem.visited_tiles
                        and cand_b not in monster_positions
                        and self.mapper.is_safe_walkable(mem, cand_b)
                    ):
                        nd_b = max(abs(cand_b[0] - dpos_p[0]), abs(cand_b[1] - dpos_p[1]))
                        if nd_b > cur_d_b:
                            key_b = (nd_b, -self.mapper.open_neighbor_count(mem, cand_b[0], cand_b[1]))
                            if key_b > best_key_b:
                                best_key_b = key_b
                                best_back = cand_b
                if best_back is not None:
                    self._door_peek_stepback = (dpos_p, 12, best_back)
                    self._last_goal = best_back
                    return self._emit_cmd(cmd_move(best_back[0], best_back[1]), pmode=pmode_now)

        # Clean stair-bolt when floor is committed to descend (e.g., L3 Leoric timeout / stall exit)
        if self._commit_descend_floor == floor_key_b and mem.down_stairs is not None and adj_mob_count == 0:
            _hp_pct_bolt = raw_to_display_hp(p._pHitPoints) / float(max(1, raw_to_display_hp(p._pMaxHP)))
            _heals_bolt = self.resources.count_healing_potions(frame)
            _close_non_boss = sum(
                1
                for m in active_monsters
                if max(abs(int(m.x) - cur_pos[0]), abs(int(m.y) - cur_pos[1])) <= 3
                and not any(sub in (m.name or "").lower() for sub in ("butcher", "leoric", "skeleton king"))
            )
            _hold_corridor_bolt = (
                self.mapper.open_neighbor_count(mem, cur_pos[0], cur_pos[1]) <= 2
                and _close_non_boss >= 2
                and leoric_mob is None
                and butcher_mob is None
                and not (_hp_pct_bolt < 0.35 and _heals_bolt == 0)
            )
            if _hold_corridor_bolt:
                pass
            elif cur_pos == mem.down_stairs:
                self._stalled_ticks = 0
                return []
            else:
                nxt_desc = self.mapper.next_step_cached(
                    mem,
                    cur_pos,
                    mem.down_stairs,
                    monster_positions=nav_monster_positions,
                    allow_closed_doors=True,
                    max_stride=self.config.move_step_stride,
                )
                if nxt_desc is None and leoric_avoid:
                    nxt_desc = self.mapper.next_step_cached(
                        mem,
                        cur_pos,
                        mem.down_stairs,
                        monster_positions=monster_positions,
                        allow_closed_doors=True,
                        max_stride=self.config.move_step_stride,
                    )
                if nxt_desc is not None:
                    door_desc = mem.doors.get(nxt_desc)
                    if door_desc is not None and door_desc[1] == 0:
                        self._clear_non_boss_ignored_monsters(active_monsters)
                        return self._emit_cmd(cmd_operate_object(door_desc[0]), pmode=pmode_now)
                    self._last_goal = mem.down_stairs
                    if any(max(abs(nxt_desc[0] - fx), abs(nxt_desc[1] - fy)) <= 1 for fx, fy in mem.forbidden_tiles):
                        return self._emit_cmd(cmd_move(mem.down_stairs[0], mem.down_stairs[1]), pmode=pmode_now)
                    return self._emit_cmd(cmd_move(nxt_desc[0], nxt_desc[1]), pmode=pmode_now)

        # 6. Combat & doorway ambush/kiting BEFORE non-urgent stat allocation or gear upgrades
        combat_cmd = self.combat.decide_combat(
            frame,
            self.mapper,
            mem,
            self.config,
            items_by_id=items_by_id,
            active_monsters=active_monsters,
        )
        if combat_cmd is not None:
            self._stalled_ticks = 0
            if combat_cmd.WhichOneof("command") == "move":
                self._last_goal = (int(combat_cmd.move.targetX), int(combat_cmd.move.targetY))
            return self._emit_cmd(combat_cmd, pmode=pmode_now)

        if self.combat.holding_choke:
            self._stalled_ticks = 0
            stat_cmd = self.knapsack.maybe_allocate_stat(frame, items_by_id=items_by_id)
            if stat_cmd is not None:
                return [stat_cmd]
            eq_cmd = self.resources.maybe_maintain_equipment(
                frame, self.config, in_combat=ranged_threat_vis, items_by_id=items_by_id, active_monsters=active_monsters
            )
            if eq_cmd is not None:
                return [eq_cmd]
            id_cmd = self.resources.maybe_use_identify_scroll(frame, self.config, items_by_id=items_by_id)
            if id_cmd is not None:
                return [id_cmd]
            return []

        # 7. Safe out-of-combat maintenance: stat allocation, proactive repair/upgrades, Identify scrolls
        stat_cmd = self.knapsack.maybe_allocate_stat(frame, items_by_id=items_by_id)
        if stat_cmd is not None:
            return [stat_cmd]

        eq_cmd = self.resources.maybe_maintain_equipment(
            frame, self.config, in_combat=False, items_by_id=items_by_id, active_monsters=active_monsters
        )
        if eq_cmd is not None:
            return [eq_cmd]

        id_cmd = self.resources.maybe_use_identify_scroll(frame, self.config, items_by_id=items_by_id)
        if id_cmd is not None:
            return [id_cmd]

        # 8. Safe shrine gamble (conserving Divine Shrines until injured or descending) & high-value loot pickup
        frontier, door_idx = self.mapper.find_exploration_frontier(mem, cur_pos[0], cur_pos[1], monster_positions)
        if (
            self._committed_frontier is not None
            and self._committed_frontier_ticks > 0
            and self._committed_frontier in mem.frontier_candidates
            and self._committed_frontier not in self.mapper.blacklisted_targets
            and mem.doors.get(self._committed_frontier, (0, 1))[1] != 1
        ):
            frontier = self._committed_frontier
            door_idx = mem.doors[frontier][0] if frontier in mem.doors and mem.doors[frontier][1] == 0 else None
        elif frontier is not None:
            self._committed_frontier = frontier
            self._committed_frontier_ticks = 90
        else:
            self._committed_frontier = None
            self._committed_frontier_ticks = 0
        has_close_loot = any(
            gid not in self.resources.dropped_item_ids
            and gid not in self._ignored_ground_ids
            and gid in items_by_id
            and (int(items_by_id[gid]._ix), int(items_by_id[gid]._iy)) not in self.mapper.blacklisted_targets
            and (int(items_by_id[gid]._ix), int(items_by_id[gid]._iy)) not in mem.forbidden_adjacent
            and max(abs(int(items_by_id[gid]._ix) - cur_pos[0]), abs(int(items_by_id[gid]._iy) - cur_pos[1])) <= 6
            for gid in frame.groundItemID
        )
        underleveled_early_floor = (
            self.config.min_clear_level_buffer > 0
            and (
                (frame.currlevel == 1 and p._pLevel < self.config.l1_target_level)
                or (
                    2 <= frame.currlevel <= 4
                    and p._pLevel < frame.currlevel + self.config.min_clear_level_buffer
                )
            )
        )
        min_seen_early = 750 if (self.config.wait_while_busy and 1 <= frame.currlevel <= 3) else 0
        floor_key = (int(frame.gnDifficulty), int(frame.currlevel))
        for m in frame.monsterData:
            if m.mode == MonsterMode.DEATH and (
                "leoric" in (m.name or "").lower() or "skeleton king" in (m.name or "").lower()
            ):
                self._leoric_slain_floors.add(floor_key)
        need_leoric = (
            self.config.wait_while_busy
            and frame.currlevel > 0
            and ((int(frame.currlevel) - 1) % 16) + 1 == 3
            and floor_key not in self._leoric_slain_floors
            and floor_key not in self._leoric_skipped_floors
            and self._has_strength_for_leoric(frame, p, items_by_id)
        )
        diff_now = int(frame.gnDifficulty)
        base_lvl_now = ((int(frame.currlevel) - 1) % 16) + 1 if frame.currlevel > 0 else 0
        if diff_now == 0:
            if base_lvl_now <= 12:
                gate_target_clvl = min(17, 5 + base_lvl_now)
            else:
                gate_target_clvl = 17 + (base_lvl_now - 12)
        elif diff_now == 1:
            gate_target_clvl = 20 + int(base_lvl_now * 10 / 16)
        else:
            gate_target_clvl = 30
        need_more_xp_on_floor = self.config.wait_while_busy and frame.currlevel > 0 and p._pLevel < gate_target_clvl
        has_unopened_doors = any(
            dstate == 0 and dpos not in self.mapper.blacklisted_targets and dpos not in mem.forbidden_adjacent
            for dpos, (_, dstate) in mem.doors.items()
        )
        # Targeted Ironman pack-skip: only skip Butcher (when undergeared) or lethal Spitter/unique packs when out of heals
        hp_pct_now_b = raw_to_display_hp(p._pHitPoints) / float(max(1, raw_to_display_hp(p._pMaxHP)))
        total_heals_now = self.resources.count_healing_potions(frame)
        skipped_pack_ids: set[int] = set()
        if floor_key in self._butcher_skipped_floors:
            for m in active_monsters:
                if "butcher" in (m.name or "").lower():
                    skipped_pack_ids.add(m.index)
        if floor_key in self._leoric_skipped_floors:
            for m in active_monsters:
                lname_l = (m.name or "").lower()
                if "leoric" in lname_l or "skeleton king" in lname_l:
                    skipped_pack_ids.add(m.index)
        if hp_pct_now_b < 0.35 and total_heals_now <= 1 and base_lvl_now != 16:
            for m in active_monsters:
                lname_m = (m.name or "").lower()
                if (
                    ("spitter" in lname_m or "acid" in lname_m or m.unique)
                    and "leoric" not in lname_m
                    and "lazarus" not in lname_m
                    and "diablo" not in lname_m
                ):
                    mdist_s = max(abs(int(m.x) - cur_pos[0]), abs(int(m.y) - cur_pos[1]))
                    if mdist_s <= 3 or (
                        mdist_s <= 6 and self.mapper.has_missile_los(mem, cur_pos, (int(m.x), int(m.y)))
                    ):
                        continue
                    skipped_pack_ids.add(m.index)
                    self.combat._ignored_monsters[m.index] = max(
                        self.combat._ignored_monsters.get(m.index, 0), 180
                    )
        descend_mobs = [m for m in active_monsters if m.index not in skipped_pack_ids]
        active_frontier_count = sum(
            1 for ft in mem.frontier_candidates if ft not in self.mapper.blacklisted_targets
        )
        has_unvisited_heal_source = any(
            fpos not in mem.visited_fountains and ftype == ObjectId.OBJ_BLOODFTN
            for fpos, (_, ftype) in mem.fountains.items()
        ) or any(
            spos not in mem.visited_shrines and stype == ShrineType.DIVINE
            for spos, (_, _, stype) in mem.shrines.items()
        )
        has_usable_heal_spell = bool(int(p._pMemSpells) & (1 << (SpellID.HEALING - 1))) and (
            raw_to_display_hp(p._pMana) >= 12
            or any(
                iid >= 0
                and iid in items_by_id
                and items_by_id[iid]._iMiscId in {ItemMiscId.IMISC_MANA, ItemMiscId.IMISC_FULLMANA}
                for iid in list(p.SpdList) + list(p.InvList)
            )
        )
        has_skipped_floor_threat = (
            floor_key in self._butcher_skipped_floors
            or floor_key in self._leoric_skipped_floors
            or bool(skipped_pack_ids)
        )
        low_hp_no_heals_descend = (
            total_heals_now == 0
            and hp_pct_now_b < 0.25
            and 3 <= base_lvl_now < 16
            and not has_unvisited_heal_source
            and not has_usable_heal_spell
            and (
                has_skipped_floor_threat
                or (active_frontier_count <= 2 and not has_unopened_doors)
            )
        )
        commit_descend_now = (
            self._commit_descend_floor == floor_key and mem.down_stairs is not None
        )
        should_descend = (
            mem.down_stairs is not None
            and (
                commit_descend_now
                or frontier is None
                or self._force_descend_ticks > 0
                or mem.ticks_on_floor >= self.config.max_ticks_per_floor
                or (
                    not descend_mobs
                    and not has_close_loot
                    and not underleveled_early_floor
                    and not need_leoric
                    and len(mem.seen) >= min_seen_early
                    and (
                        (active_frontier_count <= (0 if self.config.wait_while_busy else 3) and not has_unopened_doors)
                        or low_hp_no_heals_descend
                        or (diff_now >= 2 and not need_more_xp_on_floor and mem.ticks_on_floor >= self.config.quick_descend_ticks)
                    )
                )
            )
        )
        hp_pct = raw_to_display_hp(p._pHitPoints) / float(max(1, raw_to_display_hp(p._pMaxHP)))
        avoid_down_stairs = (
            mem.down_stairs is not None
            and not should_descend
            and cur_pos != mem.down_stairs
        )
        explore_nav_avoid = (
            (nav_monster_positions | {mem.down_stairs})
            if avoid_down_stairs
            else nav_monster_positions
        )
        explore_mob_avoid = (
            (monster_positions | {mem.down_stairs})
            if avoid_down_stairs
            else monster_positions
        )
        near_down_stairs = (
            avoid_down_stairs
            and max(abs(cur_pos[0] - mem.down_stairs[0]), abs(cur_pos[1] - mem.down_stairs[1])) <= 4
        )

        # Pull L16 levers (Unholy Altar maze) when discovered so Diablo's chamber unlocks
        for lpos, (oidx, _otype) in list(mem.levers.items()):
            if lpos in mem.pulled_levers or lpos in self.mapper.blacklisted_targets:
                continue
            ldist = max(abs(lpos[0] - cur_pos[0]), abs(lpos[1] - cur_pos[1]))
            if ldist <= 2:
                mem.pulled_levers.add(lpos)
                mem.levers.pop(lpos, None)
                self._last_goal = lpos
                return self._emit_cmd(cmd_operate_object(oidx), pmode=pmode_now)
            _l_stride = 1 if near_down_stairs else self.config.move_step_stride
            nxt = self.mapper.next_step_cached(
                mem,
                cur_pos,
                lpos,
                monster_positions=explore_mob_avoid,
                max_stride=_l_stride,
            )
            if nxt is None and avoid_down_stairs:
                nxt = self.mapper.next_step_cached(
                    mem,
                    cur_pos,
                    lpos,
                    monster_positions=monster_positions,
                    max_stride=_l_stride,
                )
            if nxt is not None:
                self._last_goal = lpos
                return self._emit_cmd(cmd_move(nxt[0], nxt[1]), pmode=pmode_now)

        if self._kickout_frontier_ticks == 0 and self._force_descend_ticks == 0 and not commit_descend_now:
            for spos, (oidx, otype, stype) in list(mem.shrines.items()):
                if spos in mem.visited_shrines or spos in self.mapper.blacklisted_targets:
                    continue
                if self.resources.should_use_shrine(otype, stype, frame, self.config):
                    sdist = max(abs(spos[0] - cur_pos[0]), abs(spos[1] - cur_pos[1]))
                    if should_descend and sdist > 14 and hp_pct >= 0.65 and (
                        p._pClass != HeroClass.SORCERER or mana_pct >= 0.65
                    ):
                        continue
                    if self.config.conserve_divine_shrines and stype == ShrineType.DIVINE:
                        hp_low = hp_pct < 0.78
                        sorc_mana_low = p._pClass == HeroClass.SORCERER and mana_pct < 0.65
                        descend_topoff = (
                            should_descend
                            and sdist <= 8
                            and (hp_pct < 0.92 or (p._pClass == HeroClass.SORCERER and mana_pct < 0.92))
                        )
                        if not (hp_low or sorc_mana_low or descend_topoff):
                            continue
                    if sdist <= 2:
                        mem.visited_shrines.add(spos)
                        self._last_goal = spos
                        return self._emit_cmd(cmd_operate_object(oidx), pmode=pmode_now)
                    _s_stride = 1 if near_down_stairs else self.config.move_step_stride
                    nxt = self.mapper.next_step_cached(
                        mem,
                        cur_pos,
                        spos,
                        monster_positions=explore_mob_avoid,
                        max_stride=_s_stride,
                    )
                    if nxt is None and avoid_down_stairs:
                        nxt = self.mapper.next_step_cached(
                            mem,
                            cur_pos,
                            spos,
                            monster_positions=monster_positions,
                            max_stride=_s_stride,
                        )
                    if nxt is not None:
                        self._last_goal = spos
                        return self._emit_cmd(cmd_move(nxt[0], nxt[1]), pmode=pmode_now)

        if self._committed_loot_id is not None and (
            self._committed_loot_id not in frame.groundItemID
            or self._committed_loot_id in self._ignored_ground_ids
        ):
            self._committed_loot_id = None

        if (
            self._kickout_frontier_ticks == 0
            and self._force_descend_ticks == 0
            and not commit_descend_now
            and not (frame.currlevel == 16 and active_monsters)
        ):
            loot_cmd = self.knapsack.maybe_pickup_loot(
                frame,
                self.mapper,
                mem,
                self.config,
                ignored_item_ids=self.resources.dropped_item_ids | self._ignored_ground_ids,
                items_by_id=items_by_id,
                preferred_item_id=self._committed_loot_id,
                urgent_only=should_descend,
            )
            if loot_cmd is not None:
                tid = self.knapsack.last_target_item_id
                tpos = self.knapsack.last_target_pos
                if tid is not None:
                    self._committed_loot_id = tid
                    self._loot_pursuit_ticks[tid] = self._loot_pursuit_ticks.get(tid, 0) + 1
                    pursuit_limit = 90 if self.config.wait_while_busy else 18
                    attempt_limit = 5 if self.config.wait_while_busy else 3
                    if (
                        self._loot_pursuit_ticks[tid] >= pursuit_limit
                        or self._loot_get_attempts.get(tid, 0) >= attempt_limit
                    ):
                        self._ignored_ground_ids.add(tid)
                        if tpos is not None:
                            self.mapper.blacklisted_targets[tpos] = max(
                                self.mapper.blacklisted_targets.get(tpos, 0), 250
                            )
                        self._committed_loot_id = None
                        loot_cmd = None
                if loot_cmd is not None:
                    if tpos is not None:
                        self._last_goal = tpos
                    elif loot_cmd.WhichOneof("command") == "getItem":
                        it_match = items_by_id.get(loot_cmd.getItem.ID)
                        if it_match is not None:
                            self._last_goal = (int(it_match._ix), int(it_match._iy))
                    elif loot_cmd.WhichOneof("command") == "move":
                        self._last_goal = (int(loot_cmd.move.targetX), int(loot_cmd.move.targetY))
                    emitted_loot = self._emit_cmd(loot_cmd, pmode=pmode_now)
                    if emitted_loot and loot_cmd.WhichOneof("command") == "getItem" and tid is not None:
                        self._loot_get_attempts[tid] = self._loot_get_attempts.get(tid, 0) + 1
                    return emitted_loot

        # 8a-fountain. Safe Blood/Purifying fountains when injured or low on mana
        if (
            self._kickout_frontier_ticks == 0
            and self._force_descend_ticks == 0
            and not commit_descend_now
            and not active_monsters
        ):
            for fpos, (fidx, ftype) in list(mem.fountains.items()):
                if fpos in mem.visited_fountains or fpos in self.mapper.blacklisted_targets:
                    continue
                need_fountain = (
                    (ftype == ObjectId.OBJ_BLOODFTN and hp_pct < 0.96)
                    or (ftype == ObjectId.OBJ_PURIFYINGFTN and raw_to_display_hp(p._pMaxMana) > 0 and mana_pct < 0.90)
                )
                if not need_fountain:
                    continue
                fdist = max(abs(fpos[0] - cur_pos[0]), abs(fpos[1] - cur_pos[1]))
                if fdist > 12:
                    continue
                if fdist <= 1:
                    clicks = self._fountain_clicks.get(fpos, 0) + 1
                    self._fountain_clicks[fpos] = clicks
                    if clicks >= 8:
                        mem.visited_fountains.add(fpos)
                    self._last_goal = fpos
                    return self._emit_cmd(cmd_operate_object(fidx), pmode=pmode_now)
                _f_stride = 1 if near_down_stairs else self.config.move_step_stride
                nxt = self.mapper.next_step_cached(
                    mem,
                    cur_pos,
                    fpos,
                    monster_positions=explore_mob_avoid,
                    max_stride=_f_stride,
                )
                if nxt is None and avoid_down_stairs:
                    nxt = self.mapper.next_step_cached(
                        mem,
                        cur_pos,
                        fpos,
                        monster_positions=monster_positions,
                        max_stride=_f_stride,
                    )
                if nxt is not None:
                    self._last_goal = fpos
                    return self._emit_cmd(cmd_move(nxt[0], nxt[1]), pmode=pmode_now)

        # 8b. Open safe nearby loot containers (chests/barrels/racks/sarcophagi/bookcases/bookstands) when no immediate threat
        near_threat = any(
            max(abs(int(m.x) - cur_pos[0]), abs(int(m.y) - cur_pos[1])) <= 5
            and self.mapper.has_missile_los(mem, cur_pos, (int(m.x), int(m.y)))
            for m in active_monsters
        )
        if (
            self._kickout_frontier_ticks == 0
            and self._force_descend_ticks == 0
            and not should_descend
            and not commit_descend_now
            and self.config.open_loot_containers
            and not near_threat
            and hp_pct >= 0.45
        ):
            lh_c = items_by_id.get(p.InvBody[EquipSlot.LEFTHAND]) if len(p.InvBody) > EquipSlot.LEFTHAND else None
            rogue_needs_gear = (
                p._pClass == HeroClass.ROGUE
                and (
                    lh_c is None
                    or (lh_c._itype == ItemType.BOW and int(lh_c._iMaxDam) <= 5 and int(lh_c._iPLDam) <= 0)
                )
            )
            cont = self.mapper.find_nearest_container(
                mem,
                cur_pos[0],
                cur_pos[1],
                monster_positions,
                max_dist=12 if rogue_needs_gear else 8,
                include_trapped=(
                    self.config.use_cursor_skill_protocol
                    and p._pClass == HeroClass.ROGUE
                    and bool(int(p._pAblSpells) & (1 << (SpellID.TRAP_DISARM - 1)))
                ),
            )
            if cont is not None:
                cpos, cidx = cont
                cobj = mem.containers.get(cpos)
                ctype = cobj[1] if cobj is not None else -1
                cdist = max(abs(cpos[0] - cur_pos[0]), abs(cpos[1] - cur_pos[1]))
                is_cardinal_adj = (abs(cpos[0] - cur_pos[0]) + abs(cpos[1] - cur_pos[1])) == 1
                sarc_needs_cardinal = (
                    ctype == ObjectId.OBJ_SARC
                    and cdist == 1
                    and not is_cardinal_adj
                    and any(
                        (cpos[0] + ox, cpos[1] + oy) not in monster_positions
                        and self.mapper.is_safe_walkable(mem, (cpos[0] + ox, cpos[1] + oy))
                        for ox, oy in ((1, 0), (-1, 0), (0, 1), (0, -1))
                    )
                )
                if cdist <= 1 and not sarc_needs_cardinal:
                    if (
                        self.config.use_cursor_skill_protocol
                        and p._pClass == HeroClass.ROGUE
                        and ctype in TRAPPABLE_CONTAINER_OBJECT_IDS
                        and cpos not in self._disarmed_containers
                        and self._disarm_attempts.get(cpos, 0) < 1
                        and bool(int(p._pAblSpells) & (1 << (SpellID.TRAP_DISARM - 1)))
                    ):
                        if p._pRSpell != SpellID.TRAP_DISARM or p._pRsplType != SpellType.SKILL:
                            self._last_goal = cpos
                            return self._emit_cmd(cmd_set_spell(SpellID.TRAP_DISARM, SpellType.SKILL), pmode=pmode_now)
                        self._disarm_attempts[cpos] = 1
                        self._disarmed_containers.add(cpos)
                        self._pending_disarm_obj = (cidx, cpos)
                        self._last_goal = cpos
                        return self._emit_cmd(cmd_cast_xy(cpos[0], cpos[1]), pmode=pmode_now)
                    emitted = self._emit_cmd(cmd_operate_object(cidx), pmode=pmode_now)
                    if emitted:
                        attempts = self._container_attempts.get(cpos, 0) + 1
                        self._container_attempts[cpos] = attempts
                        if attempts >= 2:
                            mem.opened_containers.add(cpos)
                            mem.containers.pop(cpos, None)
                    self._last_goal = cpos
                    return emitted
                cx, cy = cpos
                adj_offsets = (
                    ((1, 0), (-1, 0), (0, 1), (0, -1))
                    if ctype == ObjectId.OBJ_SARC
                    else ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1))
                )
                adj_candidates = [
                    (cx + ox, cy + oy)
                    for ox, oy in adj_offsets
                    if (cx + ox, cy + oy) not in monster_positions
                    and self.mapper.is_safe_walkable(mem, (cx + ox, cy + oy))
                ]
                adj_candidates.sort(key=lambda a: abs(a[0] - cur_pos[0]) + abs(a[1] - cur_pos[1]))
                _c_stride = 1 if near_down_stairs else self.config.move_step_stride
                for adj in adj_candidates:
                    nxt = self.mapper.next_step_cached(
                        mem,
                        cur_pos,
                        adj,
                        monster_positions=explore_mob_avoid,
                        max_stride=_c_stride,
                    )
                    if nxt is None and avoid_down_stairs:
                        nxt = self.mapper.next_step_cached(
                            mem,
                            cur_pos,
                            adj,
                            monster_positions=monster_positions,
                            max_stride=_c_stride,
                        )
                    if nxt is not None:
                        self._last_goal = cpos
                        return self._emit_cmd(cmd_move(nxt[0], nxt[1]), pmode=pmode_now)

        # 9. Controlled descent onto down-stairs (when frontier cleared or floor tick budget reached)
        if should_descend and mem.down_stairs is not None:
            if frontier is None and len(mem.seen) >= 1200:
                self._force_descend_ticks = max(self._force_descend_ticks, 45)
            if cur_pos == mem.down_stairs:
                self._stalled_ticks = 0
                return []
            nxt = self.mapper.next_step_cached(
                mem,
                cur_pos,
                mem.down_stairs,
                monster_positions=nav_monster_positions,
                allow_closed_doors=True,
                max_stride=self.config.move_step_stride,
            )
            if nxt is None and leoric_avoid:
                nxt = self.mapper.next_step_cached(
                    mem,
                    cur_pos,
                    mem.down_stairs,
                    monster_positions=monster_positions,
                    allow_closed_doors=True,
                    max_stride=self.config.move_step_stride,
                )
            if nxt is not None:
                door = mem.doors.get(nxt)
                if door is not None and door[1] == 0:
                    self._clear_non_boss_ignored_monsters(active_monsters)
                    return self._emit_cmd(cmd_operate_object(door[0]), pmode=pmode_now)
                self._last_goal = mem.down_stairs
                # If stepping next to a forbidden trigger, target down_stairs directly so Move stays legal
                if any(max(abs(nxt[0] - fx), abs(nxt[1] - fy)) <= 1 for fx, fy in mem.forbidden_tiles):
                    return self._emit_cmd(cmd_move(mem.down_stairs[0], mem.down_stairs[1]), pmode=pmode_now)
                return self._emit_cmd(cmd_move(nxt[0], nxt[1]), pmode=pmode_now)

        # 10. Explore unseen frontier or open blocking door
        if frontier is not None:
            if door_idx is not None:
                open_range = 2
                if max(abs(frontier[0] - cur_pos[0]), abs(frontier[1] - cur_pos[1])) <= open_range:
                    self._last_goal = frontier
                    if frame.currlevel >= 1:
                        self._door_peek_stepback = (frontier, 10, None)
                    self._clear_non_boss_ignored_monsters(active_monsters)
                    return self._emit_cmd(cmd_operate_object(door_idx), pmode=pmode_now)
                _fd_stride = 1 if near_down_stairs else self.config.move_step_stride
                nxt = self.mapper.next_step_cached(
                    mem,
                    cur_pos,
                    frontier,
                    monster_positions=explore_nav_avoid,
                    allow_closed_doors=True,
                    max_stride=_fd_stride,
                )
                if nxt is None and leoric_avoid:
                    nxt = self.mapper.next_step_cached(
                        mem,
                        cur_pos,
                        frontier,
                        monster_positions=explore_mob_avoid,
                        allow_closed_doors=True,
                        max_stride=_fd_stride,
                    )
                if nxt is None and avoid_down_stairs:
                    nxt = self.mapper.next_step_cached(
                        mem,
                        cur_pos,
                        frontier,
                        monster_positions=nav_monster_positions,
                        allow_closed_doors=True,
                        max_stride=_fd_stride,
                    )
                if nxt is not None:
                    door_at_nxt = mem.doors.get(nxt)
                    if door_at_nxt is not None and door_at_nxt[1] == 0:
                        self._last_goal = nxt
                        if frame.currlevel >= 1:
                            self._door_peek_stepback = (nxt, 10, None)
                        self._clear_non_boss_ignored_monsters(active_monsters)
                        return self._emit_cmd(cmd_operate_object(door_at_nxt[0]), pmode=pmode_now)
                    self._last_goal = frontier
                    return self._emit_cmd(cmd_move(nxt[0], nxt[1]), pmode=pmode_now)
            near_fog_now = (
                self.mapper.is_near_fog(mem, cur_pos, radius=3)
                or max(abs(frontier[0] - cur_pos[0]), abs(frontier[1] - cur_pos[1])) <= 5
            )
            explore_stride = (
                (
                    1
                    if (
                        p._pClass in {HeroClass.ROGUE, HeroClass.SORCERER}
                        or self.config.wait_while_busy
                    )
                    else min(2, self.config.move_step_stride)
                )
                if near_fog_now
                else self.config.move_step_stride
            )
            if near_down_stairs:
                explore_stride = 1
            use_wide_corners = p._pClass in {HeroClass.ROGUE, HeroClass.SORCERER}
            nxt = self.mapper.next_step_cached(
                mem,
                cur_pos,
                frontier,
                monster_positions=explore_nav_avoid,
                max_stride=explore_stride,
                wide_corners=use_wide_corners,
            )
            if nxt is None and leoric_avoid:
                nxt = self.mapper.next_step_cached(
                    mem,
                    cur_pos,
                    frontier,
                    monster_positions=explore_mob_avoid,
                    max_stride=explore_stride,
                    wide_corners=use_wide_corners,
                )
            if nxt is None and avoid_down_stairs:
                nxt = self.mapper.next_step_cached(
                    mem,
                    cur_pos,
                    frontier,
                    monster_positions=nav_monster_positions,
                    max_stride=explore_stride,
                    wide_corners=use_wide_corners,
                )
            if nxt is not None:
                self._last_goal = frontier
                return self._emit_cmd(cmd_move(nxt[0], nxt[1]), pmode=pmode_now)

        # Fallback: move toward down stairs if known even if path had a closed door
        if mem.down_stairs is not None:
            if cur_pos == mem.down_stairs:
                self._stalled_ticks = 0
                return []
            nxt = self.mapper.next_step_cached(
                mem,
                cur_pos,
                mem.down_stairs,
                monster_positions=nav_monster_positions,
                allow_closed_doors=True,
                max_stride=self.config.move_step_stride,
            )
            if nxt is None and leoric_avoid:
                nxt = self.mapper.next_step_cached(
                    mem,
                    cur_pos,
                    mem.down_stairs,
                    monster_positions=monster_positions,
                    allow_closed_doors=True,
                    max_stride=self.config.move_step_stride,
                )
            if nxt is not None:
                door = mem.doors.get(nxt)
                if door is not None and door[1] == 0:
                    self._clear_non_boss_ignored_monsters(active_monsters)
                    return self._emit_cmd(cmd_operate_object(door[0]), pmode=pmode_now)
                self._last_goal = mem.down_stairs
                return self._emit_cmd(cmd_move(nxt[0], nxt[1]), pmode=pmode_now)

        # Fallback: force door-aware pathing to frontier if standing idle
        if frontier is not None and pmode_now == PlayerMode.PM_STAND:
            _fb_stride = 1 if near_down_stairs else self.config.move_step_stride
            nxt = self.mapper.next_step_cached(
                mem,
                cur_pos,
                frontier,
                monster_positions=explore_nav_avoid,
                allow_closed_doors=True,
                max_stride=_fb_stride,
            )
            if nxt is None and leoric_avoid:
                nxt = self.mapper.next_step_cached(
                    mem,
                    cur_pos,
                    frontier,
                    monster_positions=explore_mob_avoid,
                    allow_closed_doors=True,
                    max_stride=_fb_stride,
                )
            if nxt is None and avoid_down_stairs:
                nxt = self.mapper.next_step_cached(
                    mem,
                    cur_pos,
                    frontier,
                    monster_positions=nav_monster_positions,
                    allow_closed_doors=True,
                    max_stride=_fb_stride,
                )
            if nxt is not None:
                door = mem.doors.get(nxt)
                if door is not None and door[1] == 0:
                    self._clear_non_boss_ignored_monsters(active_monsters)
                    return self._emit_cmd(cmd_operate_object(door[0]), pmode=pmode_now)
                self._last_goal = frontier
                return self._emit_cmd(cmd_move(nxt[0], nxt[1]), pmode=pmode_now)

        return []
