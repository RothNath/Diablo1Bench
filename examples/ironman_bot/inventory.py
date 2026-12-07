"""2D Knapsack Loot Prioritization & Level-Up Stat Allocation."""

from __future__ import annotations

from dait.constants import (
    CLASS_MAX_BASE_STATS,
    DUR_INDESTRUCTIBLE,
    ELIXIR_MISC_IDS,
    FORBIDDEN_DESCENT_SPELLS,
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

BASE_ARMOR_AC: dict[str, int] = {
    "rags": 2,
    "cape": 3,
    "cloak": 5,
    "robe": 6,
    "quilted armor": 8,
    "leather armor": 11,
    "hard leather armor": 15,
    "studded leather armor": 16,
    "ring mail": 19,
    "chain mail": 20,
    "breast plate": 22,
    "scale mail": 26,
    "splint mail": 32,
    "field plate": 43,
    "plate mail": 45,
    "gothic plate": 55,
    "full plate mail": 68,
}

BASE_SHIELD_AC: dict[str, int] = {
    "buckler": 3,
    "small shield": 6,
    "large shield": 8,
    "kite shield": 12,
    "tower shield": 16,
    "gothic shield": 16,
}

BASE_HELM_AC: dict[str, int] = {
    "cap": 2,
    "skull cap": 3,
    "helm": 5,
    "full helm": 7,
    "crown": 10,
    "great helm": 13,
}

BASE_WEAPON_AVG_DAM: dict[str, float] = {
    "dagger": 2.5,
    "short sword": 4.0,
    "sabre": 4.5,
    "scimitar": 5.0,
    "blade": 5.5,
    "falchion": 6.0,
    "long sword": 6.0,
    "claymore": 6.5,
    "broad sword": 8.0,
    "bastard sword": 10.5,
    "two-handed sword": 12.0,
    "great sword": 15.0,
    "club": 3.5,
    "spiked club": 4.5,
    "mace": 4.5,
    "morning star": 5.5,
    "flail": 7.0,
    "war hammer": 7.0,
    "maul": 13.0,
    "small axe": 6.0,
    "axe": 8.0,
    "large axe": 11.0,
    "broad axe": 12.0,
    "battle axe": 13.0,
    "great axe": 21.0,
    "short bow": 2.5,
    "hunter's bow": 3.5,
    "composite bow": 4.5,
    "long bow": 5.0,
    "short battle bow": 5.0,
    "long battle bow": 5.5,
    "short war bow": 5.5,
    "long war bow": 7.5,
}

USEFUL_BOOK_SPELLS: frozenset[int] = frozenset(
    {
        SpellID.HEALING,
        SpellID.FIREBOLT,
        SpellID.HOLY_BOLT,
        SpellID.CHARGED_BOLT,
        SpellID.LIGHTNING,
        SpellID.FIREBALL,
        SpellID.CHAIN_LIGHTNING,
        SpellID.STONE_CURSE,
        SpellID.MANA_SHIELD,
        SpellID.GOLEM,
        SpellID.GUARDIAN,
        SpellID.ELEMENTAL,
        SpellID.FLASH,
    }
)


def infer_ground_ac(it) -> int:
    """Return observed `_iAC` if available, else canonical Diablo 1 base AC from `_iName`."""
    if int(it._iAC) >= 0:
        return int(it._iAC)
    name = (it._iName or "").strip().lower()
    if it._itype == ItemType.SHIELD:
        return BASE_SHIELD_AC.get(name, 3)
    if it._itype == ItemType.HELM:
        return BASE_HELM_AC.get(name, 2)
    return BASE_ARMOR_AC.get(name, 3)


def infer_ground_weapon_avg(it) -> float:
    """Return average base weapon damage from wire fields or canonical Diablo 1 lookup."""
    if int(it._iMinDam) >= 0 and int(it._iMaxDam) >= 0 and (it._iMinDam > 0 or it._iMaxDam > 0):
        return (int(it._iMinDam) + int(it._iMaxDam)) / 2.0
    name = (it._iName or "").strip().lower()
    return BASE_WEAPON_AVG_DAM.get(name, 3.0)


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
        # First unlock near-reach gear stat requirements carried in inventory (skip identified cursed junk)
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
            if it._iMinStr > p._pStrength and (it._iMinStr - p._pStrength) <= 15 and can_str:
                return cmd_increase_stat(StatCommand.ADDSTR)
            if it._iMinDex > p._pDexterity and (it._iMinDex - p._pDexterity) <= 15 and can_dex:
                return cmd_increase_stat(StatCommand.ADDDEX)
            if it._iMinMag > p._pMagic and (it._iMinMag - p._pMagic) <= 15 and can_mag:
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
            # Warrior: boost early DEX to 28 (Block%/ToHit/AC), VIT to 32, then STR 40 -> DEX 38 -> VIT 45
            if p._pBaseDex < 28 and can_dex:
                stat = StatCommand.ADDDEX
            elif p._pBaseVit < 32 and can_vit:
                stat = StatCommand.ADDVIT
            elif p._pBaseStr < 40 and can_str:
                stat = StatCommand.ADDSTR
            elif p._pBaseDex < 38 and can_dex:
                stat = StatCommand.ADDDEX
            elif p._pBaseVit < 45 and can_vit:
                stat = StatCommand.ADDVIT
            elif p._pBaseVit < int(p._pBaseStr * 0.55) and can_vit:
                stat = StatCommand.ADDVIT
            elif p._pBaseDex < int(p._pBaseStr * 0.45) and can_dex:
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

        def _cathedral_mult(itype: int) -> float:
            if 1 <= frame.currlevel <= 4:
                if itype == ItemType.MACE:
                    return 1.35
                if itype == ItemType.SWORD:
                    return 0.70
            return 1.0

        eq_weapon_eff = (
            infer_ground_weapon_avg(weapon) * _cathedral_mult(int(weapon._itype))
            if weapon is not None and not _slot_empty_or_broken(EquipSlot.LEFTHAND)
            else 0.0
        )

        useful_spell_mask = 0
        for sp in USEFUL_BOOK_SPELLS:
            useful_spell_mask |= 1 << (sp - 1)
        has_useful_caster_spell = bool(int(p._pMemSpells) & useful_spell_mask)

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
            lname = (it._iName or "").strip().lower()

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
            elif it._iMiscId == ItemMiscId.IMISC_BOOK:
                if not free_inv:
                    continue
                if (
                    int(it._iSpell) in FORBIDDEN_DESCENT_SPELLS
                    or "town portal" in lname
                    or "warp" in lname
                ):
                    continue
                if int(it._iSpell) in USEFUL_BOOK_SPELLS or int(it._iSpell) == 0:
                    score = 96.0
                else:
                    continue
            elif it._iMiscId in SCROLL_MISC_IDS and (it._iSpell == SpellID.IDENTIFY or "identify" in lname):
                if not free_inv:
                    continue
                score = 95.0
            elif it._iMiscId in SCROLL_MISC_IDS and (it._iSpell == SpellID.HEALING or "healing" in lname):
                if not free_belt and not free_inv:
                    continue
                score = 90.0
            elif it._itype in WEAPON_ITEM_TYPES:
                if not free_inv:
                    continue
                cand_eff = infer_ground_weapon_avg(it) * _cathedral_mult(int(it._itype))
                if backup_weapon_count == 0:
                    score = 90.0
                elif cand_eff > eq_weapon_eff + 1.0:
                    score = 85.0
                elif it._iMagical > 0 and fill_ratio < 0.75:
                    score = 75.0 if it._iValue >= 600 else 64.0
                elif backup_weapon_count == 1:
                    score = 72.0
                elif fill_ratio < 0.45:
                    score = 50.0
                else:
                    continue
            elif it._itype == ItemType.SHIELD and free_inv and not is_two_handed:
                cand_ac = infer_ground_ac(it)
                score = (
                    86.0
                    if shield_needed
                    else (80.0 if cand_ac > eq_shield_ac + 1 else (66.0 if it._iMagical > 0 else 0.0))
                )
            elif it._itype in {ItemType.LIGHT_ARMOR, ItemType.MEDIUM_ARMOR, ItemType.HEAVY_ARMOR} and free_inv:
                cand_ac = infer_ground_ac(it)
                score = (
                    86.0
                    if armor_needed
                    else (80.0 if cand_ac > eq_armor_ac + 1 else (66.0 if it._iMagical > 0 else 0.0))
                )
            elif it._itype == ItemType.HELM and free_inv:
                cand_ac = infer_ground_ac(it)
                score = (
                    84.0
                    if helm_needed
                    else (78.0 if cand_ac > eq_helm_ac + 1 else (64.0 if it._iMagical > 0 else 0.0))
                )
            elif it._iMiscId in POTION_MISC_IDS:
                if not free_belt and not free_inv:
                    continue
                if p._pClass == HeroClass.SORCERER:
                    score = 92.0
                elif has_useful_caster_spell:
                    score = 60.0
                else:
                    continue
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
