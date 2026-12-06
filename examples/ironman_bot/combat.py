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
        p = self._local_player(frame)
        if p is None:
            return None
        px, py = int(p._px), int(p._py)
        if active_monsters is None:
            active_monsters = [m for m in frame.monsterData if m.mode != MonsterMode.DEATH]
        if not active_monsters:
            self._choke_hold_ticks = 0
            self._last_choke_min_dist = None
            self._choke_stall_ticks = 0
            self._retreat_streak = 0
            self._bd_kite_cooldown = 0
            self._last_target_index = None
            return None

        has_bow, can_cast_firebolt = self._has_ranged_option(frame, p, items_by_id=items_by_id)
        has_ranged = has_bow or can_cast_firebolt

        adjacent_monsters = [m for m in active_monsters if max(abs(m.x - px), abs(m.y - py)) <= 1]
        aggro_monsters = [m for m in active_monsters if max(abs(m.x - px), abs(m.y - py)) <= 7]
        in_choke = mapper.is_doorway_choke(mem, px, py)

        # Fast-path single adjacent melee engagement when holding choke or in isolated 1v1
        if not has_ranged and len(adjacent_monsters) == 1 and (in_choke or len(aggro_monsters) == 1):
            self._choke_hold_ticks = 0
            self._last_choke_min_dist = None
            self._choke_stall_ticks = 0
            self._retreat_streak = 0
            self._bd_kite_cooldown = 0
            self._last_target_index = adjacent_monsters[0].index
            return cmd_attack_monster(adjacent_monsters[0].index)

        monster_positions = {(int(m.x), int(m.y)) for m in active_monsters}
        hp_pct = raw_to_display_hp(p._pHitPoints) / float(max(1, raw_to_display_hp(p._pMaxHP)))

        nearby = [m for m in active_monsters if max(abs(m.x - px), abs(m.y - py)) <= 2]
        bd_monsters = [m for m in active_monsters if BLACK_DEATH_SUBSTR in m.name.lower()]
        adj_bd = [m for m in bd_monsters if max(abs(m.x - px), abs(m.y - py)) <= 1]
        bd_aggro = [m for m in bd_monsters if max(abs(m.x - px), abs(m.y - py)) <= 5]

        # 1. Proactive Doorway Kiting & Black Death Pack Funnel (skip single healthy stragglers)
        single_healthy_straggler = len(active_monsters) == 1 and not adj_bd and hp_pct > 0.50
        should_pull_to_choke = (
            config.use_doorway_kiting
            and not in_choke
            and not single_healthy_straggler
            and self._retreat_streak < 5
            and (
                (
                    not has_ranged
                    and (
                        len(nearby) >= 2
                        or p._pmode == PlayerMode.PM_GOTHIT
                        or len(aggro_monsters) >= 2
                        or (config.avoid_black_death_melee and len(bd_aggro) >= 1 and len(aggro_monsters) >= 2)
                    )
                )
                or (has_ranged and len(nearby) >= 3)
            )
        )
        if should_pull_to_choke:
            choke_tile = mapper.find_nearest_doorway_choke(mem, px, py, monster_positions)
            if choke_tile is not None and choke_tile != (px, py):
                path = mapper.astar_path(mem, (px, py), choke_tile, monster_positions=monster_positions)
                if path is not None and 2 <= len(path) <= 7 and path[1] not in mem.forbidden_adjacent:
                    self._retreat_streak += 1
                    return cmd_move(path[1][0], path[1][1])
        self._retreat_streak = 0

        # Hold an already-occupied doorway choke while monsters visibly close in
        if (
            config.hold_doorway_choke
            and not has_ranged
            and in_choke
            and not adjacent_monsters
            and len(aggro_monsters) >= 2
            and self._choke_hold_ticks < 6
        ):
            reachable_aggro = any(
                mapper.astar_path(
                    mem,
                    (px, py),
                    (int(m.x), int(m.y)),
                    monster_positions=monster_positions - {(int(m.x), int(m.y))},
                    allow_closed_doors=False,
                )
                is not None
                for m in aggro_monsters
            )
            if reachable_aggro:
                cur_min_dist = min(max(abs(int(m.x) - px), abs(int(m.y) - py)) for m in aggro_monsters)
                if self._last_choke_min_dist is not None and cur_min_dist >= self._last_choke_min_dist:
                    self._choke_stall_ticks += 1
                else:
                    self._choke_stall_ticks = 0
                self._last_choke_min_dist = cur_min_dist
                if self._choke_stall_ticks >= 2:
                    self._choke_hold_ticks = 99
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
                return cmd_move(best_kite[0], best_kite[1])

        # 3. Focus-fire Black Death at dist<=7 when ranged (or <=2 melee) -> Boss unique -> focus-fire
        is_boss_fight = (frame.currlevel == 16) or any(m.unique for m in active_monsters)

        def threat_key(m) -> tuple[int, int, int, int, int]:
            dist = max(abs(m.x - px), abs(m.y - py))
            if config.avoid_black_death_melee and BLACK_DEATH_SUBSTR in m.name.lower():
                if has_ranged:
                    bd_prio = 0 if dist <= 7 else 2
                else:
                    bd_prio = 0 if dist <= 2 else (1 if dist <= 5 else 2)
            else:
                bd_prio = 2
            boss_prio = 0 if (is_boss_fight and m.unique) else 1
            focus_prio = 0 if m.index == self._last_target_index else 1
            return (bd_prio, boss_prio, dist, focus_prio, m.index)

        if not has_ranged and adjacent_monsters:
            target = min(
                adjacent_monsters,
                key=lambda m: (
                    0 if (config.avoid_black_death_melee and BLACK_DEATH_SUBSTR in m.name.lower()) else 1,
                    0 if m.index == self._last_target_index else 1,
                    0 if m.unique else 1,
                    m.index,
                ),
            )
        else:
            target = min(active_monsters, key=threat_key)
        tdist = max(abs(target.x - px), abs(target.y - py))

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
                m_block = next((m for m in active_monsters if (m.x, m.y) == first), None)
                if m_block is not None:
                    self._bd_kite_cooldown = max(0, self._bd_kite_cooldown - 1)
                    self._last_target_index = m_block.index
                    if can_cast_firebolt and not has_bow:
                        if p._pRSpell != SpellID.FIREBOLT:
                            return cmd_set_spell(SpellID.FIREBOLT, SpellType.SPELL)
                        return cmd_cast_monster(m_block.index)
                    return cmd_attack_monster(m_block.index)
            nxt = mapper.pick_move_target(
                mem,
                path,
                max_stride=config.move_step_stride,
                monster_positions=monster_positions,
            )
            if nxt is not None:
                return cmd_move(nxt[0], nxt[1])

        self._bd_kite_cooldown = max(0, self._bd_kite_cooldown - 1)
        self._last_target_index = target.index
        if can_cast_firebolt and not has_bow:
            if p._pRSpell != SpellID.FIREBOLT:
                return cmd_set_spell(SpellID.FIREBOLT, SpellType.SPELL)
            return cmd_cast_monster(target.index)
        return cmd_attack_monster(target.index)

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
