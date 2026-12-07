"""Tactical Combat Controller with Doorway Kiting & Black Death Threat Asymmetry."""

from __future__ import annotations

from dait.constants import (
    BLACK_DEATH_SUBSTR,
    HeroClass,
    ItemType,
    MonsterMode,
    PlayerMode,
    SpellID,
    SpellType,
    raw_to_display_hp,
)
from dait.proto import command_pb2, game_pb2
from dait.sdk import (
    cmd_attack_monster,
    cmd_cast_monster,
    cmd_move,
    cmd_operate_object,
    cmd_set_spell,
)
from examples.ironman_bot.config import BotConfig
from examples.ironman_bot.mapper import FloorMemory, FogOfWarMapper


HIGH_PRIORITY_MOB_SUBSTRS: tuple[str, ...] = (
    "shaman",
    "spitter",
    "archer",
    "succub",
    "advocate",
    "mage",
    "witch",
)

SQUISHY_FAST_KILL_SUBSTRS: tuple[str, ...] = (
    "fallen",
    "carver",
    "devil kin",
    "dark one",
    "skeleton",
    "corpse axe",
    "corpse bow",
    "scavenger",
    "plague eater",
)


class TacticalCombatController:
    """Micro-positioning & threat prioritization linked to macro Ironman survival."""

    def __init__(self) -> None:
        self._last_target_index: int | None = None
        self._choke_hold_ticks: int = 0
        self._last_choke_min_dist: int | None = None
        self._choke_stall_ticks: int = 0
        self._retreat_streak: int = 0
        self._bd_kite_cooldown: int = 0
        self.holding_choke: bool = False
        self.is_retreating: bool = False
        self._active_choke_goal: tuple[int, int] | None = None
        self._choke_commit_ticks: int = 0
        self._retreat_cooldown: int = 0
        self._chase_target_index: int | None = None
        self._chase_best_dist: int = 999
        self._chase_stall_ticks: int = 0
        self._ignored_monsters: dict[int, int] = {}
        self._swings_on_target: int = 0
        self._last_combat_xp: int = 0
        self._stalemate_avoid: dict[int, int] = {}

    def _local_player(self, frame: game_pb2.FrameUpdate):
        for p in frame.playerData:
            if p.pnum == frame.player:
                return p
        return None

    def _has_ranged_option(
        self,
        frame: game_pb2.FrameUpdate,
        p,
        *,
        items_by_id: dict[int, data_pb2.ItemData] | None = None,
    ) -> tuple[bool, bool]:
        """Return `(has_bow, can_cast_firebolt)`."""
        if items_by_id is None:
            items_by_id = {it.ID: it for it in frame.itemData}
        has_bow = False
        for slot in (4, 5):  # LEFTHAND / RIGHTHAND
            if slot < len(p.InvBody) and p.InvBody[slot] >= 0:
                it = items_by_id.get(p.InvBody[slot])
                if it is not None and it._itype == ItemType.BOW and (it._iDurability > 0 or it._iMaxDur == 255):
                    has_bow = True
        mana = raw_to_display_hp(p._pMana)
        has_firebolt = bool(p._pMemSpells & (1 << (SpellID.FIREBOLT - 1))) and mana >= 6
        return has_bow, has_firebolt

    def _reset_combat_timers(self) -> None:
        self._choke_hold_ticks = 0
        self._last_choke_min_dist = None
        self._choke_stall_ticks = 0
        self._retreat_streak = 0
        self._bd_kite_cooldown = 0
        self._last_target_index = None
        self._active_choke_goal = None
        self._choke_commit_ticks = 0
        self._chase_target_index = None
        self._chase_best_dist = 999
        self._chase_stall_ticks = 0

    def decide_combat(
        self,
        frame: game_pb2.FrameUpdate,
        mapper: FogOfWarMapper,
        mem: FloorMemory,
        config: BotConfig,
        *,
        items_by_id: dict[int, data_pb2.ItemData] | None = None,
        active_monsters: list | None = None,
    ) -> command_pb2.Command | None:
        self.holding_choke = False
        self.is_retreating = False
        for mid in list(self._ignored_monsters):
            if self._ignored_monsters[mid] <= 1:
                self._ignored_monsters.pop(mid, None)
            else:
                self._ignored_monsters[mid] -= 1
        for mid in list(self._stalemate_avoid):
            if self._stalemate_avoid[mid] <= 1:
                self._stalemate_avoid.pop(mid, None)
            else:
                self._stalemate_avoid[mid] -= 1
        self._retreat_cooldown = max(0, self._retreat_cooldown - 1)

        p = self._local_player(frame)
        if p is None:
            return None
        xp_now = int(p._pExperience)
        if xp_now > self._last_combat_xp:
            self._last_combat_xp = xp_now
            self._swings_on_target = 0

        px, py = int(p._px), int(p._py)
        if active_monsters is None:
            active_monsters = [m for m in frame.monsterData if m.mode != MonsterMode.DEATH]
        if not active_monsters:
            self._reset_combat_timers()
            self._retreat_cooldown = 0
            self._swings_on_target = 0
            self._stalemate_avoid.clear()
            return None

        # Always engage adjacent monsters even if previously ignored for chase stalling
        candidate_monsters = [
            m
            for m in active_monsters
            if m.index not in self._ignored_monsters or max(abs(m.x - px), abs(m.y - py)) <= 1
        ]
        if not candidate_monsters:
            self._reset_combat_timers()
            return None

        has_bow, can_cast_firebolt = self._has_ranged_option(frame, p, items_by_id=items_by_id)
        has_ranged = has_bow or can_cast_firebolt

        adjacent_monsters = [m for m in candidate_monsters if max(abs(m.x - px), abs(m.y - py)) <= 1]
        aggro_monsters = [m for m in candidate_monsters if max(abs(m.x - px), abs(m.y - py)) <= 7]
        in_choke = mapper.is_doorway_choke(mem, px, py)

        # Fast-path single adjacent melee engagement when holding choke or isolated 1v1
        if not has_ranged and len(adjacent_monsters) == 1 and (in_choke or len(aggro_monsters) == 1):
            m_only = adjacent_monsters[0]
            prev_t = self._last_target_index
            self._reset_combat_timers()
            self._last_target_index = m_only.index
            self._swings_on_target = (self._swings_on_target + 1) if prev_t == m_only.index else 1
            return cmd_attack_monster(m_only.index)

        monster_positions = {(int(m.x), int(m.y)) for m in active_monsters}
        hp_pct = raw_to_display_hp(p._pHitPoints) / float(max(1, raw_to_display_hp(p._pMaxHP)))

        # Path-aware reachability filtering so wall-occluded mobs do not trigger oscillation
        open_path_len: dict[int, int] = {}
        for m in aggro_monsters:
            dist = max(abs(int(m.x) - px), abs(int(m.y) - py))
            if dist <= 1:
                open_path_len[m.index] = 1
            else:
                p_open = mapper.astar_path(
                    mem,
                    (px, py),
                    (int(m.x), int(m.y)),
                    monster_positions=monster_positions - {(int(m.x), int(m.y))},
                    allow_closed_doors=False,
                )
                if p_open is not None:
                    open_path_len[m.index] = len(p_open) - 1

        reachable_aggro = [
            m for m in aggro_monsters if m.index in open_path_len and open_path_len[m.index] <= 10
        ]
        reachable_nearby = [
            m for m in aggro_monsters if m.index in open_path_len and open_path_len[m.index] <= 4
        ]

        # If nearby mobs exist only behind walls/closed doors, open adjacent door or let explore route around
        if aggro_monsters and not reachable_aggro and not adjacent_monsters:
            for m in sorted(aggro_monsters, key=lambda mm: max(abs(mm.x - px), abs(mm.y - py))):
                if max(abs(int(m.x) - px), abs(int(m.y) - py)) <= 6:
                    p_door = mapper.astar_path(
                        mem,
                        (px, py),
                        (int(m.x), int(m.y)),
                        monster_positions=monster_positions - {(int(m.x), int(m.y))},
                        allow_closed_doors=True,
                    )
                    if p_door is not None and len(p_door) <= 9:
                        door = mem.doors.get(p_door[1])
                        if door is not None and door[1] == 0:
                            return cmd_operate_object(door[0])
            self._active_choke_goal = None
            return None

        bd_monsters = [m for m in candidate_monsters if BLACK_DEATH_SUBSTR in m.name.lower()]
        adj_bd = [m for m in bd_monsters if max(abs(m.x - px), abs(m.y - py)) <= 1]
        bd_aggro = [m for m in bd_monsters if m.index in open_path_len and open_path_len[m.index] <= 6]

        # Committed choke retreat hysteresis: follow committed choke tile to completion
        if self._active_choke_goal is not None:
            if (
                (px, py) == self._active_choke_goal
                or self._choke_commit_ticks <= 0
                or in_choke
                or not reachable_aggro
                or self._active_choke_goal in monster_positions
            ):
                self._active_choke_goal = None
                self._choke_commit_ticks = 0
                self._retreat_cooldown = 12
            else:
                path_commit = mapper.astar_path(
                    mem, (px, py), self._active_choke_goal, monster_positions=monster_positions
                )
                if path_commit is not None and 2 <= len(path_commit) <= 8:
                    nxt = mapper.pick_move_target(
                        mem,
                        path_commit,
                        max_stride=min(2, config.move_step_stride),
                        monster_positions=monster_positions,
                    )
                    if nxt is not None and nxt not in mem.forbidden_adjacent:
                        nxt_adj = sum(
                            1 for mx, my in monster_positions if max(abs(mx - nxt[0]), abs(my - nxt[1])) <= 1
                        )
                        if nxt_adj <= max(1, len(adjacent_monsters)):
                            self._choke_commit_ticks -= 1
                            self._retreat_streak += 1
                            self.is_retreating = True
                            return cmd_move(nxt[0], nxt[1])
                self._active_choke_goal = None
                self._choke_commit_ticks = 0
                self._retreat_cooldown = 12

        # 1. Proactive Doorway Kiting & Black Death Pack Funnel (path-reachable aggro only)
        single_healthy_straggler = len(active_monsters) == 1 and not adj_bd and hp_pct > 0.50
        can_retreat_now = (
            self._retreat_cooldown == 0 or hp_pct < 0.40 or len(adjacent_monsters) >= 3
        )
        should_pull_to_choke = (
            config.use_doorway_kiting
            and not in_choke
            and not single_healthy_straggler
            and can_retreat_now
            and self._retreat_streak < 5
            and (
                (
                    not has_ranged
                    and (
                        len(reachable_nearby) >= 2
                        or p._pmode == PlayerMode.PM_GOTHIT
                        or len(reachable_aggro) >= 2
                        or (config.avoid_black_death_melee and len(bd_aggro) >= 1 and len(reachable_aggro) >= 2)
                    )
                )
                or (has_ranged and len(reachable_nearby) >= 3)
            )
        )
        if should_pull_to_choke:
            choke_tile = mapper.find_nearest_doorway_choke(mem, px, py, monster_positions)
            if choke_tile is not None and choke_tile != (px, py):
                path = mapper.astar_path(mem, (px, py), choke_tile, monster_positions=monster_positions)
                if path is not None and 2 <= len(path) <= 7 and path[1] not in mem.forbidden_adjacent:
                    self._active_choke_goal = choke_tile
                    self._choke_commit_ticks = 14
                    self._retreat_streak += 1
                    self.is_retreating = True
                    nxt = mapper.pick_move_target(
                        mem,
                        path,
                        max_stride=min(2, config.move_step_stride),
                        monster_positions=monster_positions,
                    )
                    step = nxt if nxt is not None else path[1]
                    return cmd_move(step[0], step[1])
        self._retreat_streak = 0

        # Active surround escape when cornered in open space (never retreats blindly into fog)
        if (
            not has_ranged
            and mapper.open_neighbor_count(mem, px, py) >= 4
            and (
                len(adjacent_monsters) >= 3
                or (len(adjacent_monsters) >= 2 and hp_pct < 0.70 and len(reachable_aggro) >= 3)
            )
        ):
            escape_step = self._find_surround_escape_step(
                mapper, mem, px, py, monster_positions, current_adj=len(adjacent_monsters)
            )
            if escape_step is not None:
                self.is_retreating = True
                return cmd_move(escape_step[0], escape_step[1])

        # Hold an already-occupied doorway choke while monsters visibly close in
        if (
            config.hold_doorway_choke
            and not has_ranged
            and in_choke
            and not adjacent_monsters
            and (
                len(reachable_aggro) >= 2
                or (mapper.is_true_doorway(mem, px, py) and len(reachable_aggro) >= 1 and hp_pct < 0.75)
            )
            and self._choke_hold_ticks < config.choke_hold_max_ticks
        ):
            cur_min_dist = min(max(abs(int(m.x) - px), abs(int(m.y) - py)) for m in reachable_aggro)
            if self._last_choke_min_dist is not None and cur_min_dist >= self._last_choke_min_dist:
                self._choke_stall_ticks += 1
            else:
                self._choke_stall_ticks = 0
            self._last_choke_min_dist = cur_min_dist
            if self._choke_stall_ticks >= config.choke_stall_limit:
                self._choke_hold_ticks = config.choke_hold_max_ticks + 10
            else:
                self._choke_hold_ticks += 1
                self.holding_choke = True
                return None

        if adjacent_monsters:
            self._choke_hold_ticks = 0
            self._last_choke_min_dist = None
            self._choke_stall_ticks = 0

        # 2. Bounded Ranged Kiting: only kite adjacent Black Death or multi-enemy melee surrounds when hurt
        if has_ranged and self._bd_kite_cooldown == 0 and (
            (config.avoid_black_death_melee and adj_bd)
            or (len(adjacent_monsters) >= 2 and hp_pct < 0.65)
        ):
            threats = (
                [(int(m.x), int(m.y)) for m in adj_bd]
                if (config.avoid_black_death_melee and adj_bd)
                else [(int(m.x), int(m.y)) for m in adjacent_monsters]
            )
            best_kite = self._find_kite_step(
                mem,
                px,
                py,
                monster_positions,
                threats,
                min_threat_dist=2,
            )
            if best_kite is not None:
                self._bd_kite_cooldown = 2
                self.is_retreating = True
                return cmd_move(best_kite[0], best_kite[1])

        # 3. Priority Targeting: Black Death -> Stalemate rotate -> Casters -> Squishy fast-kills -> Focus
        is_boss_fight = (frame.currlevel == 16) or any(m.unique for m in candidate_monsters)
        target_pool = reachable_aggro if reachable_aggro else candidate_monsters

        def _is_high_priority_caster(m) -> bool:
            lname = m.name.lower()
            return any(sub in lname for sub in HIGH_PRIORITY_MOB_SUBSTRS)

        def _is_squishy_fast_kill(m) -> bool:
            lname = m.name.lower()
            return any(sub in lname for sub in SQUISHY_FAST_KILL_SUBSTRS)

        if (
            not has_ranged
            and len(adjacent_monsters) >= 2
            and self._last_target_index is not None
            and self._swings_on_target >= config.melee_stalemate_swings
            and any(m.index == self._last_target_index for m in adjacent_monsters)
        ):
            self._stalemate_avoid[self._last_target_index] = 40
            self._swings_on_target = 0

        def threat_key(m) -> tuple[int, int, int, int, int, int, int]:
            dist = max(abs(m.x - px), abs(m.y - py))
            eff_dist = open_path_len.get(m.index, dist + 2)
            if config.avoid_black_death_melee and BLACK_DEATH_SUBSTR in m.name.lower():
                if has_ranged:
                    bd_prio = 0 if dist <= 7 else 2
                else:
                    bd_prio = 0 if eff_dist <= 2 else (1 if eff_dist <= 5 else 2)
            else:
                bd_prio = 2
            stalemate_prio = 1 if m.index in self._stalemate_avoid else 0
            boss_prio = 0 if (is_boss_fight and m.unique) else 1
            caster_prio = 0 if (_is_high_priority_caster(m) and eff_dist <= 5) else 1
            focus_prio = 0 if m.index == self._last_target_index else 1
            return (bd_prio, stalemate_prio, boss_prio, caster_prio, eff_dist, focus_prio, m.index)

        if not has_ranged and adjacent_monsters:
            target = min(
                adjacent_monsters,
                key=lambda m: (
                    0 if (config.avoid_black_death_melee and BLACK_DEATH_SUBSTR in m.name.lower()) else 1,
                    1 if m.index in self._stalemate_avoid else 0,
                    0 if _is_high_priority_caster(m) else 1,
                    0 if (len(adjacent_monsters) >= 2 and _is_squishy_fast_kill(m)) else 1,
                    0 if m.index == self._last_target_index else 1,
                    0 if m.unique else 1,
                    m.index,
                ),
            )
        else:
            target = min(target_pool, key=threat_key)
        tdist = max(abs(target.x - px), abs(target.y - py))

        # Chase-stall blacklist so unreachable or fleeing monsters never lock movement
        if tdist > 1:
            if target.index == self._chase_target_index:
                if tdist < self._chase_best_dist:
                    self._chase_best_dist = tdist
                    self._chase_stall_ticks = 0
                else:
                    self._chase_stall_ticks += 1
            else:
                self._chase_target_index = target.index
                self._chase_best_dist = tdist
                self._chase_stall_ticks = 0
            stall_limit = 25 if config.wait_while_busy else 10
            if self._chase_stall_ticks >= stall_limit:
                self._ignored_monsters[target.index] = 60
                self._chase_target_index = None
                self._chase_best_dist = 999
                self._chase_stall_ticks = 0
                alt_pool = [m for m in target_pool if m.index != target.index]
                if not alt_pool:
                    return None
                target = min(alt_pool, key=threat_key)
                tdist = max(abs(target.x - px), abs(target.y - py))
        else:
            self._chase_target_index = None
            self._chase_best_dist = 999
            self._chase_stall_ticks = 0

        # Strict ranged discipline: cast Firebolt or fire Bow rather than melee swinging
        if can_cast_firebolt and not has_bow and tdist <= 7:
            if p._pRSpell != SpellID.FIREBOLT:
                return cmd_set_spell(SpellID.FIREBOLT, SpellType.SPELL)
            self._bd_kite_cooldown = max(0, self._bd_kite_cooldown - 1)
            self._last_target_index = target.index
            return cmd_cast_monster(target.index)

        if has_bow and tdist <= 7:
            self._bd_kite_cooldown = max(0, self._bd_kite_cooldown - 1)
            self._last_target_index = target.index
            return cmd_attack_monster(target.index)

        if tdist <= 1:
            self._bd_kite_cooldown = max(0, self._bd_kite_cooldown - 1)
            self._swings_on_target = (self._swings_on_target + 1) if self._last_target_index == target.index else 1
            self._last_target_index = target.index
            return cmd_attack_monster(target.index)

        # Path toward monster, opening any closed door along the route
        path = mapper.astar_path(
            mem,
            (px, py),
            (int(target.x), int(target.y)),
            monster_positions=monster_positions - {(int(target.x), int(target.y))},
            allow_closed_doors=True,
        )
        if path is not None and len(path) >= 2:
            first = path[1]
            door = mem.doors.get(first)
            if door is not None and door[1] == 0:
                return cmd_operate_object(door[0])
            if first in monster_positions:
                m_block = next((m for m in candidate_monsters if (m.x, m.y) == first), None)
                if m_block is not None:
                    self._bd_kite_cooldown = max(0, self._bd_kite_cooldown - 1)
                    self._swings_on_target = (self._swings_on_target + 1) if self._last_target_index == m_block.index else 1
                    self._last_target_index = m_block.index
                    if can_cast_firebolt and not has_bow:
                        if p._pRSpell != SpellID.FIREBOLT:
                            return cmd_set_spell(SpellID.FIREBOLT, SpellType.SPELL)
                        return cmd_cast_monster(m_block.index)
                    return cmd_attack_monster(m_block.index)
            # Direct melee approach in open line-of-sight prevents walk-stop lag next to monsters
            if (
                not has_ranged
                and tdist <= config.direct_melee_approach_dist
                and len(path) <= config.direct_melee_approach_dist + 2
                and all(
                    step not in mem.forbidden_adjacent
                    and (mem.doors.get(step) is None or mem.doors[step][1] != 0)
                    for step in path[1:-1]
                )
            ):
                self._bd_kite_cooldown = max(0, self._bd_kite_cooldown - 1)
                self._last_target_index = target.index
                return cmd_attack_monster(target.index)
            nxt = mapper.pick_move_target(
                mem,
                path,
                max_stride=config.move_step_stride,
                monster_positions=monster_positions,
            )
            if nxt is not None:
                return cmd_move(nxt[0], nxt[1])

        if not has_ranged and path is None and tdist > 2:
            self._ignored_monsters[target.index] = 45
            return None

        self._bd_kite_cooldown = max(0, self._bd_kite_cooldown - 1)
        self._last_target_index = target.index
        if can_cast_firebolt and not has_bow:
            if p._pRSpell != SpellID.FIREBOLT:
                return cmd_set_spell(SpellID.FIREBOLT, SpellType.SPELL)
            return cmd_cast_monster(target.index)
        return cmd_attack_monster(target.index)

    def _find_surround_escape_step(
        self,
        mapper: FogOfWarMapper,
        mem: FloorMemory,
        px: int,
        py: int,
        monster_positions: set[tuple[int, int]],
        *,
        current_adj: int,
    ) -> tuple[int, int] | None:
        if monster_positions:
            cx_e = sum(mx for mx, _ in monster_positions) / float(len(monster_positions))
            cy_e = sum(my for _, my in monster_positions) / float(len(monster_positions))
        else:
            cx_e, cy_e = float(px), float(py)
        cur_c_dist = max(abs(px - cx_e), abs(py - cy_e))

        best_step: tuple[int, int] | None = None
        best_key: tuple[int, int, int, int, int] | None = None
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
            cand = (px + dx, py + dy)
            if cand in monster_positions or not mem_is_walkable_step(mem, cand):
                continue
            adj_cand = sum(
                1 for mx, my in monster_positions if max(abs(mx - cand[0]), abs(my - cand[1])) <= 1
            )
            if adj_cand >= current_adj:
                continue
            near_fog = mapper.is_near_fog(mem, cand, radius=2)
            visited_rank = 0 if cand in mem.visited_tiles else (2 if near_fog else 1)
            away_rank = 0 if max(abs(cand[0] - cx_e), abs(cand[1] - cy_e)) > cur_c_dist else 1
            open8 = mapper.open_neighbor_count(mem, cand[0], cand[1])
            key = (adj_cand, visited_rank, away_rank, open8, 0 if dx == 0 or dy == 0 else 1)
            if best_key is None or key < best_key:
                best_key = key
                best_step = cand
        return best_step

    def _find_kite_step(
        self,
        mem: FloorMemory,
        px: int,
        py: int,
        monster_positions: set[tuple[int, int]],
        threat_positions: list[tuple[int, int]] | tuple[int, int],
        *,
        min_threat_dist: int = 2,
    ) -> tuple[int, int] | None:
        threats = (
            [threat_positions]
            if isinstance(threat_positions, tuple)
            else list(threat_positions)
        )
        if not threats:
            return None
        best_tile: tuple[int, int] | None = None
        best_score = -1e9
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
            cand = (px + dx, py + dy)
            if cand in monster_positions or not (
                cand in mem.walkable and cand not in mem.forbidden_adjacent
            ):
                continue
            door = mem.doors.get(cand)
            if door is not None and door[1] == 0:
                continue
            adj = sum(1 for mx, my in monster_positions if max(abs(mx - cand[0]), abs(my - cand[1])) <= 1)
            min_dist = min(max(abs(cand[0] - tx), abs(cand[1] - ty)) for tx, ty in threats)
            if min_dist < min_threat_dist:
                continue
            avg_dist = sum(max(abs(cand[0] - tx), abs(cand[1] - ty)) for tx, ty in threats) / float(len(threats))
            open_neighbors = sum(
                1
                for ox, oy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1))
                if (cand[0] + ox, cand[1] + oy) in mem.walkable
                and (cand[0] + ox, cand[1] + oy) not in monster_positions
                and (cand[0] + ox, cand[1] + oy) not in mem.forbidden_adjacent
            )
            score = min_dist * 4.0 + avg_dist * 1.5 + open_neighbors * 0.8 - adj * 12.0
            if score > best_score:
                best_score = score
                best_tile = cand
        return best_tile


def mem_is_walkable_step(mem: FloorMemory, pos: tuple[int, int]) -> bool:
    if pos not in mem.walkable or pos in mem.forbidden_adjacent or pos in mem.solid_objects:
        return False
    door = mem.doors.get(pos)
    return door is None or door[1] != 0


def mem_open8_fallback(mem: FloorMemory, px: int, py: int) -> int:
    return sum(
        1
        for ox, oy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1))
        if (px + ox, py + oy) not in mem.solid and (px + ox, py + oy) not in mem.solid_objects
    )
