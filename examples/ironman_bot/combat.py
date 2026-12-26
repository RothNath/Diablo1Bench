"""Tactical Combat Controller with Doorway Kiting & Black Death Threat Asymmetry."""

from __future__ import annotations

from dait.constants import (
    BLACK_DEATH_SUBSTR,
    DUR_INDESTRUCTIBLE,
    HEALING_POTION_MISC_IDS,
    EquipSlot,
    HeroClass,
    ItemQuality,
    ItemType,
    MonsterMode,
    SpellID,
    SpellType,
    raw_to_display_hp,
)
from dait.proto import command_pb2, game_pb2
from dait.sdk import (
    cmd_attack_monster,
    cmd_attack_xy,
    cmd_cast_monster,
    cmd_cast_xy,
    cmd_move,
    cmd_operate_object,
    cmd_set_spell,
)
from examples.ironman_bot.config import BotConfig
from examples.ironman_bot.mapper import FloorMemory, FogOfWarMapper
from examples.ironman_bot.resources import _est_raw_item_stats


HIGH_PRIORITY_MOB_SUBSTRS: tuple[str, ...] = (
    "shaman",
    "spitter",
    "archer",
    "viper",
    "succub",
    "advocate",
    "mage",
    "witch",
)

SQUISHY_FAST_KILL_SUBSTRS: tuple[str, ...] = (
    "fallen",
    "carver",
    "devil kin",
    "dark one",
    "skeleton",
    "corpse axe",
    "corpse bow",
    "scavenger",
    "plague eater",
)

