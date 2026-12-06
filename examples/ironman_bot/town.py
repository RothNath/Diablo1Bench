"""Town Window Controller (Rules #2 & #5: strictly active when currlevel == 0)."""

from __future__ import annotations

from dait.constants import (
    DUR_INDESTRUCTIBLE,
    HEALING_POTION_MISC_IDS,
    WEAPON_ITEM_TYPES,
    HeroClass,
    ItemMiscId,
    ItemQuality,
    ItemType,
    SpellID,
    StoreOption,
    TriggerType,
    raw_to_display_hp,
)
from dait.proto import command_pb2, game_pb2
from dait.sdk import (
    cmd_buy_item,
    cmd_identify_store_item,
    cmd_move,
    cmd_repair_item,
    cmd_select_store_option,
    cmd_talk,
)
from examples.ironman_bot.config import BotConfig
from examples.ironman_bot.mapper import FloorMemory, FogOfWarMapper


class TownWindowController:
    """Handles Tristram repairs, healing, identification, and potions during legal town windows."""

    def __init__(self) -> None:
        self._last_difficulty: int | None = None
        self.repaired_done = False
        self.cain_done = False
        self.pepin_done = False
        self._cain_identified_count: int = 0

    def reset_if_new_town_window(self, difficulty: int) -> None:
        if self._last_difficulty != difficulty:
            self._last_difficulty = difficulty
            self.repaired_done = False
            self.cain_done = False
            self.pepin_done = False
            self._cain_identified_count = 0

    def decide_town(
        self,
        frame: game_pb2.FrameUpdate,
        mapper: FogOfWarMapper,
        mem: FloorMemory,
        config: BotConfig,
    ) -> command_pb2.Command | None:
        self.reset_if_new_town_window(int(frame.gnDifficulty))
        p = next((pl for pl in frame.playerData if pl.pnum == frame.player), None)
        if p is None:
            return None

        items_by_id = {it.ID: it for it in frame.itemData}
        hp = raw_to_display_hp(p._pHitPoints)
        max_hp = max(1, raw_to_display_hp(p._pMaxHP))
        mana = raw_to_display_hp(p._pMana)
        max_mana = max(1, raw_to_display_hp(p._pMaxMana))
        needs_free_heal = hp < max_hp or (p._pClass == HeroClass.SORCERER and mana < max_mana)

        heal_pots = sum(
            1
            for iid in list(p.SpdList) + list(p.InvList)
            if iid >= 0 and iid in items_by_id and items_by_id[iid]._iMiscId in HEALING_POTION_MISC_IDS
        )
        rejuv_pots = sum(
            1
            for iid in list(p.SpdList) + list(p.InvList)
            if iid >= 0
            and iid in items_by_id
            and items_by_id[iid]._iMiscId in {ItemMiscId.IMISC_REJUV, ItemMiscId.IMISC_FULLREJUV}
        )
        id_scrolls = sum(
            1
            for iid in list(p.InvList) + list(p.SpdList)
            if iid >= 0
            and iid in items_by_id
            and (items_by_id[iid]._iSpell == SpellID.IDENTIFY or "identify" in items_by_id[iid]._iName.lower())
        )
        has_inv_space = any(v == -1 for v in p.InvList)
        has_pot_space = any(v == -1 for v in p.SpdList) or has_inv_space

        body_set = {iid for iid in p.InvBody if iid >= 0}
        body_damaged = [
            iid
            for iid in p.InvBody
            if iid >= 0
            and iid in items_by_id
            and items_by_id[iid]._iMaxDur != DUR_INDESTRUCTIBLE
            and items_by_id[iid]._iDurability < items_by_id[iid]._iMaxDur
        ]
        inv_damaged = [
            iid
            for iid in p.InvList
            if iid >= 0
            and iid in items_by_id
            and items_by_id[iid]._iMaxDur != DUR_INDESTRUCTIBLE
            and items_by_id[iid]._iDurability < items_by_id[iid]._iMaxDur
        ]
        damaged_ids = body_damaged + (inv_damaged if p._pGold >= 150 else [])

        # Determine if we already hold a non-cursed identified weapon strictly stronger than equipped
        cur_w_id = p.InvBody[4] if len(p.InvBody) > 4 else -1  # LEFTHAND
        cur_w = items_by_id.get(cur_w_id)

        def _w_avg_dam(it) -> float:
            if it is None or it._itype not in WEAPON_ITEM_TYPES:
                return 0.0
            return (it._iMinDam + it._iMaxDam) / 2.0 + max(0, it._iPLDam) * 0.25

        cur_w_cursed = (
            cur_w is not None
            and int(cur_w._iMagical) != ItemQuality.NORMAL
            and bool(cur_w._iIdentified)
            and (cur_w._iPLToHit < 0 or cur_w._iPLAC < 0 or cur_w._iPLDam < 0)
        )
        cur_w_dam = -1.0 if cur_w is None or cur_w_cursed else _w_avg_dam(cur_w)
        has_id_weapon_upgrade = any(
            iid >= 0
            and iid in items_by_id
            and (int(items_by_id[iid]._iMagical) == ItemQuality.NORMAL or items_by_id[iid]._iIdentified)
            and items_by_id[iid]._itype in WEAPON_ITEM_TYPES
            and not (
                int(items_by_id[iid]._iMagical) != ItemQuality.NORMAL
                and items_by_id[iid]._iIdentified
                and (
                    items_by_id[iid]._iPLToHit < 0
                    or items_by_id[iid]._iPLAC < 0
                    or items_by_id[iid]._iPLDam < 0
                )
            )
            and (items_by_id[iid]._iMaxDur == DUR_INDESTRUCTIBLE or items_by_id[iid]._iDurability > 1)
            and _w_avg_dam(items_by_id[iid]) > cur_w_dam + 1.5
            for iid in p.InvList
        )

        unid_ids = [
            iid
            for iid in list(p.InvBody) + list(p.InvList)
            if iid >= 0
            and iid in items_by_id
            and int(items_by_id[iid]._iMagical) != ItemQuality.NORMAL
            and not items_by_id[iid]._iIdentified
            and items_by_id[iid]._itype not in {ItemType.MISC, ItemType.GOLD}
        ]
        unid_ids.sort(
            key=lambda iid: (
                1 if items_by_id[iid]._itype in WEAPON_ITEM_TYPES else 0,
                items_by_id[iid]._iValue,
            ),
            reverse=True,
        )
        cain_min_gold = 80
        want_cain = (
            bool(unid_ids)
            and p._pGold >= cain_min_gold
            and not self.cain_done
            and self._cain_identified_count < 2
            and (
                not has_id_weapon_upgrade
                or (cur_w is not None and int(cur_w._iMagical) != ItemQuality.NORMAL and not cur_w._iIdentified)
            )
        )

        # Preserve finite gold in Normal Town (0g wasted on unneeded pots); spend safely later
        diff = int(frame.gnDifficulty)
        pot_cap = config.normal_town_pot_cap if diff == 0 else min(8, config.town_target_potions)
        hell_reserve = 30 if diff == 1 else 0
        cain_reserve = 80 if want_cain else 0
        repair_reserve = 30 if (body_damaged and not self.repaired_done) else 0
        avail_gold_for_pepin = p._pGold - hell_reserve - cain_reserve - repair_reserve
        need_id_scroll = (
            id_scrolls == 0
            and has_inv_space
            and diff >= 1
            and avail_gold_for_pepin >= 170
        )
        can_buy_pot = (
            heal_pots < pot_cap
            and has_pot_space
            and avail_gold_for_pepin >= 50
        ) or need_id_scroll

        # Handle active NPC store menu first
        if frame.stextflag > 0:
            opts = set(frame.storeOption)
            # Griswold repair submenu
            if StoreOption.REPAIR in opts:
                if config.use_town_services and damaged_ids and p._pGold >= 30 and not self.repaired_done:
                    return cmd_select_store_option(StoreOption.REPAIR)
                self.repaired_done = True
                return cmd_select_store_option(StoreOption.EXIT)

            # Pepin root menu
            if StoreOption.HEAL in opts or StoreOption.BUYITEMS in opts:
                if config.use_town_services and needs_free_heal:
                    return cmd_select_store_option(StoreOption.HEAL)
                if config.use_town_services and not self.pepin_done and can_buy_pot:
                    return cmd_select_store_option(StoreOption.BUYITEMS)
                self.pepin_done = True
                return cmd_select_store_option(StoreOption.EXIT)

            # Cain root menu
            if StoreOption.IDENTIFYANITEM in opts:
                if config.use_town_services and want_cain:
                    return cmd_select_store_option(StoreOption.IDENTIFYANITEM)
                self.cain_done = True
                return cmd_select_store_option(StoreOption.EXIT)

            # Submenu active (storeItems populated + BACK available)
            if StoreOption.BACK in opts:
                if frame.storeItems:
                    store_set = set(frame.storeItems)
                    if not self.repaired_done and p._pGold >= 30:
                        for rid in damaged_ids:
                            if rid in store_set and (rid in body_set or p._pGold >= 150):
                                return cmd_repair_item(rid)
                    if not self.cain_done and want_cain:
                        for uid in unid_ids:
                            if uid in store_set:
                                self._cain_identified_count += 1
                                return cmd_identify_store_item(uid)
                    if not self.pepin_done and need_id_scroll:
                        scroll_choices = [
                            items_by_id[sid]
                            for sid in frame.storeItems
                            if sid in items_by_id
                            and (items_by_id[sid]._iSpell == SpellID.IDENTIFY or "identify" in items_by_id[sid]._iName.lower())
                            and avail_gold_for_pepin >= max(1, items_by_id[sid]._iValue)
                        ]
                        if scroll_choices:
                            return cmd_buy_item(scroll_choices[0].ID)
                    if not self.pepin_done and heal_pots < pot_cap and has_pot_space:
                        pot_choices = [
                            items_by_id[sid]
                            for sid in frame.storeItems
                            if sid in items_by_id
                            and items_by_id[sid]._iMiscId in HEALING_POTION_MISC_IDS
                            and avail_gold_for_pepin >= (items_by_id[sid]._iValue if items_by_id[sid]._iValue > 0 else 50)
                        ]
                        if pot_choices:
                            if diff > 0 and (max_hp >= 220 or p._pClass == HeroClass.SORCERER) and rejuv_pots < 3 and avail_gold_for_pepin >= 160:
                                pot_choices.sort(
                                    key=lambda it: (
                                        0 if it._iMiscId in {ItemMiscId.IMISC_FULLREJUV, ItemMiscId.IMISC_REJUV} else 1,
                                        it._iValue,
                                    )
                                )
                            else:
                                pot_choices.sort(
                                    key=lambda it: (
                                        0 if it._iMiscId == ItemMiscId.IMISC_HEAL else (1 if it._iMiscId == ItemMiscId.IMISC_FULLHEAL else 2),
                                        it._iValue,
                                    )
                                )
                            return cmd_buy_item(pot_choices[0].ID)

                # Done in submenu -> mark current errand complete and go back
                is_pepin_stock = any(
                    sid in items_by_id
                    and (
                        items_by_id[sid]._iMiscId in HEALING_POTION_MISC_IDS
                        or items_by_id[sid]._iSpell == SpellID.IDENTIFY
                    )
                    for sid in frame.storeItems
                )
                if is_pepin_stock:
                    self.pepin_done = True
                elif damaged_ids and not self.repaired_done:
                    self.repaired_done = True
                elif unid_ids and not self.cain_done:
                    self.cain_done = True
                else:
                    self.pepin_done = True
                return cmd_select_store_option(StoreOption.BACK)

            if StoreOption.EXIT in opts:
                return cmd_select_store_option(StoreOption.EXIT)

        cur_pos = (int(p._px), int(p._py))
        towner_positions = {(int(tw._tx), int(tw._ty)) for tw in frame.townerData if tw._tx >= 0}

        if config.use_town_services:
            towners_list = [tw for tw in frame.townerData if tw._tx >= 0 and tw._tName]

            def _find_towner(substr: str):
                return next((tw for tw in towners_list if substr in tw._tName.lower()), None)

            # 1. Identify deepest weapon at Cain first so upgrades equip before repairs
            cain_tw = _find_towner("cain") if want_cain else None
            if want_cain and cain_tw is not None:
                if max(abs(cain_tw._tx - p._px), abs(cain_tw._ty - p._py)) <= 2:
                    return cmd_talk(cain_tw._tx, cain_tw._ty)
                return cmd_move(cain_tw._tx, cain_tw._ty)

            # 2. Repair equipped gear at Griswold
            gris_tw = _find_towner("griswold") if (damaged_ids and p._pGold >= 30 and not self.repaired_done) else None
            if gris_tw is not None:
                if max(abs(gris_tw._tx - p._px), abs(gris_tw._ty - p._py)) <= 2:
                    return cmd_talk(gris_tw._tx, gris_tw._ty)
                return cmd_move(gris_tw._tx, gris_tw._ty)

            # 3. Free Pepin Heal & conservative potion stock after Cain/Griswold
            pepin_tw = _find_towner("pepin") if ((needs_free_heal or can_buy_pot) and not self.pepin_done) else None
            if pepin_tw is not None:
                if max(abs(pepin_tw._tx - p._px), abs(pepin_tw._ty - p._py)) <= 2:
                    return cmd_talk(pepin_tw._tx, pepin_tw._ty)
                return cmd_move(pepin_tw._tx, pepin_tw._ty)

            # Walk toward Pepin in Tristram (55, 79) at game start if we still want extra starting potions
            if (
                diff == 0
                and config.normal_town_pot_cap > 3
                and 0 < heal_pots < pot_cap
                and avail_gold_for_pepin >= 50
                and not self.pepin_done
                and mem.ticks_on_floor < 350
            ):
                pepin_goal = mapper.find_directed_frontier(
                    mem, cur_pos, (55, 79), monster_positions=towner_positions
                )
                if pepin_goal is not None:
                    path = mapper.astar_path(mem, cur_pos, pepin_goal, monster_positions=towner_positions)
                    if path is not None and len(path) >= 2:
                        nxt = mapper.pick_move_target(
                            mem,
                            path,
                            max_stride=config.move_step_stride,
                            monster_positions=towner_positions,
                        )
                        if nxt is not None:
                            return cmd_move(nxt[0], nxt[1])

        # 4. Walk into Cathedral Level 1 entrance (never WM_DIABTOWNWARP!)
        cathedral_pos = mem.down_stairs
        if cathedral_pos is None:
            for trig in frame.triggerData:
                if trig.type == TriggerType.WM_DIABNEXTLVL:
                    cathedral_pos = (int(trig.x), int(trig.y))
                    break
        if cathedral_pos is not None:
            if cur_pos == cathedral_pos:
                return None
            towner_positions.discard(cathedral_pos)
            path = mapper.astar_path(mem, cur_pos, cathedral_pos, monster_positions=towner_positions)
            if path is not None and len(path) >= 2:
                nxt = mapper.pick_move_target(
                    mem,
                    path,
                    max_stride=config.move_step_stride,
                    monster_positions=towner_positions,
                )
                if nxt is not None:
                    return cmd_move(nxt[0], nxt[1])
            return cmd_move(cathedral_pos[0], cathedral_pos[1])

        goal = mapper.find_directed_frontier(mem, cur_pos, (25, 29), monster_positions=towner_positions)
        if goal is not None:
            path = mapper.astar_path(mem, cur_pos, goal, monster_positions=towner_positions)
            if path is not None and len(path) >= 2:
                nxt = mapper.pick_move_target(
                    mem,
                    path,
                    max_stride=config.move_step_stride,
                    monster_positions=towner_positions,
                )
                if nxt is not None:
                    return cmd_move(nxt[0], nxt[1])

        return cmd_move(max(1, cur_pos[0] - 2), max(1, cur_pos[1] - 2))
