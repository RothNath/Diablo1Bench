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
        SpellID.FIREWALL,
        SpellID.FLAME_WAVE,
        SpellID.NOVA,
        SpellID.BONE_SPIRIT,
        SpellID.BLOOD_STAR,
        SpellID.INFRAVISION,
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
            if it._iMinMag > p._pMagic and can_mag:
                is_book = it._iMiscId == ItemMiscId.IMISC_BOOK
                if is_book:
                    if p._pClass == HeroClass.SORCERER and (it._iMinMag - p._pMagic) <= 15:
                        return cmd_increase_stat(StatCommand.ADDMAG)
                    if int(it._iSpell) == SpellID.HEALING and (it._iMinMag - p._pMagic) <= 12:
                        return cmd_increase_stat(StatCommand.ADDMAG)
                elif (it._iMinMag - p._pMagic) <= 15:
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
            # Maximize DEX (To-Hit + Bow damage for stunlock + Block%) and unlock bow/armor STR reqs; save VIT for later
            if p._pBaseStr < 30 and can_str:
                stat = StatCommand.ADDSTR
            elif p._pBaseDex < 85 and can_dex:
                stat = StatCommand.ADDDEX
            elif p._pBaseStr < 45 and can_str:
                stat = StatCommand.ADDSTR
            elif p._pLevel >= 25 and p._pBaseVit < 45 and can_vit:
                stat = StatCommand.ADDVIT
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
            # Warrior: early DEX 28 (Block%/ToHit/AC), then STR 55 -> DEX 45 -> STR 75 -> DEX 60 -> VIT
            if p._pBaseDex < 28 and can_dex:
                stat = StatCommand.ADDDEX
            elif p._pBaseStr < 55 and can_str:
                stat = StatCommand.ADDSTR
            elif p._pBaseDex < 45 and can_dex:
                stat = StatCommand.ADDDEX
            elif p._pBaseStr < 75 and can_str:
                stat = StatCommand.ADDSTR
            elif p._pBaseDex < 60 and can_dex:
                stat = StatCommand.ADDDEX
            elif p._pBaseVit < 45 and can_vit:
                stat = StatCommand.ADDVIT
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
        held_id_scrolls = sum(
            1
            for iid in list(p.SpdList) + list(p.InvList)
            if iid >= 0
            and iid in items_by_id
            and items_by_id[iid]._iMiscId in SCROLL_MISC_IDS
            and (items_by_id[iid]._iSpell == SpellID.IDENTIFY or "identify" in (items_by_id[iid]._iName or "").lower())
        )
        has_fast_block_shield = any(
            iid >= 0
            and iid in items_by_id
            and items_by_id[iid]._itype == ItemType.SHIELD
            and (
                bool(int(items_by_id[iid]._iFlags) & 0x00008000)
                or "blocking" in ((items_by_id[iid]._iIName or "") + " " + (items_by_id[iid]._iName or "")).lower()
                or "stormshield" in ((items_by_id[iid]._iIName or "") + " " + (items_by_id[iid]._iName or "")).lower()
            )
            for iid in list(p.InvBody) + list(p.InvList)
        )
        has_mag_swap = any(
            iid >= 0 and iid in items_by_id and items_by_id[iid]._iPLMag > 0
            for iid in p.InvList
        )
        held_heals = sum(
            1
            for iid in list(p.SpdList) + list(p.InvList)
            if iid >= 0 and iid in items_by_id and items_by_id[iid]._iMiscId in HEALING_POTION_MISC_IDS
        )
        held_id_scrolls = sum(
            1
            for iid in list(p.SpdList) + list(p.InvList)
            if iid >= 0
            and iid in items_by_id
            and items_by_id[iid]._iMiscId in SCROLL_MISC_IDS
            and (items_by_id[iid]._iSpell == SpellID.IDENTIFY or "identify" in (items_by_id[iid]._iName or "").lower())
        )
        held_staff_items = [
            items_by_id[iid]
            for iid in list(p.InvBody) + list(p.InvList)
            if iid >= 0
            and iid in items_by_id
            and items_by_id[iid]._itype == ItemType.STAFF
            and (
                items_by_id[iid]._iCharges > 0
                or items_by_id[iid]._iMaxCharges == 0
                or (int(items_by_id[iid]._iMagical) > 0 and not items_by_id[iid]._iIdentified)
            )
        ]
        held_staff_count = len(held_staff_items)
        held_staff_spells = {int(st._iSpell) for st in held_staff_items if int(st._iSpell) > 0}
        _sorc_combat_staff_spells = {
            int(SpellID.FIREBOLT),
            int(SpellID.FIREBALL),
            int(SpellID.LIGHTNING),
            int(SpellID.CHAIN_LIGHTNING),
            int(SpellID.CHARGED_BOLT),
            int(SpellID.HOLY_BOLT),
            int(SpellID.BONE_SPIRIT),
            int(SpellID.BLOOD_STAR),
            int(SpellID.STONE_CURSE),
        }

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
                if not free_inv or held_id_scrolls >= 4:
                    continue
                score = 95.0
            elif it._iMiscId in SCROLL_MISC_IDS and (it._iSpell == SpellID.HEALING or "healing" in lname):
                if not free_belt and not free_inv:
                    continue
                score = 90.0
            elif it._itype in WEAPON_ITEM_TYPES:
                if not free_inv:
                    continue
                if p._pClass == HeroClass.WARRIOR and it._itype not in {ItemType.SWORD, ItemType.MACE, ItemType.AXE}:
                    if not (
                        it._itype == ItemType.STAFF
                        and (int(it._iSpell) in {SpellID.HEALING, SpellID.HEAL_OTHER} or "healing" in lname)
                        and (it._iCharges > 0 or it._iMaxCharges == 0 or (int(it._iMagical) > 0 and not it._iIdentified))
                        and not any(int(st._iSpell) in {SpellID.HEALING, SpellID.HEAL_OTHER} for st in held_staff_items)
                    ):
                        continue
                if p._pClass == HeroClass.ROGUE and it._itype != ItemType.BOW and not (
                    has_fast_block_shield and it._itype in {ItemType.SWORD, ItemType.MACE} and backup_weapon_count < 2
                ):
                    if not (
                        it._itype == ItemType.STAFF
                        and (int(it._iSpell) in {SpellID.HEALING, SpellID.HEAL_OTHER} or "healing" in lname)
                        and (it._iCharges > 0 or it._iMaxCharges == 0 or (int(it._iMagical) > 0 and not it._iIdentified))
                        and not any(int(st._iSpell) in {SpellID.HEALING, SpellID.HEAL_OTHER} for st in held_staff_items)
                    ):
                        continue
                if p._pClass != HeroClass.SORCERER and it._itype == ItemType.STAFF:
                    score = 84.0
                elif p._pClass == HeroClass.SORCERER and it._itype not in {ItemType.STAFF, ItemType.SWORD, ItemType.MACE}:
                    continue
                if p._pClass == HeroClass.SORCERER and it._itype == ItemType.STAFF:
                    sp = int(it._iSpell)
                    is_unid_mag = int(it._iMagical) > 0 and not it._iIdentified
                    is_heal_staff = sp in {int(SpellID.HEALING), int(SpellID.HEAL_OTHER)} or "healing" in lname
                    is_dmg_staff = sp in _sorc_combat_staff_spells
                    has_charges = it._iCharges > 0 or it._iMaxCharges == 0
                    if not has_charges and not is_unid_mag:
                        continue
                    if held_staff_count < 4 and (is_heal_staff or is_dmg_staff or is_unid_mag):
                        if is_heal_staff and (sp not in held_staff_spells or held_staff_count < 3):
                            score = 94.0
                        elif is_dmg_staff and sp not in held_staff_spells:
                            score = 90.0
                        elif is_unid_mag and fill_ratio < 0.78:
                            score = 84.0
                        elif is_dmg_staff and fill_ratio < 0.70:
                            score = 76.0
                        else:
                            continue
                    else:
                        continue
                else:
                    cand_eff = infer_ground_weapon_avg(it) * _cathedral_mult(int(it._itype))
                    if backup_weapon_count == 0:
                        score = 90.0
                    elif cand_eff > eq_weapon_eff + 0.5:
                        score = 85.0
                    elif it._iMagical > 0 and cand_eff >= eq_weapon_eff - 1.0 and fill_ratio < 0.65:
                        score = 72.0
                    else:
                        continue
            elif it._itype == ItemType.SHIELD and free_inv and (
                (not is_two_handed and p._pClass != HeroClass.ROGUE)
                or (
                    p._pClass == HeroClass.ROGUE
                    and not has_fast_block_shield
                    and (
                        bool(int(it._iFlags) & 0x00008000)
                        or "blocking" in ((it._iIName or "") + " " + lname).lower()
                        or "stormshield" in ((it._iIName or "") + " " + lname).lower()
                    )
                )
            ):
                cand_ac = infer_ground_ac(it)
                is_fb_ground = (
                    bool(int(it._iFlags) & 0x00008000)
                    or "blocking" in ((it._iIName or "") + " " + lname).lower()
                    or "stormshield" in ((it._iIName or "") + " " + lname).lower()
                )
                if shield_needed or (p._pClass == HeroClass.ROGUE and is_fb_ground):
                    score = 86.0
                elif cand_ac > eq_shield_ac or is_fb_ground:
                    score = 82.0 if is_fb_ground else 80.0
                elif it._iMagical > 0 and cand_ac >= eq_shield_ac and fill_ratio < 0.70:
                    score = 66.0
                else:
                    continue
            elif it._itype in {ItemType.LIGHT_ARMOR, ItemType.MEDIUM_ARMOR, ItemType.HEAVY_ARMOR} and free_inv:
                cand_ac = infer_ground_ac(it)
                if armor_needed:
                    score = 86.0
                elif cand_ac > eq_armor_ac:
                    score = 80.0
                elif it._iMagical > 0 and cand_ac >= eq_armor_ac and fill_ratio < 0.70:
                    score = 66.0
                else:
                    continue
            elif it._itype == ItemType.HELM and free_inv:
                cand_ac = infer_ground_ac(it)
                if helm_needed:
                    score = 84.0
                elif cand_ac > eq_helm_ac:
                    score = 78.0
                elif it._iMagical > 0 and cand_ac >= eq_helm_ac and fill_ratio < 0.70:
                    score = 64.0
                else:
                    continue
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
            elif it._iMagical > 0 and free_inv and (
                it._itype in {ItemType.RING, ItemType.AMULET}
                or (int(it._iPLMag) > 0 and not has_mag_swap and fill_ratio < 0.70)
            ):
                score = 76.0 if int(it._iPLMag) > 0 and not has_mag_swap else 72.0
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
            if path is None:
                for ox, oy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                    adj = (tpos[0] + ox, tpos[1] + oy)
                    if mapper.is_safe_walkable(mem, adj):
                        path = mapper.astar_path(mem, (int(p._px), int(p._py)), adj, allow_closed_doors=True)
                        if path is not None:
                            break
            if path is not None and len(path) >= 2:
                first_door = mem.doors.get(path[1])
                if first_door is not None and first_door[1] == 0:
                    return cmd_operate_object(first_door[0])
                nxt = mapper.pick_move_target(mem, path, max_stride=config.move_step_stride)
                if nxt is not None:
                    return cmd_move(nxt[0], nxt[1])
            if dist <= 2:
                return cmd_get_item(target_id)
            return None
        return None