UNDEAD_SPELL_SUBSTRS: tuple[str, ...] = (
    "skeleton",
    "leoric",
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

FIRE_IMMUNE_SUBSTRS: tuple[str, ...] = (
    "burning dead",
    "magma demon",
    "lava lord",
    "balrog",
    "hell spawn",
    "obsidian lord",
    "soul burner",
    "advocate",
    "leoric",
    "lazarus",
    "diablo",
)

LIGHTNING_IMMUNE_SUBSTRS: tuple[str, ...] = (
    "storm rider",
    "vortex lord",
    "lightning demon",
    "steel lord",
    "blood knight",
    "snow witch",
    "azure drake",
)

MAGIC_IMMUNE_SUBSTRS: tuple[str, ...] = (
    "advocate",
    "cabalist",
    "magistrate",
    "counsellor",
)

_SPELL_MANA_COSTS: dict[int, int] = {
    int(SpellID.FIREBOLT): 6,
    int(SpellID.CHARGED_BOLT): 6,
    int(SpellID.HOLY_BOLT): 7,
    int(SpellID.LIGHTNING): 10,
    int(SpellID.FIREBALL): 16,
    int(SpellID.FLAME_WAVE): 22,
    int(SpellID.BONE_SPIRIT): 24,
    int(SpellID.BLOOD_STAR): 25,
    int(SpellID.NOVA): 25,
    int(SpellID.CHAIN_LIGHTNING): 30,
}

_FIRE_SPELLS: set[int] = {int(SpellID.FIREBOLT), int(SpellID.FIREBALL), int(SpellID.FIREWALL), int(SpellID.FLAME_WAVE)}
_LIGHTNING_SPELLS: set[int] = {int(SpellID.CHARGED_BOLT), int(SpellID.LIGHTNING), int(SpellID.CHAIN_LIGHTNING), int(SpellID.NOVA)}
_MAGIC_SPELLS: set[int] = {int(SpellID.BONE_SPIRIT), int(SpellID.BLOOD_STAR)}


class TacticalCombatController:
    """Micro-positioning & threat prioritization linked to macro Ironman survival."""

    def __init__(self) -> None:
        self._last_target_index: int | None = None
        self._choke_hold_ticks: int = 0
        self._last_choke_min_dist: int | None = None
        self._choke_stall_ticks: int = 0
        self._pulled_monster_memory: dict[int, tuple[int, int, int, bool]] = {}  # mid -> (x, y, ttl, moved)
        self._prefire_shots_on_mob: dict[int, int] = {}
        self._retreat_streak: int = 0
        self._bd_kite_cooldown: int = 0
        self.holding_choke: bool = False
        self.is_retreating: bool = False
        self._active_choke_goal: tuple[int, int] | None = None
        self._choke_commit_ticks: int = 0
        self._retreat_cooldown: int = 0
        self._chase_target_index: int | None = None
        self._chase_best_dist: int = 999
        self._chase_stall_ticks: int = 0
        self._ignored_monsters: dict[int, int] = {}
        self._swings_on_target: int = 0
        self._last_combat_xp: int = 0
        self._stalemate_avoid: dict[int, int] = {}
        self._stone_curse_cooldown: int = 0
        self._fire_wall_cooldown: int = 0
        self._preswing_streak: int = 0
        self._corner_ambush_ticks: int = 0
        self._escape_fail_ticks: int = 0
        self._last_escape_pos: tuple[int, int] | None = None
        self._escape_cooldown: int = 0
        self._retreat_stall_ticks: int = 0
        self._last_retreat_pos: tuple[int, int] | None = None
        self._moves_since_attack: int = 0
        self._bd_adj_kite_fails: int = 0
        self._bd_adj_kite_pos: tuple[int, int] | None = None
        self._retreat_dest_counts: dict[tuple[int, int], int] = {}
        self._retreat_dest_floor: tuple[int, int] | None = None
        self._retreat_xp_mark: int = -1
        self._rogue_door_ambush: tuple[tuple[int, int], tuple[int, int], int] | None = None
        self._rogue_door_blind_shots: int = 0
        self._rogue_door_shot_cd: int = 0
        self._rogue_door_cooldown: int = 0
        self._shaman_stall_pos: tuple[int, int] | None = None
        self._shaman_stall_ticks: int = 0
        self._shaman_stall_retreat_ticks: int = 0
        self._archer_los_break_cd: int = 0
        self._fallen_flee_window: int = 0
        self._prev_fallen_indices: set[int] = set()

    def _local_player(self, frame: game_pb2.FrameUpdate):
        for p in frame.playerData:
            if p.pnum == frame.player:
                return p
        return None

    def _ranged_spell_choice(
        self,
        p,
        *,
        items_by_id: dict[int, data_pb2.ItemData],
        target=None,
        nearby_pack: int = 1,
        target_dist: int | None = None,
    ) -> tuple[int, int] | None:
        """Return `(spell_id, spell_type)` matched to target immunities, pack size, range, and mana/charges."""
        mana = raw_to_display_hp(p._pMana)
        mem_mask = int(p._pMemSpells)
        tname = (target.name or "").lower() if target is not None else ""
        is_undead = any(sub in tname for sub in UNDEAD_SPELL_SUBSTRS)
        fire_res = any(sub in tname for sub in FIRE_IMMUNE_SUBSTRS)
        light_res = any(sub in tname for sub in LIGHTNING_IMMUNE_SUBSTRS)
        magic_res = any(sub in tname for sub in MAGIC_IMMUNE_SUBSTRS)
        is_boss = bool(target is not None and getattr(target, "unique", False))
        cur_rspell = int(getattr(p, "_pRSpell", -1))
        cur_rspl_type = int(getattr(p, "_pRsplType", -1))

        def _spell_score(sp_id: int, is_charge: bool) -> float | None:
            if sp_id == SpellID.HOLY_BOLT:
                if target is not None and not is_undead:
                    return None
                return 8.5 if (is_undead and not fire_res) else (9.5 if is_undead else 2.0)
            if sp_id in _FIRE_SPELLS:
                if fire_res:
                    return 0.5
                if sp_id == SpellID.FIREBALL:
                    return 10.5 if (nearby_pack >= 2 or is_boss) else 7.5
                if sp_id in {SpellID.FIREWALL, SpellID.FLAME_WAVE}:
                    return 9.0 if (nearby_pack >= 2 or is_boss) else 5.0
                return 6.2 if not is_charge else 6.6
            if sp_id in _LIGHTNING_SPELLS:
                if light_res:
                    return 0.5
                if sp_id == SpellID.CHAIN_LIGHTNING:
                    return 11.0 if nearby_pack >= 2 else 7.0
                if sp_id == SpellID.NOVA:
                    return 9.5 if nearby_pack >= 3 else 4.5
                if sp_id == SpellID.LIGHTNING:
                    return 8.5 if (fire_res or is_boss) else 7.2
                # Charged Bolt hits with 2 bolts at close range (<=3), only 1 bolt further out
                if target_dist is not None and target_dist <= 3:
                    return 6.4
                if target_dist is not None and target_dist >= 4:
                    return 4.5
                return 5.5
            if sp_id in _MAGIC_SPELLS:
                if magic_res:
                    return 0.5
                return 9.0 if (fire_res and light_res) else 6.8
            return 5.0 if is_charge else None

        candidates: list[tuple[float, int, int]] = []
        if len(p.InvBody) > EquipSlot.LEFTHAND and p.InvBody[EquipSlot.LEFTHAND] >= 0:
            st = items_by_id.get(p.InvBody[EquipSlot.LEFTHAND])
            if st is not None and st._itype == ItemType.STAFF and st._iCharges > 0 and st._iSpell > 0:
                sp_st = int(st._iSpell)
                sc = _spell_score(sp_st, is_charge=True)
                if sc is not None:
                    # Prefer staff charges when mana is low/moderate so mana stays banked for Heal/emergencies
                    bonus = 1.8 if mana < 24 else 0.3
                    if sp_st == cur_rspell and int(SpellType.CHARGES) == cur_rspl_type and sc > 1.0:
                        bonus += 0.85
                    candidates.append((sc + bonus, sp_st, int(SpellType.CHARGES)))

        mana_pct = mana / float(max(1, raw_to_display_hp(p._pMaxMana)))
        has_cheap_bolt = any(
            (mem_mask & (1 << (sp_id - 1))) and mana >= cost
            and (
                (sp_id == SpellID.HOLY_BOLT and is_undead)
                or (sp_id in _FIRE_SPELLS and not fire_res)
                or (sp_id in _LIGHTNING_SPELLS and not light_res)
            )
            for sp_id, cost in ((int(SpellID.FIREBOLT), 6), (int(SpellID.CHARGED_BOLT), 6), (int(SpellID.HOLY_BOLT), 7), (int(SpellID.LIGHTNING), 10))
        )
        mana_reserve = 20 if (
            p._pClass == HeroClass.SORCERER
            and bool(mem_mask & (1 << (SpellID.MANA_SHIELD - 1)))
            and not bool(p.pManaShield)
        ) else 0
        for sp_id, cost in _SPELL_MANA_COSTS.items():
            if not (mem_mask & (1 << (sp_id - 1))):
                continue
            if mana < cost:
                continue
            # Preserve enough mana to re-cast Mana Shield when it drops
            if mana_reserve > 0 and sp_id != SpellID.MANA_SHIELD and mana - cost < mana_reserve and mana >= mana_reserve:
                continue
            # Avoid blowing huge mana on AoE for a single trash mob unless immune to cheaper spells
            if cost >= 16 and nearby_pack < 2 and not is_boss and not fire_res and not light_res and mana < cost + 20:
                continue
            sc = _spell_score(sp_id, is_charge=False)
            if sc is not None:
                if cost >= 16 and nearby_pack < 2 and not is_boss and has_cheap_bolt and mana_pct < 0.70:
                    sc -= 3.5
                if sp_id == cur_rspell and int(SpellType.SPELL) == cur_rspl_type and sc > 1.0:
                    sc += 0.85
                candidates.append((sc, sp_id, int(SpellType.SPELL)))

        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0], reverse=True)
        _, best_id, best_type = candidates[0]
        return (best_id, best_type)

    def _has_ranged_option(
        self,
        frame: game_pb2.FrameUpdate,
        p,
        *,
        items_by_id: dict[int, data_pb2.ItemData] | None = None,
    ) -> tuple[bool, bool]:
        """Return `(has_bow, can_cast_ranged_spell)`."""
        if items_by_id is None:
            items_by_id = {it.ID: it for it in frame.itemData}
        has_bow = False
        for slot in (4, 5):  # LEFTHAND / RIGHTHAND
            if slot < len(p.InvBody) and p.InvBody[slot] >= 0:
                it = items_by_id.get(p.InvBody[slot])
                if it is not None and it._itype == ItemType.BOW and (it._iDurability > 0 or it._iMaxDur == 255):
                    has_bow = True
        if p._pClass in {HeroClass.WARRIOR, HeroClass.ROGUE}:
            return has_bow, False
        can_cast_spell = self._ranged_spell_choice(p, items_by_id=items_by_id) is not None
        return has_bow, can_cast_spell

    def _rogue_premelee_spell_choice(
        self,
        p,
        *,
        items_by_id: dict[int, data_pb2.ItemData],
        target,
        nearby_pack: int,
        target_dist: int,
        has_bow: bool,
        hp_pct: float,
        heal_pots_left: int,
        ranged_visible: int,
    ) -> tuple[int, int] | None:
        """Select an offensive Rogue spell when safe without enabling Sorcerer kiting."""
        if p._pClass != HeroClass.ROGUE or target is None or target_dist > 7 or ranged_visible >= 2:
            return None
        if not has_bow and target_dist <= 1:
            return None
        choice = self._ranged_spell_choice(
            p,
            items_by_id=items_by_id,
            target=target,
            nearby_pack=nearby_pack,
            target_dist=target_dist,
        )
        if choice is None or choice[1] != int(SpellType.SPELL):
            return None
        sp_id, sp_type = choice
        sp_cost = _SPELL_MANA_COSTS.get(sp_id, 6)
        mana = raw_to_display_hp(p._pMana)
        mem_mask = int(p._pMemSpells)
        has_heal_mem = bool(mem_mask & (1 << (SpellID.HEALING - 1)))
        has_ms_mem = bool(mem_mask & (1 << (SpellID.MANA_SHIELD - 1)))
        if has_ms_mem and not bool(p.pManaShield):
            reserve = 20
        elif has_heal_mem and (hp_pct < 0.85 or heal_pots_left <= 3):
            reserve = 12
        else:
            reserve = 0
        if sp_id == int(SpellID.HOLY_BOLT) and BLACK_DEATH_SUBSTR in (target.name or "").lower():
            reserve = 0
        if mana < sp_cost + reserve:
            return None
        if has_bow:
            lh_it = (
                items_by_id.get(p.InvBody[EquipSlot.LEFTHAND])
                if len(p.InvBody) > EquipSlot.LEFTHAND
                else None
            )
            bow_max = int(lh_it._iMaxDam) if lh_it is not None else 4
            if sp_id == int(SpellID.HOLY_BOLT):
                pass
            elif sp_id in {int(SpellID.FIREBALL), int(SpellID.CHAIN_LIGHTNING), int(SpellID.LIGHTNING)} and (
                nearby_pack >= 2 or bool(target.unique)
            ):
                pass
            elif sp_id in {int(SpellID.FIREBOLT), int(SpellID.CHARGED_BOLT)} and bow_max <= 5:
                pass
            else:
                return None
        return (sp_id, sp_type)

    def _is_butcher_ready(
        self,
        p,
        items_by_id: dict[int, data_pb2.ItemData],
        *,
        has_bow: bool,
        can_cast_ranged: bool,
    ) -> bool:
        """Return True if hero has sufficient stats, gear, and potions to safely fight The Butcher."""
        heal_pots = sum(
            1
            for iid in list(p.SpdList) + list(p.InvList)
            if iid >= 0 and iid in items_by_id and items_by_id[iid]._iMiscId in HEALING_POTION_MISC_IDS
        )
        max_hp = raw_to_display_hp(p._pMaxHP)
        has_heal_spell = bool(int(p._pMemSpells) & (1 << (SpellID.HEALING - 1)))
        total_ac = 0
        for sl in (EquipSlot.HEAD, EquipSlot.BODY, EquipSlot.RIGHTHAND):
            if sl < len(p.InvBody) and p.InvBody[sl] >= 0 and p.InvBody[sl] in items_by_id:
                eq_it = items_by_id[p.InvBody[sl]]
                _, _, bac, _ = _est_raw_item_stats(eq_it)
                if int(eq_it._iMagical) == ItemQuality.NORMAL or bool(eq_it._iIdentified):
                    bac = max(0, bac + (bac * int(eq_it._iPLAC)) // 100)
                total_ac += max(0, bac)
        weap = (
            items_by_id.get(p.InvBody[EquipSlot.LEFTHAND])
            if len(p.InvBody) > EquipSlot.LEFTHAND
            else None
        )
        if weap is not None:
            bmin, bmax, _, _ = _est_raw_item_stats(weap)
            if int(weap._iMagical) == ItemQuality.NORMAL or bool(weap._iIdentified):
                pl_dam = int(weap._iPLDam)
                bmin = max(1, bmin + (bmin * pl_dam) // 100)
                bmax = max(bmin, bmax + (bmax * pl_dam) // 100)
            weap_avg = (bmin + bmax) / 2.0
        else:
            weap_avg = 1.0
        if p._pClass == HeroClass.SORCERER:
            mana = raw_to_display_hp(p._pMana)
            staff_charges = int(weap._iCharges) if (weap is not None and weap._itype == ItemType.STAFF) else 0
            return can_cast_ranged and (mana >= 24 or staff_charges >= 16) and heal_pots >= 2
        if p._pClass == HeroClass.ROGUE:
            return has_bow and weap is not None and int(weap._iMaxDam) >= 8 and p._pLevel >= 5 and heal_pots >= 4
        rh_id = p.InvBody[EquipSlot.RIGHTHAND] if len(p.InvBody) > EquipSlot.RIGHTHAND else -1
        rh = items_by_id.get(rh_id)
        has_shield = (
            rh is not None
            and rh._itype == ItemType.SHIELD
            and (rh._iMaxDur == DUR_INDESTRUCTIBLE or rh._iMaxDur <= 0 or rh._iDurability > 0)
        )
        return (
            has_shield
            and weap_avg >= 6.5
            and max(total_ac, int(p._pArmorClass)) >= 28
            and (int(p._pLevel) >= 6 or max_hp >= 82)
            and (heal_pots >= 8 or (has_heal_spell and heal_pots >= 6))
        )

    def _reset_combat_timers(self) -> None:
        self._choke_hold_ticks = 0
        self._last_choke_min_dist = None
        self._choke_stall_ticks = 0
        self._retreat_streak = 0
        self._bd_kite_cooldown = 0
        self._last_target_index = None
        self._active_choke_goal = None
        self._choke_commit_ticks = 0
        self._chase_target_index = None
        self._chase_best_dist = 999
        self._chase_stall_ticks = 0
        self._corner_ambush_ticks = 0
        self._escape_fail_ticks = 0
        self._last_escape_pos = None
        self._retreat_stall_ticks = 0
        self._last_retreat_pos = None
        self._moves_since_attack = 0
        self._bd_adj_kite_fails = 0
        self._bd_adj_kite_pos = None
        self._rogue_door_ambush = None
        self._rogue_door_blind_shots = 0
        self._rogue_door_shot_cd = 0
        self._rogue_door_cooldown = 0
        self._fallen_flee_window = 0
        self._prev_fallen_indices.clear()

    def _find_rogue_door_pullback(
        self,
        mapper: FogOfWarMapper,
        mem: FloorMemory,
        px: int,
        py: int,
        door_tile: tuple[int, int],
        enemy_pos: tuple[int, int],
        monster_positions: set[tuple[int, int]],
    ) -> tuple[int, int] | None:
        """Pick a visited walkable tile 2-4 steps behind `door_tile` with LoS through it."""
        dx_d, dy_d = door_tile
        # Determine doorway axis: wall on left/right => vertical doorway (0, +-1); wall on up/down => horizontal (+-1, 0)
        if (dx_d - 1, dy_d) in mem.solid and (dx_d + 1, dy_d) in mem.solid:
            axis = (0, 1)
        elif (dx_d, dy_d - 1) in mem.solid and (dx_d, dy_d + 1) in mem.solid:
            axis = (1, 0)
        else:
            return None
        # Choose the side away from the enemy
        ex, ey = enemy_pos
        proj_e = (ex - dx_d) * axis[0] + (ey - dy_d) * axis[1]
        if proj_e == 0:
            # Fallback to player's current side if enemy is aligned with wall
            proj_p = (px - dx_d) * axis[0] + (py - dy_d) * axis[1]
            sign = 1 if proj_p >= 0 else -1
        else:
            sign = -1 if proj_e > 0 else 1
        sdx, sdy = axis[0] * sign, axis[1] * sign

        best: tuple[int, int] | None = None
        best_score: tuple[int, int, int] = (999, 999, 999)
        for dist in (2, 3, 4, 5):
            cx, cy = dx_d + sdx * dist, dy_d + sdy * dist
            # Prefer straight along the axis, then slight 1-tile lateral offset if straight is blocked
            for lat in (0, 1, -1):
                tx = cx + axis[1] * lat
                ty = cy + axis[0] * lat
                cand = (tx, ty)
                if cand in monster_positions or not mem_is_walkable_step(mem, cand):
                    continue
                if cand not in mem.visited_tiles and cand != (px, py):
                    continue
                if not mapper.has_missile_los(mem, cand, door_tile):
                    continue
                if any(max(abs(mx - tx), abs(my - ty)) <= 1 for mx, my in monster_positions):
                    continue
                score = (abs(lat), abs(dist - 4), max(abs(tx - px), abs(ty - py)))
                if score < best_score:
                    best_score = score
                    best = cand
        return best

    def _find_rogue_door_blind_target(
        self,
        mapper: FogOfWarMapper,
        mem: FloorMemory,
        px: int,
        py: int,
        door_tile: tuple[int, int],
    ) -> tuple[int, int] | None:
        """Compute a tile 2-3 steps beyond `door_tile` along the doorway axis to shoot into the dark and wake enemies."""
        dx_d, dy_d = door_tile
        if (dx_d - 1, dy_d) in mem.solid and (dx_d + 1, dy_d) in mem.solid:
            axis = (0, 1)
        elif (dx_d, dy_d - 1) in mem.solid and (dx_d, dy_d + 1) in mem.solid:
            axis = (1, 0)
        else:
            return None
        proj_p = (px - dx_d) * axis[0] + (py - dy_d) * axis[1]
        if proj_p == 0:
            return None
        # Shoot opposite the player's side, through the doorway
        sign = -1 if proj_p > 0 else 1
        sdx, sdy = axis[0] * sign, axis[1] * sign
        for dist in (3, 2, 1):
            tx, ty = dx_d + sdx * dist, dy_d + sdy * dist
            if max(abs(tx - px), abs(ty - py)) <= 7 and (tx, ty) not in mem.solid:
                if mapper.has_missile_los(mem, (px, py), (tx, ty)):
                    return (tx, ty)
        return None

    def decide_combat(
        self,
        frame: game_pb2.FrameUpdate,
        mapper: FogOfWarMapper,
        mem: FloorMemory,
        config: BotConfig,
        *,
        items_by_id: dict[int, data_pb2.ItemData] | None = None,
        active_monsters: list | None = None,
    ) -> command_pb2.Command | None:
        self.holding_choke = False
        self.is_retreating = False
        floor_key = (int(frame.gnDifficulty), int(frame.currlevel))
        if self._retreat_dest_floor != floor_key:
            self._retreat_dest_floor = floor_key
            self._retreat_dest_counts.clear()
            self._archer_los_break_cd = 0
            self._fallen_flee_window = 0
            self._prev_fallen_indices.clear()
        for mid in list(self._ignored_monsters):
            if self._ignored_monsters[mid] <= 1:
                self._ignored_monsters.pop(mid, None)
            else:
                self._ignored_monsters[mid] -= 1
        for mid in list(self._stalemate_avoid):
            if self._stalemate_avoid[mid] <= 1:
                self._stalemate_avoid.pop(mid, None)
            else:
                self._stalemate_avoid[mid] -= 1
        self._retreat_cooldown = max(0, self._retreat_cooldown - 1)
        self._stone_curse_cooldown = max(0, self._stone_curse_cooldown - 1)
        self._fire_wall_cooldown = max(0, self._fire_wall_cooldown - 1)
        self._escape_cooldown = max(0, self._escape_cooldown - 1)
        self._rogue_door_cooldown = max(0, self._rogue_door_cooldown - 1)
        self._rogue_door_shot_cd = max(0, self._rogue_door_shot_cd - 1)
        self._shaman_stall_retreat_ticks = max(0, self._shaman_stall_retreat_ticks - 1)
        self._archer_los_break_cd = max(0, self._archer_los_break_cd - 1)
        self._fallen_flee_window = max(0, self._fallen_flee_window - 1)

        p = self._local_player(frame)
        if p is None:
            return None
        if (int(p._px), int(p._py)) != self._last_escape_pos:
            self._escape_fail_ticks = 0
            self._last_escape_pos = (int(p._px), int(p._py))
        if (int(p._px), int(p._py)) != self._bd_adj_kite_pos:
            self._bd_adj_kite_fails = 0
            self._bd_adj_kite_pos = (int(p._px), int(p._py))
        xp_now = int(p._pExperience)
        if self._retreat_xp_mark >= 0 and xp_now > self._retreat_xp_mark:
            self._retreat_dest_counts.clear()
        self._retreat_xp_mark = xp_now
        xp_gained_this_call = xp_now > self._last_combat_xp
        if xp_gained_this_call:
            self._last_combat_xp = xp_now
            self._swings_on_target = 0
        for mid in list(self._pulled_monster_memory):
            mx, my, ttl, moved = self._pulled_monster_memory[mid]
            if ttl <= 1:
                self._pulled_monster_memory.pop(mid, None)
                self._prefire_shots_on_mob.pop(mid, None)
            else:
                self._pulled_monster_memory[mid] = (mx, my, ttl - 1, moved)

        px, py = int(p._px), int(p._py)
        if active_monsters is None:
            active_monsters = [m for m in frame.monsterData if m.mode != MonsterMode.DEATH]
        if not active_monsters:
            self._reset_combat_timers()
            self._retreat_cooldown = 0
            self._swings_on_target = 0
            self._stalemate_avoid.clear()
            return None

        _fallen_non_shaman_substrs = ("fallen", "carver", "devil kin", "dark one")
        active_ids = {m.index for m in active_monsters}
        cur_fallen_close = {
            m.index
            for m in active_monsters
            if "shaman" not in (m.name or "").lower()
            and any(sub in (m.name or "").lower() for sub in _fallen_non_shaman_substrs)
            and max(abs(int(m.x) - px), abs(int(m.y) - py)) <= 6
        }
        if xp_gained_this_call and any(fid not in active_ids for fid in self._prev_fallen_indices):
            self._fallen_flee_window = 4 if config.wait_while_busy else 18
        self._prev_fallen_indices = cur_fallen_close

        # Always engage adjacent monsters (and non-boss monsters at dist<=2) even if previously ignored for chase stalling
        _boss_skip_substrs = ("butcher", "leoric", "skeleton king")
        candidate_monsters = [
            m
            for m in active_monsters
            if m.index not in self._ignored_monsters
            or max(abs(m.x - px), abs(m.y - py)) <= 1
            or (
                max(abs(m.x - px), abs(m.y - py)) <= 2
                and not any(sub in (m.name or "").lower() for sub in _boss_skip_substrs)
            )
        ]
        if not candidate_monsters:
            self._reset_combat_timers()
            return None

        if items_by_id is None:
            items_by_id = {it.ID: it for it in frame.itemData}
        has_bow, can_cast_firebolt = self._has_ranged_option(frame, p, items_by_id=items_by_id)
        has_ranged = has_bow or can_cast_firebolt

        # Optional Butcher readiness gate: skip The Butcher when unprepared unless already adjacent
        if any("butcher" in (m.name or "").lower() for m in candidate_monsters):
            if not self._is_butcher_ready(p, items_by_id, has_bow=has_bow, can_cast_ranged=can_cast_firebolt):
                filtered = []
                for m in candidate_monsters:
                    if "butcher" in (m.name or "").lower() and max(abs(m.x - px), abs(m.y - py)) > 1:
                        self._ignored_monsters[m.index] = 120
                    else:
                        filtered.append(m)
                candidate_monsters = filtered
                if not candidate_monsters:
                    self._reset_combat_timers()
                    return None

        adjacent_monsters = [m for m in candidate_monsters if max(abs(m.x - px), abs(m.y - py)) <= 1]
        aggro_monsters = [m for m in candidate_monsters if max(abs(m.x - px), abs(m.y - py)) <= 7]
        monster_positions = {(int(m.x), int(m.y)) for m in active_monsters}
        in_choke = mapper.is_doorway_choke(mem, px, py)
        in_behind_funnel = (
            not has_ranged
            and mapper.is_behind_doorway_funnel(mem, px, py, monster_positions)
        )
        in_funnel = in_choke or in_behind_funnel

        # Sorcerer Mana Shield combat invariant: cast immediately on aggro if dropped & mana >= 20
        if (
            p._pClass == HeroClass.SORCERER
            and not bool(p.pManaShield)
            and bool(int(p._pMemSpells) & (1 << (SpellID.MANA_SHIELD - 1)))
            and raw_to_display_hp(p._pMana) >= 20
            and aggro_monsters
            and not adjacent_monsters
        ):
            if p._pRSpell != SpellID.MANA_SHIELD or p._pRsplType != SpellType.SPELL:
                return cmd_set_spell(SpellID.MANA_SHIELD, SpellType.SPELL)
            self._moves_since_attack = 0
            return cmd_cast_xy(px, py)

        # Break Fallen Shaman resurrection loops in 1-tile chokes: XP resets
        # _swings_on_target each kill, and the fast-path below bypasses later
        # checks, so detect standing on the same choke tile near a living Shaman
        # and step back ONE tile along the choke/corridor to pull Fallen Ones
        # outside the Shaman's 5-tile resurrect range while staying 1:1.
        shaman_nearby = any(
            "shaman" in (m.name or "").lower()
            and max(abs(int(m.x) - px), abs(int(m.y) - py)) <= 8
            for m in active_monsters
        )
        _resurrectable_adj = (not adjacent_monsters) or all(
            any(sub in (m.name or "").lower() for sub in ("fallen", "carver", "devil kin", "dark one"))
            for m in adjacent_monsters
        )
        _rogue_shaman_los_clear = False
        if p._pClass == HeroClass.ROGUE and has_bow:
            for m_sh in active_monsters:
                if "shaman" not in (m_sh.name or "").lower():
                    continue
                sx_s, sy_s = int(m_sh.x), int(m_sh.y)
                sd_s = max(abs(sx_s - px), abs(sy_s - py))
                if sd_s > 7 or not mapper.has_missile_los(mem, (px, py), (sx_s, sy_s)):
                    continue
                if sd_s <= 1:
                    _rogue_shaman_los_clear = True
                    break
                dx_s, dy_s = sx_s - px, sy_s - py
                inv_s = 1.0 / float(sd_s)
                if not any(
                    (int(round(px + dx_s * (step_i * inv_s))), int(round(py + dy_s * (step_i * inv_s)))) in monster_positions
                    for step_i in range(1, sd_s)
                ):
                    _rogue_shaman_los_clear = True
                    break
        _shaman_stall_ok = (
            shaman_nearby
            and in_funnel
            and len(adjacent_monsters) <= 1
            and _resurrectable_adj
            and (
                (not has_ranged)
                or (p._pClass == HeroClass.ROGUE and has_bow and not _rogue_shaman_los_clear)
            )
        )
        shaman_stall_thresh = (8 if config.wait_while_busy else 16) if p._pClass == HeroClass.ROGUE else 24
        if _shaman_stall_ok:
            if self._shaman_stall_pos == (px, py):
                self._shaman_stall_ticks += 1
            else:
                self._shaman_stall_pos = (px, py)
                self._shaman_stall_ticks = 0
            if self._shaman_stall_ticks >= shaman_stall_thresh:
                shaman_mobs = [
                    m for m in active_monsters
                    if "shaman" in (m.name or "").lower()
                    and max(abs(int(m.x) - px), abs(int(m.y) - py)) <= 8
                ]
                if shaman_mobs:
                    sx_avg = sum(int(m.x) for m in shaman_mobs) / float(len(shaman_mobs))
                    sy_avg = sum(int(m.y) for m in shaman_mobs) / float(len(shaman_mobs))
                    cur_sdist2 = (px - sx_avg) ** 2 + (py - sy_avg) ** 2
                    cur_open = mapper.open_neighbor_count(mem, px, py)
                    hp_pct_s = raw_to_display_hp(p._pHitPoints) / float(max(1, raw_to_display_hp(p._pMaxHP)))
                    non_shaman_aggro = [
                        m for m in aggro_monsters if "shaman" not in (m.name or "").lower()
                    ]
                    best_pull: tuple[int, int] | None = None
                    best_key = (-1, -1, -1, -1.0, -1)
                    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                        nx, ny = px + dx, py + dy
                        cand = (nx, ny)
                        if cand in monster_positions or not mem_is_walkable_step(mem, cand):
                            continue
                        if not mapper.is_diag_clear(mem, px, py, dx, dy, monster_positions):
                            continue
                        cand_sdist2 = (nx - sx_avg) ** 2 + (ny - sy_avg) ** 2
                        if cand_sdist2 <= cur_sdist2 + 1e-6:
                            continue
                        adj_c = sum(1 for mx, my in monster_positions if max(abs(mx - nx), abs(my - ny)) <= 1)
                        if adj_c >= 2:
                            continue
                        open_c = mapper.open_neighbor_count(mem, nx, ny)
                        if (
                            p._pClass == HeroClass.ROGUE
                            and cur_open <= 3
                            and open_c >= 4
                            and not mapper.is_behind_doorway_funnel(mem, nx, ny, monster_positions)
                            and len(non_shaman_aggro) >= 2
                        ):
                            continue
                        if (
                            cur_open <= 2
                            and open_c >= 4
                            and not mapper.is_behind_doorway_funnel(mem, nx, ny, monster_positions)
                        ):
                            if hp_pct_s < 0.55 or sum(
                                1
                                for m in non_shaman_aggro
                                if max(abs(int(m.x) - nx), abs(int(m.y) - ny))
                                < max(abs(int(m.x) - px), abs(int(m.y) - py))
                            ) >= 2:
                                continue
                        _non_res_aggro = sum(
                            1
                            for m in aggro_monsters
                            if not any(
                                sub in (m.name or "").lower()
                                for sub in ("fallen", "carver", "devil kin", "dark one", "shaman")
                            )
                        )
                        if (
                            len(aggro_monsters) >= 4
                            and _non_res_aggro >= 1
                            and open_c >= 4
                            and not mapper.is_behind_doorway_funnel(mem, nx, ny, monster_positions)
                        ):
                            continue
                        is_chk_c = 1 if mapper.is_doorway_choke(mem, nx, ny) else 0
                        vis_c = 1 if cand in mem.visited_tiles else 0
                        key = (is_chk_c, -adj_c, -open_c, cand_sdist2, vis_c)
                        if key > best_key:
                            best_key = key
                            best_pull = cand
                    if (
                        best_pull is not None
                        and p._pClass == HeroClass.ROGUE
                        and max(abs(best_pull[0] - sx_avg), abs(best_pull[1] - sy_avg)) <= 6.0
                    ):
                        self._shaman_stall_ticks = 10
                    else:
                        self._shaman_stall_ticks = 0
                    if best_pull is not None:
                        self._shaman_stall_retreat_ticks = 30
                        self.is_retreating = True
                        self._moves_since_attack += 1
                        return cmd_move(best_pull[0], best_pull[1])
        else:
            self._shaman_stall_pos = None
            self._shaman_stall_ticks = 0
        if not in_funnel and len(aggro_monsters) >= 2:
            self._shaman_stall_retreat_ticks = 0

        # Fast-path single adjacent melee engagement when holding choke/funnel or isolated 1v1
        if (
            not has_ranged
            and self._shaman_stall_retreat_ticks == 0
            and len(adjacent_monsters) == 1
            and (in_funnel or len(aggro_monsters) == 1)
        ):
            m_only = adjacent_monsters[0]
            prev_t = self._last_target_index
            self._reset_combat_timers()
            self._last_target_index = m_only.index
            self._swings_on_target = (self._swings_on_target + 1) if prev_t == m_only.index else 1
            return cmd_attack_monster(m_only.index)
        hp_pct = raw_to_display_hp(p._pHitPoints) / float(max(1, raw_to_display_hp(p._pMaxHP)))

        # Path-aware reachability filtering via single bounded BFS ('Dijkstra map')
        far_shamans = [
            m
            for m in candidate_monsters
            if "shaman" in m.name.lower()
            and 7 < max(abs(int(m.x) - px), abs(int(m.y) - py)) <= 11
        ]
        open_path_len: dict[int, int] = {}
        need_bfs = bool(far_shamans)
        for m in aggro_monsters:
            dist = max(abs(int(m.x) - px), abs(int(m.y) - py))
            if dist <= 1:
                open_path_len[m.index] = 1
            else:
                need_bfs = True
        if need_bfs:
            bfs_dists = mapper.bounded_bfs_distances(
                mem,
                (px, py),
                max_dist=12 if far_shamans else 10,
                monster_positions=monster_positions,
                record_monster_hits=True,
            )
            for m in aggro_monsters + far_shamans:
                if m.index in open_path_len:
                    continue
                md = bfs_dists.get((int(m.x), int(m.y)))
                if md is not None:
                    open_path_len[m.index] = md

        reachable_aggro = [
            m for m in aggro_monsters if m.index in open_path_len and open_path_len[m.index] <= 10
        ]
        reachable_nearby = [
            m for m in aggro_monsters if m.index in open_path_len and open_path_len[m.index] <= 4
        ]
        los_ranged_targets = [
            m
            for m in aggro_monsters
            if has_ranged
            and max(abs(int(m.x) - px), abs(int(m.y) - py)) <= 7
            and mapper.has_missile_los(mem, (px, py), (int(m.x), int(m.y)))
        ]

        def _ray_blocked_by_mob(tx_r: int, ty_r: int) -> bool:
            steps_r = max(abs(tx_r - px), abs(ty_r - py))
            if steps_r <= 1:
                return False
            dx_r = tx_r - px
            dy_r = ty_r - py
            inv_r = 1.0 / float(steps_r)
            return any(
                (int(round(px + dx_r * (s * inv_r))), int(round(py + dy_r * (s * inv_r)))) in monster_positions
                for s in range(1, steps_r)
            )

        # Record aggroed monsters for bounded pre-firing around open corners/doorways when pulled
        for m in aggro_monsters:
            prev_mem = self._pulled_monster_memory.get(m.index)
            mx_n, my_n = int(m.x), int(m.y)
            moved_closer = False
            if prev_mem is not None:
                pmx, pmy, _pttl, _pmov = prev_mem
                if (mx_n, my_n) != (pmx, pmy) and max(abs(mx_n - px), abs(my_n - py)) < max(abs(pmx - px), abs(pmy - py)):
                    moved_closer = True
            self._pulled_monster_memory[m.index] = (mx_n, my_n, 10, moved_closer)

        # If nearby mobs exist behind grated walls or closed doors, shoot through clear missile LOS first
        if aggro_monsters and not reachable_aggro and not adjacent_monsters:
            if los_ranged_targets:
                los_target = min(
                    los_ranged_targets,
                    key=lambda mm: (max(abs(int(mm.x) - px), abs(int(mm.y) - py)), mm.index),
                )
                if has_bow:
                    self._last_target_index = los_target.index
                    self._moves_since_attack = 0
                    return cmd_attack_monster(los_target.index)
                los_spell = self._ranged_spell_choice(p, items_by_id=items_by_id, target=los_target, nearby_pack=len(los_ranged_targets))
                if los_spell is not None:
                    sp_id, sp_type = los_spell
                    if p._pRSpell != sp_id or p._pRsplType != sp_type:
                        return cmd_set_spell(sp_id, sp_type)
                    self._last_target_index = los_target.index
                    self._moves_since_attack = 0
                    return cmd_cast_monster(los_target.index)

            # Bounded pre-fire (<= 2 shots) only when a pulled monster is actively approaching along an open path
            if has_ranged and self._pulled_monster_memory:
                live_ids = {m.index for m in active_monsters}
                for mid_p, (mx_p, my_p, _ttl_p, moved_p) in sorted(
                    self._pulled_monster_memory.items(),
                    key=lambda kv: max(abs(kv[1][0] - px), abs(kv[1][1] - py)),
                ):
                    if not moved_p or mid_p not in live_ids or self._prefire_shots_on_mob.get(mid_p, 0) >= 2:
                        continue
                    if max(abs(mx_p - px), abs(my_p - py)) > 6:
                        continue
                    p_in = mapper.astar_path(mem, (mx_p, my_p), (px, py), monster_positions=set(), allow_closed_doors=False)
                    if p_in is None or not (2 <= len(p_in) <= 5):
                        continue
                    pred_tile = p_in[1]
                    if (
                        pred_tile != (px, py)
                        and max(abs(pred_tile[0] - px), abs(pred_tile[1] - py)) <= 6
                        and mapper.has_missile_los(mem, (px, py), pred_tile)
                    ):
                        if has_bow:
                            self._prefire_shots_on_mob[mid_p] = self._prefire_shots_on_mob.get(mid_p, 0) + 1
                            self._moves_since_attack = 0
                            return cmd_attack_xy(pred_tile[0], pred_tile[1])
                        pre_spell = self._ranged_spell_choice(p, items_by_id=items_by_id, nearby_pack=1)
                        if pre_spell is not None:
                            sp_id, sp_type = pre_spell
                            if p._pRSpell != sp_id or p._pRsplType != sp_type:
                                return cmd_set_spell(sp_id, sp_type)
                            self._prefire_shots_on_mob[mid_p] = self._prefire_shots_on_mob.get(mid_p, 0) + 1
                            self._moves_since_attack = 0
                            return cmd_cast_xy(pred_tile[0], pred_tile[1])

            # Check if stepping 1-2 tiles opens a clear ranged LOS angle (e.g. through a grate) before opening a door
            if has_ranged:
                for m in sorted(aggro_monsters, key=lambda mm: max(abs(mm.x - px), abs(mm.y - py))):
                    if max(abs(int(m.x) - px), abs(int(m.y) - py)) <= 8:
                        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                            cand = (px + dx, py + dy)
                            if (
                                cand not in monster_positions
                                and mapper.is_safe_walkable(mem, cand)
                                and max(abs(int(m.x) - cand[0]), abs(int(m.y) - cand[1])) <= 7
                                and mapper.has_missile_los(mem, cand, (int(m.x), int(m.y)))
                            ):
                                return cmd_move(cand[0], cand[1])

            for m in sorted(aggro_monsters, key=lambda mm: max(abs(mm.x - px), abs(mm.y - py))):
                if max(abs(int(m.x) - px), abs(int(m.y) - py)) <= 6:
                    p_door = mapper.astar_path(
                        mem,
                        (px, py),
                        (int(m.x), int(m.y)),
                        monster_positions=monster_positions - {(int(m.x), int(m.y))},
                        allow_closed_doors=True,
                    )
                    if p_door is not None and len(p_door) <= 9:
                        door = mem.doors.get(p_door[1])
                        if door is not None and door[1] == 0:
                            return cmd_operate_object(door[0])
            self._active_choke_goal = None
            return None

        bd_monsters = [m for m in candidate_monsters if BLACK_DEATH_SUBSTR in m.name.lower()]
        adj_bd = [m for m in bd_monsters if max(abs(m.x - px), abs(m.y - py)) <= 1]
        if not adj_bd:
            self._bd_adj_kite_fails = 0
        bd_aggro = [m for m in bd_monsters if m.index in open_path_len and open_path_len[m.index] <= 6]
        close_bd = [
            m
            for m in bd_monsters
            if max(abs(int(m.x) - px), abs(int(m.y) - py)) <= 3
            and m.index in open_path_len
            and open_path_len[m.index] <= 3
        ]

        _sh_id_c = p.InvBody[EquipSlot.RIGHTHAND] if len(p.InvBody) > EquipSlot.RIGHTHAND else -1
        _sh_it_c = items_by_id.get(_sh_id_c) if (_sh_id_c >= 0 and items_by_id is not None) else None
        has_active_shield = (
            p._pClass in {HeroClass.WARRIOR, HeroClass.ROGUE}
            and _sh_it_c is not None
            and _sh_it_c._itype == ItemType.SHIELD
            and (_sh_it_c._iMaxDur == DUR_INDESTRUCTIBLE or _sh_it_c._iMaxDur <= 0 or _sh_it_c._iDurability > 0)
        )

        # Committed choke retreat hysteresis: follow committed choke tile to completion
        if self._active_choke_goal is not None:
            if (
                (px, py) == self._active_choke_goal
                or self._choke_commit_ticks <= 0
                or (
                    in_choke
                    and mapper.open_neighbor_count(mem, px, py)
                    <= mapper.open_neighbor_count(mem, self._active_choke_goal[0], self._active_choke_goal[1])
                )
                or not reachable_aggro
                or self._active_choke_goal in monster_positions
            ):
                self._active_choke_goal = None
                self._choke_commit_ticks = 0
                self._retreat_cooldown = 12
            else:
                path_commit = mapper.astar_path(
                    mem, (px, py), self._active_choke_goal, monster_positions=monster_positions
                )
                if path_commit is not None and 2 <= len(path_commit) <= 12:
                    max_retreat_stride = 1 if adjacent_monsters else min(3, config.move_step_stride)
                    nxt = mapper.pick_move_target(
                        mem,
                        path_commit,
                        max_stride=max_retreat_stride,
                        monster_positions=monster_positions,
                    )
                    diag_ok = (
                        nxt is not None
                        and (
                            not adjacent_monsters
                            or abs(nxt[0] - px) != 1
                            or abs(nxt[1] - py) != 1
                            or mapper.is_diag_clear(mem, px, py, nxt[0] - px, nxt[1] - py, monster_positions)
                        )
                    )
                    if nxt is not None and diag_ok and nxt not in mem.forbidden_adjacent:
                        nxt_adj = sum(
                            1 for mx, my in monster_positions if max(abs(mx - nxt[0]), abs(my - nxt[1])) <= 1
                        )
                        nxt_open8 = mapper.open_neighbor_count(mem, nxt[0], nxt[1])
                        if has_active_shield and adjacent_monsters:
                            shield_commit_ok = nxt_adj < len(adjacent_monsters) and (
                                len(adjacent_monsters) != 2
                                or len(reachable_nearby) >= 4
                                or hp_pct < 0.45
                                or nxt_adj == 0
                                or (nxt_open8 <= 2 and nxt_adj <= 1)
                            ) and (
                                has_ranged
                                or len(adjacent_monsters) != 1
                                or nxt_adj == 0
                            )
                        else:
                            shield_commit_ok = nxt_adj <= max(1, len(adjacent_monsters))
                        if shield_commit_ok:
                            if self._last_retreat_pos == (px, py):
                                self._retreat_stall_ticks += 1
                            else:
                                self._last_retreat_pos = (px, py)
                                self._retreat_stall_ticks = 1
                            retreat_stall_limit = 3 if config.wait_while_busy else 2
                            if self._retreat_stall_ticks <= retreat_stall_limit:
                                self._choke_commit_ticks -= 1
                                self._retreat_streak += 1
                                self.is_retreating = True
                                return cmd_move(nxt[0], nxt[1])
                            self._active_choke_goal = None
                            self._choke_commit_ticks = 0
                            self._retreat_cooldown = 20
                            self._escape_cooldown = 20
                            self._retreat_stall_ticks = 0
                            self._last_retreat_pos = None
                if self._active_choke_goal is not None:
                    self._active_choke_goal = None
                    self._choke_commit_ticks = 0
                    self._retreat_cooldown = 12

        # 1. Proactive Doorway Kiting & Black Death Pack Funnel (path-reachable aggro only)
        in_door_gap = ((px - 1, py) in mem.solid and (px + 1, py) in mem.solid) or (
            (px, py - 1) in mem.solid and (px, py + 1) in mem.solid
        )
        in_tight_choke = in_door_gap or (in_choke and mapper.open_neighbor_count(mem, px, py) <= 3)
        single_healthy_straggler = len(active_monsters) == 1 and not adj_bd and hp_pct > 0.50
        can_retreat_now = (
            self._retreat_cooldown == 0
            or (
                self._escape_cooldown == 0
                and (hp_pct < 0.40 or len(adjacent_monsters) >= 2)
            )
        )
        _ranged_pull_substrs = (
            "archer", "bow", "viper", "spitter", "acid", "succub", "witch",
            "advocate", "mage", "cabalist", "magistrate", "counsellor",
            "shaman", "lightning demon",
        )
        ranged_visible = sum(
            1
            for m in reachable_aggro
            if any(sub in m.name.lower() for sub in _ranged_pull_substrs)
        )
        adj_is_ranged_p = any(
            any(sub in (m.name or "").lower() for sub in _ranged_pull_substrs)
            for m in adjacent_monsters
        )
        safe_to_pull = (
            len(adjacent_monsters) == 0
            or len(adjacent_monsters) >= 2
            or (has_bow and not in_tight_choke and len(reachable_aggro) >= 2)
        )
        has_nearby_shaman = any(
            "shaman" in m.name.lower() and open_path_len.get(m.index, 99) <= 11
            for m in candidate_monsters
        )
        _all_fallen_or_shaman = (
            bool(reachable_aggro)
            and all(
                any(
                    sub in (m.name or "").lower()
                    for sub in ("fallen", "carver", "devil kin", "dark one", "shaman")
                )
                for m in reachable_aggro
            )
            and not any(m.unique for m in reachable_aggro)
        )
        _ranged_non_shaman = sum(
            1
            for m in active_monsters
            if "shaman" not in (m.name or "").lower()
            and any(
                sub in (m.name or "").lower()
                for sub in (
                    "archer", "bow", "viper", "spitter", "acid", "succub",
                    "witch", "advocate", "mage", "counsel", "magistrate",
                )
            )
            and max(abs(int(m.x) - px), abs(int(m.y) - py)) <= 8
        )
        _shaman_open_dist = min(
            (open_path_len.get(m.index, 99) for m in candidate_monsters if "shaman" in (m.name or "").lower()),
            default=99,
        )
        _close_fallen_d2 = any(
            "shaman" not in (m.name or "").lower()
            and max(abs(int(m.x) - px), abs(int(m.y) - py)) <= 2
            for m in reachable_aggro
        )
        fallen_flee_shaman_rush = (
            self._fallen_flee_window > 0
            and len(adjacent_monsters) == 0
            and hp_pct >= 0.45
            and _all_fallen_or_shaman
            and _ranged_non_shaman == 0
            and _shaman_open_dist <= 7
            and not _close_fallen_d2
        )
        can_rush_shaman = (
            not has_ranged
            and has_nearby_shaman
            and hp_pct >= 0.45
            and (
                (
                    len(reachable_aggro) <= 3
                    and (
                        len(adjacent_monsters) == 0
                        or (len(adjacent_monsters) == 1 and len(reachable_nearby) <= 2)
                    )
                )
                or fallen_flee_shaman_rush
            )
        )
        pull_deeper_corridor = (
            not has_ranged
            and in_choke
            and not in_behind_funnel
            and len(adjacent_monsters) == 0
            and len(reachable_aggro) >= 2
            and mapper.open_neighbor_count(mem, px, py) >= 3
        )
        should_pull_to_choke = (
            config.use_doorway_kiting
            and self._corner_ambush_ticks == 0
            and self._shaman_stall_retreat_ticks == 0
            and (not in_funnel or pull_deeper_corridor)
            and not (
                in_door_gap
                and (has_ranged or mapper.open_neighbor_count(mem, px, py) <= 3)
                and len(adjacent_monsters) <= 1
                and hp_pct >= 0.45
            )
            and not single_healthy_straggler
            and not can_rush_shaman
            and can_retreat_now
            and safe_to_pull
            and self._retreat_streak < 5
            and (
                ranged_visible >= 2
                or (
                    not has_ranged
                    and (
                        len(reachable_nearby) >= 2
                        or len(reachable_aggro) >= 2
                        or (config.avoid_black_death_melee and len(bd_aggro) >= 1 and len(reachable_aggro) >= 2)
                    )
                )
                or (has_ranged and (len(reachable_nearby) >= 2 or len(reachable_aggro) >= 2))
            )
        )
        if should_pull_to_choke:
            choke_tile = mapper.find_nearest_doorway_choke(
                mem, px, py, monster_positions, allow_behind_funnel=(not has_ranged)
            )
            if choke_tile is not None and choke_tile != (px, py):
                path = mapper.astar_path(mem, (px, py), choke_tile, monster_positions=monster_positions)
                max_pull_len = 8 if adjacent_monsters else (6 if pull_deeper_corridor else 11)
                if path is not None and 2 <= len(path) <= max_pull_len and path[1] not in mem.forbidden_adjacent:
                    step1_adj = sum(
                        1 for mx, my in monster_positions if max(abs(mx - path[1][0]), abs(my - path[1][1])) <= 1
                    )
                    step1_open8 = mapper.open_neighbor_count(mem, path[1][0], path[1][1])
                    choke_open8 = mapper.open_neighbor_count(mem, choke_tile[0], choke_tile[1])
                    choke_is_behind_funnel = (
                        not has_ranged
                        and mapper.is_behind_doorway_funnel(mem, choke_tile[0], choke_tile[1], monster_positions)
                    )
                    deeper_ok = (not pull_deeper_corridor) or (
                        (choke_open8 <= 2 or choke_is_behind_funnel) and step1_adj == 0
                    )
                    if has_active_shield and adjacent_monsters:
                        pull_step_ok = step1_adj < len(adjacent_monsters) and (
                            len(adjacent_monsters) != 2
                            or len(reachable_nearby) >= 4
                            or hp_pct < 0.45
                            or step1_adj == 0
                            or (step1_open8 <= 2 and step1_adj <= 1)
                        ) and (
                            has_ranged
                            or len(adjacent_monsters) != 1
                            or step1_adj == 0
                        )
                    else:
                        better_funnel_step = (
                            len(adjacent_monsters) >= 2
                            and step1_adj <= len(adjacent_monsters)
                            and step1_open8 < mapper.open_neighbor_count(mem, px, py)
                        )
                        pull_step_ok = (
                            not adjacent_monsters
                            or (
                                (not has_ranged and len(adjacent_monsters) == 1 and step1_adj == 0)
                                or ((has_ranged or len(adjacent_monsters) != 1) and (step1_adj < len(adjacent_monsters) or better_funnel_step))
                            )
                        )
                    if deeper_ok and pull_step_ok:
                        turns_corner = len(path) >= 3 and (
                            (path[2][0] - path[1][0], path[2][1] - path[1][1])
                            != (path[1][0] - path[0][0], path[1][1] - path[0][1])
                        )
                        max_retreat_stride = (
                            1
                            if (adjacent_monsters or turns_corner or ranged_visible >= 1)
                            else min(3, config.move_step_stride)
                        )
                        nxt = mapper.pick_move_target(
                            mem,
                            path,
                            max_stride=max_retreat_stride,
                            monster_positions=monster_positions,
                        )
                        step = nxt if nxt is not None else path[1]
                        step_diag_ok = (
                            not adjacent_monsters
                            or abs(step[0] - px) != 1
                            or abs(step[1] - py) != 1
                            or mapper.is_diag_clear(
                                mem, px, py, step[0] - px, step[1] - py, monster_positions
                            )
                        )
                        if step_diag_ok and step not in mem.forbidden_adjacent:
                            if self._last_retreat_pos == (px, py):
                                self._retreat_stall_ticks += 1
                            else:
                                self._last_retreat_pos = (px, py)
                                self._retreat_stall_ticks = 1
                            retreat_stall_limit = 3 if config.wait_while_busy else 2
                            if self._retreat_stall_ticks <= retreat_stall_limit:
                                dest_repeats = self._retreat_dest_counts.get(choke_tile, 0) + 1
                                self._retreat_dest_counts[choke_tile] = dest_repeats
                                if dest_repeats >= (6 if p._pClass == HeroClass.ROGUE else 3):
                                    self._retreat_cooldown = 40
                                    self._escape_cooldown = 20
                                    self._active_choke_goal = None
                                    self._choke_commit_ticks = 0
                                    self._retreat_stall_ticks = 0
                                    self._last_retreat_pos = None
                                else:
                                    self._active_choke_goal = choke_tile
                                    self._choke_commit_ticks = 24 if config.wait_while_busy else 14
                                    self._retreat_streak += 1
                                    self.is_retreating = True
                                    return cmd_move(step[0], step[1])
                            else:
                                self._retreat_cooldown = 20
                                self._escape_cooldown = 20
                                self._retreat_stall_ticks = 0
                                self._last_retreat_pos = None
        self._retreat_streak = 0

        # Active surround escape when cornered in open space (never retreats blindly into fog)
        if (
            (not has_ranged or (p._pClass == HeroClass.ROGUE and not in_tight_choke and self._moves_since_attack <= 1))
            and self._escape_cooldown == 0
            and mapper.open_neighbor_count(mem, px, py) >= 4
            and (
                len(adjacent_monsters) >= 3
                or (len(adjacent_monsters) >= 2 and (hp_pct < 0.70 or has_ranged))
            )
        ):
            escape_step = self._find_surround_escape_step(
                mapper, mem, px, py, monster_positions, current_adj=len(adjacent_monsters)
            )
            if escape_step is not None and (has_ranged or has_active_shield):
                esc_adj = sum(
                    1
                    for mx, my in monster_positions
                    if max(abs(mx - escape_step[0]), abs(my - escape_step[1])) <= 1
                )
                esc_open8 = mapper.open_neighbor_count(mem, escape_step[0], escape_step[1])
                if has_active_shield:
                    if len(adjacent_monsters) == 2 and hp_pct >= 0.45 and len(reachable_nearby) <= 3:
                        if not (esc_adj == 0 or (esc_open8 <= 2 and esc_adj <= 1)):
                            escape_step = None
                    elif not (
                        esc_adj <= 1
                        or esc_adj <= len(adjacent_monsters) - 2
                        or (esc_open8 <= 3 and esc_adj < len(adjacent_monsters))
                    ):
                        escape_step = None
                elif not (
                    esc_adj <= 1
                    or esc_adj <= len(adjacent_monsters) - 2
                    or esc_open8 <= 3
                ):
                    escape_step = None
            if escape_step is not None:
                if self._last_escape_pos == (px, py):
                    self._escape_fail_ticks += 1
                else:
                    self._last_escape_pos = (px, py)
                    self._escape_fail_ticks = 1
                limit_esc = 4 if config.wait_while_busy else 2
                if self._escape_fail_ticks <= limit_esc:
                    self._moves_since_attack += 1
                    self._bd_kite_cooldown = max(self._bd_kite_cooldown, 1)
                    self.is_retreating = True
                    return cmd_move(escape_step[0], escape_step[1])
                self._escape_cooldown = 8 if len(adjacent_monsters) >= 4 else 16
                self._escape_fail_ticks = 0

        self._retreat_stall_ticks = 0
        self._last_retreat_pos = None

        # Rogue doorway pullback & firing-through-doorway ambush (with timeout + blind wake-up shots into the dark)
        if p._pClass == HeroClass.ROGUE and has_bow and config.use_doorway_kiting:
            ranged_pack_no_melee = ranged_visible >= 2 and not any(
                max(abs(int(m.x) - px), abs(int(m.y) - py)) <= 5
                and not any(sub in (m.name or "").lower() for sub in _ranged_pull_substrs)
                for m in reachable_aggro
            )
            # Cancel ambush if an enemy gets adjacent or cooldown is active
            if adjacent_monsters:
                if self._rogue_door_ambush is not None:
                    self._rogue_door_ambush = None
            elif self._rogue_door_ambush is not None:
                d_tile, e_pos, ticks_left = self._rogue_door_ambush
                if ticks_left <= 0:
                    # Timeout: enemy didn't walk forward -> move forward and grab another
                    self._rogue_door_ambush = None
                    self._rogue_door_cooldown = 35
                elif not los_ranged_targets:
                    # No enemy currently in LoS: either finish backing up through the doorway or fire wake-up shots into the dark
                    pull_tile = self._find_rogue_door_pullback(
                        mapper, mem, px, py, d_tile, e_pos, monster_positions
                    )
                    d_to_door = max(abs(px - d_tile[0]), abs(py - d_tile[1]))
                    self._rogue_door_ambush = (d_tile, e_pos, ticks_left - 1)
                    if pull_tile is not None and (px, py) != pull_tile and d_to_door < 2:
                        p_back = mapper.astar_path(mem, (px, py), pull_tile, monster_positions=monster_positions)
                        if p_back is not None and 2 <= len(p_back) <= 6:
                            self._moves_since_attack += 1
                            self.is_retreating = True
                            return cmd_move(p_back[1][0], p_back[1][1])
                    if (
                        self._rogue_door_blind_shots < 2
                        and self._rogue_door_shot_cd == 0
                        and d_to_door >= 2
                        and mapper.has_missile_los(mem, (px, py), d_tile)
                    ):
                        blind_tile = self._find_rogue_door_blind_target(mapper, mem, px, py, d_tile)
                        if blind_tile is not None:
                            self._rogue_door_blind_shots += 1
                            self._rogue_door_shot_cd = 14
                            self._moves_since_attack = 0
                            return cmd_attack_xy(blind_tile[0], blind_tile[1])
                    if d_to_door >= 2 and mapper.has_missile_los(mem, (px, py), d_tile):
                        # Hold behind the doorway waiting for enemies to walk into arrows
                        if self._rogue_door_blind_shots >= 2 and ticks_left <= 10:
                            self._rogue_door_ambush = None
                            self._rogue_door_cooldown = 35
                        else:
                            self.holding_choke = True
                            return None
                    else:
                        self._rogue_door_ambush = None
                        self._rogue_door_cooldown = 20
                else:
                    # Enemy IS in LoS! If we're still standing inside or past the doorway, back up through it first.
                    d_to_door = max(abs(px - d_tile[0]), abs(py - d_tile[1]))
                    pull_tile = self._find_rogue_door_pullback(
                        mapper, mem, px, py, d_tile, e_pos, monster_positions
                    )
                    if pull_tile is not None and (px, py) != pull_tile and d_to_door < 2:
                        p_back = mapper.astar_path(mem, (px, py), pull_tile, monster_positions=monster_positions)
                        if p_back is not None and 2 <= len(p_back) <= 6:
                            self._rogue_door_ambush = (d_tile, e_pos, ticks_left - 1)
                            self._moves_since_attack += 1
                            self.is_retreating = True
                            return cmd_move(p_back[1][0], p_back[1][1])
                    # Positioned behind the doorway with LoS: keep ticking timeout down & let normal bow firing shoot!
                    self._rogue_door_ambush = (d_tile, e_pos, ticks_left - 1)
            elif (
                self._rogue_door_cooldown == 0
                and not adjacent_monsters
                and los_ranged_targets
                and not in_tight_choke
                and not ranged_pack_no_melee
            ):
                # Rogue stepped through a doorway and spotted an enemy: check for a doorway behind her to back through
                nearest_m = min(
                    los_ranged_targets,
                    key=lambda mm: max(abs(int(mm.x) - px), abs(int(mm.y) - py)),
                )
                e_pos = (int(nearest_m.x), int(nearest_m.y))
                found_door: tuple[int, int] | None = None
                best_dd = 999
                for ddx in range(-3, 4):
                    for ddy in range(-3, 4):
                        cand_d = (px + ddx, py + ddy)
                        if cand_d == (px, py) or not mapper.is_true_doorway(mem, cand_d[0], cand_d[1]):
                            continue
                        dd = max(abs(ddx), abs(ddy))
                        if dd < best_dd and mapper.has_missile_los(mem, (px, py), cand_d):
                            # Ensure player is on the same side as or inside the doorway relative to enemy
                            pull_c = self._find_rogue_door_pullback(
                                mapper, mem, px, py, cand_d, e_pos, monster_positions
                            )
                            if pull_c is not None and pull_c != (px, py):
                                best_dd = dd
                                found_door = cand_d
                if found_door is not None:
                    pull_t = self._find_rogue_door_pullback(
                        mapper, mem, px, py, found_door, e_pos, monster_positions
                    )
                    if pull_t is not None and max(abs(px - found_door[0]), abs(py - found_door[1])) <= 3:
                        p_back = mapper.astar_path(mem, (px, py), pull_t, monster_positions=monster_positions)
                        if p_back is not None and 2 <= len(p_back) <= 7:
                            self._rogue_door_ambush = (found_door, e_pos, 45)
                            self._rogue_door_blind_shots = 0
                            self._rogue_door_shot_cd = 6
                            self._moves_since_attack += 1
                            self.is_retreating = True
                            return cmd_move(p_back[1][0], p_back[1][1])
            elif (
                self._rogue_door_cooldown == 0
                and not adjacent_monsters
                and mapper.is_true_doorway(mem, px, py)
                and (los_ranged_targets or reachable_aggro)
                and not ranged_pack_no_melee
            ):
                # Standing right in the doorway and sees an enemy: back up through it and fire through!
                m_ref = min(
                    (los_ranged_targets or reachable_aggro),
                    key=lambda mm: max(abs(int(mm.x) - px), abs(int(mm.y) - py)),
                )
                e_pos = (int(m_ref.x), int(m_ref.y))
                pull_t = self._find_rogue_door_pullback(
                    mapper, mem, px, py, (px, py), e_pos, monster_positions
                )
                if pull_t is not None and pull_t != (px, py):
                    p_back = mapper.astar_path(mem, (px, py), pull_t, monster_positions=monster_positions)
                    if p_back is not None and 2 <= len(p_back) <= 6:
                        self._rogue_door_ambush = ((px, py), e_pos, 45)
                        self._rogue_door_blind_shots = 0
                        self._rogue_door_shot_cd = 6
                        self._moves_since_attack += 1
                        self.is_retreating = True
                        return cmd_move(p_back[1][0], p_back[1][1])

        # Hold an already-occupied doorway choke while monsters visibly close in
        heal_pots_left = sum(
            1
            for iid in list(p.SpdList) + list(p.InvList)
            if iid >= 0 and items_by_id is not None and iid in items_by_id and items_by_id[iid]._iMiscId in HEALING_POTION_MISC_IDS
        )
        ranged_los_count = sum(
            1
            for m in reachable_aggro
            if any(sub in (m.name or "").lower() for sub in _ranged_pull_substrs)
            and mapper.has_missile_los(mem, (px, py), (int(m.x), int(m.y)))
        )
        if (
            config.hold_doorway_choke
            and not (p._pClass == HeroClass.ROGUE and has_bow)
            and ((not has_ranged) or ((has_bow or p._pClass == HeroClass.SORCERER) and not los_ranged_targets))
            and in_funnel
            and not adjacent_monsters
            and not can_rush_shaman
            and not (config.avoid_black_death_melee and close_bd)
            and not (
                reachable_aggro
                and all(any(sub in m.name.lower() for sub in HIGH_PRIORITY_MOB_SUBSTRS) for m in reachable_aggro)
            )
            and not (
                not has_ranged
                and ranged_los_count >= 1
                and (
                    ranged_los_count >= 2
                    or (
                        reachable_aggro
                        and all(
                            any(sub in m.name.lower() for sub in _ranged_pull_substrs)
                            for m in reachable_aggro
                        )
                    )
                )
            )
            and (
                len(reachable_aggro) >= 2
                or (
                    not has_ranged
                    and len(aggro_monsters) >= 2
                    and (in_behind_funnel or (in_choke and mapper.open_neighbor_count(mem, px, py) <= 2))
                )
                or (
                    mapper.is_true_doorway(mem, px, py)
                    and len(reachable_aggro) >= 1
                    and (hp_pct < 0.75 or len(active_monsters) >= 2)
                )
            )
            and self._choke_hold_ticks < config.choke_hold_max_ticks
            and bool(reachable_aggro or aggro_monsters)
        ):
            _hold_targets = reachable_aggro if reachable_aggro else aggro_monsters
            cur_min_dist = min(max(abs(int(m.x) - px), abs(int(m.y) - py)) for m in _hold_targets)
            if self._last_choke_min_dist is not None and cur_min_dist >= self._last_choke_min_dist:
                self._choke_stall_ticks += 1
            else:
                self._choke_stall_ticks = 0
            self._last_choke_min_dist = cur_min_dist
            if self._choke_stall_ticks >= config.choke_stall_limit:
                self._choke_hold_ticks = config.choke_hold_max_ticks + 10
            else:
                self._choke_hold_ticks += 1
                self.holding_choke = True
                if not has_ranged and self._preswing_streak < 3:
                    preswing = self._find_melee_preswing_tile(mem, px, py, _hold_targets, monster_positions)
                    if preswing is not None:
                        self._preswing_streak += 1
                        self._moves_since_attack = 0
                        return cmd_attack_xy(preswing[0], preswing[1])
                if not has_ranged and p._pClass == HeroClass.ROGUE:
                    snipe_cands = [
                        (max(abs(int(m.x) - px), abs(int(m.y) - py)), int(m.index), m)
                        for m in active_monsters
                        if 2 <= max(abs(int(m.x) - px), abs(int(m.y) - py)) <= 7
                        and mapper.has_missile_los(mem, (px, py), (int(m.x), int(m.y)))
                        and not _ray_blocked_by_mob(int(m.x), int(m.y))
                    ]
                    if snipe_cands:
                        snipe_cands.sort(
                            key=lambda item: (
                                0
                                if (
                                    BLACK_DEATH_SUBSTR in (item[2].name or "").lower()
                                    or any(sub in (item[2].name or "").lower() for sub in HIGH_PRIORITY_MOB_SUBSTRS)
                                )
                                else 1,
                                item[0],
                                item[1],
                            )
                        )
                        d_snipe, _, m_snipe = snipe_cands[0]
                        snipe_pack = sum(
                            1
                            for m in candidate_monsters
                            if max(abs(int(m.x) - int(m_snipe.x)), abs(int(m.y) - int(m_snipe.y))) <= 3
                        )
                        snipe_choice = self._rogue_premelee_spell_choice(
                            p,
                            items_by_id=items_by_id,
                            target=m_snipe,
                            nearby_pack=snipe_pack,
                            target_dist=d_snipe,
                            has_bow=False,
                            hp_pct=hp_pct,
                            heal_pots_left=heal_pots_left,
                            ranged_visible=ranged_visible,
                        )
                        if snipe_choice is not None:
                            sp_id, sp_type = snipe_choice
                            if p._pRSpell != sp_id or p._pRsplType != sp_type:
                                return cmd_set_spell(sp_id, sp_type)
                            self._last_target_index = m_snipe.index
                            self._moves_since_attack = 0
                            return cmd_cast_monster(m_snipe.index)
                return None

        if adjacent_monsters:
            self._choke_hold_ticks = 0
            self._last_choke_min_dist = None
            self._choke_stall_ticks = 0
            self._preswing_streak = 0
            self._corner_ambush_ticks = 0

        # Doorway pull-and-close reset: shut an adjacent open door to split/recover from packs or under-geared Unique fights
        _lh_id_cb = p.InvBody[EquipSlot.LEFTHAND] if len(p.InvBody) > EquipSlot.LEFTHAND else -1
        _lh_item_cb = items_by_id.get(_lh_id_cb) if (_lh_id_cb >= 0 and items_by_id is not None) else None
        _lh_max_dam_cb = int(_lh_item_cb._iMaxDam) if _lh_item_cb is not None else 0
        rogue_undergeared_l1 = (
            p._pClass == HeroClass.ROGUE
            and has_bow
            and int(frame.currlevel) == 1
            and _lh_max_dam_cb <= 4
            and int(p._pLevel) <= 2
            and heal_pots_left <= 3
        )
        should_close_door_reset = (
            (not has_ranged or has_bow)
            and not adjacent_monsters
            and (
                (hp_pct < 0.42 and len(reachable_aggro) >= 3)
                or (
                    p._pClass == HeroClass.ROGUE
                    and has_bow
                    and (
                        (hp_pct < 0.62 and (len(reachable_aggro) >= 2 or any(m.unique for m in reachable_aggro)))
                        or (rogue_undergeared_l1 and any(m.unique for m in reachable_aggro))
                    )
                )
            )
        )
        if should_close_door_reset:
            for (dx_d, dy_d), (oidx_d, dstate_d) in mem.doors.items():
                if dstate_d == 1 and max(abs(dx_d - px), abs(dy_d - py)) == 1 and (dx_d, dy_d) not in monster_positions:
                    if all(
                        ((m.x - px) * (dx_d - px) + (m.y - py) * (dy_d - py)) >= 0
                        for m in reachable_aggro[:3]
                    ):
                        if rogue_undergeared_l1:
                            for m_u in reachable_aggro:
                                if m_u.unique:
                                    self._ignored_monsters[m_u.index] = 120
                        self._rogue_door_ambush = None
                        return cmd_operate_object(oidx_d)

        # Corner-ambush hold: once tucked behind a corner with 0 LoS to ranged kiters,
        # wait briefly so their chase AI pulls them around the corner 1-by-1.
        if (not has_ranged or ((has_bow or p._pClass == HeroClass.SORCERER) and not los_ranged_targets)) and not adjacent_monsters and self._corner_ambush_ticks > 0:
            _ranged_substrs_ambush = (
                "archer", "bow", "viper", "spitter", "acid", "succub", "witch",
                "advocate", "mage", "cabalist", "magistrate", "counsellor",
                "shaman", "lightning demon",
            )
            ranged_ambush = [
                m for m in reachable_aggro
                if any(sub in m.name.lower() for sub in _ranged_substrs_ambush)
            ]
            melee_closing_open = (
                not has_ranged
                and not in_funnel
                and mapper.open_neighbor_count(mem, px, py) >= 4
                and any(
                    max(abs(int(m.x) - px), abs(int(m.y) - py)) <= 3
                    and not any(sub in m.name.lower() for sub in _ranged_substrs_ambush)
                    for m in reachable_aggro
                )
            )
            if not ranged_ambush or melee_closing_open:
                self._corner_ambush_ticks = 0
                if not has_ranged:
                    self._archer_los_break_cd = 32
            else:
                ambush_los = sum(1 for m in ranged_ambush if mapper.has_missile_los(mem, (px, py), (int(m.x), int(m.y))))
                min_r_dist = min(max(abs(int(m.x) - px), abs(int(m.y) - py)) for m in ranged_ambush)
                if ambush_los > 0 and (has_bow or min_r_dist <= 3):
                    # Kiter just popped into LoS / around the corner — shoot or pounce!
                    self._corner_ambush_ticks = 0
                elif ambush_los == 0 and min_r_dist <= 8:
                    self._corner_ambush_ticks -= 1
                    if not has_ranged and self._corner_ambush_ticks <= 0:
                        self._archer_los_break_cd = 32
                    if not has_ranged:
                        preswing_a = self._find_melee_preswing_tile(mem, px, py, reachable_aggro, monster_positions)
                        if preswing_a is not None:
                            self._moves_since_attack = 0
                            return cmd_attack_xy(preswing_a[0], preswing_a[1])
                    self.holding_choke = True
                    return None
                else:
                    self._corner_ambush_ticks = 0
                    if not has_ranged:
                        self._archer_los_break_cd = 32

        # Corner & L-Bend LoS-breaking vs ranged packs (archers, spitters, witches, advocates)
        # For melee Warrior, also break LoS when 2+ ranged mobs have line of sight (including from
        # straight corridors/doorway mouths for strict 0-LoS cover) or with 1 non-ranged melee mob adjacent
        # so melee mobs follow around the corner and archers switch to chase AI.
        _ranged_substrs_los = (
            "archer", "bow", "viper", "spitter", "acid", "succub", "witch",
            "advocate", "mage", "cabalist", "magistrate", "counsellor",
            "shaman", "lightning demon",
        )
        adj_is_ranged = any(
            any(sub in (m.name or "").lower() for sub in _ranged_substrs_los)
            for m in adjacent_monsters
        )
        melee_los_break_ok = (not has_ranged) and self._archer_los_break_cd == 0 and (
            (not adjacent_monsters and (ranged_visible >= 2 or (ranged_visible >= 1 and hp_pct < 0.55)))
            or (len(adjacent_monsters) == 1 and not adj_is_ranged and ranged_visible >= 2 and not in_choke and not in_door_gap)
        )
        if (
            self._bd_kite_cooldown == 0
            and (
                melee_los_break_ok
                or (
                    has_ranged
                    and not adjacent_monsters
                    and (
                        (not in_choke and not in_door_gap and (ranged_visible >= 3 or (ranged_visible >= 2 and hp_pct < 0.85) or (ranged_visible >= 1 and hp_pct < 0.45)))
                        or (has_bow and (ranged_visible >= 2 or (ranged_visible >= 1 and hp_pct < 0.65)) and self._moves_since_attack == 0)
                        or (ranged_visible >= 2 and hp_pct < 0.72 and self._moves_since_attack == 0)
                    )
                )
                or (
                    has_bow
                    and len(adjacent_monsters) == 1
                    and ranged_visible >= 2
                    and self._moves_since_attack == 0
                    and not any(
                        any(sub in (m.name or "").lower() for sub in ("butcher", "leoric", "skeleton king", "lazarus", "diablo"))
                        for m in adjacent_monsters
                    )
                )
            )
        ):
            ranged_mobs = [
                m for m in reachable_aggro
                if any(sub in m.name.lower() for sub in _ranged_substrs_los)
            ]
            cur_los_count = sum(1 for m in ranged_mobs if mapper.has_missile_los(mem, (px, py), (int(m.x), int(m.y))))
            if ranged_mobs and cur_los_count > 0:
                require_zero_los = (not has_ranged) and (in_choke or in_door_gap)
                # 1-tile immediate corner break / pie-slicing (prefer 0 LoS, else strictly fewer archers in LoS)
                best_1: tuple[int, int] | None = None
                best_1_los = cur_los_count
                for dx_c, dy_c in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                    cand = (px + dx_c, py + dy_c)
                    if cand in monster_positions or not mem_is_walkable_step(mem, cand):
                        continue
                    if adjacent_monsters:
                        if cand not in mem.visited_tiles:
                            continue
                        if not mapper.is_diag_clear(mem, px, py, dx_c, dy_c, monster_positions):
                            continue
                        cand_adj = sum(
                            1 for mx, my in monster_positions if max(abs(mx - cand[0]), abs(my - cand[1])) <= 1
                        )
                        if cand_adj > 1:
                            continue
                    elif cand not in mem.visited_tiles and mapper.is_near_fog(mem, cand, radius=1):
                        continue
                    cand_los = sum(1 for m in ranged_mobs if mapper.has_missile_los(mem, cand, (int(m.x), int(m.y))))
                    if require_zero_los:
                        cand_ok = cand_los == 0
                    else:
                        cand_ok = cand_los < best_1_los and (cand_los == 0 or (cur_los_count >= 2 and cand_los <= 1))
                    if cand_ok:
                        best_1_los = cand_los
                        best_1 = cand
                        if cand_los == 0:
                            break
                if best_1 is not None:
                    self._bd_kite_cooldown = 2
                    if has_ranged:
                        self._moves_since_attack += 1
                    if best_1_los == 0:
                        if not has_ranged:
                            self._corner_ambush_ticks = 28
                        elif has_bow:
                            self._corner_ambush_ticks = 14
                    elif not has_ranged:
                        self._archer_los_break_cd = 12 if (ranged_visible >= 2 and hp_pct < 0.65) else 32
                    self.is_retreating = True
                    return cmd_move(best_1[0], best_1[1])
                # 2-6 tile (2-7 in choke) L-corner / doorway retreat against archer/caster packs (avoid long 0%-block death marches)
                if ranged_visible >= 2:
                    if not has_ranged and in_choke:
                        max_cd_l = 7
                        max_path_l = 8
                    else:
                        max_cd_l = 6
                        max_path_l = 7
                    best_corner: tuple[int, int] | None = None
                    best_ckey: tuple[int, int] = (cur_los_count, 99)
                    for cand in mem.visited_tiles:
                        cd = max(abs(cand[0] - px), abs(cand[1] - py))
                        if not (2 <= cd <= max_cd_l):
                            continue
                        if cand in monster_positions or not mem_is_walkable_step(mem, cand):
                            continue
                        if adjacent_monsters:
                            cand_adj = sum(
                                1 for mx, my in monster_positions if max(abs(mx - cand[0]), abs(my - cand[1])) <= 1
                            )
                            if cand_adj > 1:
                                continue
                        cand_los = sum(1 for m in ranged_mobs if mapper.has_missile_los(mem, cand, (int(m.x), int(m.y))))
                        if require_zero_los:
                            cand_ok = cand_los == 0
                        else:
                            cand_ok = cand_los < cur_los_count and (cand_los == 0 or cand_los <= 1)
                        if cand_ok:
                            ckey = (cand_los, cd)
                            if ckey < best_ckey:
                                best_ckey = ckey
                                best_corner = cand
                    if best_corner is not None:
                        p_l = mapper.astar_path(mem, (px, py), best_corner, monster_positions=monster_positions)
                        if p_l is not None and 2 <= len(p_l) <= max_path_l and p_l[1] not in mem.forbidden_adjacent:
                            step1_l = p_l[1]
                            step1_ok = True
                            if adjacent_monsters:
                                step1_adj = sum(
                                    1 for mx, my in monster_positions if max(abs(mx - step1_l[0]), abs(my - step1_l[1])) <= 1
                                )
                                step1_ok = (
                                    step1_adj <= 1
                                    and mapper.is_diag_clear(mem, px, py, step1_l[0] - px, step1_l[1] - py, monster_positions)
                                )
                            if step1_ok:
                                turns_corner_l = len(p_l) >= 3 and (
                                    (p_l[2][0] - p_l[1][0], p_l[2][1] - p_l[1][1])
                                    != (p_l[1][0] - p_l[0][0], p_l[1][1] - p_l[0][1])
                                )
                                nxt_l = mapper.pick_move_target(
                                    mem,
                                    p_l,
                                    max_stride=(
                                        1
                                        if (adjacent_monsters or turns_corner_l or ranged_visible >= 1)
                                        else min(3, config.move_step_stride)
                                    ),
                                    monster_positions=monster_positions,
                                )
                                step_l = nxt_l if nxt_l is not None else step1_l
                                self._bd_kite_cooldown = 2
                                if has_ranged:
                                    self._moves_since_attack += 1
                                if best_ckey[0] == 0:
                                    if not has_ranged:
                                        self._corner_ambush_ticks = 28
                                    elif has_bow:
                                        self._corner_ambush_ticks = 14
                                elif not has_ranged:
                                    self._archer_los_break_cd = 12 if (ranged_visible >= 2 and hp_pct < 0.65) else 32
                                self.is_retreating = True
                                return cmd_move(step_l[0], step_l[1])
                if not has_ranged:
                    self._archer_los_break_cd = 12 if (ranged_visible >= 2 and hp_pct < 0.65) else 32

        # 2-tick worst-case burst stop-loss gate: disengage before eating fatal multi-mob burst
        # (Disabled for Shield Warrior/Rogue: PM_WALK drops shield block to 0% and triggers chain PM_GOTHIT)
        if (
            frame.currlevel >= 5
            and self._bd_kite_cooldown == 0
            and not has_active_shield
            and (len(adjacent_monsters) >= 1 or (not has_ranged and ranged_visible >= 2))
            and not (in_door_gap and len(adjacent_monsters) <= 1)
        ):
            base_lvl_c = ((max(1, int(frame.currlevel)) - 1) % 16) + 1
            est_hit_c = 10 + base_lvl_c * 2 if base_lvl_c <= 8 else (18 + (base_lvl_c - 8) * 3 if base_lvl_c <= 12 else 28 + (base_lvl_c - 12) * 4)
            if int(frame.gnDifficulty) == 1:
                est_hit_c = est_hit_c * 2 + 1
            elif int(frame.gnDifficulty) >= 2:
                est_hit_c = est_hit_c * 2 + 3
            cur_ehp = raw_to_display_hp(p._pHitPoints) + (raw_to_display_hp(p._pMana) if bool(p.pManaShield) else 0)
            incoming_burst = (len(adjacent_monsters) + ranged_visible) * est_hit_c
            if cur_ehp <= incoming_burst * 1.35:
                threats_burst = [(int(m.x), int(m.y)) for m in (adjacent_monsters if adjacent_monsters else reachable_aggro)]
                burst_kite = self._find_kite_step(
                    mem,
                    px,
                    py,
                    monster_positions,
                    threats_burst,
                    min_threat_dist=2 if adjacent_monsters else 4,
                    mapper=mapper,
                )
                if burst_kite is not None:
                    self._bd_kite_cooldown = 2
                    self.is_retreating = True
                    return cmd_move(burst_kite[0], burst_kite[1])

        # 2. Bounded Ranged Kiting: kite adjacent Black Death, bosses, hurt/crowded Rogues/Sorcerers,
        # and stutter-step away before melee threats close to adjacent range (strictly into cleared tiles)
        heal_pots_left = sum(
            1
            for iid in list(p.SpdList) + list(p.InvList)
            if iid >= 0 and iid in items_by_id and items_by_id[iid]._iMiscId in HEALING_POTION_MISC_IDS
        )
        _major_boss_substrs = ("butcher", "leoric", "skeleton king", "lazarus", "diablo")
        major_boss_adj = any(
            any(sub in (m.name or "").lower() for sub in _major_boss_substrs)
            for m in adjacent_monsters
        )
        leoric_only_adj = (
            len(adjacent_monsters) == 1
            and (
                "leoric" in (adjacent_monsters[0].name or "").lower()
                or "skeleton king" in (adjacent_monsters[0].name or "").lower()
            )
        )
        hold_leoric_doorway = (
            has_bow
            and in_tight_choke
            and leoric_only_adj
            and len(aggro_monsters) >= 2
            and ranged_visible <= 1
        )
        boss_kite = (major_boss_adj and not hold_leoric_doorway) or (
            (not in_tight_choke)
            and any(m.unique for m in adjacent_monsters)
            and (hp_pct < 0.70 or len(adjacent_monsters) >= 2)
        )
        holding_safe_choke = (
            in_tight_choke
            and len(adjacent_monsters) == 1
            and not adj_bd
            and not (config.avoid_black_death_melee and close_bd)
            and (not major_boss_adj or hold_leoric_doorway)
            and ranged_visible <= 1
            and self._shaman_stall_retreat_ticks == 0
        )
        early_rogue_kite = (
            p._pClass == HeroClass.ROGUE
            and 1 <= frame.currlevel <= 4
            and bool(adjacent_monsters)
            and not holding_safe_choke
            and (len(adjacent_monsters) >= 2 or hp_pct < 0.60 or heal_pots_left == 0 or len(reachable_aggro) >= 2)
        )
        kite_scan_radius = 3 if (config.wait_while_busy or heal_pots_left == 0 or hp_pct < 0.55) else 2
        close_melee_threats = [
            m
            for m in reachable_aggro
            if max(abs(int(m.x) - px), abs(int(m.y) - py)) <= kite_scan_radius
            and not any(sub in m.name.lower() for sub in HIGH_PRIORITY_MOB_SUBSTRS)
        ]
        # Jarulf Ch. 5 monster speed/AI tiers (observable via name):
        # - slow (16 ticks/tile vs player 8): zombies/ghouls/rotting/black death -> trivially kitable 1v1
        # - fast (6-8 ticks/tile <= player 8): scavengers/horned/butcher/diablo -> backpedaling loses DPS race
        _slow_melee_substrs = ("zombie", "ghoul", "rotting", BLACK_DEATH_SUBSTR, "flesh eater")
        _fast_melee_substrs = (
            "scavenger", "plague eater", "shadow beast", "bone gasher",
            "horned", "mud runner", "frost charger", "butcher", "diablo",
        )
        def _is_slow_melee(m) -> bool:
            return (not m.unique) and any(sub in (m.name or "").lower() for sub in _slow_melee_substrs)
        def _is_fast_melee(m) -> bool:
            return any(sub in (m.name or "").lower() for sub in _fast_melee_substrs)
        has_slow_close = any(_is_slow_melee(m) for m in close_melee_threats)
        has_boss_close = any(
            any(sub in (m.name or "").lower() for sub in _major_boss_substrs)
            for m in close_melee_threats
        )
        non_fast_close = [m for m in close_melee_threats if not _is_fast_melee(m)]
        only_fast_close = bool(close_melee_threats) and not non_fast_close
        open_space_now = mapper.open_neighbor_count(mem, px, py) >= 4
        proactive_ranged_kite = (
            has_ranged
            and not adjacent_monsters
            and not in_choke
            and not in_door_gap
            and self._moves_since_attack == 0
            and bool(close_melee_threats)
            and (
                has_boss_close
                or (open_space_now and has_slow_close)
                or (
                    not (only_fast_close and len(close_melee_threats) == 1 and hp_pct >= 0.45 and heal_pots_left > 0)
                    and (
                        (hp_pct < 0.55 and len(close_melee_threats) >= 1)
                        or (heal_pots_left == 0 and hp_pct < 0.78 and len(close_melee_threats) >= 1)
                        or (not config.wait_while_busy and len(close_melee_threats) >= 2)
                        or (
                            p._pClass == HeroClass.ROGUE
                            and open_space_now
                            and (
                                (1 <= frame.currlevel <= 2 and len(close_melee_threats) >= 2)
                                or sum(
                                    1
                                    for m in close_melee_threats
                                    if max(abs(int(m.x) - px), abs(int(m.y) - py)) <= 2
                                )
                                >= 2
                            )
                        )
                    )
                )
            )
        )
        adj_kite_needed = (
            (not holding_safe_choke)
            and (
                len(adjacent_monsters) >= 2
                or (
                    bool(adjacent_monsters)
                    and (hp_pct < 0.60 or heal_pots_left == 0 or len(reachable_aggro) >= 2)
                )
            )
        )
        bd_adj_can_kite = bool(adj_bd and self._bd_adj_kite_fails == 0)
        non_adj_close_bd = [m for m in close_bd if max(abs(int(m.x) - px), abs(int(m.y) - py)) >= 2]
        bd_kite_now = bool(
            config.avoid_black_death_melee
            and (bd_adj_can_kite or (not adj_bd and non_adj_close_bd and self._moves_since_attack == 0))
        )
        if has_ranged and (
            bd_kite_now
            or (
                self._bd_kite_cooldown == 0
                and self._moves_since_attack == 0
                and (early_rogue_kite or boss_kite or adj_kite_needed or proactive_ranged_kite)
            )
        ):
            if bd_kite_now:
                threats = [(int(m.x), int(m.y)) for m in (adj_bd if bd_adj_can_kite else non_adj_close_bd)]
                min_bd_d = min(max(abs(px - tx), abs(py - ty)) for tx, ty in threats)
                min_d_kite = 2 if bd_adj_can_kite else (4 if min_bd_d >= 3 else 3)
                req_clear_kite = (not bd_adj_can_kite) and (min_bd_d >= 3) and hp_pct >= 0.35
                avoid_chokes_kite = False
            else:
                threats = (
                    [(int(m.x), int(m.y)) for m in adjacent_monsters]
                    if adjacent_monsters
                    else [(int(m.x), int(m.y)) for m in close_melee_threats]
                )
                min_d_kite = 2 if adjacent_monsters else 3
                req_clear_kite = hp_pct >= 0.35
                avoid_chokes_kite = bool(
                    major_boss_adj
                    or any(
                        any(sub in (m.name or "").lower() for sub in _major_boss_substrs)
                        for m in close_melee_threats
                    )
                )
            kite_steps = min(3, max(2, config.move_step_stride)) if config.wait_while_busy else 1
            best_kite = self._find_kite_step(
                mem,
                px,
                py,
                monster_positions,
                threats,
                min_threat_dist=min_d_kite,
                require_cleared=req_clear_kite,
                max_steps=kite_steps,
                mapper=mapper,
                avoid_chokes=avoid_chokes_kite,
            )
            if best_kite is None and bd_kite_now and not bd_adj_can_kite:
                best_kite = self._find_kite_step(
                    mem,
                    px,
                    py,
                    monster_positions,
                    threats,
                    min_threat_dist=2,
                    require_cleared=False,
                    max_steps=kite_steps,
                    mapper=mapper,
                    avoid_chokes=avoid_chokes_kite,
                )
            if best_kite is None and len(adjacent_monsters) >= 2 and not in_tight_choke:
                best_kite = self._find_surround_escape_step(
                    mapper, mem, px, py, monster_positions, current_adj=len(adjacent_monsters)
                )
            if best_kite is not None:
                self._bd_kite_cooldown = 1 if config.wait_while_busy else (3 if (early_rogue_kite or boss_kite) else 2)
                self._moves_since_attack += 1
                if bd_adj_can_kite:
                    self._bd_adj_kite_fails += 1
                    self._bd_adj_kite_pos = (px, py)
                self.is_retreating = True
                return cmd_move(best_kite[0], best_kite[1])

        # 3. Priority Targeting: Black Death -> Stalemate rotate -> Casters -> Squishy fast-kills -> Focus
        is_boss_fight = (frame.currlevel == 16) or any(m.unique for m in candidate_monsters)
        target_pool = reachable_aggro if reachable_aggro else candidate_monsters

        def _is_summoner(m) -> bool:
            lname = m.name.lower()
            return "leoric" in lname or "skeleton king" in lname or "shaman" in lname

        def _is_high_priority_caster(m) -> bool:
            lname = m.name.lower()
            return any(sub in lname for sub in HIGH_PRIORITY_MOB_SUBSTRS)

        def _is_squishy_fast_kill(m) -> bool:
            if m.unique:
                return False
            lname = m.name.lower()
            return any(sub in lname for sub in SQUISHY_FAST_KILL_SUBSTRS)

        if (
            not has_ranged
            and len(adjacent_monsters) >= 2
            and self._last_target_index is not None
            and self._swings_on_target >= config.melee_stalemate_swings
        ):
            cur_adj_target = next(
                (m for m in adjacent_monsters if m.index == self._last_target_index),
                None,
            )
            if cur_adj_target is not None and not _is_summoner(cur_adj_target):
                self._stalemate_avoid[self._last_target_index] = 40
                self._swings_on_target = 0

        def threat_key(m) -> tuple[int, int, int, int, int, int, int]:
            dist = max(abs(m.x - px), abs(m.y - py))
            eff_dist = open_path_len.get(m.index, dist + 2)
            if config.avoid_black_death_melee and BLACK_DEATH_SUBSTR in m.name.lower():
                if has_ranged:
                    bd_prio = 0 if dist <= 7 else 2
                else:
                    bd_prio = 0 if eff_dist <= 2 else (1 if eff_dist <= 5 else 2)
            else:
                bd_prio = 2
            stalemate_prio = 1 if m.index in self._stalemate_avoid else 0
            boss_prio = 0 if (is_boss_fight and m.unique) else 1
            caster_prio = (
                0
                if (
                    _is_high_priority_caster(m)
                    and (
                        eff_dist <= 5
                        or (
                            (has_bow or p._pClass == HeroClass.ROGUE)
                            and dist <= 7
                            and mapper.has_missile_los(mem, (px, py), (int(m.x), int(m.y)))
                            and not _ray_blocked_by_mob(int(m.x), int(m.y))
                        )
                    )
                )
                else 1
            )
            focus_prio = 0 if m.index == self._last_target_index else 1
            return (bd_prio, stalemate_prio, boss_prio, caster_prio, eff_dist, focus_prio, m.index)

        nearby_shaman = next(
            (
                m
                for m in sorted(candidate_monsters, key=lambda mm: open_path_len.get(mm.index, 99))
                if "shaman" in m.name.lower() and open_path_len.get(m.index, 99) <= 11
            ),
            None,
        )
        if (
            not has_ranged
            and nearby_shaman is not None
            and can_rush_shaman
            and (
                not adjacent_monsters
                or (
                    "shaman" not in adjacent_monsters[0].name.lower()
                    and not (config.avoid_black_death_melee and BLACK_DEATH_SUBSTR in adjacent_monsters[0].name.lower())
                )
            )
        ):
            target = nearby_shaman
        elif (not has_ranged or has_bow) and adjacent_monsters:
            target = min(
                adjacent_monsters,
                key=lambda m: (
                    0 if (config.avoid_black_death_melee and BLACK_DEATH_SUBSTR in m.name.lower()) else 1,
                    1 if m.index in self._stalemate_avoid else 0,
                    0 if (len(adjacent_monsters) >= 3 and hp_pct < 0.75 and _is_squishy_fast_kill(m)) else 1,
                    0 if _is_summoner(m) else 1,
                    0 if _is_high_priority_caster(m) else 1,
                    0 if (len(adjacent_monsters) >= 2 and _is_squishy_fast_kill(m)) else 1,
                    (1 if m.unique else 0) if len(adjacent_monsters) >= 2 else (0 if m.unique else 1),
                    0 if m.index == self._last_target_index else 1,
                    m.index,
                ),
            )
        elif (has_bow or p._pClass == HeroClass.SORCERER) and not adjacent_monsters and los_ranged_targets:
            target = min(
                los_ranged_targets,
                key=lambda m: (
                    0 if (config.avoid_black_death_melee and BLACK_DEATH_SUBSTR in m.name.lower()) else 1,
                    0 if (_is_summoner(m) and not _ray_blocked_by_mob(int(m.x), int(m.y))) else 1,
                    0 if (_is_high_priority_caster(m) and not _ray_blocked_by_mob(int(m.x), int(m.y))) else 1,
                    0 if max(abs(int(m.x) - px), abs(int(m.y) - py)) <= 3 else 1,
                    threat_key(m),
                ),
            )
        else:
            target = min(target_pool, key=threat_key)
        tdist = max(abs(target.x - px), abs(target.y - py))

        # Chase-stall blacklist so unreachable or fleeing monsters never lock movement
        if tdist > 1:
            if target.index == self._chase_target_index:
                if tdist < self._chase_best_dist:
                    self._chase_best_dist = tdist
                    self._chase_stall_ticks = 0
                else:
                    self._chase_stall_ticks += 1
            else:
                self._chase_target_index = target.index
                self._chase_best_dist = tdist
                self._chase_stall_ticks = 0
            stall_limit = 55 if config.wait_while_busy else 10
            if self._chase_stall_ticks >= stall_limit:
                self._ignored_monsters[target.index] = 60
                self._chase_target_index = None
                self._chase_best_dist = 999
                self._chase_stall_ticks = 0
                alt_pool = [m for m in target_pool if m.index != target.index]
                if not alt_pool:
                    return None
                target = min(alt_pool, key=threat_key)
                tdist = max(abs(target.x - px), abs(target.y - py))
        else:
            self._chase_target_index = None
            self._chase_best_dist = 999
            self._chase_stall_ticks = 0

        # Cast Stone Curse once on dangerous non-Diablo Uniques, Black Death, or Hell elites when mana is plentiful
        _stone_elites = (
            "blood knight",
            "steel lord",
            "advocate",
            "magistrate",
            "counsellor",
            "balrog",
            "lava lord",
            "snow witch",
        )
        t_lname = (target.name or "").lower()
        if (
            p._pClass in {HeroClass.SORCERER, HeroClass.ROGUE}
            and (p._pClass != HeroClass.ROGUE or len(adjacent_monsters) <= 1)
            and self._stone_curse_cooldown == 0
            and bool(int(p._pMemSpells) & (1 << (SpellID.STONE_CURSE - 1)))
            and raw_to_display_hp(p._pMana) >= 50
            and tdist <= 6
            and "diablo" not in t_lname
            and (
                target.unique
                or BLACK_DEATH_SUBSTR in t_lname
                or any(sub in t_lname for sub in _stone_elites)
            )
        ):
            if p._pRSpell != SpellID.STONE_CURSE or p._pRsplType != SpellType.SPELL:
                return cmd_set_spell(SpellID.STONE_CURSE, SpellType.SPELL)
            self._stone_curse_cooldown = 25
            self._moves_since_attack = 0
            self._bd_adj_kite_fails = 0
            return cmd_cast_monster(target.index)

        # Cast Fire Wall once in doorway/choke against >= 2 approaching non-fire-immune monsters
        if (
            p._pClass == HeroClass.SORCERER
            and self._fire_wall_cooldown == 0
            and (in_choke or in_door_gap)
            and len(reachable_aggro) >= 2
            and 2 <= tdist <= 5
            and bool(int(p._pMemSpells) & (1 << (SpellID.FIREWALL - 1)))
            and raw_to_display_hp(p._pMana) >= 36
            and not any(sub in t_lname for sub in FIRE_IMMUNE_SUBSTRS)
        ):
            if p._pRSpell != SpellID.FIREWALL or p._pRsplType != SpellType.SPELL:
                return cmd_set_spell(SpellID.FIREWALL, SpellType.SPELL)
            self._fire_wall_cooldown = 35
            self._moves_since_attack = 0
            self._bd_adj_kite_fails = 0
            return cmd_cast_monster(target.index)

        # Strict ranged discipline: cast best element-aware spell / Staff charges or fire Bow rather than melee swinging
        nearby_pack = sum(
            1
            for m in candidate_monsters
            if max(abs(int(m.x) - int(target.x)), abs(int(m.y) - int(target.y))) <= 3
        )
        spell_choice = (
            self._ranged_spell_choice(
                p,
                items_by_id=items_by_id,
                target=target,
                nearby_pack=nearby_pack,
                target_dist=tdist,
            )
            if can_cast_firebolt
            else None
        )
        if spell_choice is not None and not has_bow and tdist <= 7 and (
            tdist <= 1 or mapper.has_missile_los(mem, (px, py), (int(target.x), int(target.y)))
        ):
            sp_id, sp_type = spell_choice
            if p._pRSpell != sp_id or p._pRsplType != sp_type:
                return cmd_set_spell(sp_id, sp_type)
            self._bd_kite_cooldown = max(0, self._bd_kite_cooldown - 1)
            self._last_target_index = target.index
            self._moves_since_attack = 0
            self._bd_adj_kite_fails = 0
            return cmd_cast_monster(target.index)

        if (
            p._pClass == HeroClass.ROGUE
            and tdist <= 7
            and (len(adjacent_monsters) == 0 or has_bow)
            and mapper.has_missile_los(mem, (px, py), (int(target.x), int(target.y)))
            and not _ray_blocked_by_mob(int(target.x), int(target.y))
        ):
            rogue_sp = self._rogue_premelee_spell_choice(
                p,
                items_by_id=items_by_id,
                target=target,
                nearby_pack=nearby_pack,
                target_dist=tdist,
                has_bow=has_bow,
                hp_pct=hp_pct,
                heal_pots_left=heal_pots_left,
                ranged_visible=ranged_visible,
            )
            if rogue_sp is not None:
                sp_id, sp_type = rogue_sp
                if p._pRSpell != sp_id or p._pRsplType != sp_type:
                    return cmd_set_spell(sp_id, sp_type)
                self._bd_kite_cooldown = max(0, self._bd_kite_cooldown - 1)
                self._last_target_index = target.index
                self._moves_since_attack = 0
                self._bd_adj_kite_fails = 0
                return cmd_cast_monster(target.index)

        if has_bow and tdist <= 7 and (
            tdist <= 1 or mapper.has_missile_los(mem, (px, py), (int(target.x), int(target.y)))
        ):
            self._bd_kite_cooldown = max(0, self._bd_kite_cooldown - 1)
            self._last_target_index = target.index
            self._moves_since_attack = 0
            self._bd_adj_kite_fails = 0
            return cmd_attack_monster(target.index)

        if tdist <= 1:
            self._bd_kite_cooldown = max(0, self._bd_kite_cooldown - 1)
            self._preswing_streak = 0
            self._swings_on_target = (self._swings_on_target + 1) if self._last_target_index == target.index else 1
            self._last_target_index = target.index
            self._moves_since_attack = 0
            self._bd_adj_kite_fails = 0
            self._retreat_dest_counts.clear()
            return cmd_attack_monster(target.index)

        # Shift pre-swing vs approaching melee mob at dist == 2 (lands first-strike hit-recovery stunlock)
        if (
            not has_ranged
            and tdist == 2
            and self._preswing_streak < 3
            and (in_funnel or len(aggro_monsters) == 1)
        ):
            tname_l = (target.name or "").lower()
            is_ranged_kiter = any(
                sub in tname_l
                for sub in ("archer", "bow", "viper", "spitter", "acid", "succub", "witch", "advocate", "shaman")
            )
            if not is_ranged_kiter and BLACK_DEATH_SUBSTR not in tname_l:
                preswing = self._find_melee_preswing_tile(mem, px, py, [target], monster_positions)
                if preswing is not None:
                    self._preswing_streak += 1
                    self._last_target_index = target.index
                    self._moves_since_attack = 0
                    return cmd_attack_xy(preswing[0], preswing[1])
        elif tdist != 2:
            self._preswing_streak = 0

        # Kiter corner-pinning: angle around ranged kiters to herd them into walls/corners
        if not has_ranged and 2 <= tdist <= 5:
            tname_pin = (target.name or "").lower()
            if any(sub in tname_pin for sub in ("archer", "bow", "viper", "spitter", "acid", "succub", "witch", "advocate", "shaman")):
                pin_step = self._find_kiter_pin_step(mapper, mem, px, py, int(target.x), int(target.y), monster_positions)
                if pin_step is not None:
                    self._bd_kite_cooldown = max(0, self._bd_kite_cooldown - 1)
                    self._last_target_index = target.index
                    return cmd_move(pin_step[0], pin_step[1])

        # Path toward monster, opening any closed door along the route
        bd_adj_avoid: set[tuple[int, int]] = set()
        if config.avoid_black_death_melee and has_ranged:
            for bm in candidate_monsters:
                if BLACK_DEATH_SUBSTR in (bm.name or "").lower():
                    bx, by = int(bm.x), int(bm.y)
                    for ox_b in (-1, 0, 1):
                        for oy_b in (-1, 0, 1):
                            if ox_b == 0 and oy_b == 0:
                                continue
                            bp = (bx + ox_b, by + oy_b)
                            if bp != (px, py) and bp != (int(target.x), int(target.y)):
                                bd_adj_avoid.add(bp)
        path = None
        used_bd_avoid = False
        if bd_adj_avoid:
            path = mapper.astar_path(
                mem,
                (px, py),
                (int(target.x), int(target.y)),
                monster_positions=(monster_positions | bd_adj_avoid) - {(int(target.x), int(target.y))},
                allow_closed_doors=True,
            )
            used_bd_avoid = path is not None
        if path is None:
            path = mapper.astar_path(
                mem,
                (px, py),
                (int(target.x), int(target.y)),
                monster_positions=monster_positions - {(int(target.x), int(target.y))},
                allow_closed_doors=True,
            )
        if path is not None and len(path) >= 2:
            first = path[1]
            door = mem.doors.get(first)
            if door is not None and door[1] == 0:
                return cmd_operate_object(door[0])
            if first in monster_positions:
                m_block = next((m for m in candidate_monsters if (m.x, m.y) == first), None)
                if m_block is not None:
                    self._bd_kite_cooldown = max(0, self._bd_kite_cooldown - 1)
                    self._swings_on_target = (self._swings_on_target + 1) if self._last_target_index == m_block.index else 1
                    self._last_target_index = m_block.index
                    self._bd_adj_kite_fails = 0
                    if spell_choice is not None and not has_bow:
                        sp_id, sp_type = spell_choice
                        if p._pRSpell != sp_id or p._pRsplType != sp_type:
                            return cmd_set_spell(sp_id, sp_type)
                        self._moves_since_attack = 0
                        return cmd_cast_monster(m_block.index)
                    self._moves_since_attack = 0
                    return cmd_attack_monster(m_block.index)
            # Never lunge out of a 1:1 funnel into >= 2 aggro monsters
            if (
                not has_ranged
                and not adjacent_monsters
                and not shaman_nearby
                and not can_rush_shaman
                and self._shaman_stall_retreat_ticks == 0
                and self._choke_stall_ticks < config.choke_stall_limit
                and ranged_los_count < 2
                and len(aggro_monsters) >= 2
                and (
                    in_behind_funnel
                    or (in_choke and mapper.open_neighbor_count(mem, px, py) <= 2)
                )
                and self._choke_hold_ticks < config.choke_hold_max_ticks
            ):
                self._choke_hold_ticks += 1
                self.holding_choke = True
                if self._preswing_streak < 3:
                    preswing_f = self._find_melee_preswing_tile(mem, px, py, aggro_monsters, monster_positions)
                    if preswing_f is not None:
                        self._preswing_streak += 1
                        self._moves_since_attack = 0
                        return cmd_attack_xy(preswing_f[0], preswing_f[1])
                return None
            # Direct melee approach in open line-of-sight prevents walk-stop lag next to monsters
            if (
                not has_ranged
                and tdist <= config.direct_melee_approach_dist
                and len(path) <= config.direct_melee_approach_dist + 2
                and not (tdist >= 2 and ((in_funnel and len(aggro_monsters) >= 2) or len(active_monsters) >= 3))
                and all(
                    step not in mem.forbidden_adjacent
                    and (mem.doors.get(step) is None or mem.doors[step][1] != 0)
                    for step in path[1:-1]
                )
            ):
                self._bd_kite_cooldown = max(0, self._bd_kite_cooldown - 1)
                self._last_target_index = target.index
                self._moves_since_attack = 0
                self._bd_adj_kite_fails = 0
                return cmd_attack_monster(target.index)
            pack_or_choke_caution = (
                len(active_monsters) >= 2
                or len(reachable_aggro) >= 2
                or in_funnel
                or mapper.open_neighbor_count(mem, px, py) <= 4
                or mapper.is_near_fog(mem, (px, py), radius=4)
                or any(
                    mapper.open_neighbor_count(mem, step[0], step[1]) <= 3 or step in mem.doors
                    for step in path[1 : min(len(path), 4)]
                )
            )
            _kiter_substrs = ("archer", "bow", "viper", "spitter", "acid", "succub", "witch", "advocate", "shaman")
            straight_kiter_charge = (
                not has_ranged
                and not adjacent_monsters
                and any(sub in (target.name or "").lower() for sub in _kiter_substrs)
                and not any(
                    max(abs(int(m.x) - px), abs(int(m.y) - py)) <= 3
                    and not any(sub in (m.name or "").lower() for sub in _kiter_substrs)
                    for m in active_monsters
                )
                and not mapper.is_near_fog(mem, (px, py), radius=2)
                and len(path) >= 3
                and (
                    (path[2][0] - path[1][0], path[2][1] - path[1][1])
                    == (path[1][0] - path[0][0], path[1][1] - path[0][1])
                )
            )
            approach_stride = (
                min(2, config.move_step_stride)
                if straight_kiter_charge
                else (
                    1
                    if (
                        (has_ranged and (bd_adj_avoid or mapper.is_near_fog(mem, (px, py), radius=4)))
                        or (not has_ranged and pack_or_choke_caution)
                    )
                    else config.move_step_stride
                )
            )
            nxt = mapper.pick_move_target(
                mem,
                path,
                max_stride=approach_stride,
                monster_positions=(monster_positions | bd_adj_avoid) if used_bd_avoid else monster_positions,
            )
            if nxt is not None:
                return cmd_move(nxt[0], nxt[1])

        if not has_ranged and path is None and tdist > 2:
            self._ignored_monsters[target.index] = 45
            return None

        self._bd_kite_cooldown = max(0, self._bd_kite_cooldown - 1)
        self._last_target_index = target.index
        self._bd_adj_kite_fails = 0
        # Early Sorcerer mana conservation: melee isolated Fallen Ones with staff when healthy and mana & charges are low
        if (
            spell_choice is not None
            and not has_bow
            and p._pClass == HeroClass.SORCERER
            and 1 <= frame.currlevel <= 3
            and tdist <= 1
            and hp_pct >= 0.72
            and len(reachable_aggro) == 1
            and "fallen" in (target.name or "").lower()
            and "shaman" not in (target.name or "").lower()
            and spell_choice[1] == SpellType.SPELL
            and raw_to_display_hp(p._pMana) < raw_to_display_hp(p._pMaxMana) * 0.45
        ):
            self._moves_since_attack = 0
            return cmd_attack_monster(target.index)
        if spell_choice is not None and not has_bow:
            sp_id, sp_type = spell_choice
            if p._pRSpell != sp_id or p._pRsplType != sp_type:
                return cmd_set_spell(sp_id, sp_type)
            self._moves_since_attack = 0
            return cmd_cast_monster(target.index)
        self._moves_since_attack = 0
        return cmd_attack_monster(target.index)

    def _find_surround_escape_step(
        self,
        mapper: FogOfWarMapper,
        mem: FloorMemory,
        px: int,
        py: int,
        monster_positions: set[tuple[int, int]],
        *,
        current_adj: int,
    ) -> tuple[int, int] | None:
        if monster_positions:
            cx_e = sum(mx for mx, _ in monster_positions) / float(len(monster_positions))
            cy_e = sum(my for _, my in monster_positions) / float(len(monster_positions))
        else:
            cx_e, cy_e = float(px), float(py)
        cur_c_dist = max(abs(px - cx_e), abs(py - cy_e))
        if mem.up_stairs is not None:
            ux, uy = mem.up_stairs
            cur_up_dist = max(abs(px - ux), abs(py - uy))
        else:
            ux, uy = 0, 0
            cur_up_dist = 0

        best_step: tuple[int, int] | None = None
        best_key: tuple[int, int, int, int, int, int] | None = None
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
            cand = (px + dx, py + dy)
            if cand in monster_positions or not mem_is_walkable_step(mem, cand):
                continue
            if not mapper.is_diag_clear(mem, px, py, dx, dy, monster_positions):
                continue
            adj_cand = sum(
                1 for mx, my in monster_positions if max(abs(mx - cand[0]), abs(my - cand[1])) <= 1
            )
            if adj_cand >= current_adj:
                continue
            near_fog = mapper.is_near_fog(mem, cand, radius=2)
            visited_rank = 0 if cand in mem.visited_tiles else (2 if near_fog else 1)
            stairs_rank = (
                0
                if (mem.up_stairs is not None and max(abs(cand[0] - ux), abs(cand[1] - uy)) < cur_up_dist)
                else 1
            )
            away_rank = 0 if max(abs(cand[0] - cx_e), abs(cand[1] - cy_e)) > cur_c_dist else 1
            open8 = mapper.open_neighbor_count(mem, cand[0], cand[1])
            key = (adj_cand, visited_rank, stairs_rank, away_rank, open8, 0 if dx == 0 or dy == 0 else 1)
            if best_key is None or key < best_key:
                best_key = key
                best_step = cand
        return best_step

    def _find_kite_step(
        self,
        mem: FloorMemory,
        px: int,
        py: int,
        monster_positions: set[tuple[int, int]],
        threat_positions: list[tuple[int, int]] | tuple[int, int],
        *,
        min_threat_dist: int = 2,
        require_cleared: bool = False,
        max_steps: int = 1,
        mapper: FogOfWarMapper | None = None,
        avoid_chokes: bool = False,
    ) -> tuple[int, int] | None:
        threats = (
            [threat_positions]
            if isinstance(threat_positions, tuple)
            else list(threat_positions)
        )
        if not threats:
            return None

        def _pick_one(cx: int, cy: int, min_d: int, req_clear: bool) -> tuple[int, int] | None:
            if mem.up_stairs is not None:
                ux_k, uy_k = mem.up_stairs
                cur_up_k = max(abs(cx - ux_k), abs(cy - uy_k))
            else:
                ux_k, uy_k = 0, 0
                cur_up_k = 0
            best_tile: tuple[int, int] | None = None
            best_score = -1e9
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                cand = (cx + dx, cy + dy)
                if cand in monster_positions or not mem_is_walkable_step(mem, cand):
                    continue
                if mapper is not None:
                    if not mapper.is_diag_clear(mem, cx, cy, dx, dy, monster_positions):
                        continue
                elif dx != 0 and dy != 0:
                    c1, c2 = (cx + dx, cy), (cx, cy + dy)
                    if not mem_is_walkable_step(mem, c1) or not mem_is_walkable_step(mem, c2):
                        continue
                near_fog = any(
                    (cand[0] + ox, cand[1] + oy) not in mem.seen
                    for ox, oy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1))
                )
                if req_clear and cand not in mem.visited_tiles and near_fog:
                    continue
                adj = sum(1 for mx, my in monster_positions if max(abs(mx - cand[0]), abs(my - cand[1])) <= 1)
                min_dist = min(max(abs(cand[0] - tx), abs(cand[1] - ty)) for tx, ty in threats)
                if min_dist < min_d:
                    continue
                avg_dist = sum(max(abs(cand[0] - tx), abs(cand[1] - ty)) for tx, ty in threats) / float(len(threats))
                open_neighbors = sum(
                    1
                    for ox, oy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1))
                    if (cand[0] + ox, cand[1] + oy) in mem.walkable
                    and (cand[0] + ox, cand[1] + oy) not in monster_positions
                    and (cand[0] + ox, cand[1] + oy) not in mem.forbidden_adjacent
                )
                open_r2 = sum(
                    1
                    for ox in range(-2, 3)
                    for oy in range(-2, 3)
                    if (cand[0] + ox, cand[1] + oy) in mem.walkable
                    and (cand[0] + ox, cand[1] + oy) not in monster_positions
                    and (cand[0] + ox, cand[1] + oy) not in mem.forbidden_adjacent
                )
                visited_bonus = 22.0 if cand in mem.visited_tiles else -22.0
                fog_pen = 45.0 if near_fog else 0.0
                stairs_bonus = 0.0
                if mem.up_stairs is not None:
                    cand_up_k = max(abs(cand[0] - ux_k), abs(cand[1] - uy_k))
                    stairs_bonus = max(-4.0, min(8.0, (cur_up_k - cand_up_k) * 5.0))
                choke_bonus = 0.0
                if avoid_chokes:
                    choke_bonus = -24.0 if open_neighbors <= 3 else (-9.0 if open_neighbors <= 5 else 0.0)
                    room_bonus = open_r2 * 1.35
                else:
                    is_td = mapper is not None and mapper.is_true_doorway(mem, cand[0], cand[1])
                    if is_td:
                        choke_bonus = 14.0
                    elif open_neighbors <= 2:
                        if mapper is not None and any(
                            mapper.is_true_doorway(mem, cand[0] + ox, cand[1] + oy)
                            for ox, oy in ((1, 0), (-1, 0), (0, 1), (0, -1))
                        ):
                            choke_bonus = 6.0
                        else:
                            choke_bonus = -28.0
                    room_bonus = 0.0 if is_td else open_r2 * 0.45
                score = (
                    min_dist * 4.0
                    + avg_dist * 1.5
                    + open_neighbors * 0.8
                    + visited_bonus
                    + stairs_bonus
                    + choke_bonus
                    + room_bonus
                    - fog_pen
                    - adj * 14.0
                )
                if score > best_score:
                    best_score = score
                    best_tile = cand
            return best_tile

        first = _pick_one(px, py, min_threat_dist, require_cleared)
        if first is None or max_steps <= 1:
            return first

        cur = first
        visited_chain = {(px, py), first}
        for _ in range(max_steps - 1):
            if not avoid_chokes and mapper is not None and (
                mapper.is_true_doorway(mem, cur[0], cur[1])
                or (mapper.is_doorway_choke(mem, cur[0], cur[1]) and mapper.open_neighbor_count(mem, cur[0], cur[1]) <= 3)
            ):
                break
            cur_min_d = min(max(abs(cur[0] - tx), abs(cur[1] - ty)) for tx, ty in threats)
            if avoid_chokes:
                nxt = _pick_one(cur[0], cur[1], max(2, cur_min_d), True)
                if nxt is None or nxt in visited_chain:
                    break
                if max(abs(nxt[0] - px), abs(nxt[1] - py)) <= max(abs(cur[0] - px), abs(cur[1] - py)):
                    break
            else:
                nxt = _pick_one(cur[0], cur[1], cur_min_d + 1, True)
                if nxt is None or nxt in visited_chain:
                    break
                if mapper is not None and mapper.open_neighbor_count(mem, cur[0], cur[1]) <= 3 and mapper.open_neighbor_count(mem, nxt[0], nxt[1]) >= 5:
                    break
            nxt_adj = sum(1 for mx, my in monster_positions if max(abs(mx - nxt[0]), abs(my - nxt[1])) <= 1)
            if nxt_adj > 0:
                break
            visited_chain.add(nxt)
            cur = nxt
        return cur

    @staticmethod
    def _find_melee_preswing_tile(
        mem: FloorMemory,
        px: int,
        py: int,
        candidates: list,
        monster_positions: set[tuple[int, int]],
    ) -> tuple[int, int] | None:
        """Predict adjacent arrival tile for an incoming melee mob at dist == 2 to Shift pre-swing."""
        for m in candidates:
            mx, my = int(m.x), int(m.y)
            if max(abs(mx - px), abs(my - py)) != 2:
                continue
            mname_l = (m.name or "").lower()
            if BLACK_DEATH_SUBSTR in mname_l:
                continue
            fx = getattr(m, "futx", None)
            fy = getattr(m, "futy", None)
            if fx is not None and fy is not None:
                fx_i, fy_i = int(fx), int(fy)
                if max(abs(fx_i - px), abs(fy_i - py)) == 1 and (fx_i, fy_i) not in monster_positions and mem_is_walkable_step(mem, (fx_i, fy_i)):
                    return (fx_i, fy_i)
            dx = 0 if mx == px else (1 if mx > px else -1)
            dy = 0 if my == py else (1 if my > py else -1)
            for cand in ((px + dx, py + dy), (px + dx, py), (px, py + dy)):
                if cand != (px, py) and max(abs(cand[0] - px), abs(cand[1] - py)) == 1:
                    if cand not in monster_positions and mem_is_walkable_step(mem, cand):
                        return cand
        return None

    @staticmethod
    def _find_kiter_pin_step(
        mapper: FogOfWarMapper,
        mem: FloorMemory,
        px: int,
        py: int,
        tx: int,
        ty: int,
        monster_positions: set[tuple[int, int]],
    ) -> tuple[int, int] | None:
        """Choose an adjacent step that closes distance while herding a ranged kiter toward walls/corners."""
        cur_dist = max(abs(tx - px), abs(ty - py))
        if cur_dist <= 1:
            return None
        best_step: tuple[int, int] | None = None
        best_score = -1e9
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
            cand = (px + dx, py + dy)
            if cand in monster_positions or not mem_is_walkable_step(mem, cand):
                continue
            if not mapper.is_diag_clear(mem, px, py, dx, dy, monster_positions):
                continue
            nd = max(abs(tx - cand[0]), abs(ty - cand[1]))
            if nd >= cur_dist:
                continue
            # Vector from our candidate tile through the kiter = direction kiter would flee
            push_dx = 0 if tx == cand[0] else (1 if tx > cand[0] else -1)
            push_dy = 0 if ty == cand[1] else (1 if ty > cand[1] else -1)
            flee_tile = (tx + push_dx, ty + push_dy)
            flee_blocked = 1 if (flee_tile in mem.solid or flee_tile in mem.solid_objects or flee_tile in monster_positions) else 0
            flee_open = 0 if flee_blocked else mapper.open_neighbor_count(mem, flee_tile[0], flee_tile[1])
            cand_adj = sum(1 for mx, my in monster_positions if max(abs(mx - cand[0]), abs(my - cand[1])) <= 1)
            # Prefer closing distance AND pushing kiter into blocked/low-openness walls/corners
            score = (cur_dist - nd) * 6.0 + flee_blocked * 5.0 + (8 - flee_open) * 1.1 - max(0, cand_adj - 1) * 8.0
            if score > best_score:
                best_score = score
                best_step = cand
        return best_step


def mem_is_walkable_step(mem: FloorMemory, pos: tuple[int, int]) -> bool:
    if pos not in mem.walkable or pos in mem.forbidden_adjacent or pos in mem.solid_objects:
        return False
    door = mem.doors.get(pos)
    return door is None or door[1] != 0


def mem_open8_fallback(mem: FloorMemory, px: int, py: int) -> int:
    return sum(
        1
        for ox, oy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1))
        if (px + ox, py + oy) not in mem.solid and (px + ox, py + oy) not in mem.solid_objects
    )
