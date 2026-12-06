"""Epsilon-Budgeting Resource Manager (Potions, Durability Swaps, Identify & Shrines)."""

from __future__ import annotations

from collections import deque

from dait.constants import (
    DUR_INDESTRUCTIBLE,
    HEALING_POTION_MISC_IDS,
    INV_GRID_CELLS,
    LEVELS_PER_DIFFICULTY,
    RISKY_SHRINES,
    WEAPON_ITEM_TYPES,
    EquipSlot,
    HeroClass,
    ItemMiscId,
    ItemQuality,
    ItemType,
    MonsterMode,
    ObjectId,
    ShrineType,
    SpellID,
    raw_to_display_hp,
)
from dait.proto import command_pb2, data_pb2, game_pb2
from dait.sdk import (
    cmd_drop_cursor_item,
    cmd_identify_item,
    cmd_put_cursor_item,
    cmd_put_in_cursor,
    cmd_skill_repair,
    cmd_toggle_inventory,
    cmd_use_belt_item,
    cmd_use_item,
)
from examples.ironman_bot.config import BotConfig


class EpsilonResourceManager:
    """Manages finite potion budgets, weapon durability rotation, and epistemic risk."""

    def __init__(self) -> None:
        self.pending_actions: deque[command_pb2.Command] = deque()
        self.dropped_item_ids: set[int] = set()
        self._budget_floor_key: tuple[int, int] | None = None
        self._floor_start_pots: int = 0
        self._last_total_heals: int = 0
        self._floor_pots_burned: int = 0

    def _local_player(self, frame: game_pb2.FrameUpdate):
        for p in frame.playerData:
            if p.pnum == frame.player:
                return p
        return None

    def count_healing_potions(self, frame: game_pb2.FrameUpdate) -> int:
        p = self._local_player(frame)
        if p is None:
            return 0
        items_by_id = {it.ID: it for it in frame.itemData}
        count = 0
        for iid in list(p.SpdList) + list(p.InvList):
            if iid >= 0 and iid in items_by_id and items_by_id[iid]._iMiscId in HEALING_POTION_MISC_IDS:
                count += 1
        return count

    def maybe_drink_potion(
        self,
        frame: game_pb2.FrameUpdate,
        config: BotConfig,
        *,
        items_by_id: dict[int, data_pb2.ItemData] | None = None,
        active_monsters: list | None = None,
    ) -> command_pb2.Command | None:
        p = self._local_player(frame)
        if p is None:
            return None
        hp = raw_to_display_hp(p._pHitPoints)
        max_hp = max(1, raw_to_display_hp(p._pMaxHP))
        mana = raw_to_display_hp(p._pMana)
        max_mana = max(1, raw_to_display_hp(p._pMaxMana))
        hp_pct = hp / float(max_hp)
        mana_pct = mana / float(max_mana)

        if items_by_id is None:
            items_by_id = {it.ID: it for it in frame.itemData}
        standard_heals: list[tuple[str, int]] = []
        rejuvs: list[tuple[str, int]] = []
        mana_pots: list[tuple[str, int]] = []

        for slot, iid in enumerate(p.SpdList):
            if iid < 0 or iid not in items_by_id:
                continue
            mid = items_by_id[iid]._iMiscId
            if mid in {ItemMiscId.IMISC_HEAL, ItemMiscId.IMISC_FULLHEAL}:
                standard_heals.append(("belt", slot))
            elif mid in {ItemMiscId.IMISC_REJUV, ItemMiscId.IMISC_FULLREJUV}:
                rejuvs.append(("belt", slot))
            elif mid in {ItemMiscId.IMISC_MANA, ItemMiscId.IMISC_FULLMANA}:
                mana_pots.append(("belt", slot))

        for iid in p.InvList:
            if iid < 0 or iid not in items_by_id:
                continue
            mid = items_by_id[iid]._iMiscId
            if mid in {ItemMiscId.IMISC_HEAL, ItemMiscId.IMISC_FULLHEAL}:
                standard_heals.append(("inv", iid))
            elif mid in {ItemMiscId.IMISC_REJUV, ItemMiscId.IMISC_FULLREJUV}:
                rejuvs.append(("inv", iid))
            elif mid in {ItemMiscId.IMISC_MANA, ItemMiscId.IMISC_FULLMANA}:
                mana_pots.append(("inv", iid))

        total_heals = len(standard_heals) + len(rejuvs)
        floor_key = (int(frame.gnDifficulty), int(frame.currlevel))
        if self._budget_floor_key != floor_key:
            self._budget_floor_key = floor_key
            self._floor_start_pots = total_heals
            self._last_total_heals = total_heals
            self._floor_pots_burned = 0
        else:
            if total_heals < self._last_total_heals:
                self._floor_pots_burned += self._last_total_heals - total_heals
            self._last_total_heals = total_heals

        if active_monsters is None:
            active_monsters = [m for m in frame.monsterData if m.mode != MonsterMode.DEATH]
        visible_enemies = len(active_monsters)
        adj_enemies = sum(
            1
            for m in active_monsters
            if max(abs(int(m.x) - int(p._px)), abs(int(m.y) - int(p._py))) <= 2
        )

        # Combat-aware dynamic epsilon threshold + sustainable floor budget gate + Boss mode
        is_boss_fight = (frame.currlevel == 16) or any(m.unique for m in active_monsters)
        effective_thresh = config.hp_drink_threshold
        rejuv_thresh = max(config.rejuv_emergency_threshold, 0.36) if (is_boss_fight and visible_enemies > 0) else config.rejuv_emergency_threshold
        over_floor_budget = False
        if frame.currlevel > 0:
            remaining_floors = max(1, LEVELS_PER_DIFFICULTY - max(1, int(frame.currlevel)) + 1)
            sustainable_budget = max(1.0, (max(1, self._floor_start_pots) / float(remaining_floors)) * 1.5)
            over_floor_budget = (self._floor_pots_burned + 1) > sustainable_budget
            if visible_enemies == 0:
                effective_thresh = 0.25
            elif adj_enemies <= 1:
                effective_thresh = 0.32 if total_heals <= remaining_floors else 0.36
            else:
                effective_thresh = min(effective_thresh, 0.45 if total_heals <= remaining_floors else 0.48)
            if is_boss_fight and visible_enemies > 0:
                effective_thresh = max(effective_thresh, 0.48)

        divine_visible = (
            visible_enemies == 0
            and any(obj.selectable and obj.shrineType == ShrineType.DIVINE for obj in frame.objectData)
        )

        def emit_pot(choice: tuple[str, int]) -> command_pb2.Command:
            kind, val = choice
            return cmd_use_belt_item(val) if kind == "belt" else cmd_use_item(val)

        inv_heals = [c for c in standard_heals if c[0] == "inv"]
        chosen_heal = inv_heals[0] if (inv_heals and hp_pct > 0.28) else (standard_heals[0] if standard_heals else None)

        if hp_pct <= rejuv_thresh:
            if rejuvs:
                return emit_pot(rejuvs[0])
            if standard_heals:
                return emit_pot(standard_heals[0])

        if hp_pct <= effective_thresh and not divine_visible:
            if not over_floor_budget or hp_pct <= 0.26:
                if chosen_heal is not None:
                    return emit_pot(chosen_heal)
                if rejuvs and hp_pct <= 0.45:
                    return emit_pot(rejuvs[0])

        if p._pClass == HeroClass.SORCERER:
            if visible_enemies > 0 and mana < 6:
                if mana_pots:
                    return emit_pot(mana_pots[0])
                if rejuvs and hp_pct <= 0.75 and (not over_floor_budget or hp_pct <= 0.40):
                    return emit_pot(rejuvs[0])
            if (mana_pct <= config.mana_drink_threshold or (visible_enemies > 0 and mana <= 12 and mana_pct <= 0.30)) and mana_pots:
                return emit_pot(mana_pots[0])
        return None

    def maybe_maintain_equipment(
        self,
        frame: game_pb2.FrameUpdate,
        config: BotConfig,
        *,
        in_combat: bool = False,
        items_by_id: dict[int, data_pb2.ItemData] | None = None,
    ) -> command_pb2.Command | None:
        if self.pending_actions:
            return self.pending_actions.popleft()

        p = self._local_player(frame)
        if p is None:
            return None
        if items_by_id is None:
            items_by_id = {it.ID: it for it in frame.itemData}

        # Clear dangling cursor item safely before fighting
        if p.HoldItem >= 0:
            if not frame.invflag:
                return cmd_toggle_inventory()
            free_idx = next((i for i, v in enumerate(p.InvList) if v == -1), None)
            if free_idx is not None:
                return cmd_put_cursor_item(EquipSlot.INV1 + free_idx)
            return cmd_drop_cursor_item()

        def _is_cursed(it: data_pb2.ItemData) -> bool:
            return it._iIdentified and (it._iPLToHit < 0 or it._iPLAC < 0 or it._iPLDam < 0)

        def _meets_reqs(it: data_pb2.ItemData) -> bool:
            return it._iMinStr <= p._pStrength and it._iMinDex <= p._pDexterity and it._iMinMag <= p._pMagic

        # 1. Multi-slot Warrior SkillRepair (lazy threshold to preserve max_dur across 48 floors)
        has_repair_skill = bool(p._pAblSpells & (1 << (SpellID.ITEM_REPAIR - 1)))
        if has_repair_skill:
            repair_slots = (EquipSlot.LEFTHAND, EquipSlot.RIGHTHAND, EquipSlot.BODY, EquipSlot.HEAD)
            out_combat_dur_thresh = 5 if frame.currlevel == 16 else 4
            emergency_repair: tuple[int, int] | None = None
            proactive_repair: tuple[float, int, int] | None = None
            for slot in repair_slots:
                if slot >= len(p.InvBody) or p.InvBody[slot] < 0:
                    continue
                eq = items_by_id.get(p.InvBody[slot])
                if eq is None or eq._iMaxDur == DUR_INDESTRUCTIBLE or eq._iDurability == DUR_INDESTRUCTIBLE:
                    continue
                if eq._iMaxDur <= 2 or eq._iDurability <= 0:
                    continue
                dur = int(eq._iDurability)
                pct = dur / float(max(1, eq._iMaxDur))
                if dur <= 3:
                    if emergency_repair is None or dur < emergency_repair[0]:
                        emergency_repair = (dur, eq.ID)
                elif not in_combat and (dur <= out_combat_dur_thresh or pct <= config.proactive_repair_pct):
                    key = (pct, dur, eq.ID)
                    if proactive_repair is None or key < proactive_repair:
                        proactive_repair = key
            if emergency_repair is not None:
                return cmd_skill_repair(emergency_repair[1])
            if proactive_repair is not None:
                return cmd_skill_repair(proactive_repair[2])

        # 2. Primary weapon maintenance & AC/damage/durability-aware swap
        weapon_id = p.InvBody[EquipSlot.LEFTHAND] if len(p.InvBody) > EquipSlot.LEFTHAND else -1
        weapon = items_by_id.get(weapon_id)
        weapon_broken = weapon is None or (
            weapon._iMaxDur != DUR_INDESTRUCTIBLE
            and weapon._iDurability != DUR_INDESTRUCTIBLE
            and weapon._iDurability <= 0
        )

        needs_swap = False
        if weapon_broken:
            needs_swap = True
        elif weapon is not None and weapon._iMaxDur != DUR_INDESTRUCTIBLE and weapon._iDurability != DUR_INDESTRUCTIBLE:
            dur_pct = weapon._iDurability / float(max(1, weapon._iMaxDur))
            if in_combat:
                needs_swap = weapon._iDurability <= 1
            else:
                needs_swap = weapon._iDurability <= config.durability_swap_abs or dur_pct <= config.durability_swap_pct

        def _is_healthy_dur(it: data_pb2.ItemData) -> bool:
            if it._iMaxDur == DUR_INDESTRUCTIBLE or it._iDurability == DUR_INDESTRUCTIBLE:
                return True
            if it._iMaxDur <= 0:
                return it._iDurability > 0
            return (
                it._iDurability > config.durability_swap_abs
                and (it._iDurability / float(it._iMaxDur)) > config.durability_swap_pct
            )

        def _weapon_score(it: data_pb2.ItemData) -> float:
            s = (
                (it._iMinDam + it._iMaxDam) / 2.0
                + max(0, it._iPLToHit) * 0.25
                + max(0, it._iPLAC) * 0.6
                + min(30, max(0, it._iDurability)) * 0.1
            )
            if it._itype == ItemType.BOW and p._pClass == HeroClass.ROGUE:
                s += 8.0
            return s

        best_backup: data_pb2.ItemData | None = None
        best_rank: tuple[int, float] = (-1, -1e9)
        best_score = -1e9
        for iid in p.InvList:
            if iid < 0 or iid not in items_by_id:
                continue
            cand = items_by_id[iid]
            if cand._itype not in WEAPON_ITEM_TYPES:
                continue
            if cand._iMaxDur != DUR_INDESTRUCTIBLE and cand._iDurability <= 1:
                continue
            if not cand._iIdentified:
                if config.avoid_blind_cursed_equip or not weapon_broken:
                    continue
            elif _is_cursed(cand):
                continue
            if not _meets_reqs(cand):
                continue
            score = _weapon_score(cand)
            healthy = 1 if _is_healthy_dur(cand) else 0
            rank = (healthy, score)
            if rank > best_rank:
                best_rank = rank
                best_score = score
                best_backup = cand

        if best_backup is not None:
            cur_score = -1.0 if weapon_broken or weapon is None else _weapon_score(weapon)
            cand_healthy = _is_healthy_dur(best_backup)
            swap_improves_dur = (
                weapon_broken
                or weapon is None
                or cand_healthy
                or best_backup._iDurability > weapon._iDurability + 2
            )
            if (needs_swap and swap_improves_dur) or (
                not in_combat
                and not needs_swap
                and best_backup._iIdentified
                and cand_healthy
                and best_score > cur_score + 2.5
            ):
                self._queue_equip_swap(frame, best_backup.ID, EquipSlot.LEFTHAND, p.InvList)
                return self.pending_actions.popleft()

        if in_combat:
            return None

        # 3. Defensive gear upgrades & pre-break swap preservation (Shield / Armor / Helm / Amulet / Rings)
        def _armor_score(it: data_pb2.ItemData) -> float:
            return (
                it._iAC
                + max(0, it._iPLAC)
                + max(0, it._iPLToHit) * 0.2
                + min(25, max(0, it._iDurability)) * 0.08
            )

        is_two_handed = weapon is not None and weapon._itype in {ItemType.BOW, ItemType.STAFF}
        best_def_upgrade: tuple[tuple[int, float], int, int] | None = None
        for iid in p.InvList:
            if iid < 0 or iid not in items_by_id:
                continue
            cand = items_by_id[iid]
            if not cand._iIdentified or _is_cursed(cand) or not _meets_reqs(cand):
                continue
            target_slots: tuple[int, ...]
            has_dur = True
            if cand._itype == ItemType.SHIELD:
                if is_two_handed:
                    continue
                target_slots = (EquipSlot.RIGHTHAND,)
            elif cand._itype in {ItemType.LIGHT_ARMOR, ItemType.MEDIUM_ARMOR, ItemType.HEAVY_ARMOR}:
                target_slots = (EquipSlot.BODY,)
            elif cand._itype == ItemType.HELM:
                target_slots = (EquipSlot.HEAD,)
            elif cand._itype == ItemType.AMULET:
                target_slots = (EquipSlot.AMULET,)
                has_dur = False
            elif cand._itype == ItemType.RING:
                target_slots = (EquipSlot.LEFTRING, EquipSlot.RIGHTRING)
                has_dur = False
            else:
                continue

            if has_dur and cand._iMaxDur != DUR_INDESTRUCTIBLE and cand._iMaxDur > 0 and cand._iDurability <= 2:
                continue

            cand_score = _armor_score(cand)
            chosen_slot = None
            chosen_cur_score = 1e9
            chosen_cur_low_dur = False
            for ts in target_slots:
                if ts >= len(p.InvBody):
                    continue
                cur_id = p.InvBody[ts]
                cur_it = items_by_id.get(cur_id)
                if cur_it is None:
                    chosen_slot = ts
                    chosen_cur_score = -1.0
                    chosen_cur_low_dur = True
                    break
                cur_broken = (
                    has_dur
                    and cur_it._iMaxDur != DUR_INDESTRUCTIBLE
                    and cur_it._iMaxDur > 0
                    and cur_it._iDurability <= 0
                )
                cur_low_dur = (
                    has_dur
                    and not has_repair_skill
                    and cur_it._iMaxDur != DUR_INDESTRUCTIBLE
                    and cur_it._iMaxDur > 0
                    and (
                        cur_it._iDurability <= 3
                        or (cur_it._iDurability / float(cur_it._iMaxDur)) <= 0.15
                    )
                    and (
                        cand._iMaxDur == DUR_INDESTRUCTIBLE
                        or cand._iDurability > cur_it._iDurability + 2
                    )
                )
                cs = -1.0 if cur_broken else _armor_score(cur_it)
                if cur_low_dur and not chosen_cur_low_dur:
                    chosen_cur_score = cs
                    chosen_slot = ts
                    chosen_cur_low_dur = True
                elif cur_low_dur == chosen_cur_low_dur and cs < chosen_cur_score:
                    chosen_cur_score = cs
                    chosen_slot = ts
            if chosen_slot is not None and (
                chosen_cur_score < 0 or chosen_cur_low_dur or cand_score >= chosen_cur_score + 2.0
            ):
                priority = (1 if chosen_cur_low_dur else 0, cand_score - chosen_cur_score)
                if best_def_upgrade is None or priority > best_def_upgrade[0]:
                    best_def_upgrade = (priority, cand.ID, chosen_slot)

        if best_def_upgrade is not None:
            self._queue_equip_swap(frame, best_def_upgrade[1], best_def_upgrade[2], p.InvList)
            return self.pending_actions.popleft()

        # 4. Purge confirmed cursed gear and strictly dominated excess weapons
        occupied = sum(1 for cell in p.InvGrid if cell != 0)
        free_inv_slots = sum(1 for v in p.InvList if v == -1)
        if occupied / float(INV_GRID_CELLS) >= 0.65 or free_inv_slots < 8:
            for iid in p.InvList:
                if iid >= 0 and iid in items_by_id and _is_cursed(items_by_id[iid]):
                    self._queue_drop_inv_item(frame, iid)
                    return self.pending_actions.popleft()

        inv_weapons = [
            items_by_id[iid]
            for iid in p.InvList
            if iid >= 0
            and iid in items_by_id
            and items_by_id[iid]._itype in WEAPON_ITEM_TYPES
            and items_by_id[iid]._iIdentified
        ]
        if len(inv_weapons) > 2:
            inv_weapons.sort(key=lambda it: (1 if _is_healthy_dur(it) else 0, _weapon_score(it)), reverse=True)
            anchor = inv_weapons[1]
            anchor_score = _weapon_score(anchor)
            anchor_dur = 999 if anchor._iMaxDur == DUR_INDESTRUCTIBLE else int(anchor._iDurability)
            for spare in inv_weapons[2:]:
                spare_dur = 999 if spare._iMaxDur == DUR_INDESTRUCTIBLE else int(spare._iDurability)
                if _weapon_score(spare) < anchor_score and spare_dur <= anchor_dur:
                    self._queue_drop_inv_item(frame, spare.ID)
                    return self.pending_actions.popleft()

        return None

    def _queue_equip_swap(
        self,
        frame: game_pb2.FrameUpdate,
        item_id: int,
        target_slot: int,
        inv_list,
    ) -> None:
        if not frame.invflag:
            self.pending_actions.append(cmd_toggle_inventory())
        self.pending_actions.append(cmd_put_in_cursor(item_id))
        self.pending_actions.append(cmd_put_cursor_item(target_slot))
        free_slot = next((i for i, v in enumerate(inv_list) if v == -1 or v == item_id), None)
        if free_slot is not None:
            self.pending_actions.append(cmd_put_cursor_item(EquipSlot.INV1 + free_slot))
        self.pending_actions.append(cmd_toggle_inventory())

    def _queue_drop_inv_item(
        self,
        frame: game_pb2.FrameUpdate,
        item_id: int,
    ) -> None:
        self.dropped_item_ids.add(item_id)
        if not frame.invflag:
            self.pending_actions.append(cmd_toggle_inventory())
        self.pending_actions.append(cmd_put_in_cursor(item_id))
        self.pending_actions.append(cmd_drop_cursor_item())
        self.pending_actions.append(cmd_toggle_inventory())

    def maybe_use_identify_scroll(
        self,
        frame: game_pb2.FrameUpdate,
        config: BotConfig,
        *,
        items_by_id: dict[int, data_pb2.ItemData] | None = None,
    ) -> command_pb2.Command | None:
        p = self._local_player(frame)
        if p is None:
            return None
        if items_by_id is None:
            items_by_id = {it.ID: it for it in frame.itemData}
        scroll_count = sum(
            1
            for iid in list(p.InvList) + list(p.SpdList)
            if iid >= 0
            and iid in items_by_id
            and (items_by_id[iid]._iSpell == SpellID.IDENTIFY or "identify" in items_by_id[iid]._iName.lower())
        )
        if scroll_count <= 0:
            return None

        candidates: list[data_pb2.ItemData] = []
        for iid in list(p.InvList) + list(p.InvBody):
            if iid < 0 or iid not in items_by_id:
                continue
            it = items_by_id[iid]
            if not it._iIdentified and it._itype != ItemType.MISC:
                candidates.append(it)

        if not candidates:
            return None

        if not config.gate_identify_scrolls:
            return cmd_identify_item(candidates[0].ID)

        weapon_id = p.InvBody[EquipSlot.LEFTHAND] if len(p.InvBody) > EquipSlot.LEFTHAND else -1
        weapon = items_by_id.get(weapon_id)
        weapon_actually_broken = weapon is None or (
            weapon._iMaxDur != DUR_INDESTRUCTIBLE and weapon._iDurability <= 0
        )
        has_id_backup = any(
            iid >= 0
            and iid in items_by_id
            and items_by_id[iid]._iIdentified
            and items_by_id[iid]._itype in WEAPON_ITEM_TYPES
            and not (
                items_by_id[iid]._iPLToHit < 0
                or items_by_id[iid]._iPLAC < 0
                or items_by_id[iid]._iPLDam < 0
            )
            and (items_by_id[iid]._iMaxDur == DUR_INDESTRUCTIBLE or items_by_id[iid]._iDurability > 1)
            for iid in p.InvList
        )
        emergency_weapon_need = weapon_actually_broken and not has_id_backup
        if scroll_count <= 1 and not emergency_weapon_need:
            return None

        # Disciplined: save Identify scrolls for Unique drops or high-tier (>= identify_min_value) Magic items
        high_tier = [
            it
            for it in candidates
            if it._iMagical == ItemQuality.UNIQUE
            or (
                it._iMagical == ItemQuality.MAGIC
                and it._itype
                in (
                    WEAPON_ITEM_TYPES
                    | {
                        ItemType.RING,
                        ItemType.AMULET,
                        ItemType.HELM,
                        ItemType.SHIELD,
                        ItemType.MEDIUM_ARMOR,
                        ItemType.HEAVY_ARMOR,
                    }
                )
                and it._iValue >= config.identify_min_value
            )
        ]
        if high_tier:
            high_tier.sort(key=lambda it: (it._iMagical, it._iValue), reverse=True)
            return cmd_identify_item(high_tier[0].ID)
        return None

    def should_use_shrine(
        self,
        shrine_otype: int,
        shrine_type: int,
        frame: game_pb2.FrameUpdate,
        config: BotConfig,
    ) -> bool:
        if not config.avoid_risky_shrines:
            return True
        if shrine_type == ShrineType.TOWN or shrine_type in RISKY_SHRINES:
            return False
        if shrine_otype in {ObjectId.OBJ_GOATSHRINE, ObjectId.OBJ_CAULDRON}:
            p = self._local_player(frame)
            if p is None:
                return False
            hp_pct = raw_to_display_hp(p._pHitPoints) / float(max(1, raw_to_display_hp(p._pMaxHP)))
            return hp_pct < 0.30 and self.count_healing_potions(frame) == 0
        return True
