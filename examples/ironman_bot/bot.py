"""Hierarchical Ironman Example Bot (`IronmanExampleBot`).

Strictly consumes only `FrameUpdate` observations via `dait.sdk` / `dait.constants`
and emits at most 1 `Command` per game tick. Zero core evaluator imports.
"""

from __future__ import annotations

from collections import deque

from dait.constants import (
    CursorId,
    EquipSlot,
    HeroClass,
    ItemType,
    MonsterMode,
    PlayerMode,
    ShrineType,
    raw_to_display_hp,
)
from dait.proto import command_pb2, game_pb2
from dait.sdk import (
    cmd_cancel_qtext,
    cmd_clear_cursor,
    cmd_move,
    cmd_operate_object,
    cmd_toggle_inventory,
)
from examples.ironman_bot.combat import TacticalCombatController
from examples.ironman_bot.config import BotConfig
from examples.ironman_bot.inventory import KnapsackManager
from examples.ironman_bot.mapper import FogOfWarMapper
from examples.ironman_bot.resources import EpsilonResourceManager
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
        self._watchdog_floor_key: tuple[int, int] | None = None
        self._watchdog_xp: int = 0
        self._watchdog_seen: int = 0
        self._watchdog_anchor: tuple[int, int] | None = None
        self._watchdog_ticks: int = 0
        self._force_descend_ticks: int = 0
        self._kickout_frontier_ticks: int = 0
        self._committed_frontier: tuple[int, int] | None = None
        self._committed_frontier_ticks: int = 0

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
            else:
                self._watchdog_ticks += 1

            if self._watchdog_ticks >= 180:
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
                    if max(abs(int(m.x) - cur_pos[0]), abs(int(m.y) - cur_pos[1])) > 1:
                        self.combat._ignored_monsters[m.index] = max(
                            self.combat._ignored_monsters.get(m.index, 0), 150
                        )
                self._kickout_frontier_ticks = 140
                if mem.down_stairs is not None and mem.ticks_on_floor >= self.config.quick_descend_ticks:
                    self._force_descend_ticks = 220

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

        # 3c. Respect real-time DevilutionX action/walk animations while allowing surround escape
        if self.config.wait_while_busy and frame.stextflag == 0:
            if p._pmode in {PlayerMode.PM_GOTHIT, PlayerMode.PM_BLOCK}:
                allow_escape = (
                    frame.currlevel > 0
                    and adj_mob_count >= 2
                    and not self.mapper.is_doorway_choke(mem, cur_pos[0], cur_pos[1])
                )
                if not allow_escape:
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
                        max(abs(int(m.x) - cur_pos[0]), abs(int(m.y) - cur_pos[1])) <= 1
                        for m in active_monsters
                    )
                    if not near_mob and (self._tick - self._last_action_tick) < 14:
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

        # 5. Emergency gear repair (<= 3 dur), broken-weapon swap, or staff switch in combat
        lh_id = p.InvBody[EquipSlot.LEFTHAND] if len(p.InvBody) > EquipSlot.LEFTHAND else -1
        lh_it = items_by_id.get(lh_id)
        holding_non_sorc_staff = (
            p._pClass != HeroClass.SORCERER and lh_it is not None and lh_it._itype == ItemType.STAFF
        )
        if in_immediate_melee or ((p._pClass == HeroClass.SORCERER or holding_non_sorc_staff) and bool(active_monsters)):
            emerg_eq = self.resources.maybe_maintain_equipment(
                frame, self.config, in_combat=True, items_by_id=items_by_id, active_monsters=active_monsters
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
                frame, self.config, in_combat=False, items_by_id=items_by_id, active_monsters=active_monsters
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
        should_descend = (
            mem.down_stairs is not None
            and (
                frontier is None
                or self._force_descend_ticks > 0
                or mem.ticks_on_floor >= self.config.max_ticks_per_floor
                or (
                    not active_monsters
                    and not has_close_loot
                    and not underleveled_early_floor
                    and not need_leoric
                    and len(mem.seen) >= min_seen_early
                    and (
                        len(mem.frontier_candidates) <= 3
                        or (not need_more_xp_on_floor and mem.ticks_on_floor >= self.config.quick_descend_ticks)
                    )
                )
            )
        )
        hp_pct = raw_to_display_hp(p._pHitPoints) / float(max(1, raw_to_display_hp(p._pMaxHP)))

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
            nxt = self.mapper.next_step_cached(
                mem,
                cur_pos,
                lpos,
                monster_positions=monster_positions,
                max_stride=self.config.move_step_stride,
            )
            if nxt is not None:
                self._last_goal = lpos
                return self._emit_cmd(cmd_move(nxt[0], nxt[1]), pmode=pmode_now)

        if self._kickout_frontier_ticks == 0 and self._force_descend_ticks == 0:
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

        if (
            self._kickout_frontier_ticks == 0
            and self._force_descend_ticks == 0
            and not (frame.currlevel == 16 and active_monsters)
        ):
            loot_cmd = self.knapsack.maybe_pickup_loot(
                frame,
                self.mapper,
                mem,
                self.config,
                ignored_item_ids=self.resources.dropped_item_ids,
                items_by_id=items_by_id,
            )
            if loot_cmd is not None:
                if loot_cmd.WhichOneof("command") == "getItem":
                    it_match = items_by_id.get(loot_cmd.getItem.ID)
                    if it_match is not None:
                        self._last_goal = (int(it_match._ix), int(it_match._iy))
                elif loot_cmd.WhichOneof("command") == "move":
                    self._last_goal = (int(loot_cmd.move.targetX), int(loot_cmd.move.targetY))
                return self._emit_cmd(loot_cmd, pmode=pmode_now)

        # 8b. Open safe nearby loot containers (chests/barrels/racks/sarcophagi) when floor is clear
        if (
            self._kickout_frontier_ticks == 0
            and self._force_descend_ticks == 0
            and self.config.open_loot_containers
            and not active_monsters
            and hp_pct >= 0.45
            and (not should_descend or underleveled_early_floor or mem.ticks_on_floor < self.config.quick_descend_ticks)
        ):
            cont = self.mapper.find_nearest_container(
                mem, cur_pos[0], cur_pos[1], monster_positions, max_dist=8
            )
            if cont is not None:
                cpos, cidx = cont
                cdist = max(abs(cpos[0] - cur_pos[0]), abs(cpos[1] - cur_pos[1]))
                if cdist <= 1:
                    mem.opened_containers.add(cpos)
                    self._last_goal = cpos
                    return self._emit_cmd(cmd_operate_object(cidx), pmode=pmode_now)
                cx, cy = cpos
                for ox, oy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                    adj = (cx + ox, cy + oy)
                    if adj not in monster_positions and self.mapper.is_safe_walkable(mem, adj):
                        nxt = self.mapper.next_step_cached(
                            mem,
                            cur_pos,
                            adj,
                            monster_positions=monster_positions,
                            max_stride=self.config.move_step_stride,
                        )
                        if nxt is not None:
                            self._last_goal = cpos
                            return self._emit_cmd(cmd_move(nxt[0], nxt[1]), pmode=pmode_now)

        # 9. Controlled descent onto down-stairs (when frontier cleared or floor tick budget reached)
        if should_descend and mem.down_stairs is not None:
            if cur_pos == mem.down_stairs:
                self._stalled_ticks = 0
                return []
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
                    return self._emit_cmd(cmd_operate_object(door_idx), pmode=pmode_now)
                nxt = self.mapper.next_step_cached(
                    mem,
                    cur_pos,
                    frontier,
                    monster_positions=monster_positions,
                    allow_closed_doors=True,
                    max_stride=self.config.move_step_stride,
                )
                if nxt is not None:
                    door_at_nxt = mem.doors.get(nxt)
                    if door_at_nxt is not None and door_at_nxt[1] == 0:
                        self._last_goal = nxt
                        return self._emit_cmd(cmd_operate_object(door_at_nxt[0]), pmode=pmode_now)
                    self._last_goal = frontier
                    return self._emit_cmd(cmd_move(nxt[0], nxt[1]), pmode=pmode_now)
            nxt = self.mapper.next_step_cached(
                mem,
                cur_pos,
                frontier,
                monster_positions=monster_positions,
                max_stride=self.config.move_step_stride,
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
                monster_positions=monster_positions,
                allow_closed_doors=True,
                max_stride=self.config.move_step_stride,
            )
            if nxt is not None:
                door = mem.doors.get(nxt)
                if door is not None and door[1] == 0:
                    return self._emit_cmd(cmd_operate_object(door[0]), pmode=pmode_now)
                self._last_goal = mem.down_stairs
                return self._emit_cmd(cmd_move(nxt[0], nxt[1]), pmode=pmode_now)

        # Fallback: force door-aware pathing to frontier if standing idle
        if frontier is not None and pmode_now == PlayerMode.PM_STAND:
            nxt = self.mapper.next_step_cached(
                mem,
                cur_pos,
                frontier,
                monster_positions=monster_positions,
                allow_closed_doors=True,
                max_stride=self.config.move_step_stride,
            )
            if nxt is not None:
                door = mem.doors.get(nxt)
                if door is not None and door[1] == 0:
                    return self._emit_cmd(cmd_operate_object(door[0]), pmode=pmode_now)
                self._last_goal = frontier
                return self._emit_cmd(cmd_move(nxt[0], nxt[1]), pmode=pmode_now)

        return []
