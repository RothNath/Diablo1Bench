"""Epsilon-Budgeting Resource Manager (Potions, Durability Swaps, Identify & Shrines)."""

from __future__ import annotations

from collections import deque

from dait.constants import (
    DUR_INDESTRUCTIBLE,
    ELIXIR_MISC_IDS,
    FORBIDDEN_DESCENT_SPELLS,
    HEALING_POTION_MISC_IDS,
    INV_GRID_CELLS,
    INV_GRID_COLS,
    INV_GRID_ROWS,
    LEVELS_PER_DIFFICULTY,
    RISKY_SHRINES,
    SCROLL_MISC_IDS,
    WEAPON_ITEM_TYPES,
    CursorId,
    EquipSlot,
    HeroClass,
    ItemMiscId,
    ItemQuality,
    ItemType,
    MonsterMode,
    ObjectId,
    PlayerMode,
    ShrineType,
    SpellID,
    SpellType,
    raw_to_display_hp,
)
from dait.proto import command_pb2, data_pb2, game_pb2
from dait.sdk import (
    cmd_cast_xy,
    cmd_clear_cursor,
    cmd_drop_cursor_item,
    cmd_identify_item,
    cmd_put_cursor_item,
    cmd_put_in_cursor,
    cmd_set_spell,
    cmd_skill_repair,
    cmd_toggle_inventory,
    cmd_use_belt_item,
    cmd_use_item,
)
from examples.ironman_bot.config import BotConfig

UNDEAD_MONSTER_SUBSTRS: tuple[str, ...] = (
    "skeleton",
    "zombie",
    "ghoul",
    "rotting carcass",
    "black death",
    "corpse",
    "burning dead",
    "horror",
    "lich",
    "knight",
    "lord",
)

ANIMAL_MONSTER_SUBSTRS: tuple[str, ...] = (
    "scavenger",
    "plague eater",
    "shadow beast",
    "bone gasper",
    "spitter",
    "acid",
    "viper",
    "wing",
    "bat",
    "gargoyle",
)

_WIDE_TWO_HAND_KEYWORDS: tuple[str, ...] = (
    "maul",
    "two-handed",
    "great sword",
    "claymore",
    "bastard",
    "flail",
    "war hammer",
)


def item_grid_size(it: data_pb2.ItemData | None) -> tuple[int, int]:
    """Return authentic Diablo 1 `(width, height)` cells in the 10x4 inventory grid."""
    if it is None:
        return (1, 1)
    if it._itype in {ItemType.RING, ItemType.AMULET, ItemType.GOLD}:
        return (1, 1)
    if it._itype == ItemType.MISC:
        if it._iMiscId == ItemMiscId.IMISC_BOOK:
            return (2, 2)
        return (1, 1)
    if it._itype == ItemType.HELM:
        return (2, 2)
    if it._itype == ItemType.SHIELD:
        lname = (it._iName or "").strip().lower()
        if "buckler" in lname or "small shield" in lname:
            return (2, 2)
        return (2, 3)
    if it._itype in {
        ItemType.LIGHT_ARMOR,
        ItemType.MEDIUM_ARMOR,
        ItemType.HEAVY_ARMOR,
        ItemType.BOW,
        ItemType.AXE,
        ItemType.STAFF,
    }:
        return (2, 3)
    if it._itype in {ItemType.SWORD, ItemType.MACE}:
        lname = (it._iName or "").strip().lower()
        if any(kw in lname for kw in _WIDE_TWO_HAND_KEYWORDS):
            return (2, 3)
        return (1, 3)
    return (1, 1)


def find_free_grid_rect(
    inv_grid,
    width: int,
    height: int,
    *,
    ignore_id: int | None = None,
) -> int | None:
    """Return top-left cell index `row * 10 + col` fitting a `width x height` item."""
    if len(inv_grid) < INV_GRID_CELLS:
        return None
    dx_mode = any(int(v) < 0 for v in inv_grid)
    w = max(1, min(INV_GRID_COLS, int(width)))
    h = max(1, min(INV_GRID_ROWS, int(height)))

    def _cell_free(val: int) -> bool:
        if ignore_id is not None and val == ignore_id:
            return True
        return val < 0 if dx_mode else val == 0

    for row in range(INV_GRID_ROWS - h + 1):
        for col in range(INV_GRID_COLS - w + 1):
            ok = True
            for dr in range(h):
                base = (row + dr) * INV_GRID_COLS + col
                for dc in range(w):
                    if not _cell_free(int(inv_grid[base + dc])):
                        ok = False
                        break
                if not ok:
                    break
            if ok:
                return row * INV_GRID_COLS + col
    return None


