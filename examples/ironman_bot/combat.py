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

    def _local_player(self, frame: game_pb2.FrameUpdate):
        for p in frame.playerData:
            if p.pnum == frame.player:
                return p
        return None

    def _has_ranged_option(self, frame: game_pb2.FrameUpdate, p) -> tuple[bool, bool]:
        """Return `(has_bow, can_cast_firebolt)`."""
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
    ) -> command_pb2.Command | None:
        p = self._local_player(frame)
        if p is None:
            return None
        px, py = int(p._px), int(p._py)
        active_monsters = [m for m in frame.monsterData if m.mode != MonsterMode.DEATH]
        if not active_monsters:
            return None

        monster_positions = {(int(m.x), int(m.y)) for m in active_monsters}
        has_bow, can_cast_firebolt = self._has_ranged_option(frame, p)
        has_ranged = has_bow or can_cast_firebolt

        nearby = [m for m in active_monsters if max(abs(m.x - px), abs(m.y - py)) <= 2]
        in_choke = mapper.is_doorway_choke(mem, px, py)

        # 1. Doorway Kiting: if >= 2 monsters nearby in open room (or hit-recovery), retreat to doorway choke!
        if config.use_doorway_kiting and not in_choke and (len(nearby) >= 2 or p._pmode == PlayerMode.PM_GOTHIT):
            choke_tile = mapper.find_nearest_doorway_choke(mem, px, py, monster_positions)
            if choke_tile is not None and choke_tile != (px, py):
                path = mapper.astar_path(mem, (px, py), choke_tile, monster_positions=monster_positions)
                if path is not None and len(path) >= 2 and path[1] not in mem.forbidden_adjacent:
                    return cmd_move(path[1][0], path[1][1])

        # 2. Black Death Asymmetry: if ranged available & Black Death is adjacent, step back to kite!
        adj_bd = [
            m
            for m in active_monsters
            if BLACK_DEATH_SUBSTR in m.name.lower() and max(abs(m.x - px), abs(m.y - py)) <= 1
        ]
        if config.avoid_black_death_melee and adj_bd and has_ranged:
            best_kite = self._find_kite_step(mem, px, py, monster_positions, (adj_bd[0].x, adj_bd[0].y))
            if best_kite is not None:
                return cmd_move(best_kite[0], best_kite[1])

        # 3. Prioritize threat: Black Death first (to minimize permanent MaxHP hits), else nearest
        def threat_key(m) -> tuple[int, int]:
            dist = max(abs(m.x - px), abs(m.y - py))
            bd_prio = 0 if (config.avoid_black_death_melee and BLACK_DEATH_SUBSTR in m.name.lower() and dist <= 4) else 1
            return (bd_prio, dist)

        target = min(active_monsters, key=threat_key)
        tdist = max(abs(target.x - px), abs(target.y - py))

        # Ready Firebolt if Sorcerer/caster has mana
        if can_cast_firebolt and not has_bow and tdist <= 7:
            if p._pRSpell != SpellID.FIREBOLT:
                return cmd_set_spell(SpellID.FIREBOLT, SpellType.SPELL)
            return cmd_cast_monster(target.index)

        if has_bow and tdist <= 7:
            return cmd_attack_monster(target.index)

        if tdist <= 1:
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
            nxt = path[1]
            door = mem.doors.get(nxt)
            if door is not None and door[1] == 0:
                return cmd_operate_object(door[0])
            if nxt in monster_positions:
                m_block = next((m for m in active_monsters if (m.x, m.y) == nxt), None)
                if m_block is not None:
                    return cmd_attack_monster(m_block.index)
            if nxt not in mem.forbidden_adjacent:
                return cmd_move(nxt[0], nxt[1])

        return cmd_attack_monster(target.index)

    def _find_kite_step(
        self,
        mem: FloorMemory,
        px: int,
        py: int,
        monster_positions: set[tuple[int, int]],
        threat_pos: tuple[int, int],
    ) -> tuple[int, int] | None:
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
            dist_threat = max(abs(cand[0] - threat_pos[0]), abs(cand[1] - threat_pos[1]))
            score = dist_threat * 3.0 - adj * 10.0
            if score > best_score and dist_threat >= 2:
                best_score = score
                best_tile = cand
        return best_tile
