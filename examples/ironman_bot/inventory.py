"""2D Knapsack Loot Prioritization & Level-Up Stat Allocation."""

from __future__ import annotations

from dait.constants import (
    DUR_INDESTRUCTIBLE,
    HEALING_POTION_MISC_IDS,
    INV_GRID_CELLS,
    POTION_MISC_IDS,
    SCROLL_MISC_IDS,
    WEAPON_ITEM_TYPES,
    EquipSlot,
    HeroClass,
    ItemMiscId,
    ItemType,
    SpellID,
    StatCommand,
)
from dait.proto import command_pb2, game_pb2
from dait.sdk import cmd_get_item, cmd_increase_stat, cmd_move, cmd_operate_object
from examples.ironman_bot.config import BotConfig
from examples.ironman_bot.mapper import FloorMemory, FogOfWarMapper


class KnapsackManager:
    """Balances 10x4 spatial inventory capacity and character stat scaling."""

    def maybe_allocate_stat(
        self,
        frame: game_pb2.FrameUpdate,
        *,
        items_by_id: dict | None = None,
    ) -> command_pb2.Command | None:
        p = next((pl for pl in frame.playerData if pl.pnum == frame.player), None)
        if p is None or p._pStatPts <= 0:
            return None

        if items_by_id is None:
            items_by_id = {it.ID: it for it in frame.itemData}
        # First unlock gear stat requirements carried in inventory (skip identified cursed junk)
        for iid in p.InvList:
            if iid < 0 or iid not in items_by_id:
                continue
            it = items_by_id[iid]
            if it._iIdentified and (it._iPLToHit < 0 or it._iPLAC < 0 or it._iPLDam < 0):
                continue
            if it._iMinStr > p._pBaseStr:
                return cmd_increase_stat(StatCommand.ADDSTR)
            if it._iMinDex > p._pBaseDex:
                return cmd_increase_stat(StatCommand.ADDDEX)
            if it._iMinMag > p._pBaseMag:
                return cmd_increase_stat(StatCommand.ADDMAG)

        # Uncapped 48-floor Ironman stat allocation scaling survival & class damage
        if p._pClass == HeroClass.SORCERER:
            if p._pBaseMag < 55:
                stat = StatCommand.ADDMAG
            elif p._pBaseVit < int(p._pBaseMag * 0.35):
                stat = StatCommand.ADDVIT
            else:
                stat = StatCommand.ADDMAG
        elif p._pClass == HeroClass.ROGUE:
            if p._pBaseStr < 45:
                stat = StatCommand.ADDSTR
            elif p._pBaseVit < int(p._pBaseStr * 0.50):
                stat = StatCommand.ADDVIT
            elif p._pBaseDex < int(p._pBaseStr * 0.55):
                stat = StatCommand.ADDDEX
            else:
                stat = StatCommand.ADDSTR
        else:
            if p._pBaseStr < 45:
                stat = StatCommand.ADDSTR
            elif p._pBaseVit < int(p._pBaseStr * 0.50):
                stat = StatCommand.ADDVIT
            elif p._pBaseDex < int(p._pBaseStr * 0.35):
                stat = StatCommand.ADDDEX
            else:
                stat = StatCommand.ADDSTR
        return cmd_increase_stat(stat)

    def maybe_pickup_loot(
        self,
        frame: game_pb2.FrameUpdate,
        mapper: FogOfWarMapper,
        mem: FloorMemory,
        config: BotConfig,
        *,
        ignored_item_ids: set[int] = frozenset(),  # type: ignore[assignment]
        items_by_id: dict | None = None,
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

        if items_by_id is None:
            items_by_id = {it.ID: it for it in frame.itemData}
        backup_weapon_count = sum(
            1
            for iid in p.InvList
            if iid >= 0
            and iid in items_by_id
            and items_by_id[iid]._itype in WEAPON_ITEM_TYPES
            and (
                items_by_id[iid]._iMaxDur == DUR_INDESTRUCTIBLE
                or items_by_id[iid]._iDurability > 1
            )
        )

        def _slot_empty_or_broken(slot: int) -> bool:
            if slot >= len(p.InvBody) or p.InvBody[slot] < 0:
                return True
            eq = items_by_id.get(p.InvBody[slot])
            return eq is None or (eq._iMaxDur != DUR_INDESTRUCTIBLE and eq._iMaxDur > 0 and eq._iDurability <= 0)

        weapon = items_by_id.get(p.InvBody[EquipSlot.LEFTHAND]) if len(p.InvBody) > EquipSlot.LEFTHAND else None
        is_two_handed = weapon is not None and weapon._itype in {ItemType.BOW, ItemType.STAFF}
        shield_needed = not is_two_handed and _slot_empty_or_broken(EquipSlot.RIGHTHAND)
        armor_needed = _slot_empty_or_broken(EquipSlot.BODY)
        helm_needed = _slot_empty_or_broken(EquipSlot.HEAD)
        held_heals = sum(
            1
            for iid in list(p.SpdList) + list(p.InvList)
            if iid >= 0 and iid in items_by_id and items_by_id[iid]._iMiscId in HEALING_POTION_MISC_IDS
        )

        best: tuple[float, int, tuple[int, int]] | None = None
        for gid in frame.groundItemID:
            if gid in ignored_item_ids:
                continue
            it = items_by_id.get(gid)
            if it is None:
                continue
            if it._iIdentified and (it._iPLToHit < 0 or it._iPLAC < 0 or it._iPLDam < 0):
                continue
            pos = (int(it._ix), int(it._iy))
            if pos in mapper.blacklisted_targets or pos in mem.forbidden_adjacent:
                continue
            dist = max(abs(it._ix - p._px), abs(it._iy - p._py))

            score = 0.0
            if it._iMiscId in {ItemMiscId.IMISC_REJUV, ItemMiscId.IMISC_FULLREJUV}:
                if not free_belt and not free_inv:
                    continue
                score = 105.0
            elif it._iMiscId in HEALING_POTION_MISC_IDS:
                if (not free_belt and not free_inv) or (held_heals >= 18 and dist > 6):
                    continue
                score = 100.0
            elif it._iMiscId in SCROLL_MISC_IDS and (it._iSpell == SpellID.IDENTIFY or "identify" in it._iName.lower()):
                if not free_inv:
                    continue
                score = 95.0
            elif it._itype in WEAPON_ITEM_TYPES:
                if not free_inv:
                    continue
                if backup_weapon_count == 0:
                    score = 90.0
                elif it._iMagical > 0 and fill_ratio < 0.75:
                    score = 75.0 if it._iValue >= 600 else 60.0
                elif backup_weapon_count == 1:
                    score = 72.0
                elif fill_ratio < 0.50:
                    score = 50.0
                else:
                    continue
            elif it._itype == ItemType.SHIELD and free_inv and not is_two_handed:
                score = 86.0 if shield_needed else (66.0 if it._iMagical > 0 else 0.0)
            elif it._itype in {ItemType.LIGHT_ARMOR, ItemType.MEDIUM_ARMOR, ItemType.HEAVY_ARMOR} and free_inv:
                score = 86.0 if armor_needed else (66.0 if it._iMagical > 0 else 0.0)
            elif it._itype == ItemType.HELM and free_inv:
                score = 84.0 if helm_needed else (64.0 if it._iMagical > 0 else 0.0)
            elif it._iMiscId in POTION_MISC_IDS:
                if not free_belt and not free_inv:
                    continue
                score = 92.0 if p._pClass == HeroClass.SORCERER else 25.0
            elif it._itype == ItemType.GOLD:
                if p._pGold >= 1200 or fill_ratio >= config.skip_gold_knapsack_ratio:
                    continue
                score = 55.0 if p._pGold < 600 else 20.0
            elif it._iMagical > 0 and free_inv:
                score = 72.0
            else:
                continue

            if score <= 0.0:
                continue

            dist = max(abs(it._ix - p._px), abs(it._iy - p._py))
            score -= dist * 1.5
            if best is None or score > best[0]:
                best = (score, it.ID, pos)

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
                    return cmd_operate_object(door[0])
                if nxt in mem.forbidden_adjacent:
                    return None
                return cmd_move(nxt[0], nxt[1])
            return None
        return None
