"""Town Window Controller (Rules #2 & #5: strictly active when currlevel == 0)."""

from __future__ import annotations

from dait.constants import (
    DUR_INDESTRUCTIBLE,
    HEALING_POTION_MISC_IDS,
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

    def reset_if_new_town_window(self, difficulty: int) -> None:
        if self._last_difficulty != difficulty:
            self._last_difficulty = difficulty
            self.repaired_done = False
            self.cain_done = False
            self.pepin_done = False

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
        heal_pots = sum(
            1
            for iid in list(p.SpdList) + list(p.InvList)
            if iid >= 0 and iid in items_by_id and items_by_id[iid]._iMiscId in HEALING_POTION_MISC_IDS
        )
        damaged_ids = [
            iid
            for iid in list(p.InvBody) + list(p.InvList)
            if iid >= 0
            and iid in items_by_id
            and items_by_id[iid]._iMaxDur != DUR_INDESTRUCTIBLE
            and items_by_id[iid]._iDurability < items_by_id[iid]._iMaxDur
        ]
        unid_ids = [
            iid
            for iid in list(p.InvBody) + list(p.InvList)
            if iid >= 0
            and iid in items_by_id
            and not items_by_id[iid]._iIdentified
            and items_by_id[iid]._itype != 0
        ]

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
                if config.use_town_services and hp < max_hp:
                    return cmd_select_store_option(StoreOption.HEAL)
                if config.use_town_services and not self.pepin_done and (heal_pots < 5 and p._pGold >= 60):
                    return cmd_select_store_option(StoreOption.BUYITEMS)
                self.pepin_done = True
                return cmd_select_store_option(StoreOption.EXIT)

            # Cain root menu
            if StoreOption.IDENTIFYANITEM in opts:
                if config.use_town_services and unid_ids and p._pGold >= 80 and not self.cain_done:
                    return cmd_select_store_option(StoreOption.IDENTIFYANITEM)
                self.cain_done = True
                return cmd_select_store_option(StoreOption.EXIT)

            # Submenu active (storeItems populated + BACK available)
            if StoreOption.BACK in opts:
                if frame.storeItems:
                    for sid in frame.storeItems:
                        it = items_by_id.get(sid)
                        if it is None:
                            continue
                        if not self.repaired_done and sid in damaged_ids and p._pGold >= 30:
                            return cmd_repair_item(sid)
                        if not self.cain_done and sid in unid_ids and p._pGold >= 80:
                            return cmd_identify_store_item(sid)
                        if not self.pepin_done and it._iMiscId in HEALING_POTION_MISC_IDS and heal_pots < 5 and p._pGold >= max(1, it._iValue):
                            return cmd_buy_item(sid)
                # Done in submenu -> mark current errand complete and go back
                if damaged_ids and not self.repaired_done:
                    self.repaired_done = True
                elif unid_ids and not self.cain_done:
                    self.cain_done = True
                else:
                    self.pepin_done = True
                return cmd_select_store_option(StoreOption.BACK)

            if StoreOption.EXIT in opts:
                return cmd_select_store_option(StoreOption.EXIT)

        if config.use_town_services:
            towners = {tw._tName.lower(): tw for tw in frame.townerData if tw._tx >= 0}
            # 1. Repair gear at Griswold
            if damaged_ids and p._pGold >= 30 and not self.repaired_done and "griswold" in towners:
                tw = towners["griswold"]
                if max(abs(tw._tx - p._px), abs(tw._ty - p._py)) <= 2:
                    return cmd_talk(tw._tx, tw._ty)
                return cmd_move(tw._tx, tw._ty)

            # 2. Identify gear at Cain
            if unid_ids and p._pGold >= 80 and not self.cain_done and "cain" in towners:
                tw = towners["cain"]
                if max(abs(tw._tx - p._px), abs(tw._ty - p._py)) <= 2:
                    return cmd_talk(tw._tx, tw._ty)
                return cmd_move(tw._tx, tw._ty)

            # 3. Heal & stock healing potions at Pepin
            if (hp < max_hp or (heal_pots < 5 and p._pGold >= 60)) and not self.pepin_done and "pepin" in towners:
                tw = towners["pepin"]
                if max(abs(tw._tx - p._px), abs(tw._ty - p._py)) <= 2:
                    return cmd_talk(tw._tx, tw._ty)
                return cmd_move(tw._tx, tw._ty)

        # 4. Walk into Cathedral Level 1 entrance (never WM_DIABTOWNWARP!)
        cathedral_pos = mem.down_stairs
        if cathedral_pos is None:
            for trig in frame.triggerData:
                if trig.type == TriggerType.WM_DIABNEXTLVL:
                    cathedral_pos = (int(trig.x), int(trig.y))
                    break
        if cathedral_pos is not None:
            path = mapper.astar_path(mem, (int(p._px), int(p._py)), cathedral_pos)
            if path is not None and len(path) >= 2:
                return cmd_move(path[1][0], path[1][1])
            return cmd_move(cathedral_pos[0], cathedral_pos[1])

        return cmd_move(int(p._px), max(1, int(p._py) - 3))