class EpsilonResourceManager:
    """Manages finite potion budgets, weapon durability rotation, and epistemic risk."""

    def __init__(self) -> None:
        self.pending_actions: deque[command_pb2.Command] = deque()
        self.dropped_item_ids: set[int] = set()
        self._budget_floor_key: tuple[int, int] | None = None
        self._floor_start_pots: int = 0
        self._last_total_heals: int = 0
        self._floor_pots_burned: int = 0
        self._active_repair_item_id: int | None = None
        self._active_identify_item_id: int | None = None
        self._hold_clear_attempts: int = 0
        self._last_hold_id: int = -1
        self._pot_cooldown: int = 0
        self._repair_cast_cooldown: int = 0
        self._heal_cast_cooldown: int = 0
        self._seen_mob_floor: tuple[int, int] | None = None
        self._seen_mob_indices: set[int] = set()
        self._floor_undead_seen: int = 0
        self._floor_animal_seen: int = 0
        self._floor_other_seen: int = 0

    def _local_player(self, frame: game_pb2.FrameUpdate):
        for p in frame.playerData:
            if p.pnum == frame.player:
                return p
        return None

    def observe_monsters(self, frame: game_pb2.FrameUpdate, active_monsters: list) -> None:
        """Record monster classes observed per floor to adapt Mace vs Sword damage multipliers."""
        floor_key = (int(frame.gnDifficulty), int(frame.currlevel))
        if self._seen_mob_floor != floor_key:
            self._seen_mob_floor = floor_key
            self._seen_mob_indices.clear()
            self._floor_undead_seen = 0
            self._floor_animal_seen = 0
            self._floor_other_seen = 0
        for m in active_monsters:
            idx = int(m.index)
            if idx in self._seen_mob_indices:
                continue
            self._seen_mob_indices.add(idx)
            lname = (m.name or "").lower()
            if any(sub in lname for sub in UNDEAD_MONSTER_SUBSTRS):
                self._floor_undead_seen += 1
            elif any(sub in lname for sub in ANIMAL_MONSTER_SUBSTRS):
                self._floor_animal_seen += 1
            else:
                self._floor_other_seen += 1

    def _weapon_class_multiplier(self, itype: int, currlevel: int) -> float:
        """Diablo 1 damage modifier: Maces deal +50% to Undead (-50% Animals); Swords reverse."""
        if itype not in {ItemType.MACE, ItemType.SWORD}:
            return 1.0
        total = self._floor_undead_seen + self._floor_animal_seen + self._floor_other_seen
        if total >= 4:
            u_frac = self._floor_undead_seen / float(total)
            a_frac = self._floor_animal_seen / float(total)
            o_frac = self._floor_other_seen / float(total)
            if itype == ItemType.MACE:
                return max(0.65, min(1.45, u_frac * 1.45 + a_frac * 0.55 + o_frac * 1.0))
            return max(0.65, min(1.45, u_frac * 0.55 + a_frac * 1.45 + o_frac * 1.0))
        # Default priors by Diablo 1 act depth: Cathedral L1-4 is overwhelmingly Undead + Demon
        if 0 <= currlevel <= 4:
            return 1.35 if itype == ItemType.MACE else 0.70
        return 1.0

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
        self._pot_cooldown = max(0, self._pot_cooldown - 1)
        p = self._local_player(frame)
        if p is None:
            return None
        hp = raw_to_display_hp(p._pHitPoints)
        max_hp = max(1, raw_to_display_hp(p._pMaxHP))
        mana = raw_to_display_hp(p._pMana)
        max_mana = max(1, raw_to_display_hp(p._pMaxMana))
        hp_pct = hp / float(max_hp)
        mana_pct = mana / float(max_mana)

        if self._pot_cooldown > 0 and hp_pct > 0.25:
            return None

        if items_by_id is None:
            items_by_id = {it.ID: it for it in frame.itemData}
        small_heals: list[tuple[str, int]] = []
        full_heals: list[tuple[str, int]] = []
        rejuvs: list[tuple[str, int]] = []
        mana_pots: list[tuple[str, int]] = []

        for slot, iid in enumerate(p.SpdList):
            if iid < 0 or iid not in items_by_id:
                continue
            mid = items_by_id[iid]._iMiscId
            if mid == ItemMiscId.IMISC_HEAL:
                small_heals.append(("belt", slot))
            elif mid == ItemMiscId.IMISC_FULLHEAL:
                full_heals.append(("belt", slot))
            elif mid in {ItemMiscId.IMISC_REJUV, ItemMiscId.IMISC_FULLREJUV}:
                rejuvs.append(("belt", slot))
            elif mid in {ItemMiscId.IMISC_MANA, ItemMiscId.IMISC_FULLMANA}:
                mana_pots.append(("belt", slot))

        for iid in p.InvList:
            if iid < 0 or iid not in items_by_id:
                continue
            mid = items_by_id[iid]._iMiscId
            if mid == ItemMiscId.IMISC_HEAL:
                small_heals.append(("inv", iid))
            elif mid == ItemMiscId.IMISC_FULLHEAL:
                full_heals.append(("inv", iid))
            elif mid in {ItemMiscId.IMISC_REJUV, ItemMiscId.IMISC_FULLREJUV}:
                rejuvs.append(("inv", iid))
            elif mid in {ItemMiscId.IMISC_MANA, ItemMiscId.IMISC_FULLMANA}:
                mana_pots.append(("inv", iid))

        standard_heals = small_heals + full_heals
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

        # Combat-aware dynamic epsilon threshold + burst surround override + Boss mode
        is_boss_fight = (frame.currlevel == 16) or any(m.unique for m in active_monsters)
        effective_thresh = config.hp_drink_threshold
        rejuv_thresh = (
            max(config.rejuv_emergency_threshold, 0.36)
            if (is_boss_fight and visible_enemies > 0)
            else config.rejuv_emergency_threshold
        )
        burst_danger = adj_enemies >= 3 or (p._pmode == PlayerMode.PM_GOTHIT and adj_enemies >= 2)
        over_floor_budget = False
        budget_bypass_floor = 0.26
        if frame.currlevel > 0:
            remaining_floors = max(1, LEVELS_PER_DIFFICULTY - max(1, int(frame.currlevel)) + 1)
            sustainable_budget = max(1.0, (max(1, self._floor_start_pots) / float(remaining_floors)) * 1.5)
            over_floor_budget = (self._floor_pots_burned + 1) > sustainable_budget
            if visible_enemies == 0:
                effective_thresh = 0.22
            elif adj_enemies <= 1:
                effective_thresh = 0.30 if total_heals <= remaining_floors else 0.34
            else:
                effective_thresh = min(effective_thresh, 0.38 if total_heals <= remaining_floors else 0.42)
            if burst_danger:
                effective_thresh = max(effective_thresh, 0.48)
                budget_bypass_floor = 0.36
            if is_boss_fight and visible_enemies > 0:
                effective_thresh = max(effective_thresh, 0.48)
                budget_bypass_floor = 0.36

        divine_visible = (
            visible_enemies == 0
            and any(obj.selectable and obj.shrineType == ShrineType.DIVINE for obj in frame.objectData)
        )

        def emit_pot(choice: tuple[str, int], *, set_heal_cd: bool = True) -> command_pb2.Command:
            if set_heal_cd:
                self._pot_cooldown = config.potion_drink_cooldown_ticks
            kind, val = choice
            return cmd_use_belt_item(val) if kind == "belt" else cmd_use_item(val)

        # Prefer belt potions in active combat, inventory potions out of combat to preserve belt stock
        def _pick_preferred(choices: list[tuple[str, int]]) -> tuple[str, int] | None:
            if not choices:
                return None
            prefer_kind = "belt" if adj_enemies >= 1 else "inv"
            pref = [c for c in choices if c[0] == prefer_kind]
            return pref[0] if pref else choices[0]

        # Save Full Healing potions for emergencies when regular small potions are still available
        if hp_pct > 0.28 and small_heals:
            chosen_heal = _pick_preferred(small_heals)
        else:
            chosen_heal = _pick_preferred(small_heals) or _pick_preferred(full_heals)

        if hp_pct <= rejuv_thresh:
            pick_rejuv = _pick_preferred(rejuvs)
            if pick_rejuv is not None:
                return emit_pot(pick_rejuv)
            pick_full = _pick_preferred(full_heals)
            if pick_full is not None:
                return emit_pot(pick_full)
            pick_std = _pick_preferred(standard_heals)
            if pick_std is not None:
                return emit_pot(pick_std)

        if hp_pct <= effective_thresh and not divine_visible:
            if not over_floor_budget or hp_pct <= budget_bypass_floor:
                if chosen_heal is not None:
                    return emit_pot(chosen_heal)
                if full_heals and hp_pct <= 0.34:
                    pick_full = _pick_preferred(full_heals)
                    if pick_full is not None:
                        return emit_pot(pick_full)
                if rejuvs and hp_pct <= 0.40:
                    pick_rejuv = _pick_preferred(rejuvs)
                    if pick_rejuv is not None:
                        return emit_pot(pick_rejuv)

        if p._pClass == HeroClass.SORCERER:
            if visible_enemies > 0 and mana < 6:
                if mana_pots:
                    return emit_pot(mana_pots[0], set_heal_cd=False)
                if rejuvs and hp_pct <= 0.75 and (not over_floor_budget or hp_pct <= 0.40):
                    return emit_pot(rejuvs[0])
            if (mana_pct <= config.mana_drink_threshold or (visible_enemies > 0 and mana <= 12 and mana_pct <= 0.30)) and mana_pots:
                return emit_pot(mana_pots[0], set_heal_cd=False)
        elif (
            visible_enemies == 0
            and hp_pct < 0.68
            and mana < 12
            and bool(int(p._pMemSpells) & (1 << (SpellID.HEALING - 1)))
            and mana_pots
            and not divine_visible
        ):
            return emit_pot(mana_pots[0], set_heal_cd=False)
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

        self._repair_cast_cooldown = max(0, self._repair_cast_cooldown - 1)
        self._heal_cast_cooldown = max(0, self._heal_cast_cooldown - 1)
        p = self._local_player(frame)
        if p is None:
            return None
        if items_by_id is None:
            items_by_id = {it.ID: it for it in frame.itemData}

        # Out of combat: consume Elixirs, read safe Spell Books, cast learned Healing spell or Scroll of Healing
        if not in_combat and p.HoldItem < 0:
            for slot, iid in enumerate(p.SpdList):
                if iid >= 0 and iid in items_by_id and items_by_id[iid]._iMiscId in ELIXIR_MISC_IDS:
                    return cmd_use_belt_item(slot)
            for iid in p.InvList:
                if iid >= 0 and iid in items_by_id and items_by_id[iid]._iMiscId in ELIXIR_MISC_IDS:
                    return cmd_use_item(iid)

            for iid in p.InvList:
                if iid >= 0 and iid in items_by_id:
                    it = items_by_id[iid]
                    if (
                        it._iMiscId == ItemMiscId.IMISC_BOOK
                        and int(it._iSpell) not in FORBIDDEN_DESCENT_SPELLS
                        and "town portal" not in (it._iName or "").lower()
                        and "warp" not in (it._iName or "").lower()
                        and p._pMagic >= it._iMinMag
                    ):
                        return cmd_use_item(iid)

            hp_disp = raw_to_display_hp(p._pHitPoints)
            max_hp_disp = max(1, raw_to_display_hp(p._pMaxHP))
            hp_pct = hp_disp / float(max_hp_disp)
            mana_disp = raw_to_display_hp(p._pMana)
            if (
                hp_pct < 0.82
                and bool(int(p._pMemSpells) & (1 << (SpellID.HEALING - 1)))
                and mana_disp >= 12
                and self._heal_cast_cooldown == 0
                and frame.currlevel > 0
            ):
                if p._pRSpell != SpellID.HEALING or p._pRsplType != SpellType.SPELL:
                    return cmd_set_spell(SpellID.HEALING, SpellType.SPELL)
                self._heal_cast_cooldown = 15 if config.wait_while_busy else 1
                return cmd_cast_xy(int(p._px), int(p._py))

            if hp_pct < 0.62 and frame.currlevel > 0:
                for slot, iid in enumerate(p.SpdList):
                    if iid >= 0 and iid in items_by_id:
                        it = items_by_id[iid]
                        if it._iMiscId in SCROLL_MISC_IDS and (
                            it._iSpell == SpellID.HEALING or "healing" in (it._iName or "").lower()
                        ):
                            return cmd_use_belt_item(slot)
                for iid in p.InvList:
                    if iid >= 0 and iid in items_by_id:
                        it = items_by_id[iid]
                        if it._iMiscId in SCROLL_MISC_IDS and (
                            it._iSpell == SpellID.HEALING or "healing" in (it._iName or "").lower()
                        ):
                            return cmd_use_item(iid)

        # Clear dangling cursor item safely before fighting (2D InvGrid rectangle-aware!)
        if p.HoldItem >= 0:
            if p.HoldItem != self._last_hold_id:
                self._last_hold_id = p.HoldItem
                self._hold_clear_attempts = 0
            if not frame.invflag:
                return cmd_toggle_inventory()
            self._hold_clear_attempts += 1
            if self._hold_clear_attempts <= 3:
                hold_it = items_by_id.get(p.HoldItem)
                hw, hh = item_grid_size(hold_it)
                rect_slot = find_free_grid_rect(p.InvGrid, hw, hh)
                if rect_slot is not None and self._hold_clear_attempts == 1:
                    return cmd_put_cursor_item(EquipSlot.INV1 + rect_slot)
                if any(cell < 0 for cell in p.InvGrid):
                    free_cells = [i for i, v in enumerate(p.InvGrid) if v < 0]
                else:
                    free_cells = [i for i, v in enumerate(p.InvGrid) if v == 0]
                if free_cells:
                    idx = free_cells[(self._hold_clear_attempts - 1) % len(free_cells)]
                    return cmd_put_cursor_item(EquipSlot.INV1 + idx)
                free_idx = next((i for i, v in enumerate(p.InvList) if v == -1), None)
                if free_idx is not None:
                    return cmd_put_cursor_item(EquipSlot.INV1 + free_idx)
            return cmd_drop_cursor_item()
        else:
            self._last_hold_id = -1
            self._hold_clear_attempts = 0

        def _is_cursed(it: data_pb2.ItemData) -> bool:
            return (
                int(it._iMagical) != ItemQuality.NORMAL
                and bool(it._iIdentified)
                and (it._iPLToHit < 0 or it._iPLAC < 0 or it._iPLDam < 0)
            )

        def _is_known_safe(it: data_pb2.ItemData) -> bool:
            return (int(it._iMagical) == ItemQuality.NORMAL or bool(it._iIdentified)) and not _is_cursed(it)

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
                if eq._iMaxDur <= 2 or eq._iDurability <= 0 or eq._iDurability >= eq._iMaxDur:
                    continue
                dur = int(eq._iDurability)
                pct = dur / float(max(1, eq._iMaxDur))
                # Don't waste max durability repairing low-AC starter Caps outside emergencies
                low_ac_head = slot == EquipSlot.HEAD and int(eq._iAC) <= 2
                emerg_thresh = 2 if low_ac_head else 3
                if dur <= emerg_thresh:
                    if emergency_repair is None or dur < emergency_repair[0]:
                        emergency_repair = (dur, eq.ID)
                elif not in_combat and not low_ac_head and (dur <= out_combat_dur_thresh or pct <= config.proactive_repair_pct):
                    key = (pct, dur, eq.ID)
                    if proactive_repair is None or key < proactive_repair:
                        proactive_repair = key
            repair_target_id: int | None = None
            if emergency_repair is not None:
                repair_target_id = emergency_repair[1]
            elif proactive_repair is not None:
                repair_target_id = proactive_repair[2]
            if repair_target_id is not None:
                if not config.use_cursor_skill_protocol:
                    return cmd_skill_repair(repair_target_id)
                self._active_repair_item_id = repair_target_id
                if frame.cursor == CursorId.CURSOR_REPAIR:
                    self._repair_cast_cooldown = 0
                    if not frame.invflag:
                        return cmd_toggle_inventory()
                    self._active_repair_item_id = None
                    return cmd_skill_repair(repair_target_id)
                if frame.cursor in {
                    CursorId.CURSOR_IDENTIFY,
                    CursorId.CURSOR_RECHARGE,
                    CursorId.CURSOR_DISARM,
                }:
                    return cmd_clear_cursor()
                if p._pRSpell != SpellID.ITEM_REPAIR or p._pRsplType != SpellType.SKILL:
                    return cmd_set_spell(SpellID.ITEM_REPAIR, SpellType.SKILL)
                if self._repair_cast_cooldown > 0:
                    return None
                self._repair_cast_cooldown = 15
                return cmd_cast_xy(int(p._px), int(p._py))

        if config.use_cursor_skill_protocol and frame.cursor == CursorId.CURSOR_REPAIR:
            self._active_repair_item_id = None
            self._repair_cast_cooldown = 0
            return cmd_clear_cursor()

        # 2. Primary weapon maintenance & monster-class-aware swap (Maces vs Undead, Swords vs Animals)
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

        shield_id = p.InvBody[EquipSlot.RIGHTHAND] if len(p.InvBody) > EquipSlot.RIGHTHAND else -1
        shield_it = items_by_id.get(shield_id)
        shield_ac = int(shield_it._iAC) + max(0, int(shield_it._iPLAC)) if shield_it is not None else 0

        def _weapon_score(it: data_pb2.ItemData) -> float:
            mult = self._weapon_class_multiplier(int(it._itype), int(frame.currlevel))
            base_avg = (it._iMinDam + it._iMaxDam) / 2.0
            s = (
                base_avg * mult * 1.5
                + max(0, it._iPLDam) * 0.08 * mult
                + max(0, it._iPLToHit) * 0.20
                + max(0, it._iPLAC) * 0.45
                + min(20, max(0, it._iDurability)) * 0.03
            )
            if it._itype == ItemType.BOW and p._pClass == HeroClass.ROGUE:
                s += 8.0
            if (
                p._pClass == HeroClass.WARRIOR
                and shield_it is not None
                and it._itype in {ItemType.AXE, ItemType.BOW, ItemType.STAFF}
            ):
                s -= shield_ac * 0.8 + 3.0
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
            if not _is_known_safe(cand):
                if config.avoid_blind_cursed_equip or not weapon_broken:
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
                and _is_known_safe(best_backup)
                and cand_healthy
                and best_score > cur_score + 1.2
            ):
                self._queue_equip_swap(
                    frame,
                    best_backup.ID,
                    EquipSlot.LEFTHAND,
                    p.InvList,
                    p.InvGrid,
                    items_by_id=items_by_id,
                    cur_body_id=weapon_id if not weapon_broken else -1,
                )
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
        best_def_upgrade: tuple[tuple[int, float], int, int, int] | None = None
        for iid in p.InvList:
            if iid < 0 or iid not in items_by_id:
                continue
            cand = items_by_id[iid]
            if not _is_known_safe(cand) or not _meets_reqs(cand):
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
            chosen_cur_id = -1
            for ts in target_slots:
                if ts >= len(p.InvBody):
                    continue
                cur_id = p.InvBody[ts]
                cur_it = items_by_id.get(cur_id)
                if cur_it is None:
                    chosen_slot = ts
                    chosen_cur_score = -1.0
                    chosen_cur_low_dur = True
                    chosen_cur_id = -1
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
                    chosen_cur_id = -1 if cur_broken else cur_id
                elif cur_low_dur == chosen_cur_low_dur and cs < chosen_cur_score:
                    chosen_cur_score = cs
                    chosen_slot = ts
                    chosen_cur_id = -1 if cur_broken else cur_id
            if chosen_slot is not None and (
                chosen_cur_score < 0 or chosen_cur_low_dur or cand_score >= chosen_cur_score + 2.0
            ):
                priority = (1 if chosen_cur_low_dur else 0, cand_score - chosen_cur_score)
                if best_def_upgrade is None or priority > best_def_upgrade[0]:
                    best_def_upgrade = (priority, cand.ID, chosen_slot, chosen_cur_id)

        if best_def_upgrade is not None:
            self._queue_equip_swap(
                frame,
                best_def_upgrade[1],
                best_def_upgrade[2],
                p.InvList,
                p.InvGrid,
                items_by_id=items_by_id,
                cur_body_id=best_def_upgrade[3],
            )
            return self.pending_actions.popleft()

        # 3b. Restock empty belt slots from inventory potions (prevents empty-belt stun-lock)
        if config.restock_belt_from_inventory:
            free_belt = next((i for i, v in enumerate(p.SpdList) if v < 0), None)
            if free_belt is not None:
                pot_prio = {
                    ItemMiscId.IMISC_FULLREJUV: 0,
                    ItemMiscId.IMISC_REJUV: 1,
                    ItemMiscId.IMISC_FULLHEAL: 2,
                    ItemMiscId.IMISC_HEAL: 3,
                }
                inv_pots = [
                    items_by_id[iid]
                    for iid in p.InvList
                    if iid >= 0 and iid in items_by_id and items_by_id[iid]._iMiscId in pot_prio
                ]
                if inv_pots:
                    inv_pots.sort(key=lambda it: (pot_prio[it._iMiscId], it.ID))
                    chosen_pot = inv_pots[0]
                    if not frame.invflag:
                        self.pending_actions.append(cmd_toggle_inventory())
                    self.pending_actions.append(cmd_put_in_cursor(chosen_pot.ID))
                    self.pending_actions.append(cmd_put_cursor_item(EquipSlot.BELT1 + free_belt))
                    self.pending_actions.append(cmd_toggle_inventory())
                    return self.pending_actions.popleft()

        # 4. Purge confirmed cursed gear, inferior excess armor, and excess weapons (keeping Mace+Sword diversity)
        if any(cell < 0 for cell in p.InvGrid):
            occupied = sum(1 for cell in p.InvGrid if cell >= 0)
        else:
            occupied = sum(1 for cell in p.InvGrid if cell != 0)
        free_inv_slots = sum(1 for v in p.InvList if v == -1)
        if occupied / float(INV_GRID_CELLS) >= 0.55 or free_inv_slots < 8:
            for iid in p.InvList:
                if iid >= 0 and iid in items_by_id and _is_cursed(items_by_id[iid]):
                    self._queue_drop_inv_item(frame, iid)
                    return self.pending_actions.popleft()

            slot_map = {
                ItemType.SHIELD: EquipSlot.RIGHTHAND,
                ItemType.LIGHT_ARMOR: EquipSlot.BODY,
                ItemType.MEDIUM_ARMOR: EquipSlot.BODY,
                ItemType.HEAVY_ARMOR: EquipSlot.BODY,
                ItemType.HELM: EquipSlot.HEAD,
            }
            for iid in p.InvList:
                if iid < 0 or iid not in items_by_id:
                    continue
                cand = items_by_id[iid]
                if int(cand._iMagical) != ItemQuality.NORMAL or cand._itype not in slot_map:
                    continue
                eq_id = p.InvBody[slot_map[cand._itype]] if slot_map[cand._itype] < len(p.InvBody) else -1
                eq_it = items_by_id.get(eq_id)
                if eq_it is not None and _armor_score(cand) <= _armor_score(eq_it) - 0.5:
                    self._queue_drop_inv_item(frame, iid)
                    return self.pending_actions.popleft()

        inv_weapons = [
            items_by_id[iid]
            for iid in p.InvList
            if iid >= 0
            and iid in items_by_id
            and items_by_id[iid]._itype in WEAPON_ITEM_TYPES
            and _is_known_safe(items_by_id[iid])
        ]
        if len(inv_weapons) > 2:
            inv_weapons.sort(key=lambda it: (1 if _is_healthy_dur(it) else 0, _weapon_score(it)), reverse=True)
            best_mace = next((it.ID for it in inv_weapons if it._itype == ItemType.MACE and _is_healthy_dur(it)), None)
            best_sword = next((it.ID for it in inv_weapons if it._itype == ItemType.SWORD and _is_healthy_dur(it)), None)
            keep_ids = {inv_weapons[0].ID, inv_weapons[1].ID}
            if best_mace is not None:
                keep_ids.add(best_mace)
            if best_sword is not None:
                keep_ids.add(best_sword)
            anchor = inv_weapons[1]
            anchor_score = _weapon_score(anchor)
            anchor_dur = 999 if anchor._iMaxDur == DUR_INDESTRUCTIBLE else int(anchor._iDurability)
            for spare in inv_weapons[2:]:
                if spare.ID in keep_ids:
                    continue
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
        inv_grid=None,
        *,
        items_by_id: dict[int, data_pb2.ItemData] | None = None,
        cur_body_id: int | None = None,
    ) -> None:
        if not frame.invflag:
            self.pending_actions.append(cmd_toggle_inventory())
        self.pending_actions.append(cmd_put_in_cursor(item_id))
        self.pending_actions.append(cmd_put_cursor_item(target_slot))

        if cur_body_id is None:
            lp = next((pl for pl in frame.playerData if pl.pnum == frame.player), None)
            cur_body_id = (
                int(lp.InvBody[target_slot])
                if lp is not None and target_slot < len(lp.InvBody)
                else -1
            )

        if cur_body_id >= 0:
            out_it = items_by_id.get(cur_body_id) if items_by_id is not None else None
            ow, oh = item_grid_size(out_it)
            free_slot = None
            if inv_grid is not None:
                free_slot = find_free_grid_rect(inv_grid, ow, oh, ignore_id=item_id)
                if free_slot is None:
                    free_slot = next((i for i, v in enumerate(inv_grid) if v == item_id), None)
                    if free_slot is None:
                        if any(v < 0 for v in inv_grid):
                            free_slot = next((i for i, v in enumerate(inv_grid) if v < 0), None)
                        else:
                            free_slot = next((i for i, v in enumerate(inv_grid) if v == 0), None)
            if free_slot is None:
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

        candidates: list[data_pb2.ItemData] = []
        for iid in list(p.InvList) + list(p.InvBody):
            if iid < 0 or iid not in items_by_id:
                continue
            it = items_by_id[iid]
            if (
                int(it._iMagical) != ItemQuality.NORMAL
                and not it._iIdentified
                and it._itype not in {ItemType.MISC, ItemType.GOLD}
            ):
                candidates.append(it)

        if config.use_cursor_skill_protocol and frame.cursor == CursorId.CURSOR_IDENTIFY:
            if not candidates:
                self._active_identify_item_id = None
                return cmd_clear_cursor()
            target_it = (
                items_by_id.get(self._active_identify_item_id)
                if self._active_identify_item_id is not None
                else None
            )
            if target_it is None or target_it._iIdentified:
                candidates.sort(key=lambda it: (it._iMagical, it._iValue), reverse=True)
                target_it = candidates[0]
            if not frame.invflag:
                return cmd_toggle_inventory()
            self._active_identify_item_id = None
            return cmd_identify_item(target_it.ID)

        if not candidates:
            return None

        scroll_sources: list[tuple[str, int]] = []
        for slot, iid in enumerate(p.SpdList):
            if iid >= 0 and iid in items_by_id:
                it = items_by_id[iid]
                if it._iSpell == SpellID.IDENTIFY or "identify" in it._iName.lower():
                    scroll_sources.append(("belt", slot))
        for iid in p.InvList:
            if iid >= 0 and iid in items_by_id:
                it = items_by_id[iid]
                if it._iSpell == SpellID.IDENTIFY or "identify" in it._iName.lower():
                    scroll_sources.append(("inv", iid))

        scroll_count = len(scroll_sources)
        if scroll_count <= 0:
            return None

        chosen_target: data_pb2.ItemData | None = None
        if not config.gate_identify_scrolls:
            chosen_target = candidates[0]
        else:
            weapon_id = p.InvBody[EquipSlot.LEFTHAND] if len(p.InvBody) > EquipSlot.LEFTHAND else -1
            weapon = items_by_id.get(weapon_id)
            weapon_actually_broken = weapon is None or (
                weapon._iMaxDur != DUR_INDESTRUCTIBLE and weapon._iDurability <= 0
            )
            has_id_backup = any(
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
                for iid in p.InvList
            )
            emergency_weapon_need = weapon_actually_broken and not has_id_backup
            if scroll_count <= 1 and not emergency_weapon_need:
                return None

            # Disciplined: save Identify scrolls for Unique drops or high-tier (>= identify_min_value) Magic items
            # (or DevilutionX player/ground items where _iValue is masked to -1)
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
                    and (it._iValue < 0 or it._iValue >= config.identify_min_value)
                )
            ]
            if high_tier:
                high_tier.sort(key=lambda it: (it._iMagical, it._iValue), reverse=True)
                chosen_target = high_tier[0]

        if chosen_target is None:
            return None
        if not config.use_cursor_skill_protocol:
            return cmd_identify_item(chosen_target.ID)

        self._active_identify_item_id = chosen_target.ID
        kind, val = scroll_sources[0]
        return cmd_use_belt_item(val) if kind == "belt" else cmd_use_item(val)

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
