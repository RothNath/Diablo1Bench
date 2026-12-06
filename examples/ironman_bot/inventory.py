"""2D Knapsack Loot Prioritization & Level-Up Stat Allocation."""

from __future__ import annotations

from dait.constants import (
    HEALING_POTION_MISC_IDS,
    INV_GRID_CELLS,
    POTION_MISC_IDS,
    SCROLL_MISC_IDS,
    WEAPON_ITEM_TYPES,
    HeroClass,
    ItemType,
    SpellID,
    StatCommand,
)
from dait.proto import command_pb2, game_pb2
from dait.sdk import cmd_get_item, cmd_increase_stat
from examples.ironman_bot.config import BotConfig
from examples.ironman_bot.mapper import FloorMemory, FogOfWarMapper


class KnapsackManager:
    """Balances 10x4 spatial inventory capacity and character stat scaling."""

    def maybe_allocate_stat(self, frame: game_pb2.FrameUpdate) -> command_pb2.Command | None:
        p = next((pl for pl in frame.playerData if pl.pnum == frame.player), None)
        if p is None or p._pStatPts <= 0:
            return None

        items_by_id = {it.ID: it for it in frame.itemData}
        # First unlock gear stat requirements carried in inventory
        for iid in p.InvList:
            if iid < 0 or iid not in items_by_id:
                continue
            it = items_by_id[iid]
            if it._iMinStr > p._pBaseStr:
                return cmd_increase_stat(StatCommand.ADDSTR)
            if it._iMinDex > p._pBaseDex:
                return cmd_increase_stat(StatCommand.ADDDEX)
            if it._iMinMag > p._pBaseMag:
                return cmd_increase_stat(StatCommand.ADDMAG)

        # Class-based Ironman stat allocation favoring survival & damage
        if p._pClass == HeroClass.SORCERER:
            stat = StatCommand.ADDMAG if p._pBaseMag < 70 else StatCommand.ADDVIT
        elif p._pClass == HeroClass.ROGUE:
            stat = StatCommand.ADDDEX if p._pBaseDex < 60 else StatCommand.ADDVIT
        else:
            stat = StatCommand.ADDVIT if (p._pBaseVit < 45 and p._pBaseStr >= 35) else StatCommand.ADDSTR
        return cmd_increase_stat(stat)

    def maybe_pickup_loot(
        self,
        frame: game_pb2.FrameUpdate,
        mapper: FogOfWarMapper,
        mem: FloorMemory,
        config: BotConfig,
    ) -> command_pb2.Command | None:
        if not frame.groundItemID:
            return None
        p = next((pl for pl in frame.playerData if pl.pnum == frame.player), None)
        if p is None:
            return None

        occupied = sum(1 for cell in p.InvGrid if cell != 0)
        fill_ratio = occupied / float(INV_GRID_CELLS)
        free_inv = any(v == -1 for v in p.InvList)
        free_belt = any(v == -1 for v in p.SpdList)

        items_by_id = {it.ID: it for it in frame.itemData}
        has_backup_weapon = any(
            iid >= 0 and iid in items_by_id and items_by_id[iid]._itype in WEAPON_ITEM_TYPES
            for iid in p.InvList
        )

        best: tuple[float, int, tuple[int, int]] | None = None
        for gid in frame.groundItemID:
            it = items_by_id.get(gid)
            if it is None:
                continue
            if (it._ix, it._iy) in mapper.blacklisted_targets:
                continue
            if any(max(abs(it._ix - fx), abs(it._iy - fy)) <= 1 for fx, fy in mem.forbidden_tiles):
                continue

            score = 0.0
            if it._iMiscId in HEALING_POTION_MISC_IDS:
                if not free_belt and not free_inv:
                    continue
                score = 100.0
            elif it._iMiscId in SCROLL_MISC_IDS and (it._iSpell == SpellID.IDENTIFY or "identify" in it._iName.lower()):
                if not free_inv:
                    continue
                score = 95.0
            elif it._itype in WEAPON_ITEM_TYPES:
                if not free_inv:
                    continue
                score = 88.0 if not has_backup_weapon else 65.0
            elif it._iMiscId in POTION_MISC_IDS:
                if not free_belt and not free_inv:
                    continue
                score = 60.0 if p._pClass == HeroClass.SORCERER else 25.0
            elif it._itype == ItemType.GOLD:
                if fill_ratio >= config.skip_gold_knapsack_ratio:
                    continue
                score = 20.0
            elif it._iMagical > 0 and free_inv:
                score = 72.0
            else:
                continue

            dist = max(abs(it._ix - p._px), abs(it._iy - p._py))
            score -= dist * 1.5
            if best is None or score > best[0]:
                best = (score, it.ID, (int(it._ix), int(it._iy)))

        if best is not None and best[0] > 0:
            _, target_id, tpos = best
            dist = max(abs(tpos[0] - p._px), abs(tpos[1] - p._py))
            if dist <= 1:
                return cmd_get_item(target_id)
            path = mapper.astar_path(mem, (int(p._px), int(p._py)), tpos, allow_closed_doors=True)
            if path is not None and len(path) >= 2:
                nxt = path[1]
                door = mem.doors.get(nxt)
                if door is not None and door[1] == 0:
                    from dait.sdk import cmd_operate_object
                    return cmd_operate_object(door[0])
                from dait.sdk import cmd_move
                return cmd_move(nxt[0], nxt[1])
            return None
        return None
