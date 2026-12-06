"""2D Knapsack Loot Prioritization & Level-Up Stat Allocation."""

from __future__ import annotations

from dait.constants import (
    CLASS_MAX_BASE_STATS,
    DUR_INDESTRUCTIBLE,
    ELIXIR_MISC_IDS,
    HEALING_POTION_MISC_IDS,
    INV_GRID_CELLS,
    POTION_MISC_IDS,
    SCROLL_MISC_IDS,
    WEAPON_ITEM_TYPES,
    EquipSlot,
    HeroClass,
    ItemMiscId,
    ItemQuality,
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

        caps = CLASS_MAX_BASE_STATS.get(
            int(p._pClass),
            {"str": 250, "mag": 250, "dex": 250, "vit": 250},
        )
        can_str = p._pBaseStr < caps["str"]
        can_mag = p._pBaseMag < caps["mag"]
        can_dex = p._pBaseDex < caps["dex"]
        can_vit = p._pBaseVit < caps["vit"]

        if items_by_id is None:
            items_by_id = {it.ID: it for it in frame.itemData}
        # First unlock gear stat requirements carried in inventory (skip identified cursed magic/unique junk)
        for iid in p.InvList:
            if iid < 0 or iid not in items_by_id:
                continue
            it = items_by_id[iid]
            if (
                int(it._iMagical) != ItemQuality.NORMAL
                and it._iIdentified
                and (it._iPLToHit < 0 or it._iPLAC < 0 or it._iPLDam < 0)
            ):
                continue
            if it._iMinStr > p._pBaseStr and can_str:
                return cmd_increase_stat(StatCommand.ADDSTR)
            if it._iMinDex > p._pBaseDex and can_dex:
                return cmd_increase_stat(StatCommand.ADDDEX)
            if it._iMinMag > p._pBaseMag and can_mag:
                return cmd_increase_stat(StatCommand.ADDMAG)

        # Cap-aware 48-floor Ironman stat allocation scaling survival & class damage
        if p._pClass == HeroClass.SORCERER:
            if p._pBaseMag < 55 and can_mag:
                stat: int | None = StatCommand.ADDMAG
            elif p._pBaseVit < int(p._pBaseMag * 0.35) and can_vit:
                stat = StatCommand.ADDVIT
            elif can_mag:
                stat = StatCommand.ADDMAG
            else:
                stat = next(
                    (
                        c
                        for ok, c in (
                            (can_vit, StatCommand.ADDVIT),
                            (can_dex, StatCommand.ADDDEX),
                            (can_str, StatCommand.ADDSTR),
                        )
                        if ok
                    ),
                    None,
                )
        elif p._pClass == HeroClass.ROGUE:
            if p._pBaseStr < 45 and can_str:
                stat = StatCommand.ADDSTR
            elif p._pBaseVit < int(p._pBaseStr * 0.50) and can_vit:
                stat = StatCommand.ADDVIT
            elif p._pBaseDex < int(p._pBaseStr * 0.55) and can_dex:
                stat = StatCommand.ADDDEX
            elif can_dex:
                stat = StatCommand.ADDDEX
            else:
                stat = next(
                    (
                        c
                        for ok, c in (
                            (can_vit, StatCommand.ADDVIT),
                            (can_str, StatCommand.ADDSTR),
                            (can_mag, StatCommand.ADDMAG),
                        )
                        if ok
                    ),
                    None,
                )
        else:
            if p._pBaseVit < 35 and can_vit:
                stat = StatCommand.ADDVIT
            elif p._pBaseDex < 30 and can_dex:
                stat = StatCommand.ADDDEX
            elif p._pBaseStr < 45 and can_str:
                stat = StatCommand.ADDSTR
            elif p._pBaseVit < int(p._pBaseStr * 0.55) and can_vit:
                stat = StatCommand.ADDVIT
            elif p._pBaseDex < int(p._pBaseStr * 0.40) and can_dex:
                stat = StatCommand.ADDDEX
            elif can_str:
                stat = StatCommand.ADDSTR
            else:
                stat = next(
                    (
                        c
                        for ok, c in (
                            (can_vit, StatCommand.ADDVIT),
                            (can_dex, StatCommand.ADDDEX),
                            (can_mag, StatCommand.ADDMAG),
                        )
                        if ok
                    ),
                    None,
                )

        if stat is None:
            return None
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

        if any(cell < 0 for cell in p.InvGrid):
            occupied = sum(1 for cell in p.InvGrid if cell >= 0)
        else:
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

        def _equipped_ac(slot: int) -> int:
            if slot >= len(p.InvBody) or p.InvBody[slot] < 0:
                return 0
            eq = items_by_id.get(p.InvBody[slot])
            if eq is None or (eq._iMaxDur != DUR_INDESTRUCTIBLE and eq._iMaxDur > 0 and eq._iDurability <= 0):
                return 0
            return int(eq._iAC) + max(0, int(eq._iPLAC))

        weapon = items_by_id.get(p.InvBody[EquipSlot.LEFTHAND]) if len(p.InvBody) > EquipSlot.LEFTHAND else None
        is_two_handed = weapon is not None and weapon._itype in {ItemType.BOW, ItemType.STAFF}
        shield_needed = not is_two_handed and _slot_empty_or_broken(EquipSlot.RIGHTHAND)
        armor_needed = _slot_empty_or_broken(EquipSlot.BODY)
        helm_needed = _slot_empty_or_broken(EquipSlot.HEAD)
        eq_shield_ac = _equipped_ac(EquipSlot.RIGHTHAND)
        eq_armor_ac = _equipped_ac(EquipSlot.BODY)
        eq_helm_ac = _equipped_ac(EquipSlot.HEAD)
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
            if (
                int(it._iMagical) != ItemQuality.NORMAL
                and it._iIdentified
                and (it._iPLToHit < 0 or it._iPLAC < 0 or it._iPLDam < 0)
            ):
                continue
            pos = (int(it._ix), int(it._iy))
            if pos in mapper.blacklisted_targets or pos in mem.forbidden_adjacent:
                continue
            dist = max(abs(it._ix - p._px), abs(it._iy - p._py))

            score = 0.0
            if it._iMiscId in ELIXIR_MISC_IDS:
                if not free_belt and not free_inv:
                    continue
                score = 108.0
            elif it._iMiscId in {ItemMiscId.IMISC_REJUV, ItemMiscId.IMISC_FULLREJUV}:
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
                score = (
                    86.0
                    if shield_needed
                    else (78.0 if it._iAC > eq_shield_ac + 1 else (66.0 if it._iMagical > 0 else 0.0))
                )
            elif it._itype in {ItemType.LIGHT_ARMOR, ItemType.MEDIUM_ARMOR, ItemType.HEAVY_ARMOR} and free_inv:
                score = (
                    86.0
                    if armor_needed
                    else (78.0 if it._iAC > eq_armor_ac + 1 else (66.0 if it._iMagical > 0 else 0.0))
                )
            elif it._itype == ItemType.HELM and free_inv:
                score = (
                    84.0
                    if helm_needed
                    else (76.0 if it._iAC > eq_helm_ac + 1 else (64.0 if it._iMagical > 0 else 0.0))
                )
            elif it._iMiscId in POTION_MISC_IDS:
                if not free_belt and not free_inv:
                    continue
                score = 92.0 if p._pClass == HeroClass.SORCERER else 25.0
            elif it._itype == ItemType.GOLD:
                if (p._pGold >= 2500 or dist > 6) and (p._pGold >= 1200 or fill_ratio >= config.skip_gold_knapsack_ratio):
                    continue
                if fill_ratio >= config.skip_gold_knapsack_ratio:
                    continue
                score = 55.0 if p._pGold < 600 else 28.0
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
                first_door = mem.doors.get(path[1])
                if first_door is not None and first_door[1] == 0:
                    return cmd_operate_object(first_door[0])
                nxt = mapper.pick_move_target(mem, path, max_stride=config.move_step_stride)
                if nxt is not None:
                    return cmd_move(nxt[0], nxt[1])
            return None
        return None
