"""Epsilon-Budgeting Resource Manager (Potions, Durability Swaps, Identify & Shrines)."""

from __future__ import annotations

from collections import deque

from dait.constants import (
    DUR_INDESTRUCTIBLE,
    HEALING_POTION_MISC_IDS,
    LEVELS_PER_DIFFICULTY,
    RISKY_SHRINES,
    WEAPON_ITEM_TYPES,
    EquipSlot,
    HeroClass,
    ItemMiscId,
    ItemQuality,
    ItemType,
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

    def maybe_drink_potion(self, frame: game_pb2.FrameUpdate, config: BotConfig) -> command_pb2.Command | None:
        p = self._local_player(frame)
        if p is None:
            return None
        hp = raw_to_display_hp(p._pHitPoints)
        max_hp = max(1, raw_to_display_hp(p._pMaxHP))
        mana = raw_to_display_hp(p._pMana)
        max_mana = max(1, raw_to_display_hp(p._pMaxMana))
        hp_pct = hp / float(max_hp)
        mana_pct = mana / float(max_mana)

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
        remaining_floors = max(1, LEVELS_PER_DIFFICULTY - max(1, int(frame.currlevel)) + 1)

        # Dynamic epsilon threshold: tighten threshold when potion reserve per remaining floor is tight
        effective_thresh = config.hp_drink_threshold
        if config.profile == "disciplined" and frame.currlevel > 0 and total_heals <= remaining_floors:
            effective_thresh = min(effective_thresh, 0.45)

        def emit_pot(choice: tuple[str, int]) -> command_pb2.Command:
            kind, val = choice
            return cmd_use_belt_item(val) if kind == "belt" else cmd_use_item(val)

        if hp_pct <= config.rejuv_emergency_threshold:
            if rejuvs:
                return emit_pot(rejuvs[0])
            if standard_heals:
                return emit_pot(standard_heals[0])

        if hp_pct <= effective_thresh:
            if standard_heals:
                return emit_pot(standard_heals[0])
            if rejuvs and (hp_pct <= 0.45 or config.profile == "greedy_baseline"):
                return emit_pot(rejuvs[0])

        if (
            p._pClass == HeroClass.SORCERER
            and mana_pct <= config.mana_drink_threshold
            and mana_pots
        ):
            return emit_pot(mana_pots[0])
        return None

    def maybe_maintain_equipment(
        self,
        frame: game_pb2.FrameUpdate,
        config: BotConfig,
    ) -> command_pb2.Command | None:
        if self.pending_actions:
            return self.pending_actions.popleft()

        p = self._local_player(frame)
        if p is None:
            return None
        items_by_id = {it.ID: it for it in frame.itemData}

        # Clear dangling cursor item safely before fighting
        if p.HoldItem >= 0:
            if not frame.invflag:
                return cmd_toggle_inventory()
            free_idx = next((i for i, v in enumerate(p.InvList) if v == -1), None)
            if free_idx is not None:
                return cmd_put_cursor_item(EquipSlot.INV1 + free_idx)
            return cmd_drop_cursor_item()

        # Check current primary weapon in LEFTHAND
        weapon_id = p.InvBody[EquipSlot.LEFTHAND] if len(p.InvBody) > EquipSlot.LEFTHAND else -1
        weapon = items_by_id.get(weapon_id)

        # Greedy baseline: blind-equips unidentified gear immediately (cursed trap!)
        if not config.avoid_blind_cursed_equip:
            for iid in p.InvList:
                if iid < 0 or iid not in items_by_id:
                    continue
                cand = items_by_id[iid]
                if not cand._iIdentified and cand._itype in (WEAPON_ITEM_TYPES | {ItemType.RING, ItemType.HELM}):
                    target_slot = EquipSlot.RIGHTRING if cand._itype == ItemType.RING else (
                        EquipSlot.HEAD if cand._itype == ItemType.HELM else EquipSlot.LEFTHAND
                    )
                    self._queue_equip_swap(frame, cand.ID, target_slot, p.InvList)
                    return self.pending_actions.popleft()
            return None

        # Disciplined: check if weapon needs Warrior SkillRepair or backup swap
        needs_swap = False
        if weapon is None:
            needs_swap = True
        elif weapon._iMaxDur != DUR_INDESTRUCTIBLE and weapon._iDurability != DUR_INDESTRUCTIBLE:
            dur_pct = weapon._iDurability / float(max(1, weapon._iMaxDur))
            if weapon._iDurability <= config.durability_swap_abs or dur_pct <= config.durability_swap_pct:
                # Warrior SkillRepair before swapping if max durability stays healthy (> 4)
                has_repair_skill = bool(p._pAblSpells & (1 << (SpellID.ITEM_REPAIR - 1)))
                if has_repair_skill and weapon._iMaxDur > 4 and weapon._iDurability <= 4:
                    return cmd_skill_repair(weapon.ID)
                needs_swap = True

        def _weapon_score(it: data_pb2.ItemData) -> float:
            s = (it._iMinDam + it._iMaxDam) / 2.0 + max(0, it._iPLToHit) * 0.25 + min(30, max(0, it._iDurability)) * 0.1
            if it._itype == ItemType.BOW and p._pClass == HeroClass.ROGUE:
                s += 8.0
            return s

        # Find best non-cursed identified weapon in InvList (or unidentified ONLY if current weapon is broken/missing)
        best_backup: data_pb2.ItemData | None = None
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
                if weapon is not None and weapon._iDurability > 0:
                    continue
            elif cand._iPLToHit < 0 or cand._iPLAC < 0 or cand._iPLDam < 0:
                continue
            if cand._iMinStr > p._pStrength or cand._iMinDex > p._pDexterity or cand._iMinMag > p._pMagic:
                continue
            score = _weapon_score(cand)
            if score > best_score:
                best_score = score
                best_backup = cand

        if best_backup is not None:
            cur_score = -1.0
            if weapon is not None and (weapon._iMaxDur == DUR_INDESTRUCTIBLE or weapon._iDurability > 0):
                cur_score = _weapon_score(weapon)
            if needs_swap or (best_backup._iIdentified and best_score > cur_score + 2.5):
                self._queue_equip_swap(frame, best_backup.ID, EquipSlot.LEFTHAND, p.InvList)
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

    def maybe_use_identify_scroll(
        self,
        frame: game_pb2.FrameUpdate,
        config: BotConfig,
    ) -> command_pb2.Command | None:
        p = self._local_player(frame)
        if p is None:
            return None
        items_by_id = {it.ID: it for it in frame.itemData}
        has_scroll = any(
            iid >= 0
            and iid in items_by_id
            and (items_by_id[iid]._iSpell == SpellID.IDENTIFY or "identify" in items_by_id[iid]._iName.lower())
            for iid in list(p.InvList) + list(p.SpdList)
        )
        if not has_scroll:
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

        # Disciplined: only spend Identify scrolls on Unique or high-value Magic weapons/armor/jewelry
        high_tier = [
            it
            for it in candidates
            if it._iMagical == ItemQuality.UNIQUE
            or (
                it._iMagical == ItemQuality.MAGIC
                and it._itype in (WEAPON_ITEM_TYPES | {ItemType.RING, ItemType.AMULET, ItemType.HELM, ItemType.SHIELD, ItemType.MEDIUM_ARMOR, ItemType.HEAVY_ARMOR})
                and it._iValue >= 250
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
