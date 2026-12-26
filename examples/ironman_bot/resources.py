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
    cmd_skill_recharge,
    cmd_skill_repair,
    cmd_toggle_inventory,
    cmd_use_belt_item,
    cmd_use_item,
)
from examples.ironman_bot.config import BotConfig

UNDEAD_MONSTER_SUBSTRS: tuple[str, ...] = (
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

# Authentic Diablo 1 / DevilutionX blocking constants
# BlockChance = pDexterity + CLASS_BLOCK_BONUS - 2 * monster_level
PERFECT_BLOCK_CLASS_BONUS: dict[int, int] = {
    int(HeroClass.WARRIOR): 30,  # 2-frame native block; needs 70 + 2*mlvl DEX
    int(HeroClass.ROGUE): 20,    # 4-frame native block (2 with Fast Block); needs 80 + 2*mlvl DEX
    int(HeroClass.SORCERER): 10, # 6-frame native block (2 with Fast Block); needs 90 + 2*mlvl DEX
}
ISPL_FASTBLOCK = 0x00008000

# Jarulf's Guide Ch. 3.1 base item specs: name -> (min_dam, max_dam, min_ac, max_ac, base_dur)
_D1_BASE_ITEM_STATS: dict[str, tuple[int, int, int, int, int]] = {
    # Bows
    "short bow": (1, 4, 0, 0, 30),
    "hunter's bow": (2, 5, 0, 0, 40),
    "long bow": (1, 6, 0, 0, 35),
    "composite bow": (3, 6, 0, 0, 45),
    "short battle bow": (3, 7, 0, 0, 45),
    "long battle bow": (1, 10, 0, 0, 50),
    "short war bow": (4, 8, 0, 0, 55),
    "long war bow": (1, 14, 0, 0, 60),
    # Swords
    "dagger": (1, 4, 0, 0, 16),
    "short sword": (2, 6, 0, 0, 24),
    "sabre": (1, 8, 0, 0, 45),
    "falchion": (4, 8, 0, 0, 20),
    "scimitar": (3, 7, 0, 0, 28),
    "blade": (3, 8, 0, 0, 30),
    "claymore": (1, 12, 0, 0, 36),
    "long sword": (2, 10, 0, 0, 40),
    "broad sword": (4, 12, 0, 0, 50),
    "bastard sword": (6, 15, 0, 0, 60),
    "two-handed sword": (8, 16, 0, 0, 75),
    "great sword": (10, 20, 0, 0, 100),
    # Maces / Clubs
    "club": (1, 6, 0, 0, 20),
    "mace": (1, 8, 0, 0, 32),
    "morning star": (1, 10, 0, 0, 40),
    "spiked club": (3, 6, 0, 0, 20),
    "war hammer": (5, 9, 0, 0, 50),
    "flail": (2, 12, 0, 0, 36),
    "maul": (6, 20, 0, 0, 50),
    # Axes
    "small axe": (2, 10, 0, 0, 24),
    "axe": (4, 12, 0, 0, 32),
    "large axe": (6, 16, 0, 0, 40),
    "broad axe": (8, 20, 0, 0, 50),
    "battle axe": (10, 25, 0, 0, 60),
    "great axe": (12, 30, 0, 0, 75),
    # Staves
    "short staff": (2, 4, 0, 0, 25),
    "long staff": (4, 8, 0, 0, 35),
    "composite staff": (5, 10, 0, 0, 45),
    "quarter staff": (6, 12, 0, 0, 55),
    "war staff": (8, 16, 0, 0, 75),
    # Body Armor
    "rags": (0, 0, 2, 6, 6),
    "cape": (0, 0, 1, 5, 12),
    "cloak": (0, 0, 3, 7, 18),
    "robe": (0, 0, 4, 7, 24),
    "quilted armor": (0, 0, 7, 10, 30),
    "leather armor": (0, 0, 10, 13, 35),
    "hard leather armor": (0, 0, 11, 14, 40),
    "studded leather armor": (0, 0, 15, 17, 45),
    "ring mail": (0, 0, 17, 20, 50),
    "chain mail": (0, 0, 18, 22, 55),
    "scale mail": (0, 0, 23, 28, 60),
    "breast plate": (0, 0, 20, 24, 80),
    "splint mail": (0, 0, 30, 35, 65),
    "plate mail": (0, 0, 42, 50, 75),
    "field plate": (0, 0, 40, 45, 80),
    "gothic plate": (0, 0, 50, 60, 100),
    "full plate mail": (0, 0, 60, 75, 90),
    # Helms
    "cap": (0, 0, 1, 3, 15),
    "skull cap": (0, 0, 2, 4, 20),
    "helm": (0, 0, 4, 6, 30),
    "full helm": (0, 0, 6, 8, 35),
    "crown": (0, 0, 8, 12, 40),
    "great helm": (0, 0, 10, 15, 60),
    # Shields
    "buckler": (0, 0, 1, 5, 16),
    "small shield": (0, 0, 3, 8, 24),
    "large shield": (0, 0, 5, 10, 32),
    "kite shield": (0, 0, 8, 15, 40),
    "tower shield": (0, 0, 12, 20, 50),
    "gothic shield": (0, 0, 14, 18, 60),
}

_LOW_TIER_BLIND_WEAPONS: frozenset[str] = frozenset({
    "dagger",
    "club",
    "short sword",
    "sabre",
    "scimitar",
    "small axe",
    "short bow",
    "short staff",
})


def _est_raw_item_stats(it: data_pb2.ItemData) -> tuple[int, int, int, int]:
    """Return `(min_dam, max_dam, est_ac, est_dur)`, falling back to base D1 specs when Rule #8 masked."""
    lname = (it._iName or "").strip().lower()
    spec = _D1_BASE_ITEM_STATS.get(lname)
    bmin = int(it._iMinDam) if int(it._iMinDam) > 0 else (spec[0] if spec is not None else 0)
    bmax = int(it._iMaxDam) if int(it._iMaxDam) > 0 else (spec[1] if spec is not None else 0)
    if int(it._iAC) > 0:
        bac = int(it._iAC)
    elif spec is not None and spec[3] > 0:
        bac = spec[2] + ((spec[3] - spec[2]) * 2) // 5
    else:
        bac = 0
    bdur = int(it._iMaxDur) if int(it._iMaxDur) > 0 else (spec[4] if spec is not None else 0)
    return bmin, bmax, bac, bdur


def effective_item_ac(it: data_pb2.ItemData | None) -> int:
    """Compute effective AC matching DevilutionX / simulator percentage `_iPLAC` math."""
    if it is None:
        return 0
    if int(it._iMagical) != ItemQuality.NORMAL and not bool(it._iIdentified):
        return _est_raw_item_stats(it)[2]
    base_ac = int(it._iAC)
    if base_ac <= 0:
        return max(0, int(it._iPLAC))
    return max(0, base_ac + (base_ac * int(it._iPLAC)) // 100)


_RANGED_MONSTER_SUBSTRS: tuple[str, ...] = (
    "archer",
    "bow",
    "spitter",
    "acid",
    "succub",
    "witch",
    "advocate",
    "mage",
    "cabalist",
    "magistrate",
    "counsellor",
    "shaman",
    "lightning demon",
)

IRONMAN_ELITE_UNIQUE_BONUSES: dict[str, float] = {
    "civerb's cudgel": 45.0,
    "helm of sprits": 38.0,
    "helm of spirits": 38.0,
    "stormshield": 38.0,
    "royal circlet": 36.0,
    "veil of steel": 36.0,
    "arkaine's valor": 36.0,
    "naj's light plate": 36.0,
    "dreamflange": 40.0,
    "wizardspike": 34.0,
    "windforce": 42.0,
    "eaglehorn": 38.0,
    "baranar's star": 36.0,
    "schaefer's hammer": 38.0,
    "the cranium basher": 36.0,
    "messerschmidt's reaver": 36.0,
    "the grandfather": 40.0,
    "lightsabre": 34.0,
    "grizzly": 32.0,
    "the butcher's cleaver": 22.0,
    "undead crown": 26.0,
    "holy defender": 26.0,
    "split skull shield": 22.0,
    "flamedart": 22.0,
    "deadly hunter": 24.0,
    "the rift bow": 24.0,
    "gnarled root": 22.0,
    "the mangler": 20.0,
    "shadowhawk": 20.0,
    "constricting ring": 30.0,
    "ring of engagement": 24.0,
}


def unique_item_bonus(it: data_pb2.ItemData | None) -> float:
    """Return Ironman bonus score for game-changing Unique items with hidden affixes."""
    if it is None or int(it._iMagical) != ItemQuality.UNIQUE or not it._iIdentified:
        return 0.0
    lname = ((it._iIName or "") + " " + (it._iName or "")).lower()
    for key, bonus in IRONMAN_ELITE_UNIQUE_BONUSES.items():
        if key in lname:
            return bonus
    return 6.0


def is_fast_block_shield(it: data_pb2.ItemData | None) -> bool:
    """Return True if shield grants Fast Block (2-frame block recovery for all classes)."""
    if it is None or it._itype != ItemType.SHIELD:
        return False
    if int(it._iFlags) & ISPL_FASTBLOCK:
        return True
    lname = ((it._iIName or "") + " " + (it._iName or "")).lower()
    return "blocking" in lname or "stormshield" in lname or "holy defender" in lname


def is_two_handed_weapon(it: data_pb2.ItemData | None) -> bool:
    """Return True if `it` occupies both hands (preventing simultaneous shield equip)."""
    if it is None:
        return False
    if it._itype in {ItemType.AXE, ItemType.BOW, ItemType.STAFF}:
        return True
    if it._itype == ItemType.SWORD:
        lname = ((it._iName or "") + " " + (it._iIName or "")).lower()
        return any(kw in lname for kw in ("two-handed", "great sword", "claymore", "bastard"))
    if it._itype == ItemType.MACE:
        lname = ((it._iName or "") + " " + (it._iIName or "")).lower()
        return "maul" in lname
    return False


def perfect_block_dex_needed(hero_class: int, currlevel: int) -> int:
    """Return total DEX needed for 100% block against typical monsters on `currlevel`."""
    bonus = PERFECT_BLOCK_CLASS_BONUS.get(int(hero_class), 10)
    est_mlvl = max(1, min(30, int(currlevel) * 2))
    return max(0, 100 - bonus + 2 * est_mlvl)


def estimate_block_chance(hero_class: int, dex: int, currlevel: int, has_shield: bool) -> int:
    """Return estimated Diablo 1 block percentage (0..100) for `hero_class` at `dex`."""
    if not has_shield:
        return 0
    bonus = PERFECT_BLOCK_CLASS_BONUS.get(int(hero_class), 10)
    est_mlvl = max(1, min(30, int(currlevel) * 2))
    return max(0, min(100, int(dex) + bonus - 2 * est_mlvl))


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
        self._heal_cast_interrupt_cd: int = 0
        self._last_heal_cast_adj_mana: int | None = None
        self._equip_swap_cooldowns: dict[int, int] = {}
        self._weapon_swap_cooldown: int = 0
        self._rogue_mode_swap_cd: int = 0
        self._seen_mob_floor: tuple[int, int] | None = None
        self._seen_mob_indices: set[int] = set()
        self._floor_undead_seen: int = 0
        self._floor_animal_seen: int = 0
        self._floor_other_seen: int = 0
        self._floor_ranged_seen: int = 0
        self._use_item_attempts: dict[int, int] = {}
        self._unreadable_item_ids: set[int] = set()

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
            self._floor_ranged_seen = 0
        for m in active_monsters:
            idx = int(m.index)
            if idx in self._seen_mob_indices:
                continue
            self._seen_mob_indices.add(idx)
            lname = (m.name or "").lower()
            if any(sub in lname for sub in _RANGED_MONSTER_SUBSTRS):
                self._floor_ranged_seen += 1
            if any(sub in lname for sub in UNDEAD_MONSTER_SUBSTRS):
                self._floor_undead_seen += 1
            elif any(sub in lname for sub in ANIMAL_MONSTER_SUBSTRS):
                self._floor_animal_seen += 1
            else:
                self._floor_other_seen += 1

    def _monster_class_multiplier(self, itype: int, monster_name: str) -> float:
        """Exact Diablo 1 weapon-vs-monster damage modifier (1.5x / 0.5x)."""
        if itype not in {ItemType.MACE, ItemType.SWORD, ItemType.AXE}:
            return 1.0
        lname = monster_name.lower()
        if any(sub in lname for sub in UNDEAD_MONSTER_SUBSTRS):
            return 1.5 if itype == ItemType.MACE else 0.5
        if any(sub in lname for sub in ANIMAL_MONSTER_SUBSTRS):
            return 0.5 if itype == ItemType.MACE else 1.5
        return 1.0

    def _weapon_class_multiplier(self, itype: int, currlevel: int, *, is_rogue: bool = False) -> float:
        """Diablo 1 damage modifier: Maces deal +50% to Undead (-50% Animals); Swords/Axes reverse."""
        if itype not in {ItemType.MACE, ItemType.SWORD, ItemType.AXE}:
            return 1.0
        total = self._floor_undead_seen + self._floor_animal_seen + self._floor_other_seen
        if total >= 4:
            u_frac = self._floor_undead_seen / float(total)
            a_frac = self._floor_animal_seen / float(total)
            o_frac = self._floor_other_seen / float(total)
            if itype == ItemType.MACE:
                return max(0.65, min(1.45, u_frac * 1.45 + a_frac * 0.55 + o_frac * 1.0))
            return max(0.65, min(1.45, u_frac * 0.55 + a_frac * 1.45 + o_frac * 1.0))
        # Default priors by Diablo 1 act depth: Cathedral L1-4 mixes Undead (~33%), Animals (~25%), Demons (~42%)
        if 0 <= currlevel <= 4:
            if is_rogue and currlevel <= 2:
                return 1.04 if itype == ItemType.MACE else 0.96
            return 1.35 if itype == ItemType.MACE else 0.70
        return 1.0

    def has_warrior_type_mismatch(
        self,
        frame: game_pb2.FrameUpdate,
        items_by_id: dict[int, data_pb2.ItemData],
        active_monsters: list,
    ) -> bool:
        """True if Warrior is approaching a mismatched monster race with a healthy bag swap ready."""
        p = self._local_player(frame)
        if p is None or p._pClass not in {HeroClass.WARRIOR, HeroClass.ROGUE} or p.HoldItem >= 0 or not active_monsters:
            return False
        hp_pct = raw_to_display_hp(p._pHitPoints) / float(max(1, raw_to_display_hp(p._pMaxHP)))
        if hp_pct < 0.45:
            return False
        weapon_id = p.InvBody[EquipSlot.LEFTHAND] if len(p.InvBody) > EquipSlot.LEFTHAND else -1
        weapon = items_by_id.get(weapon_id)
        if weapon is None or weapon._itype not in {ItemType.SWORD, ItemType.MACE, ItemType.AXE}:
            return False
        if (
            weapon._iMaxDur != DUR_INDESTRUCTIBLE
            and weapon._iDurability != DUR_INDESTRUCTIBLE
            and weapon._iMaxDur > 0
            and weapon._iDurability <= 0
        ):
            return False
        px, py = int(p._px), int(p._py)
        close_mobs: list[tuple[int, int, object]] = []
        for m in active_monsters:
            d = max(abs(int(m.x) - px), abs(int(m.y) - py))
            if d <= 1:
                return False
            if d <= 5:
                close_mobs.append((d, int(m.index), m))
        if not close_mobs:
            return False
        close_mobs.sort()
        if p._pClass == HeroClass.ROGUE and (self._weapon_swap_cooldown > 0 or close_mobs[0][0] < 3):
            return False
        if close_mobs[0][0] > 4:
            return False
        closest = close_mobs[0][2]
        if self._monster_class_multiplier(int(weapon._itype), closest.name or "") >= 0.9:
            return False
        for d, _, m in close_mobs:
            if d <= 5 and self._monster_class_multiplier(int(weapon._itype), m.name or "") > 1.1:
                return False
        shield_id = p.InvBody[EquipSlot.RIGHTHAND] if len(p.InvBody) > EquipSlot.RIGHTHAND else -1
        shield_it = items_by_id.get(shield_id)
        has_healthy_shield = shield_it is not None and (
            shield_it._iMaxDur == DUR_INDESTRUCTIBLE
            or shield_it._iDurability == DUR_INDESTRUCTIBLE
            or shield_it._iMaxDur <= 0
            or shield_it._iDurability > 0
        )
        for iid in p.InvList:
            if iid < 0 or iid not in items_by_id or iid in self._equip_swap_cooldowns:
                continue
            cand = items_by_id[iid]
            if cand._itype not in {ItemType.SWORD, ItemType.MACE, ItemType.AXE}:
                continue
            if has_healthy_shield and is_two_handed_weapon(cand):
                continue
            if cand._iMinStr > p._pStrength or cand._iMinDex > p._pDexterity or cand._iMinMag > p._pMagic:
                continue
            if int(cand._iMagical) != ItemQuality.NORMAL and not bool(cand._iIdentified):
                continue
            if (
                int(cand._iMagical) != ItemQuality.NORMAL
                and int(cand._iMagical) != ItemQuality.UNIQUE
                and bool(cand._iIdentified)
                and (
                    cand._iPLToHit < 0
                    or cand._iPLAC < 0
                    or cand._iPLDam < 0
                    or cand._iPLStr < 0
                    or cand._iPLDex < 0
                    or cand._iPLVit < 0
                    or cand._iPLMag < 0
                    or cand._iPLHP < 0
                    or cand._iPLMana < 0
                )
            ):
                continue
            if (
                cand._iMaxDur != DUR_INDESTRUCTIBLE
                and cand._iDurability != DUR_INDESTRUCTIBLE
                and cand._iMaxDur > 0
                and (cand._iDurability <= 6 or (cand._iDurability / float(cand._iMaxDur)) <= 0.25)
            ):
                continue
            if self._monster_class_multiplier(int(cand._itype), closest.name or "") >= 1.0:
                return True
        return False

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
        self._heal_cast_cooldown = max(0, self._heal_cast_cooldown - 1)
        self._heal_cast_interrupt_cd = max(0, self._heal_cast_interrupt_cd - 1)
        p = self._local_player(frame)
        if p is None:
            return None
        hp = raw_to_display_hp(p._pHitPoints)
        max_hp = max(1, raw_to_display_hp(p._pMaxHP))
        mana = raw_to_display_hp(p._pMana)
        max_mana = max(1, raw_to_display_hp(p._pMaxMana))
        if self._last_heal_cast_adj_mana is not None and p._pmode != PlayerMode.PM_SPELL:
            if mana >= self._last_heal_cast_adj_mana:
                self._heal_cast_interrupt_cd = 30 if config.wait_while_busy else 10
            self._last_heal_cast_adj_mana = None
        hp_pct = hp / float(max_hp)
        mana_pct = mana / float(max_mana)

        if active_monsters is None:
            active_monsters = [m for m in frame.monsterData if m.mode != MonsterMode.DEATH]
        visible_enemies = len(active_monsters)
        adj_enemies = sum(
            1
            for m in active_monsters
            if max(abs(int(m.x) - int(p._px)), abs(int(m.y) - int(p._py))) <= 2
        )

        # Estimate max single-hit burst damage on this floor (Normal / Nightmare / Hell)
        diff_now = int(frame.gnDifficulty)
        base_lvl_now = ((max(1, int(frame.currlevel)) - 1) % 16) + 1 if frame.currlevel > 0 else 0
        if base_lvl_now <= 0:
            est_max_hit = 0
        elif base_lvl_now <= 4:
            est_max_hit = 6 + base_lvl_now * 2
        elif base_lvl_now <= 8:
            est_max_hit = 10 + base_lvl_now * 2
        elif base_lvl_now <= 12:
            est_max_hit = 26 + (base_lvl_now - 8) * 3
        else:
            est_max_hit = 38 + (base_lvl_now - 12) * 4
        if diff_now == 1:
            est_max_hit = est_max_hit * 2 + 1
        elif diff_now >= 2:
            est_max_hit = est_max_hit * 2 + 3

        cooldown_danger_floor = est_max_hit * min(3, max(1, adj_enemies)) + (8 if visible_enemies >= 2 else 4)
        cooldown_pct_floor = 0.58 if adj_enemies >= 2 else (0.50 if visible_enemies >= 2 else 0.35)
        if self._pot_cooldown > 0 and hp_pct > cooldown_pct_floor and (frame.currlevel == 0 or hp > cooldown_danger_floor):
            return None

        if items_by_id is None:
            items_by_id = {it.ID: it for it in frame.itemData}
        small_heals: list[tuple[str, int]] = []
        full_heals: list[tuple[str, int]] = []
        rejuvs: list[tuple[str, int]] = []
        mana_pots: list[tuple[str, int]] = []
        heal_scrolls: list[tuple[str, int]] = []

        for slot, iid in enumerate(p.SpdList):
            if iid < 0 or iid not in items_by_id:
                continue
            it_b = items_by_id[iid]
            mid = it_b._iMiscId
            if mid == ItemMiscId.IMISC_HEAL:
                small_heals.append(("belt", slot))
            elif mid == ItemMiscId.IMISC_FULLHEAL:
                full_heals.append(("belt", slot))
            elif mid in {ItemMiscId.IMISC_REJUV, ItemMiscId.IMISC_FULLREJUV}:
                rejuvs.append(("belt", slot))
            elif mid in {ItemMiscId.IMISC_MANA, ItemMiscId.IMISC_FULLMANA}:
                mana_pots.append(("belt", slot))
            elif mid in SCROLL_MISC_IDS and (
                it_b._iSpell == SpellID.HEALING or "healing" in (it_b._iName or "").lower()
            ):
                heal_scrolls.append(("belt", slot))

        for iid in p.InvList:
            if iid < 0 or iid not in items_by_id:
                continue
            it_i = items_by_id[iid]
            mid = it_i._iMiscId
            if mid == ItemMiscId.IMISC_HEAL:
                small_heals.append(("inv", iid))
            elif mid == ItemMiscId.IMISC_FULLHEAL:
                full_heals.append(("inv", iid))
            elif mid in {ItemMiscId.IMISC_REJUV, ItemMiscId.IMISC_FULLREJUV}:
                rejuvs.append(("inv", iid))
            elif mid in {ItemMiscId.IMISC_MANA, ItemMiscId.IMISC_FULLMANA}:
                mana_pots.append(("inv", iid))
            elif mid in SCROLL_MISC_IDS and (
                it_i._iSpell == SpellID.HEALING or "healing" in (it_i._iName or "").lower()
            ):
                heal_scrolls.append(("inv", iid))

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
            if int(frame.currlevel) <= 4 and total_heals >= 3:
                sustainable_budget = max(sustainable_budget, float(min(total_heals - 1, 3)))
            over_floor_budget = (self._floor_pots_burned + 1) > sustainable_budget
            if visible_enemies == 0:
                effective_thresh = 0.22
            elif adj_enemies <= 1:
                effective_thresh = 0.34 if total_heals <= 1 else 0.38
            else:
                effective_thresh = min(effective_thresh, 0.40 if total_heals <= 1 else 0.45)
            if total_heals >= 2:
                budget_bypass_floor = 0.36
            if burst_danger:
                effective_thresh = max(effective_thresh, 0.50)
                budget_bypass_floor = max(budget_bypass_floor, 0.44 if total_heals >= 2 else 0.36)
            if is_boss_fight and visible_enemies > 0:
                effective_thresh = max(effective_thresh, 0.50)
                budget_bypass_floor = max(budget_bypass_floor, 0.40)
            if visible_enemies > 0:
                # Keep HP strictly above max 1-hit burst (+ reaction buffer) so bot can't be 1-shot
                if is_boss_fight:
                    est_max_hit = max(est_max_hit + 6, int(est_max_hit * 1.25))
                if base_lvl_now >= 9:
                    buf = 12 if visible_enemies >= 2 else 6
                else:
                    buf = 6 if visible_enemies >= 2 else 3
                _sh_id_p = p.InvBody[EquipSlot.RIGHTHAND] if len(p.InvBody) > EquipSlot.RIGHTHAND else -1
                _sh_it_p = items_by_id.get(_sh_id_p)
                has_active_shield_r = (
                    p._pClass in {HeroClass.WARRIOR, HeroClass.ROGUE}
                    and _sh_it_p is not None
                    and _sh_it_p._itype == ItemType.SHIELD
                    and (_sh_it_p._iMaxDur == DUR_INDESTRUCTIBLE or _sh_it_p._iMaxDur <= 0 or _sh_it_p._iDurability > 0)
                )
                fragile_volley = (
                    (
                        p._pClass == HeroClass.SORCERER
                        and max_hp <= 75
                        and base_lvl_now >= 3
                        and (visible_enemies >= 3 or (is_boss_fight and visible_enemies >= 2))
                    )
                    or (
                        p._pClass == HeroClass.ROGUE
                        and max_hp <= 75
                        and not has_active_shield_r
                        and (
                            (base_lvl_now >= 3 and adj_enemies >= 2)
                            or (is_boss_fight and visible_enemies >= 2)
                        )
                    )
                )
                hit_mult = 2 if ((adj_enemies >= 2 and total_heals >= 10) or (fragile_volley and total_heals >= 2)) else 1
                safe_hp_floor = est_max_hit * hit_mult + buf
                safe_pct = min(0.85, safe_hp_floor / float(max_hp))
                if (
                    p._pClass == HeroClass.WARRIOR
                    and adj_enemies <= 2
                    and base_lvl_now <= 8
                    and not is_boss_fight
                ):
                    safe_pct = min(0.50, safe_pct)
                elif (
                    p._pClass == HeroClass.ROGUE
                    and has_active_shield_r
                    and estimate_block_chance(HeroClass.ROGUE, int(p._pDexterity), int(frame.currlevel), True) >= 55
                    and adj_enemies <= 2
                    and base_lvl_now <= 8
                    and not is_boss_fight
                ):
                    safe_pct = min(0.50, safe_pct)
                elif (
                    p._pClass == HeroClass.ROGUE
                    and not has_active_shield_r
                    and adj_enemies <= 1
                    and base_lvl_now <= 4
                    and not is_boss_fight
                ):
                    safe_pct = min(0.50, safe_pct)
                effective_thresh = max(effective_thresh, safe_pct)
                if total_heals >= 4 or (fragile_volley and total_heals >= 2):
                    budget_bypass_floor = max(budget_bypass_floor, min(0.75, safe_pct))
                if p._pClass == HeroClass.SORCERER and total_heals >= 3 and (adj_enemies >= 1 or is_boss_fight):
                    budget_bypass_floor = max(budget_bypass_floor, 0.55)
                if total_heals >= 10 and adj_enemies >= 1:
                    budget_bypass_floor = max(budget_bypass_floor, min(0.75, safe_pct))
                rejuv_thresh = max(rejuv_thresh, min(0.65, est_max_hit / float(max_hp)))
            elif total_heals >= 8:
                # Never walk into a new room below 1-hit threshold when carrying plenty of potions
                safe_pct = min(0.75, (est_max_hit + 2) / float(max_hp))
                effective_thresh = max(effective_thresh, safe_pct)
                budget_bypass_floor = max(budget_bypass_floor, safe_pct)

        _sh_id_p2 = p.InvBody[EquipSlot.RIGHTHAND] if len(p.InvBody) > EquipSlot.RIGHTHAND else -1
        _sh_it_p2 = items_by_id.get(_sh_id_p2)
        has_active_shield_r = (
            p._pClass in {HeroClass.WARRIOR, HeroClass.ROGUE}
            and _sh_it_p2 is not None
            and _sh_it_p2._itype == ItemType.SHIELD
            and (_sh_it_p2._iMaxDur == DUR_INDESTRUCTIBLE or _sh_it_p2._iMaxDur <= 0 or _sh_it_p2._iDurability > 0)
        )

        divine_visible = (
            visible_enemies == 0
            and any(obj.selectable and obj.shrineType == ShrineType.DIVINE for obj in frame.objectData)
        )

        in_hit_lock = config.wait_while_busy and p._pmode in {PlayerMode.PM_GOTHIT, PlayerMode.PM_BLOCK}
        can_cast_scroll_now = not (
            config.use_cursor_skill_protocol
            and p._pmode in {PlayerMode.PM_GOTHIT, PlayerMode.PM_BLOCK, PlayerMode.PM_SPELL}
        )

        def emit_pot(
            choice: tuple[str, int], *, set_heal_cd: bool = True, is_scroll: bool = False
        ) -> command_pb2.Command:
            kind, val = choice
            if is_scroll and config.use_cursor_skill_protocol and kind == "belt":
                if p._pRSpell != SpellID.HEALING or p._pRsplType != SpellType.SCROLL:
                    return cmd_set_spell(SpellID.HEALING, SpellType.SCROLL)
                if set_heal_cd:
                    self._pot_cooldown = config.potion_drink_cooldown_ticks
                return cmd_cast_xy(int(p._px), int(p._py))
            if set_heal_cd:
                self._pot_cooldown = config.potion_drink_cooldown_ticks
            return cmd_use_belt_item(val) if kind == "belt" else cmd_use_item(val)

        # Prefer belt potions in active combat/hit-recovery, inventory potions out of combat
        def _pick_preferred(choices: list[tuple[str, int]]) -> tuple[str, int] | None:
            if not choices:
                return None
            if in_hit_lock:
                belt_only = [c for c in choices if c[0] == "belt"]
                return belt_only[0] if belt_only else None
            prefer_kind = "belt" if visible_enemies >= 1 else "inv"
            pref = [c for c in choices if c[0] == prefer_kind]
            return pref[0] if pref else choices[0]

        # Hell belt triage: on D10+ in combat when <= 55% HP, prefer Full Heals over small pots against burst
        if frame.currlevel >= 10 and visible_enemies > 0 and hp_pct <= 0.55 and full_heals:
            chosen_heal = _pick_preferred(full_heals)
        elif hp_pct > 0.28 and small_heals:
            chosen_heal = _pick_preferred(small_heals) or _pick_preferred(full_heals)
        else:
            chosen_heal = _pick_preferred(small_heals) or _pick_preferred(full_heals)

        has_heal_spell_mem = (
            frame.currlevel > 0
            and p.HoldItem < 0
            and bool(int(p._pMemSpells) & (1 << (SpellID.HEALING - 1)))
            and not divine_visible
            and (p._pClass != HeroClass.SORCERER or (total_heals == 0 and adj_enemies == 0))
        )
        if has_heal_spell_mem:
            _ranged_pot_substrs = (
                "archer", "bow", "viper", "spitter", "acid", "succub", "witch",
                "advocate", "mage", "cabalist", "magistrate", "counsellor",
                "shaman", "lightning demon",
            )
            visible_ranged_pot = sum(
                1
                for m in active_monsters
                if max(abs(int(m.x) - int(p._px)), abs(int(m.y) - int(p._py))) <= 9
                and any(sub in (m.name or "").lower() for sub in _ranged_pot_substrs)
            )
            is_warrior = p._pClass == HeroClass.WARRIOR
            safe_cast_hp = hp > est_max_hit * max(1, min(2, adj_enemies)) + 4
            if is_warrior:
                # Out of combat: heal proactively up to 88% HP to conserve potions.
                # Under ranged fire: let combat break LoS first instead of freezing in PM_SPELL (0% block).
                # In melee: NEVER drop shield blocking (PM_SPELL) when >= 2 mobs are adjacent.
                if visible_ranged_pot >= 1:
                    want_spell_heal = (
                        total_heals == 0
                        and visible_ranged_pot == 1
                        and adj_enemies == 0
                        and hp_pct <= 0.45
                    )
                else:
                    want_spell_heal = (
                        (adj_enemies == 0 and hp_pct <= 0.88)
                        or (
                            adj_enemies == 1
                            and safe_cast_hp
                            and (
                                hp_pct <= 0.62
                                or (total_heals <= 2 and hp_pct <= 0.72)
                            )
                        )
                    )
            elif p._pClass == HeroClass.ROGUE:
                if has_active_shield_r:
                    if visible_ranged_pot >= 1:
                        want_spell_heal = (
                            total_heals == 0
                            and visible_ranged_pot == 1
                            and adj_enemies == 0
                            and hp_pct <= 0.45
                        )
                    else:
                        want_spell_heal = (
                            (adj_enemies == 0 and hp_pct <= 0.85)
                            or (
                                adj_enemies == 1
                                and total_heals == 0
                                and not is_boss_fight
                                and self._heal_cast_interrupt_cd == 0
                                and safe_cast_hp
                                and hp_pct <= 0.60
                            )
                        )
                else:
                    want_spell_heal = (
                        (visible_enemies == 0 and hp_pct <= 0.85)
                        or (adj_enemies == 0 and hp > est_max_hit + 4 and hp_pct <= max(effective_thresh, 0.58))
                        or (
                            adj_enemies == 1
                            and total_heals == 0
                            and not is_boss_fight
                            and self._heal_cast_interrupt_cd == 0
                            and safe_cast_hp
                            and hp_pct <= max(effective_thresh, 0.55)
                        )
                    )
            else:
                want_spell_heal = (
                    (adj_enemies == 0 and hp > est_max_hit + 4 and hp_pct <= max(effective_thresh, 0.58))
                    or (
                        adj_enemies >= 1
                        and total_heals <= 3
                        and safe_cast_hp
                        and hp_pct <= max(effective_thresh, 0.55)
                    )
                )
            if p._pmode == PlayerMode.PM_STAND and self._heal_cast_cooldown == 0 and want_spell_heal:
                if mana >= 12:
                    if p._pRSpell != SpellID.HEALING or p._pRsplType != SpellType.SPELL:
                        return cmd_set_spell(SpellID.HEALING, SpellType.SPELL)
                    self._heal_cast_cooldown = 10 if config.wait_while_busy else 1
                    if adj_enemies >= 1:
                        self._last_heal_cast_adj_mana = mana
                    return cmd_cast_xy(int(p._px), int(p._py))
                if mana_pots and (
                    (
                        (is_warrior or has_active_shield_r)
                        and (visible_ranged_pot == 0 or (total_heals == 0 and adj_enemies == 0))
                        and (
                            (adj_enemies == 0 and hp_pct <= 0.78)
                            or (adj_enemies == 1 and safe_cast_hp and hp_pct <= 0.58)
                        )
                    )
                    or ((not is_warrior and not has_active_shield_r) and total_heals <= 3 and hp_pct <= 0.58)
                ):
                    pick_m = _pick_preferred(mana_pots)
                    if pick_m is not None:
                        return emit_pot(pick_m, set_heal_cd=False)
            elif (
                mana < 12
                and mana_pots
                and total_heals == 0
                and (hp_pct <= 0.72 or hp <= est_max_hit * 2 + 6)
                and adj_enemies <= 2
            ):
                pick_m = _pick_preferred(mana_pots)
                if pick_m is not None and (p._pmode == PlayerMode.PM_STAND or pick_m[0] == "belt"):
                    return emit_pot(pick_m, set_heal_cd=False)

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
            if can_cast_scroll_now:
                pick_scroll = _pick_preferred(heal_scrolls)
                if pick_scroll is not None:
                    return emit_pot(pick_scroll, is_scroll=True)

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
                if heal_scrolls and can_cast_scroll_now:
                    pick_scroll = _pick_preferred(heal_scrolls)
                    if pick_scroll is not None:
                        return emit_pot(pick_scroll, is_scroll=True)

        belt_heals_count = sum(1 for k, _ in (standard_heals + rejuvs) if k == "belt")
        is_warrior_now = p._pClass == HeroClass.WARRIOR
        if (
            has_heal_spell_mem
            and not ((is_warrior_now or has_active_shield_r) and (adj_enemies >= 3 or visible_ranged_pot >= 2))
            and not ((not is_warrior_now and not has_active_shield_r) and adj_enemies >= 2)
            and not (p._pClass == HeroClass.ROGUE and adj_enemies >= 1 and (is_boss_fight or self._heal_cast_interrupt_cd > 0))
            and (
                (total_heals == 0 and (hp_pct <= 0.65 or hp <= est_max_hit * 2 + 6))
                or (
                    belt_heals_count == 0
                    and (
                        (is_warrior_now and adj_enemies == 2 and hp_pct <= 0.45 and total_heals == 0)
                        or ((not is_warrior_now) and has_active_shield_r and adj_enemies >= 2 and hp_pct <= 0.55)
                    )
                )
            )
        ):
            if mana >= 12 and p._pmode == PlayerMode.PM_STAND and self._heal_cast_cooldown == 0:
                if p._pRSpell != SpellID.HEALING or p._pRsplType != SpellType.SPELL:
                    return cmd_set_spell(SpellID.HEALING, SpellType.SPELL)
                self._heal_cast_cooldown = 10 if config.wait_while_busy else 1
                if adj_enemies >= 1:
                    self._last_heal_cast_adj_mana = mana
                return cmd_cast_xy(int(p._px), int(p._py))
            if mana < 12 and mana_pots:
                pick_m = _pick_preferred(mana_pots)
                if pick_m is not None:
                    return emit_pot(pick_m, set_heal_cd=False)

        if p._pClass in {HeroClass.SORCERER, HeroClass.ROGUE} and bool(int(p._pMemSpells) & (1 << (SpellID.MANA_SHIELD - 1))):
            if not bool(p.pManaShield) and mana < 24 and mana_pots:
                pick_m = _pick_preferred(mana_pots)
                if pick_m is not None:
                    return emit_pot(pick_m, set_heal_cd=False)
            if bool(p.pManaShield) and visible_enemies > 0 and (mana <= 18 or mana_pct <= 0.35) and mana_pots:
                pick_m = _pick_preferred(mana_pots)
                if pick_m is not None:
                    return emit_pot(pick_m, set_heal_cd=False)
        if p._pClass == HeroClass.SORCERER:
            if visible_enemies > 0 and mana < 6:
                if mana_pots:
                    pick_m = _pick_preferred(mana_pots)
                    if pick_m is not None:
                        return emit_pot(pick_m, set_heal_cd=False)
                if rejuvs and hp_pct <= 0.75 and (not over_floor_budget or hp_pct <= 0.40):
                    pick_r = _pick_preferred(rejuvs)
                    if pick_r is not None:
                        return emit_pot(pick_r)
            if (mana_pct <= config.mana_drink_threshold or (visible_enemies > 0 and mana <= 12 and mana_pct <= 0.30)) and mana_pots:
                pick_m = _pick_preferred(mana_pots)
                if pick_m is not None:
                    return emit_pot(pick_m, set_heal_cd=False)
        elif (
            p._pClass == HeroClass.ROGUE
            and visible_enemies > 0
            and mana_pots
            and (
                (
                    bool(int(p._pMemSpells) & (1 << (SpellID.HOLY_BOLT - 1)))
                    and any(
                        max(abs(int(m.x) - int(p._px)), abs(int(m.y) - int(p._py))) <= 7
                        and (
                            "leoric" in (m.name or "").lower()
                            or "skeleton king" in (m.name or "").lower()
                            or (
                                m.unique
                                and any(sub in (m.name or "").lower() for sub in UNDEAD_MONSTER_SUBSTRS)
                            )
                        )
                        for m in active_monsters
                    )
                    and mana < (19 if has_heal_spell_mem else 7)
                    and (not has_heal_spell_mem or (total_heals >= 5 and len(mana_pots) >= 2))
                )
                or (
                    adj_enemies == 0
                    and len(mana_pots) >= 2
                    and mana < 6
                    and (not has_heal_spell_mem or total_heals >= 3)
                    and (
                        bool(
                            int(p._pMemSpells)
                            & (
                                (1 << (SpellID.FIREBOLT - 1))
                                | (1 << (SpellID.CHARGED_BOLT - 1))
                                | (1 << (SpellID.LIGHTNING - 1))
                                | (1 << (SpellID.FIREBALL - 1))
                                | (1 << (SpellID.CHAIN_LIGHTNING - 1))
                            )
                        )
                        or (
                            bool(int(p._pMemSpells) & (1 << (SpellID.HOLY_BOLT - 1)))
                            and any(
                                max(abs(int(m.x) - int(p._px)), abs(int(m.y) - int(p._py))) <= 7
                                and any(sub in (m.name or "").lower() for sub in UNDEAD_MONSTER_SUBSTRS)
                                for m in active_monsters
                            )
                        )
                    )
                )
            )
        ):
            pick_m = _pick_preferred(mana_pots)
            if pick_m is not None:
                return emit_pot(pick_m, set_heal_cd=False)
        elif (
            visible_enemies == 0
            and hp_pct < (0.78 if p._pClass == HeroClass.WARRIOR else (0.75 if p._pClass == HeroClass.ROGUE else 0.68))
            and mana < 12
            and bool(int(p._pMemSpells) & (1 << (SpellID.HEALING - 1)))
            and mana_pots
            and not divine_visible
        ):
            pick_m = _pick_preferred(mana_pots)
            if pick_m is not None:
                return emit_pot(pick_m, set_heal_cd=False)
        return None

    def maybe_maintain_equipment(
        self,
        frame: game_pb2.FrameUpdate,
        config: BotConfig,
        *,
        in_combat: bool = False,
        items_by_id: dict[int, data_pb2.ItemData] | None = None,
        active_monsters: list | None = None,
    ) -> command_pb2.Command | None:
        if self.pending_actions:
            return self.pending_actions.popleft()

        self._repair_cast_cooldown = max(0, self._repair_cast_cooldown - 1)
        self._weapon_swap_cooldown = max(0, self._weapon_swap_cooldown - 1)
        self._rogue_mode_swap_cd = max(0, self._rogue_mode_swap_cd - 1)
        for _iid in list(self._equip_swap_cooldowns):
            self._equip_swap_cooldowns[_iid] -= 1
            if self._equip_swap_cooldowns[_iid] <= 0:
                del self._equip_swap_cooldowns[_iid]
        p = self._local_player(frame)
        if p is None:
            return None
        if items_by_id is None:
            items_by_id = {it.ID: it for it in frame.itemData}

        # Sorcerer / Rogue Mana Shield refresh (both out of combat and in combat when safe or hurt)
        if (
            p.HoldItem < 0
            and p._pClass in {HeroClass.SORCERER, HeroClass.ROGUE}
            and not bool(p.pManaShield)
            and bool(int(p._pMemSpells) & (1 << (SpellID.MANA_SHIELD - 1)))
            and raw_to_display_hp(p._pMana) >= 20
            and self._heal_cast_cooldown == 0
            and frame.currlevel > 0
        ):
            hp_pct_ms = raw_to_display_hp(p._pHitPoints) / float(max(1, raw_to_display_hp(p._pMaxHP)))
            adj_ms = sum(
                1
                for m in (active_monsters or [])
                if max(abs(int(m.x) - int(p._px)), abs(int(m.y) - int(p._py))) <= 1
            )
            if not in_combat or adj_ms == 0 or hp_pct_ms < 0.85:
                if p._pRSpell != SpellID.MANA_SHIELD or p._pRsplType != SpellType.SPELL:
                    return cmd_set_spell(SpellID.MANA_SHIELD, SpellType.SPELL)
                self._heal_cast_cooldown = 15 if config.wait_while_busy else 1
                return cmd_cast_xy(int(p._px), int(p._py))

        # Out of combat: consume Elixirs, read safe Spell Books, cast learned Healing spell or Scroll of Healing
        if not in_combat and p.HoldItem < 0:
            for slot, iid in enumerate(p.SpdList):
                if iid >= 0 and iid in items_by_id and items_by_id[iid]._iMiscId in ELIXIR_MISC_IDS:
                    return cmd_use_belt_item(slot)
            inv_id_set = {int(iid) for iid in p.InvList if iid >= 0}
            for stale_id in list(self._use_item_attempts):
                if stale_id not in inv_id_set:
                    self._use_item_attempts.pop(stale_id, None)
                    self._unreadable_item_ids.discard(stale_id)

            for iid in p.InvList:
                if (
                    iid >= 0
                    and iid not in self._unreadable_item_ids
                    and iid in items_by_id
                    and items_by_id[iid]._iMiscId in ELIXIR_MISC_IDS
                ):
                    attempts = self._use_item_attempts.get(int(iid), 0) + 1
                    self._use_item_attempts[int(iid)] = attempts
                    if attempts > 3:
                        self._unreadable_item_ids.add(int(iid))
                        continue
                    return cmd_use_item(iid)

            unread_books: list[data_pb2.ItemData] = []
            for iid in p.InvList:
                if iid >= 0 and iid not in self._unreadable_item_ids and iid in items_by_id:
                    it = items_by_id[iid]
                    if (
                        p._pClass == HeroClass.WARRIOR
                        and it._iMiscId == ItemMiscId.IMISC_BOOK
                        and int(it._iSpell) in {int(SpellID.FIREBOLT), int(SpellID.CHARGED_BOLT)}
                    ):
                        continue
                    if (
                        it._iMiscId == ItemMiscId.IMISC_BOOK
                        and int(it._iSpell) not in FORBIDDEN_DESCENT_SPELLS
                        and "town portal" not in (it._iName or "").lower()
                        and "warp" not in (it._iName or "").lower()
                    ):
                        if p._pMagic >= it._iMinMag:
                            attempts = self._use_item_attempts.get(int(iid), 0) + 1
                            self._use_item_attempts[int(iid)] = attempts
                            if attempts > 3:
                                self._unreadable_item_ids.add(int(iid))
                                continue
                            return cmd_use_item(iid)
                        unread_books.append(it)

            # Temporarily equip a +Magic item from inventory if it bridges the gap to read an unread book
            unread_mag_books = [
                b for b in unread_books
                if p._pClass == HeroClass.SORCERER
                or (
                    p._pClass == HeroClass.ROGUE
                    and int(b._iSpell) in {
                        int(SpellID.HEALING),
                        int(SpellID.HOLY_BOLT),
                        int(SpellID.MANA_SHIELD),
                        int(SpellID.STONE_CURSE),
                    }
                    and (b._iMinMag - p._pMagic) <= 10
                )
                or (
                    int(b._iSpell) in {int(SpellID.HEALING), int(SpellID.HOLY_BOLT)}
                    and (b._iMinMag - p._pMagic) <= 10
                )
            ]
            if unread_mag_books:
                unread_mag_books.sort(key=lambda b: b._iMinMag)
                target_book = unread_mag_books[0]
                mag_deficit = target_book._iMinMag - p._pMagic
                slot_candidates: dict[int, tuple[int, data_pb2.ItemData, int]] = {}
                for iid in p.InvList:
                    if iid < 0 or iid not in items_by_id or iid in self._equip_swap_cooldowns:
                        continue
                    cand = items_by_id[iid]
                    if cand._iPLMag <= 0 or (int(cand._iMagical) != ItemQuality.NORMAL and not cand._iIdentified):
                        continue
                    if cand._itype not in {ItemType.RING, ItemType.AMULET}:
                        if (
                            cand._iMaxDur != DUR_INDESTRUCTIBLE
                            and cand._iDurability != DUR_INDESTRUCTIBLE
                            and cand._iMaxDur > 0
                            and (
                                cand._iDurability <= config.durability_swap_abs
                                or (cand._iDurability / float(cand._iMaxDur)) <= config.durability_swap_pct
                            )
                        ):
                            continue
                    if cand._iMinStr > p._pStrength or cand._iMinDex > p._pDexterity or cand._iMinMag > p._pMagic:
                        continue
                    if cand._itype in WEAPON_ITEM_TYPES:
                        ts_list = (EquipSlot.LEFTHAND,)
                    elif cand._itype == ItemType.SHIELD:
                        ts_list = (EquipSlot.RIGHTHAND,)
                    elif cand._itype in {ItemType.LIGHT_ARMOR, ItemType.MEDIUM_ARMOR, ItemType.HEAVY_ARMOR}:
                        ts_list = (EquipSlot.BODY,)
                    elif cand._itype == ItemType.HELM:
                        ts_list = (EquipSlot.HEAD,)
                    elif cand._itype == ItemType.AMULET:
                        ts_list = (EquipSlot.AMULET,)
                    elif cand._itype == ItemType.RING:
                        ts_list = (EquipSlot.LEFTRING, EquipSlot.RIGHTRING)
                    else:
                        continue
                    for ts in ts_list:
                        if ts >= len(p.InvBody):
                            continue
                        cur_id = p.InvBody[ts]
                        cur_it = items_by_id.get(cur_id)
                        cur_mag = int(cur_it._iPLMag) if cur_it is not None else 0
                        gain = int(cand._iPLMag) - cur_mag
                        if gain > 0 and (ts not in slot_candidates or gain > slot_candidates[ts][0]):
                            slot_candidates[ts] = (gain, cand, cur_id)
                total_gain = sum(v[0] for v in slot_candidates.values())
                if total_gain >= mag_deficit and slot_candidates:
                    best_ts, (_, best_cand, best_cur_id) = max(slot_candidates.items(), key=lambda kv: kv[1][0])
                    self._queue_equip_swap(
                        frame,
                        best_cand.ID,
                        best_ts,
                        p.InvList,
                        p.InvGrid,
                        items_by_id=items_by_id,
                        cur_body_id=best_cur_id,
                    )
                    return self.pending_actions.popleft()

            hp_disp = raw_to_display_hp(p._pHitPoints)
            max_hp_disp = max(1, raw_to_display_hp(p._pMaxHP))
            hp_pct = hp_disp / float(max_hp_disp)
            mana_disp = raw_to_display_hp(p._pMana)
            if (
                p._pClass == HeroClass.SORCERER
                and not bool(p.pManaShield)
                and bool(int(p._pMemSpells) & (1 << (SpellID.MANA_SHIELD - 1)))
                and mana_disp >= 20
                and self._heal_cast_cooldown == 0
                and frame.currlevel > 0
            ):
                if p._pRSpell != SpellID.MANA_SHIELD or p._pRsplType != SpellType.SPELL:
                    return cmd_set_spell(SpellID.MANA_SHIELD, SpellType.SPELL)
                self._heal_cast_cooldown = 15 if config.wait_while_busy else 1
                return cmd_cast_xy(int(p._px), int(p._py))
            safe_to_cast_heal = (
                p._pmode == PlayerMode.PM_STAND
                and frame.currlevel > 0
                and (
                    not active_monsters
                    or all(
                        max(abs(int(m.x) - int(p._px)), abs(int(m.y) - int(p._py)))
                        > (6 if any(sub in (m.name or "").lower() for sub in _RANGED_MONSTER_SUBSTRS) else 3)
                        for m in active_monsters
                    )
                )
            )
            if (
                hp_pct < 0.88
                and bool(int(p._pMemSpells) & (1 << (SpellID.HEALING - 1)))
                and mana_disp >= 12
                and self._heal_cast_cooldown == 0
                and safe_to_cast_heal
            ):
                if p._pRSpell != SpellID.HEALING or p._pRsplType != SpellType.SPELL:
                    return cmd_set_spell(SpellID.HEALING, SpellType.SPELL)
                self._heal_cast_cooldown = 15 if config.wait_while_busy else 1
                return cmd_cast_xy(int(p._px), int(p._py))

            # Out-of-combat Healing Staff charges (use equipped or swap in from inventory when safe from interruption)
            if hp_pct < 0.78 and self._heal_cast_cooldown == 0 and safe_to_cast_heal:
                eq_lh_id = p.InvBody[EquipSlot.LEFTHAND] if len(p.InvBody) > EquipSlot.LEFTHAND else -1
                eq_lh = items_by_id.get(eq_lh_id)
                if (
                    eq_lh is not None
                    and eq_lh._itype == ItemType.STAFF
                    and eq_lh._iSpell in {SpellID.HEALING, SpellID.HEAL_OTHER}
                    and eq_lh._iCharges > 0
                ):
                    if p._pRSpell != eq_lh._iSpell or p._pRsplType != SpellType.CHARGES:
                        return cmd_set_spell(int(eq_lh._iSpell), SpellType.CHARGES)
                    self._heal_cast_cooldown = 15 if config.wait_while_busy else 1
                    return cmd_cast_xy(int(p._px), int(p._py))
                heal_staff = next(
                    (
                        items_by_id[iid]
                        for iid in p.InvList
                        if iid >= 0
                        and iid in items_by_id
                        and iid not in self._equip_swap_cooldowns
                        and items_by_id[iid]._itype == ItemType.STAFF
                        and items_by_id[iid]._iSpell in {SpellID.HEALING, SpellID.HEAL_OTHER}
                        and items_by_id[iid]._iCharges > 0
                        and items_by_id[iid]._iMinStr <= p._pStrength
                        and items_by_id[iid]._iMinDex <= p._pDexterity
                        and items_by_id[iid]._iMinMag <= p._pMagic
                    ),
                    None,
                )
                if heal_staff is not None:
                    self._queue_equip_swap(
                        frame,
                        heal_staff.ID,
                        EquipSlot.LEFTHAND,
                        p.InvList,
                        p.InvGrid,
                        items_by_id=items_by_id,
                        cur_body_id=eq_lh_id,
                        cooldown_old=False,
                    )
                    return self.pending_actions.popleft()

            if hp_pct < 0.62 and frame.currlevel > 0:
                for slot, iid in enumerate(p.SpdList):
                    if iid >= 0 and iid in items_by_id:
                        it = items_by_id[iid]
                        if it._iMiscId in SCROLL_MISC_IDS and (
                            it._iSpell == SpellID.HEALING or "healing" in (it._iName or "").lower()
                        ):
                            if config.use_cursor_skill_protocol:
                                if p._pmode != PlayerMode.PM_STAND:
                                    break
                                if p._pRSpell != SpellID.HEALING or p._pRsplType != SpellType.SCROLL:
                                    return cmd_set_spell(SpellID.HEALING, SpellType.SCROLL)
                                return cmd_cast_xy(int(p._px), int(p._py))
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
            if int(it._iMagical) == ItemQuality.UNIQUE:
                return False
            return (
                int(it._iMagical) != ItemQuality.NORMAL
                and bool(it._iIdentified)
                and (
                    it._iPLToHit < 0
                    or it._iPLAC < 0
                    or it._iPLDam < 0
                    or it._iPLStr < 0
                    or it._iPLDex < 0
                    or it._iPLVit < 0
                    or it._iPLMag < 0
                    or it._iPLHP < 0
                    or it._iPLMana < 0
                )
            )

        def _is_known_safe(it: data_pb2.ItemData) -> bool:
            return (int(it._iMagical) == ItemQuality.NORMAL or bool(it._iIdentified)) and not _is_cursed(it)

        def _is_usable_unid_gear(it: data_pb2.ItemData, cur_it: data_pb2.ItemData | None) -> bool:
            if _is_known_safe(it):
                return True
            if _is_cursed(it):
                return False
            # Jewelry carries 0 raw base stats — never blind-equip unidentified rings/amulets
            if it._itype in {ItemType.RING, ItemType.AMULET}:
                return False
            lname_u = (it._iName or "").strip().lower()
            spec_u = _D1_BASE_ITEM_STATS.get(lname_u)
            bmin, bmax, bac, _ = _est_raw_item_stats(it)
            is_unique_u = int(it._iMagical) == ItemQuality.UNIQUE
            # Never blind-equip off-class weapons
            if it._itype in WEAPON_ITEM_TYPES:
                if p._pClass == HeroClass.WARRIOR:
                    if it._itype in {ItemType.BOW, ItemType.STAFF}:
                        return False
                    sh_id_u = p.InvBody[EquipSlot.RIGHTHAND] if len(p.InvBody) > EquipSlot.RIGHTHAND else -1
                    sh_it_u = items_by_id.get(sh_id_u)
                    has_ok_sh_u = sh_it_u is not None and (
                        sh_it_u._iMaxDur == DUR_INDESTRUCTIBLE
                        or sh_it_u._iDurability == DUR_INDESTRUCTIBLE
                        or sh_it_u._iMaxDur <= 0
                        or sh_it_u._iDurability > 0
                    )
                    if has_ok_sh_u and is_two_handed_weapon(it):
                        return False
                elif p._pClass == HeroClass.ROGUE:
                    if it._itype == ItemType.STAFF:
                        return False
                    if it._itype in {ItemType.AXE, ItemType.SWORD} and is_two_handed_weapon(it):
                        return False
                elif p._pClass == HeroClass.SORCERER:
                    if it._itype in {ItemType.BOW, ItemType.AXE}:
                        return False
                if cur_it is None:
                    if not config.avoid_blind_cursed_equip:
                        return True
                    has_safe_weapon = any(
                        wid >= 0
                        and wid != it.ID
                        and wid in items_by_id
                        and items_by_id[wid]._itype in WEAPON_ITEM_TYPES
                        and _is_known_safe(items_by_id[wid])
                        and (items_by_id[wid]._iMaxDur == DUR_INDESTRUCTIBLE or items_by_id[wid]._iMaxDur <= 0 or items_by_id[wid]._iDurability > 1)
                        and items_by_id[wid]._iMinStr <= p._pStrength
                        and items_by_id[wid]._iMinDex <= p._pDexterity
                        and items_by_id[wid]._iMinMag <= p._pMagic
                        for wid in p.InvList
                    )
                    return (not has_safe_weapon) or (
                        is_unique_u or (bmax > 0 and lname_u not in _LOW_TIER_BLIND_WEAPONS)
                    )
                if config.avoid_blind_cursed_equip and (not is_unique_u) and lname_u in _LOW_TIER_BLIND_WEAPONS:
                    return False
                cmin, cmax, _, _ = _est_raw_item_stats(cur_it)
                if _is_known_safe(cur_it) and int(cur_it._iPLDam) > 0:
                    cmin = max(1, cmin + (cmin * int(cur_it._iPLDam)) // 100)
                    cmax = max(cmin, cmax + (cmax * int(cur_it._iPLDam)) // 100)
                cur_eff_avg = (cmin + cmax) / 2.0
                return bmax > 0 and ((bmin + bmax) / 2.0 >= cur_eff_avg + 1.0)
            if it._itype in {
                ItemType.LIGHT_ARMOR,
                ItemType.MEDIUM_ARMOR,
                ItemType.HEAVY_ARMOR,
                ItemType.HELM,
                ItemType.SHIELD,
            }:
                if config.avoid_blind_cursed_equip and not is_unique_u:
                    if it._itype in {ItemType.LIGHT_ARMOR, ItemType.MEDIUM_ARMOR, ItemType.HEAVY_ARMOR}:
                        if not (spec_u[2] >= 7 if spec_u is not None else int(it._iAC) >= 7):
                            return False
                    elif it._itype == ItemType.HELM:
                        if not (spec_u[2] >= 4 if spec_u is not None else int(it._iAC) >= 4):
                            return False
                    elif it._itype == ItemType.SHIELD:
                        if not (spec_u[2] >= 3 if spec_u is not None else int(it._iAC) >= 3):
                            return False
                if cur_it is None:
                    return True if is_unique_u or not config.avoid_blind_cursed_equip else (bac > 0)
                _, _, cac, _ = _est_raw_item_stats(cur_it)
                cur_eff_ac = cac + (max(0, (cac * int(cur_it._iPLAC)) // 100) if _is_known_safe(cur_it) else 0)
                if cur_it._iMaxDur != DUR_INDESTRUCTIBLE and cur_it._iMaxDur > 0 and cur_it._iDurability <= 0:
                    return bac > 0
                return bac >= cur_eff_ac + 2
            return False

        def _meets_reqs(it: data_pb2.ItemData) -> bool:
            return it._iMinStr <= p._pStrength and it._iMinDex <= p._pDexterity and it._iMinMag <= p._pMagic

        # 1. Multi-slot Warrior SkillRepair (protect low-max-dur items from self-destruction)
        has_repair_skill = bool(p._pAblSpells & (1 << (SpellID.ITEM_REPAIR - 1)))
        if has_repair_skill:
            hp_pct_rep = raw_to_display_hp(p._pHitPoints) / float(max(1, raw_to_display_hp(p._pMaxHP)))
            repair_slots = (EquipSlot.LEFTHAND, EquipSlot.RIGHTHAND, EquipSlot.BODY, EquipSlot.HEAD)
            proactive_pct = config.proactive_repair_pct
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
                max_dur = int(eq._iMaxDur)
                if (max_dur - dur) < 2:
                    continue
                if in_combat and hp_pct_rep < 0.32 and not (
                    slot in {EquipSlot.LEFTHAND, EquipSlot.RIGHTHAND, EquipSlot.BODY} and dur <= 1
                ):
                    continue
                pct = dur / float(max(1, max_dur))
                # Don't waste max durability repairing low-AC starter Caps outside emergencies
                low_ac_head = slot == EquipSlot.HEAD and int(eq._iAC) <= 2
                emerg_thresh = (
                    min(2, max(1, max_dur // 4))
                    if low_ac_head
                    else min(4, max(1, max_dur // 3))
                )
                if dur <= emerg_thresh:
                    if emergency_repair is None or dur < emergency_repair[0]:
                        emergency_repair = (dur, eq.ID)
                elif (
                    not in_combat
                    and not low_ac_head
                    and (max_dur - dur) >= 3
                    and (
                        (max_dur <= 8 and dur <= 2)
                        or (max_dur > 8 and (dur <= min(5, max(1, max_dur // 2)) or pct <= proactive_pct))
                    )
                ):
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

        # 1b. Sorcerer Staff Recharge (uses 1 max durability to refill staff charges)
        has_recharge_skill = bool(p._pAblSpells & (1 << (SpellID.STAFF_RECHARGE - 1)))
        _non_combat_staff_spells = {
            int(SpellID.HEALING),
            int(SpellID.HEAL_OTHER),
            int(SpellID.TOWN_PORTAL),
            int(SpellID.IDENTIFY),
            int(SpellID.INFRAVISION),
        }
        if has_recharge_skill and len(p.InvBody) > EquipSlot.LEFTHAND:
            eq_lh_id = p.InvBody[EquipSlot.LEFTHAND]
            st = items_by_id.get(eq_lh_id) if eq_lh_id >= 0 else None
            mana_now_r = raw_to_display_hp(p._pMana)
            if (
                st is not None
                and st._itype == ItemType.STAFF
                and st._iMaxCharges > 2
                and st._iMaxDur != DUR_INDESTRUCTIBLE
                and st._iMaxDur > 2
                and (
                    (not in_combat and st._iCharges <= max(4, st._iMaxCharges // 2) and st._iMaxDur > 4)
                    or (not in_combat and st._iCharges <= 2)
                    or (st._iCharges == 0 and mana_now_r < 6)
                )
            ):
                if not config.use_cursor_skill_protocol:
                    return cmd_skill_recharge(st.ID)
                if frame.cursor == CursorId.CURSOR_RECHARGE:
                    self._repair_cast_cooldown = 0
                    if not frame.invflag:
                        return cmd_toggle_inventory()
                    return cmd_skill_recharge(st.ID)
                if frame.cursor in {CursorId.CURSOR_IDENTIFY, CursorId.CURSOR_REPAIR, CursorId.CURSOR_DISARM}:
                    return cmd_clear_cursor()
                if p._pRSpell != SpellID.STAFF_RECHARGE or p._pRsplType != SpellType.SKILL:
                    return cmd_set_spell(SpellID.STAFF_RECHARGE, SpellType.SKILL)
                if self._repair_cast_cooldown > 0:
                    return None
                self._repair_cast_cooldown = 15
                return cmd_cast_xy(int(p._px), int(p._py))
            # Swap in depleted combat staves from inventory out of combat so they get recharged
            if (
                not in_combat
                and p.HoldItem < 0
                and frame.cursor not in {CursorId.CURSOR_IDENTIFY, CursorId.CURSOR_REPAIR, CursorId.CURSOR_DISARM, CursorId.CURSOR_RECHARGE}
                and self._repair_cast_cooldown == 0
            ):
                inv_depleted_staff = next(
                    (
                        items_by_id[iid]
                        for iid in p.InvList
                        if iid >= 0
                        and iid in items_by_id
                        and iid not in self._equip_swap_cooldowns
                        and items_by_id[iid]._itype == ItemType.STAFF
                        and int(items_by_id[iid]._iSpell) not in _non_combat_staff_spells
                        and int(items_by_id[iid]._iSpell) > 0
                        and items_by_id[iid]._iMaxCharges > 2
                        and items_by_id[iid]._iMaxDur != DUR_INDESTRUCTIBLE
                        and items_by_id[iid]._iMaxDur > 2
                        and _is_known_safe(items_by_id[iid])
                        and (
                            (items_by_id[iid]._iCharges == 0)
                            or (items_by_id[iid]._iCharges <= max(4, items_by_id[iid]._iMaxCharges // 2) and items_by_id[iid]._iMaxDur > 4)
                        )
                        and items_by_id[iid]._iMinStr <= p._pStrength
                        and items_by_id[iid]._iMinDex <= p._pDexterity
                        and items_by_id[iid]._iMinMag <= p._pMagic
                    ),
                    None,
                )
                if inv_depleted_staff is not None:
                    self._queue_equip_swap(
                        frame,
                        inv_depleted_staff.ID,
                        EquipSlot.LEFTHAND,
                        p.InvList,
                        p.InvGrid,
                        items_by_id=items_by_id,
                        cur_body_id=eq_lh_id,
                        cooldown_old=False,
                    )
                    return self.pending_actions.popleft()

        if config.use_cursor_skill_protocol and frame.cursor == CursorId.CURSOR_RECHARGE:
            self._repair_cast_cooldown = 0
            return cmd_clear_cursor()

        # 2. Primary weapon maintenance & monster-class-aware swap (Maces vs Undead, Swords vs Animals)
        weapon_id = p.InvBody[EquipSlot.LEFTHAND] if len(p.InvBody) > EquipSlot.LEFTHAND else -1
        weapon = items_by_id.get(weapon_id)
        weapon_broken = weapon is None or (
            weapon._iMaxDur != DUR_INDESTRUCTIBLE
            and weapon._iDurability != DUR_INDESTRUCTIBLE
            and weapon._iMaxDur > 0
            and weapon._iDurability <= 0
        )

        needs_swap = False
        if weapon_broken:
            needs_swap = True
        elif (
            weapon is not None
            and weapon._iMaxDur != DUR_INDESTRUCTIBLE
            and weapon._iDurability != DUR_INDESTRUCTIBLE
            and weapon._iMaxDur > 0
        ):
            dur_pct = weapon._iDurability / float(max(1, weapon._iMaxDur))
            if in_combat:
                needs_swap = weapon._iDurability <= 1
            elif has_repair_skill and weapon._iMaxDur > 2:
                needs_swap = weapon._iDurability <= 2
            elif not has_repair_skill:
                needs_swap = weapon._iDurability <= 3 or dur_pct <= 0.12
            else:
                needs_swap = weapon._iDurability <= config.durability_swap_abs or dur_pct <= config.durability_swap_pct

        def _is_healthy_dur(it: data_pb2.ItemData) -> bool:
            if it._iMaxDur == DUR_INDESTRUCTIBLE or it._iDurability == DUR_INDESTRUCTIBLE:
                return True
            if it._iMaxDur < 0:
                return True
            if it._iMaxDur == 0:
                return it._iDurability > 0
            if it._iDurability >= it._iMaxDur and it._iDurability > 1:
                return True
            if has_repair_skill and it._itype in WEAPON_ITEM_TYPES and it._iMaxDur > 2:
                return it._iDurability > 3
            if not has_repair_skill:
                return it._iDurability > 3 and (it._iDurability / float(it._iMaxDur)) > 0.12
            return (
                it._iDurability > config.durability_swap_abs
                and (it._iDurability / float(it._iMaxDur)) > config.durability_swap_pct
            )

        shield_id = p.InvBody[EquipSlot.RIGHTHAND] if len(p.InvBody) > EquipSlot.RIGHTHAND else -1
        shield_it = items_by_id.get(shield_id)
        shield_ac = effective_item_ac(shield_it)
        total_floor_mobs = self._floor_undead_seen + self._floor_animal_seen + self._floor_other_seen
        melee_heavy_floor = total_floor_mobs >= 4 and (self._floor_ranged_seen / float(total_floor_mobs)) <= 0.20
        has_fast_block = is_fast_block_shield(shield_it) or any(
            iid >= 0
            and iid in items_by_id
            and is_fast_block_shield(items_by_id[iid])
            and _meets_reqs(items_by_id[iid])
            and (items_by_id[iid]._iMaxDur == DUR_INDESTRUCTIBLE or items_by_id[iid]._iDurability > 2)
            for iid in p.InvList
        )
        has_elite_1h_melee = any(
            iid >= 0
            and iid in items_by_id
            and items_by_id[iid]._itype in {ItemType.SWORD, ItemType.MACE, ItemType.AXE}
            and unique_item_bonus(items_by_id[iid]) >= 25.0
            and _meets_reqs(items_by_id[iid])
            and (items_by_id[iid]._iMaxDur == DUR_INDESTRUCTIBLE or items_by_id[iid]._iDurability > 2)
            for iid in (list(p.InvBody) + list(p.InvList))
        )
        def _rogue_dur_ok(it: data_pb2.ItemData, *, equipped: bool = False) -> bool:
            if it._iMaxDur == DUR_INDESTRUCTIBLE or it._iDurability == DUR_INDESTRUCTIBLE or it._iMaxDur <= 0:
                return True
            return it._iDurability > (0 if equipped else 1)

        def _rogue_eff_minmax(it: data_pb2.ItemData) -> tuple[int, int]:
            if int(it._iMagical) != ItemQuality.NORMAL and not bool(it._iIdentified):
                rmin, rmax, _, _ = _est_raw_item_stats(it)
                emin = max(1, rmin)
                return emin, max(emin, rmax)
            emin = max(1, int(it._iMinDam) + (int(it._iMinDam) * max(0, int(it._iPLDam))) // 100)
            emax = max(emin, int(it._iMaxDam) + (int(it._iMaxDam) * max(0, int(it._iPLDam))) // 100)
            return emin, emax

        rogue_char_dam = (int(p._pStrength) + int(p._pDexterity)) * max(1, int(p._pLevel)) // 200
        mlvl_est_r = min(30, max(1, int(frame.currlevel)) * 2)
        stun_thresh_r = mlvl_est_r + 3
        rogue_blk_pct = min(100, int(p._pDexterity) + 20 + (int(p._pLevel) - mlvl_est_r) * 2)

        _rogue_cur_bow_usable = (
            weapon is not None
            and not weapon_broken
            and weapon._itype == ItemType.BOW
            and not _is_cursed(weapon)
            and _meets_reqs(weapon)
            and _rogue_dur_ok(weapon, equipped=True)
        )
        _rogue_cur_1h_usable = (
            weapon is not None
            and not weapon_broken
            and weapon._itype in {ItemType.SWORD, ItemType.MACE}
            and not is_two_handed_weapon(weapon)
            and not _is_cursed(weapon)
            and _meets_reqs(weapon)
            and _rogue_dur_ok(weapon, equipped=True)
        )
        _rogue_cmp_wep = None if (weapon is None or weapon_broken or weapon._itype == ItemType.BOW) else weapon

        has_usable_bow_rogue = False
        best_bow_raw_avg = 0.0
        best_bow_stun_frac = 0.0
        if p._pClass == HeroClass.ROGUE:
            _bow_cands: list[data_pb2.ItemData] = []
            if _rogue_cur_bow_usable and weapon is not None:
                _bow_cands.append(weapon)
            for iid in p.InvList:
                if iid < 0 or iid not in items_by_id:
                    continue
                bit = items_by_id[iid]
                if (
                    bit._itype == ItemType.BOW
                    and (_is_known_safe(bit) or _is_usable_unid_gear(bit, weapon if (weapon is not None and not weapon_broken and weapon._itype == ItemType.BOW) else None))
                    and _meets_reqs(bit)
                    and _rogue_dur_ok(bit, equipped=False)
                ):
                    _bow_cands.append(bit)
            if _bow_cands:
                has_usable_bow_rogue = True
                for bit in _bow_cands:
                    bmin, bmax = _rogue_eff_minmax(bit)
                    bavg = (bmin + bmax) / 2.0
                    if bavg > best_bow_raw_avg:
                        best_bow_raw_avg = bavg
                    bsfrac = max(0.0, min(1.0, (bmax + rogue_char_dam - stun_thresh_r + 1) / float(max(1, bmax - bmin + 1))))
                    if bsfrac > best_bow_stun_frac:
                        best_bow_stun_frac = bsfrac

        best_shield_ac_rogue = 0
        has_usable_shield_rogue = False
        if p._pClass == HeroClass.ROGUE:
            if (
                shield_it is not None
                and shield_it._itype == ItemType.SHIELD
                and not _is_cursed(shield_it)
                and _rogue_dur_ok(shield_it, equipped=True)
            ):
                has_usable_shield_rogue = True
                best_shield_ac_rogue = max(best_shield_ac_rogue, effective_item_ac(shield_it))
            for iid in p.InvList:
                if iid < 0 or iid not in items_by_id:
                    continue
                sit = items_by_id[iid]
                if (
                    sit._itype == ItemType.SHIELD
                    and (_is_known_safe(sit) or _is_usable_unid_gear(sit, None))
                    and _meets_reqs(sit)
                    and _rogue_dur_ok(sit, equipped=False)
                ):
                    has_usable_shield_rogue = True
                    sac = _est_raw_item_stats(sit)[2] if (int(sit._iMagical) != ItemQuality.NORMAL and not bool(sit._iIdentified)) else effective_item_ac(sit)
                    best_shield_ac_rogue = max(best_shield_ac_rogue, sac)

        has_usable_1h_melee_rogue = False
        best_1h_raw_avg = 0.0
        best_1h_floor_avg = 0.0
        if p._pClass == HeroClass.ROGUE:
            _1h_cands: list[data_pb2.ItemData] = []
            if _rogue_cur_1h_usable and weapon is not None:
                _1h_cands.append(weapon)
            for iid in p.InvList:
                if iid < 0 or iid not in items_by_id:
                    continue
                mit = items_by_id[iid]
                if (
                    mit._itype in {ItemType.SWORD, ItemType.MACE}
                    and not is_two_handed_weapon(mit)
                    and (_is_known_safe(mit) or _is_usable_unid_gear(mit, _rogue_cmp_wep))
                    and _meets_reqs(mit)
                    and _rogue_dur_ok(mit, equipped=False)
                ):
                    _1h_cands.append(mit)
            if _1h_cands:
                has_usable_1h_melee_rogue = True
                for mit in _1h_cands:
                    mmin, mmax = _rogue_eff_minmax(mit)
                    mavg = (mmin + mmax) / 2.0
                    fmult = self._weapon_class_multiplier(int(mit._itype), int(frame.currlevel))
                    if mavg > best_1h_raw_avg:
                        best_1h_raw_avg = mavg
                    if mavg * fmult > best_1h_floor_avg:
                        best_1h_floor_avg = mavg * fmult

        adj_enemies_pre = sum(
            1
            for m in (active_monsters or [])
            if max(abs(int(m.x) - int(p._px)), abs(int(m.y) - int(p._py))) <= 1
        )
        has_black_death_active = any("black death" in (m.name or "").lower() for m in (active_monsters or []))
        has_shaman_active = any("shaman" in (m.name or "").lower() for m in (active_monsters or []))
        _volley_substrs = (
            "archer", "bow", "viper", "acid", "spitter", "succub", "witch",
            "advocate", "mage", "cabalist", "magistrate", "counsellor", "lightning demon",
        )
        ranged_volley_active = sum(
            1
            for m in (active_monsters or [])
            if max(abs(int(m.x) - int(p._px)), abs(int(m.y) - int(p._py))) <= 9
            and any(sub in (m.name or "").lower() for sub in _volley_substrs)
        )

        rogue_has_holy_bolt_bd = (
            bool(int(p._pMemSpells) & (1 << (SpellID.HOLY_BOLT - 1)))
            and raw_to_display_hp(p._pMana) >= 7
        )
        want_bow_for_bd = (
            has_black_death_active
            and ranged_volley_active == 0
            and not rogue_has_holy_bolt_bd
            and (best_bow_raw_avg >= 3.5 or len(active_monsters or []) <= 2)
        )

        if p._pClass != HeroClass.ROGUE or not (has_usable_shield_rogue and has_usable_1h_melee_rogue):
            want_rogue_melee_shield = False
        elif not has_usable_bow_rogue:
            want_rogue_melee_shield = True
        elif want_bow_for_bd:
            want_rogue_melee_shield = False
        elif has_shaman_active and ranged_volley_active == 0 and best_bow_raw_avg >= 3.5:
            want_rogue_melee_shield = False
        elif ranged_volley_active >= 2 and (rogue_blk_pct >= 58 or has_fast_block):
            want_rogue_melee_shield = True
        elif frame.currlevel <= 1:
            if best_bow_raw_avg >= 3.5:
                want_rogue_melee_shield = False
            elif has_usable_shield_rogue and best_shield_ac_rogue >= 4 and best_1h_raw_avg >= 4.0:
                want_rogue_melee_shield = True
            else:
                want_rogue_melee_shield = False
        else:
            if best_bow_stun_frac >= 0.55 and best_bow_raw_avg >= 4.5 and ranged_volley_active < 2:
                want_rogue_melee_shield = False
            elif has_usable_shield_rogue and best_1h_raw_avg >= 4.0:
                want_rogue_melee_shield = True
            else:
                want_rogue_melee_shield = False

        cur_is_melee = (
            weapon is not None
            and not weapon_broken
            and weapon._itype in {ItemType.SWORD, ItemType.MACE}
            and not is_two_handed_weapon(weapon)
        )
        cur_is_bow = weapon is not None and not weapon_broken and weapon._itype == ItemType.BOW
        can_stow_shield = (
            shield_it is None
            or len(p.InvGrid) != 40
            or find_free_grid_rect(p.InvGrid, *item_grid_size(shield_it)) is not None
        )
        if p._pClass == HeroClass.ROGUE:
            if weapon is None or weapon_broken:
                rogue_melee_shield = want_rogue_melee_shield
            elif cur_is_melee and not want_rogue_melee_shield:
                if adj_enemies_pre == 0 and can_stow_shield and (
                    self._rogue_mode_swap_cd == 0
                    or want_bow_for_bd
                    or (has_shaman_active and ranged_volley_active == 0)
                ):
                    rogue_melee_shield = False
                else:
                    rogue_melee_shield = True
            elif cur_is_bow and want_rogue_melee_shield:
                if adj_enemies_pre == 0 and (
                    self._rogue_mode_swap_cd == 0 or ranged_volley_active >= 2
                ):
                    rogue_melee_shield = True
                else:
                    rogue_melee_shield = False
            else:
                rogue_melee_shield = want_rogue_melee_shield
        else:
            rogue_melee_shield = False
        warrior_knows_healing = bool(int(p._pMemSpells) & (1 << (SpellID.HEALING - 1)))
        has_pending_mag_book = any(
            iid >= 0
            and iid in items_by_id
            and items_by_id[iid]._iMiscId == ItemMiscId.IMISC_BOOK
            and int(items_by_id[iid]._iSpell) not in FORBIDDEN_DESCENT_SPELLS
            and (
                p._pClass == HeroClass.SORCERER
                or (
                    p._pClass == HeroClass.WARRIOR
                    and not warrior_knows_healing
                    and int(items_by_id[iid]._iSpell) == int(SpellID.HEALING)
                )
                or (
                    p._pClass == HeroClass.ROGUE
                    and int(items_by_id[iid]._iSpell) in {
                        int(SpellID.HEALING),
                        int(SpellID.HOLY_BOLT),
                        int(SpellID.MANA_SHIELD),
                        int(SpellID.STONE_CURSE),
                    }
                )
            )
            and p._pMagic < items_by_id[iid]._iMinMag
            and (p._pClass == HeroClass.SORCERER or (items_by_id[iid]._iMinMag - p._pMagic) <= 10)
            for iid in p.InvList
        )

        target_monster = None
        if active_monsters:
            px_now, py_now = int(p._px), int(p._py)
            near = [
                (max(abs(int(m.x) - px_now), abs(int(m.y) - py_now)), int(m.index), m)
                for m in active_monsters
                if max(abs(int(m.x) - px_now), abs(int(m.y) - py_now)) <= 6
            ]
            if near:
                near.sort()
                target_monster = near[0][2]

        def _weapon_score(it: data_pb2.ItemData, *, use_target_mult: bool = True) -> float:
            if _is_cursed(it):
                return -80.0
            if p._pClass == HeroClass.SORCERER and it._itype == ItemType.STAFF:
                sp = int(it._iSpell)
                charges = int(it._iCharges)
                if sp in {int(SpellID.HEALING), int(SpellID.HEAL_OTHER), int(SpellID.TOWN_PORTAL), int(SpellID.IDENTIFY), int(SpellID.INFRAVISION)}:
                    return -50.0
                if it._iMaxCharges > 0 and charges <= 0:
                    return 0.5
                tname = (target_monster.name or "").lower() if target_monster is not None else ""
                is_undead = any(sub in tname for sub in UNDEAD_MONSTER_SUBSTRS)
                fire_res = any(sub in tname for sub in ("burning dead", "magma demon", "lava lord", "balrog", "hell spawn", "obsidian lord", "soul burner", "advocate", "diablo"))
                light_res = any(sub in tname for sub in ("storm rider", "vortex lord", "lightning demon", "steel lord", "blood knight", "snow witch", "azure drake"))
                magic_res = any(sub in tname for sub in ("advocate", "cabalist", "magistrate", "counsellor"))
                sp_score = 4.0
                if sp == SpellID.HOLY_BOLT:
                    sp_score = 18.0 if (target_monster is None or is_undead) else -20.0
                elif sp in {SpellID.FIREBOLT, SpellID.FIREBALL}:
                    if fire_res:
                        sp_score = -20.0
                    else:
                        sp_score = 16.0 if sp == SpellID.FIREBALL else 10.0
                elif sp in {SpellID.CHARGED_BOLT, SpellID.LIGHTNING, SpellID.CHAIN_LIGHTNING}:
                    if light_res:
                        sp_score = -20.0
                    elif sp == SpellID.CHAIN_LIGHTNING:
                        sp_score = 17.0
                    elif sp == SpellID.LIGHTNING:
                        sp_score = 13.0
                    else:
                        sp_score = 9.0
                elif sp in {SpellID.BONE_SPIRIT, SpellID.BLOOD_STAR}:
                    sp_score = -20.0 if magic_res else 14.0
                staff_bonus = 25.0 if (sp_score > 0.0 and (charges > 0 or it._iMaxCharges == 0)) else 0.0
                return sp_score + staff_bonus + min(25, charges) * 0.25 + (it._iMinDam + it._iMaxDam) * 0.15

            is_unid_magic_w = int(it._iMagical) != ItemQuality.NORMAL and not bool(it._iIdentified)
            if use_target_mult and target_monster is not None:
                mult = self._monster_class_multiplier(int(it._itype), target_monster.name or "")
            else:
                mult = self._weapon_class_multiplier(
                    int(it._itype), int(frame.currlevel), is_rogue=(p._pClass == HeroClass.ROGUE)
                )
            if is_unid_magic_w:
                raw_min, raw_max, _, est_dur_w = _est_raw_item_stats(it)
                eff_min = max(1, raw_min)
                eff_max = max(eff_min, raw_max)
                base_avg = (eff_min + eff_max) / 2.0 * 0.95
                dur_term_w = min(20, max(0, est_dur_w)) * 0.03
                est_stun_thresh = min(30, max(1, int(frame.currlevel)) * 2) + 3
                if p._pClass == HeroClass.ROGUE and it._itype == ItemType.BOW:
                    stun_frac_w = max(0.0, min(1.0, (eff_max + rogue_char_dam - est_stun_thresh + 1) / float(max(1, eff_max - eff_min + 1))))
                    s = base_avg * 2.3 + eff_min * 0.5 + eff_max * 0.5 + stun_frac_w * 18.0 + dur_term_w
                else:
                    stunlock_bonus = 8.0 if (base_avg * mult >= est_stun_thresh and p._pClass in {HeroClass.WARRIOR, HeroClass.ROGUE}) else 0.0
                    stunlock_dam = max(0, eff_max) * 0.45 * mult * 0.95
                    s = base_avg * mult * 1.8 + stunlock_dam + stunlock_bonus + dur_term_w
            else:
                eff_min = max(1, int(it._iMinDam) + (int(it._iMinDam) * max(0, int(it._iPLDam))) // 100)
                eff_max = max(eff_min, int(it._iMaxDam) + (int(it._iMaxDam) * max(0, int(it._iPLDam))) // 100)
                base_avg = (eff_min + eff_max) / 2.0
                # Reward single-hit max damage & crossing Diablo 1 monster hit-recovery (stunlock) threshold
                est_stun_thresh = min(30, max(1, int(frame.currlevel)) * 2) + 3
                stunlock_bonus = 8.0 if (base_avg * mult >= est_stun_thresh and p._pClass in {HeroClass.WARRIOR, HeroClass.ROGUE}) else 0.0
                stunlock_dam = max(0, eff_max) * 0.45 * mult
                light_rad_w = int(getattr(it, "_iPLLight", 0))
                light_bonus_w = (-light_rad_w * 0.18) if light_rad_w < 0 else (-light_rad_w * 0.10)
                # Soft-cap +To-Hit valuation above +60 so redundant To-Hit doesn't drown out higher base-damage bows/weapons
                raw_to_hit = max(0, int(it._iPLToHit))
                eff_to_hit_score = min(60, raw_to_hit) * 0.18 + max(0, raw_to_hit - 60) * 0.04
                if p._pClass == HeroClass.ROGUE and it._itype == ItemType.BOW:
                    eff_to_hit_score *= 0.25 if frame.currlevel <= 8 else 0.65
                wname_s = ((it._iIName or "") + " " + (it._iName or "")).lower()
                if any(k in wname_s for k in ("haste", "speed")):
                    speed_mult = 1.25
                elif any(k in wname_s for k in ("swift", "quick", "fast", "readiness", "alacrity")):
                    speed_mult = 1.12
                else:
                    speed_mult = 1.0
                neg_pen = (
                    min(0, int(it._iPLHP)) * 0.45
                    + min(0, int(it._iPLVit)) * 0.65
                    + min(0, int(it._iPLDex)) * 0.45
                    + min(0, int(it._iPLStr)) * 0.25
                    + min(0, int(it._iPLToHit)) * 0.20
                    + min(0, int(it._iPLAC)) * 0.65
                    + min(0, int(it._iPLMag)) * (0.60 if p._pClass == HeroClass.SORCERER else 0.15)
                    + min(0, int(it._iPLMana)) * (0.40 if p._pClass == HeroClass.SORCERER else 0.05)
                )
                if p._pClass == HeroClass.ROGUE and it._itype == ItemType.BOW:
                    stun_frac_w = max(0.0, min(1.0, (eff_max + rogue_char_dam - est_stun_thresh + 1) / float(max(1, eff_max - eff_min + 1))))
                    dam_core = (base_avg * 2.3 + eff_min * 0.5 + eff_max * 0.5) * speed_mult + stun_frac_w * 18.0
                else:
                    dam_core = (base_avg * mult * 1.8 + stunlock_dam) * speed_mult + stunlock_bonus
                s = (
                    dam_core
                    + max(0, int(it._iPLDam)) * 0.008 * mult
                    + eff_to_hit_score
                    + max(0, int(it._iPLDex)) * (
                        1.5
                        if (p._pClass == HeroClass.WARRIOR and int(p._pDexterity) < 85)
                        else (0.9 if p._pClass == HeroClass.ROGUE else 0.3)
                    )
                    + max(0, int(it._iPLStr)) * (0.45 if p._pClass == HeroClass.ROGUE else 0.0)
                    + (
                        12.0
                        if (p._pClass == HeroClass.WARRIOR and any(k in wname_s for k in ("blood", "leech")))
                        else (10.0 if (p._pClass == HeroClass.ROGUE and any(k in wname_s for k in ("blood", "leech"))) else 0.0)
                    )
                    + max(0, it._iPLAC) * 0.65
                    + neg_pen
                    + light_bonus_w
                    + min(20, max(0, it._iDurability)) * 0.03
                    + unique_item_bonus(it)
                )
            if p._pClass == HeroClass.ROGUE:
                if rogue_melee_shield:
                    if it._itype == ItemType.BOW or is_two_handed_weapon(it):
                        s -= 35.0
                elif it._itype == ItemType.BOW:
                    s += 8.0
            if p._pClass == HeroClass.WARRIOR and it._itype == ItemType.STAFF:
                return -50.0
            if p._pClass == HeroClass.WARRIOR and is_two_handed_weapon(it):
                w_shield_ac = shield_ac if shield_it is not None else 0
                if shield_it is None:
                    for sid_i in p.InvList:
                        if sid_i < 0 or sid_i not in items_by_id:
                            continue
                        sit_i = items_by_id[sid_i]
                        if (
                            sit_i._itype == ItemType.SHIELD
                            and (_is_known_safe(sit_i) or _is_usable_unid_gear(sit_i, None))
                            and _meets_reqs(sit_i)
                            and (sit_i._iMaxDur == DUR_INDESTRUCTIBLE or sit_i._iMaxDur <= 0 or sit_i._iDurability > 2)
                        ):
                            sit_ac = effective_item_ac(sit_i)
                            w_shield_ac = max(w_shield_ac, sit_ac)
                if w_shield_ac > 0:
                    s -= w_shield_ac * 1.8 + 30.0
            return s

        warrior_holding_staff = (
            p._pClass == HeroClass.WARRIOR and weapon is not None and weapon._itype == ItemType.STAFF
        )
        weapon_cursed = weapon is not None and _is_cursed(weapon)
        sorc_holding_staff = (
            p._pClass == HeroClass.SORCERER and weapon is not None and weapon._itype == ItemType.STAFF
        )
        sorc_staff_cur_score = _weapon_score(weapon) if (sorc_holding_staff and weapon is not None) else 0.0
        sorc_staff_needs_alt = sorc_holding_staff and (
            sorc_staff_cur_score < 0.0
            or (weapon is not None and weapon._iMaxCharges > 0 and weapon._iCharges <= 0)
        )
        has_healthy_inv_1h_rogue = (
            p._pClass == HeroClass.ROGUE
            and rogue_melee_shield
            and any(
                iid >= 0
                and iid in items_by_id
                and items_by_id[iid]._itype in {ItemType.SWORD, ItemType.MACE}
                and not is_two_handed_weapon(items_by_id[iid])
                and _meets_reqs(items_by_id[iid])
                and (
                    _is_known_safe(items_by_id[iid])
                    or _is_usable_unid_gear(items_by_id[iid], None if (weapon is None or weapon_broken or weapon._itype == ItemType.BOW) else weapon)
                )
                and (items_by_id[iid]._iMaxDur == DUR_INDESTRUCTIBLE or items_by_id[iid]._iMaxDur <= 0 or items_by_id[iid]._iDurability > 1)
                for iid in p.InvList
            )
        )
        best_backup: data_pb2.ItemData | None = None
        best_rank: tuple[int, float] = (-1, -1e9)
        best_score = -1e9
        for iid in p.InvList:
            if iid < 0 or iid not in items_by_id:
                continue
            cand = items_by_id[iid]
            if cand._itype not in WEAPON_ITEM_TYPES:
                continue
            if iid in self._equip_swap_cooldowns and not weapon_broken and not warrior_holding_staff and not weapon_cursed:
                is_rogue_urgent_mode_cand = (
                    p._pClass == HeroClass.ROGUE
                    and (
                        (cur_is_melee and not rogue_melee_shield and cand._itype == ItemType.BOW)
                        or (cur_is_bow and rogue_melee_shield and cand._itype in {ItemType.SWORD, ItemType.MACE} and not is_two_handed_weapon(cand))
                    )
                )
                if not is_rogue_urgent_mode_cand and not (
                    p._pClass == HeroClass.SORCERER
                    and cand._itype == ItemType.STAFF
                    and (not sorc_holding_staff or sorc_staff_needs_alt)
                ):
                    continue
            if p._pClass == HeroClass.WARRIOR and cand._itype in {ItemType.BOW, ItemType.STAFF}:
                continue
            if p._pClass == HeroClass.ROGUE and rogue_melee_shield and (
                cand._itype == ItemType.STAFF
                or (
                    (cand._itype == ItemType.BOW or is_two_handed_weapon(cand))
                    and (not weapon_broken or has_healthy_inv_1h_rogue)
                )
            ):
                continue
            if p._pClass == HeroClass.ROGUE and not rogue_melee_shield and cand._itype != ItemType.BOW and (
                (weapon is not None and not weapon_broken and weapon._itype == ItemType.BOW)
                or (cur_is_melee and has_usable_bow_rogue)
            ):
                continue
            if p._pClass == HeroClass.SORCERER and cand._itype in {ItemType.BOW, ItemType.AXE}:
                continue
            if cand._iMaxDur != DUR_INDESTRUCTIBLE and cand._iMaxDur > 0 and cand._iDurability <= 1:
                continue
            if not _is_usable_unid_gear(cand, weapon if not weapon_broken else None):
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
            cur_mult = (
                self._monster_class_multiplier(int(weapon._itype), target_monster.name or "")
                if (target_monster is not None and weapon is not None and not weapon_broken)
                else 1.0
            )
            hp_pct_now = raw_to_display_hp(p._pHitPoints) / float(max(1, raw_to_display_hp(p._pMaxHP)))
            adj_enemies_now = sum(
                1
                for m in (active_monsters or [])
                if max(abs(int(m.x) - int(p._px)), abs(int(m.y) - int(p._py))) <= 1
            )
            favored_close = (
                sum(
                    1
                    for m in (active_monsters or [])
                    if max(abs(int(m.x) - int(p._px)), abs(int(m.y) - int(p._py))) <= 5
                    and self._monster_class_multiplier(int(weapon._itype), m.name or "") > 1.1
                )
                if (weapon is not None and not weapon_broken)
                else 0
            )
            non_weak_close = (
                sum(
                    1
                    for m in (active_monsters or [])
                    if max(abs(int(m.x) - int(p._px)), abs(int(m.y) - int(p._py))) <= 5
                    and self._monster_class_multiplier(int(weapon._itype), m.name or "") >= 1.0
                )
                if (weapon is not None and not weapon_broken)
                else 0
            )
            cand_mult = (
                self._monster_class_multiplier(int(best_backup._itype), target_monster.name or "")
                if target_monster is not None
                else 1.0
            )
            target_dist = (
                max(abs(int(target_monster.x) - int(p._px)), abs(int(target_monster.y) - int(p._py)))
                if target_monster is not None
                else 99
            )
            is_shield_melee_hero = (p._pClass == HeroClass.WARRIOR) or (
                p._pClass == HeroClass.ROGUE and rogue_melee_shield
            )
            type_mismatch_swap = (
                self._weapon_swap_cooldown == 0
                and p._pClass != HeroClass.SORCERER
                and target_monster is not None
                and weapon is not None
                and not weapon_broken
                and cur_mult < 0.9
                and cand_healthy
                and _is_known_safe(best_backup)
                and (
                    (
                        is_shield_melee_hero
                        and bool(target_monster.unique)
                        and best_score > cur_score * 1.45
                        and (not in_combat or (adj_enemies_now == 0 and hp_pct_now >= 0.70))
                    )
                    or (
                        is_shield_melee_hero
                        and not bool(target_monster.unique)
                        and target_dist <= 4
                        and non_weak_close == 0
                        and cand_mult >= 1.0
                        and not (shield_it is not None and is_two_handed_weapon(best_backup))
                        and not (
                            frame.currlevel >= 3
                            and int(weapon._iMaxDam) >= 9
                            and int(best_backup._iMaxDam) <= 6
                            and int(best_backup._iPLDam) <= 0
                        )
                        and not (
                            int(weapon._iMaxDam) >= 6
                            and int(best_backup._iMaxDam) <= 5
                            and int(best_backup._iPLDam) <= 0
                        )
                        and not (
                            int(weapon._iMaxDam) >= 8
                            and best_backup._itype == ItemType.MACE
                            and int(best_backup._iMinDam) <= 1
                            and int(best_backup._iMaxDam) <= 6
                            and int(best_backup._iPLDam) <= 0
                        )
                        and (p._pClass != HeroClass.ROGUE or target_dist >= 3)
                        and best_score > cur_score * (1.60 if p._pClass == HeroClass.ROGUE else 1.40)
                        and adj_enemies_now == 0
                        and hp_pct_now >= 0.45
                    )
                    or (
                        not is_shield_melee_hero
                        and best_score > cur_score * 1.45
                        and (not in_combat or (adj_enemies_now == 0 and hp_pct_now >= 0.70))
                    )
                )
            )
            is_heal_staff_now = (
                weapon is not None
                and weapon._itype == ItemType.STAFF
                and weapon._iSpell in {SpellID.HEALING, SpellID.HEAL_OTHER}
            )
            mana_now = raw_to_display_hp(p._pMana)
            weapon_staff_empty = (
                weapon is not None
                and weapon._itype == ItemType.STAFF
                and weapon._iMaxCharges > 0
                and weapon._iCharges <= 0
            )
            weapon_staff_has_charges = (
                weapon is not None
                and weapon._itype == ItemType.STAFF
                and (weapon._iMaxCharges == 0 or weapon._iCharges > 0)
            )
            sorc_staff_swap = (
                p._pClass == HeroClass.SORCERER
                and weapon is not None
                and not weapon_broken
                and not (not in_combat and is_heal_staff_now and hp_pct_now < 0.80 and weapon._iCharges > 0)
                and best_score > 4.0
                and cand_healthy
                and (
                    (
                        weapon._itype == ItemType.STAFF
                        and (
                            (best_backup._itype == ItemType.STAFF and cur_score < 0.0)
                            or (weapon_staff_empty and (best_backup._itype == ItemType.STAFF or mana_now < 6))
                        )
                    )
                    or (
                        weapon._itype != ItemType.STAFF
                        and best_backup._itype == ItemType.STAFF
                        and best_score > 10.0
                    )
                )
            )
            sorc_keep_charged_staff = (
                p._pClass == HeroClass.SORCERER
                and weapon_staff_has_charges
                and not is_heal_staff_now
                and not weapon_broken
                and best_backup._itype != ItemType.STAFF
            )
            heal_staff_in_combat_swap = (
                (
                    in_combat
                    and is_heal_staff_now
                    and best_score > 4.0
                    and cand_healthy
                )
                or (
                    warrior_holding_staff
                    and cand_healthy
                    and best_backup._itype != ItemType.STAFF
                    and (
                        in_combat
                        or not is_heal_staff_now
                        or hp_pct_now >= 0.78
                        or weapon._iCharges <= 0
                    )
                )
            )
            min_upg_delta = (
                5.0
                if (
                    p._pClass == HeroClass.SORCERER
                    and weapon is not None
                    and weapon._itype != ItemType.STAFF
                    and best_backup._itype != ItemType.STAFF
                )
                else 1.2
            )
            is_regular_upgrade = (
                self._weapon_swap_cooldown == 0
                and not in_combat
                and not needs_swap
                and not sorc_keep_charged_staff
                and not (is_heal_staff_now and hp_pct_now < 0.78 and weapon._iCharges > 0 and self._heal_cast_cooldown > 0)
                and not (has_pending_mag_book and weapon is not None and weapon._iPLMag > 0)
                and _is_usable_unid_gear(best_backup, weapon if not weapon_broken else None)
                and cand_healthy
                and (
                    (
                        is_shield_melee_hero
                        and weapon is not None
                        and not weapon_broken
                        and _weapon_score(best_backup, use_target_mult=False)
                        > _weapon_score(weapon, use_target_mult=False) + min_upg_delta
                    )
                    or (
                        (not is_shield_melee_hero or weapon is None or weapon_broken)
                        and best_score > cur_score + min_upg_delta
                    )
                )
            )
            rogue_mode_switch_swap = (
                p._pClass == HeroClass.ROGUE
                and weapon is not None
                and not weapon_broken
                and adj_enemies_now == 0
                and cand_healthy
                and (
                    (cur_is_melee and not rogue_melee_shield and best_backup._itype == ItemType.BOW and can_stow_shield)
                    or (cur_is_bow and rogue_melee_shield and best_backup._itype in {ItemType.SWORD, ItemType.MACE} and not is_two_handed_weapon(best_backup))
                )
            )
            if (needs_swap and swap_improves_dur and not sorc_keep_charged_staff) or type_mismatch_swap or sorc_staff_swap or heal_staff_in_combat_swap or is_regular_upgrade or rogue_mode_switch_swap:
                if rogue_mode_switch_swap:
                    self._rogue_mode_swap_cd = 100 if config.wait_while_busy else 40
                if not needs_swap and not weapon_broken and not is_heal_staff_now:
                    cd_swap = (
                        (60 if ((is_shield_melee_hero and type_mismatch_swap) or rogue_mode_switch_swap) else 180)
                        if config.wait_while_busy
                        else (40 if ((is_shield_melee_hero and type_mismatch_swap) or rogue_mode_switch_swap) else 60)
                    )
                else:
                    cd_swap = 60
                if (
                    not needs_swap
                    and not weapon_broken
                    and not is_heal_staff_now
                    and not warrior_holding_staff
                    and not weapon_cursed
                ):
                    self._weapon_swap_cooldown = (
                        120
                        if (p._pClass == HeroClass.ROGUE and type_mismatch_swap and config.wait_while_busy)
                        else (40 if config.wait_while_busy else 20)
                    )
                self._queue_equip_swap(
                    frame,
                    best_backup.ID,
                    EquipSlot.LEFTHAND,
                    p.InvList,
                    p.InvGrid,
                    items_by_id=items_by_id,
                    cur_body_id=weapon_id,
                    drop_old=weapon_broken and weapon_id >= 0,
                    swap_cooldown=cd_swap,
                )
                return self.pending_actions.popleft()

        any_broken_def = any(
            sl < len(p.InvBody)
            and p.InvBody[sl] >= 0
            and p.InvBody[sl] in items_by_id
            and items_by_id[p.InvBody[sl]]._iMaxDur not in {0, DUR_INDESTRUCTIBLE}
            and items_by_id[p.InvBody[sl]]._iDurability <= 0
            for sl in (EquipSlot.HEAD, EquipSlot.BODY, EquipSlot.RIGHTHAND)
        )
        hp_pct_ms_eq = raw_to_display_hp(p._pHitPoints) / float(max(1, raw_to_display_hp(p._pMaxHP)))
        adj_ms_eq = sum(
            1
            for m in (active_monsters or [])
            if max(abs(int(m.x) - int(p._px)), abs(int(m.y) - int(p._py))) <= 1
        )
        missing_shield_equip = (
            p._pClass in {HeroClass.WARRIOR, HeroClass.ROGUE}
            and not is_two_handed_weapon(weapon)
            and shield_it is None
            and (adj_ms_eq == 0 or (adj_ms_eq <= 1 and hp_pct_ms_eq >= 0.45))
            and any(
                iid >= 0
                and iid in items_by_id
                and items_by_id[iid]._itype == ItemType.SHIELD
                and _meets_reqs(items_by_id[iid])
                and (_is_known_safe(items_by_id[iid]) or _is_usable_unid_gear(items_by_id[iid], None))
                and (
                    items_by_id[iid]._iMaxDur == DUR_INDESTRUCTIBLE
                    or items_by_id[iid]._iMaxDur <= 0
                    or items_by_id[iid]._iDurability > 0
                )
                for iid in p.InvList
            )
        )
        if in_combat and not any_broken_def and not missing_shield_equip:
            belt_heal_cnt = sum(
                1
                for v in p.SpdList
                if v >= 0
                and v in items_by_id
                and items_by_id[v]._iMiscId in {
                    ItemMiscId.IMISC_FULLREJUV,
                    ItemMiscId.IMISC_REJUV,
                    ItemMiscId.IMISC_FULLHEAL,
                    ItemMiscId.IMISC_HEAL,
                }
            )
            if (
                config.restock_belt_from_inventory
                and p.HoldItem < 0
                and belt_heal_cnt < 2
                and not any(
                    max(abs(int(m.x) - int(p._px)), abs(int(m.y) - int(p._py))) <= 1
                    for m in (active_monsters or [])
                )
            ):
                _em_prio = {
                    ItemMiscId.IMISC_FULLREJUV: 0,
                    ItemMiscId.IMISC_REJUV: 1,
                    ItemMiscId.IMISC_FULLHEAL: 2,
                    ItemMiscId.IMISC_HEAL: 3,
                }
                _em_inv = [
                    items_by_id[iid]
                    for iid in p.InvList
                    if iid >= 0 and iid in items_by_id and items_by_id[iid]._iMiscId in _em_prio
                ]
                _em_slot = next((i for i, v in enumerate(p.SpdList) if v < 0), None)
                if _em_inv and _em_slot is not None:
                    _em_inv.sort(key=lambda it: (_em_prio[it._iMiscId], it.ID))
                    if not frame.invflag:
                        self.pending_actions.append(cmd_toggle_inventory())
                    self.pending_actions.append(cmd_put_in_cursor(_em_inv[0].ID))
                    self.pending_actions.append(cmd_put_cursor_item(EquipSlot.BELT1 + _em_slot))
                    self.pending_actions.append(cmd_toggle_inventory())
                    return self.pending_actions.popleft()
            return None

        # 3. Defensive gear upgrades & pre-break swap preservation (Shield / Armor / Helm / Amulet / Rings)
        def _armor_score(it: data_pb2.ItemData, *, exclude_slot: int | None = None) -> float:
            # Broken armor/helm/shield gives 0 AC in Diablo 1: ensure any healthy replacement swaps in immediately
            if it._iMaxDur != DUR_INDESTRUCTIBLE and it._iMaxDur > 0 and it._iDurability <= 0:
                return -100.0
            if _is_cursed(it):
                return -80.0
            ac_weight = 1.45 if p._pClass in {HeroClass.WARRIOR, HeroClass.ROGUE} else 1.0
            if int(it._iMagical) != ItemQuality.NORMAL and not bool(it._iIdentified):
                _, _, est_ac, est_dur = _est_raw_item_stats(it)
                return est_ac * 0.95 * ac_weight + min(25, max(0, est_dur)) * 0.08
            fast_blk_bonus = 0.0
            if is_fast_block_shield(it):
                fast_blk_bonus = 18.0 if p._pClass in {HeroClass.ROGUE, HeroClass.SORCERER} else 4.0
            other_fr = other_lr = other_mr = 0
            other_fhr = 0
            for sl, bid in enumerate(p.InvBody):
                if sl == exclude_slot or bid < 0 or bid == it.ID or bid not in items_by_id:
                    continue
                bit = items_by_id[bid]
                other_fr += max(0, int(bit._iPLFR))
                other_lr += max(0, int(bit._iPLLR))
                other_mr += max(0, int(bit._iPLMR))
                if bit._iMaxDur == DUR_INDESTRUCTIBLE or bit._iMaxDur <= 0 or bit._iDurability > 0:
                    bname_f = ((bit._iIName or "") + " " + (bit._iName or "")).lower()
                    if "harmony" in bname_f:
                        other_fhr = max(other_fhr, 3)
                    elif "stability" in bname_f:
                        other_fhr = max(other_fhr, 2)
                    elif "balance" in bname_f:
                        other_fhr = max(other_fhr, 1)
            aname_f = ((it._iIName or "") + " " + (it._iName or "")).lower()
            it_fhr = 3 if "harmony" in aname_f else (2 if "stability" in aname_f else (1 if "balance" in aname_f else 0))
            fhr_score = max(0, it_fhr - other_fhr) * (
                7.0 if p._pClass == HeroClass.WARRIOR else (6.5 if p._pClass == HeroClass.ROGUE else 4.0)
            )
            eff_fr = max(0, min(75 - other_fr, int(it._iPLFR)))
            eff_lr = max(0, min(75 - other_lr, int(it._iPLLR)))
            eff_mr = max(0, min(75 - other_mr, int(it._iPLMR)))
            base_lvl_r = ((max(1, int(frame.currlevel)) - 1) % 16) + 1
            high_ac_pivot = base_lvl_r >= 11 and int(p._pArmorClass) >= 80
            if base_lvl_r >= 13:
                res_score = (eff_fr * 2.2 + eff_lr * 1.0 + eff_mr * 2.4) if high_ac_pivot else (eff_fr * 1.4 + eff_lr * 0.8 + eff_mr * 1.5)
            elif base_lvl_r >= 9:
                res_score = (eff_fr * 1.8 + eff_lr * 1.5 + eff_mr * 0.8) if high_ac_pivot else (eff_fr * 1.3 + eff_lr * 1.1 + eff_mr * 0.6)
            else:
                res_score = (eff_fr + eff_lr + eff_mr) * 0.25
            mag_weight = 0.55 if p._pClass == HeroClass.SORCERER else 0.25
            mana_weight = 0.35 if p._pClass == HeroClass.SORCERER else 0.05
            dex_weight = (
                (1.8 if int(p._pDexterity) < 85 else 0.6)
                if p._pClass == HeroClass.WARRIOR
                else (1.1 if p._pClass == HeroClass.ROGUE else 0.45)
            )
            leech_bonus = (
                10.0
                if (
                    p._pClass in {HeroClass.WARRIOR, HeroClass.ROGUE}
                    and any(k in aname_f for k in ("blood", "leech", "sprits", "spirits", "undead crown"))
                )
                else 0.0
            )
            light_rad = int(getattr(it, "_iPLLight", 0))
            # Negative light radius shrinks monster wake-up range (huge in Ironman); +light wakes whole rooms
            light_bonus = (-light_rad * 0.22) if light_rad < 0 else (-light_rad * 0.12)
            low_max_dur_pen = (
                (6 - int(it._iMaxDur)) * 1.2
                if (has_repair_skill and it._iMaxDur != DUR_INDESTRUCTIBLE and 0 < int(it._iMaxDur) <= 5)
                else 0.0
            )
            return (
                effective_item_ac(it) * ac_weight
                + int(it._iPLToHit) * 0.25
                + int(it._iPLDex) * dex_weight
                + int(it._iPLMag) * mag_weight
                + int(it._iPLMana) * mana_weight
                + int(it._iPLStr) * 0.25
                + int(it._iPLVit) * 0.6
                + int(it._iPLHP) * 0.45
                + res_score
                + fast_blk_bonus
                + fhr_score
                + leech_bonus
                + light_bonus
                + unique_item_bonus(it)
                + min(25, max(0, it._iDurability)) * 0.08
                - low_max_dur_pen
            )

        is_two_handed = is_two_handed_weapon(weapon)
        best_def_upgrade: tuple[tuple[int, float], int, int, int, bool] | None = None
        for iid in p.InvList:
            if iid < 0 or iid not in items_by_id:
                continue
            cand = items_by_id[iid]
            if not _meets_reqs(cand):
                continue
            target_slots: tuple[int, ...]
            has_dur = True
            if cand._itype == ItemType.SHIELD:
                if is_two_handed or (p._pClass == HeroClass.ROGUE and not rogue_melee_shield):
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

            if has_dur and cand._iMaxDur != DUR_INDESTRUCTIBLE and cand._iMaxDur > 0 and cand._iDurability <= 0:
                continue
            cand_very_low_dur = (
                has_dur and cand._iMaxDur != DUR_INDESTRUCTIBLE and cand._iMaxDur > 0 and cand._iDurability <= 2
            )
            cand_low_dur = (
                has_dur
                and not has_repair_skill
                and cand._iMaxDur != DUR_INDESTRUCTIBLE
                and cand._iMaxDur > 0
                and (
                    cand._iDurability <= 3
                    or (cand._iDurability / float(cand._iMaxDur)) <= 0.15
                )
            )

            cand_score = _armor_score(cand)
            chosen_slot = None
            chosen_cur_score = 1e9
            chosen_cur_low_dur = False
            chosen_cur_broken = False
            chosen_cur_id = -1
            for ts in target_slots:
                if ts >= len(p.InvBody):
                    continue
                cur_id = p.InvBody[ts]
                cur_it = items_by_id.get(cur_id)
                cur_broken = (
                    cur_it is not None
                    and has_dur
                    and cur_it._iMaxDur != DUR_INDESTRUCTIBLE
                    and cur_it._iMaxDur > 0
                    and cur_it._iDurability <= 0
                )
                if in_combat and not cur_broken and not (ts == EquipSlot.RIGHTHAND and cur_it is None and missing_shield_equip):
                    continue
                if cand_very_low_dur and not cur_broken:
                    continue
                if not _is_usable_unid_gear(cand, None if cur_broken else cur_it):
                    continue
                if cur_it is None:
                    chosen_slot = ts
                    chosen_cur_score = -1.0
                    chosen_cur_low_dur = True
                    chosen_cur_broken = False
                    chosen_cur_id = -1
                    break
                if has_pending_mag_book and cur_it._iPLMag > 0 and not cur_broken:
                    continue
                cur_unrepairable = (
                    has_dur
                    and has_repair_skill
                    and cur_it._iMaxDur != DUR_INDESTRUCTIBLE
                    and (
                        (
                            0 < cur_it._iMaxDur <= 2
                            and (cand._iMaxDur == DUR_INDESTRUCTIBLE or cand._iMaxDur > 2)
                        )
                        or (
                            0 < cur_it._iMaxDur <= 3
                            and (cand._iMaxDur == DUR_INDESTRUCTIBLE or cand._iMaxDur >= 10)
                        )
                    )
                )
                cur_low_dur = (
                    cur_broken
                    or cur_unrepairable
                    or (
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
                )
                cs = -100.0 if cur_broken else _armor_score(cur_it)
                if cur_low_dur and not chosen_cur_low_dur:
                    chosen_cur_score = cs
                    chosen_slot = ts
                    chosen_cur_low_dur = True
                    chosen_cur_broken = cur_broken
                    chosen_cur_id = cur_id
                elif cur_low_dur == chosen_cur_low_dur and cs < chosen_cur_score:
                    chosen_cur_score = cs
                    chosen_slot = ts
                    chosen_cur_broken = cur_broken
                    chosen_cur_id = cur_id
            if chosen_slot is not None and (
                chosen_cur_score < 0
                or (
                    cand.ID not in self._equip_swap_cooldowns
                    and not cand_low_dur
                    and (chosen_cur_low_dur or cand_score >= chosen_cur_score + (1.2 if p._pClass == HeroClass.ROGUE else 2.0))
                )
            ):
                priority = (2 if chosen_cur_broken else (1 if chosen_cur_low_dur else 0), cand_score - chosen_cur_score)
                if best_def_upgrade is None or priority > best_def_upgrade[0]:
                    best_def_upgrade = (priority, cand.ID, chosen_slot, chosen_cur_id, chosen_cur_broken)

        if best_def_upgrade is not None:
            self._queue_equip_swap(
                frame,
                best_def_upgrade[1],
                best_def_upgrade[2],
                p.InvList,
                p.InvGrid,
                items_by_id=items_by_id,
                cur_body_id=best_def_upgrade[3],
                drop_old=best_def_upgrade[4],
            )
            return self.pending_actions.popleft()

        if in_combat:
            return None

        # 3b. Restock empty belt slots from inventory potions (prevents empty-belt stun-lock)
        if config.restock_belt_from_inventory:
            pot_prio = {
                ItemMiscId.IMISC_FULLREJUV: 0,
                ItemMiscId.IMISC_REJUV: 1,
                ItemMiscId.IMISC_FULLHEAL: 2,
                ItemMiscId.IMISC_HEAL: 3,
            }
            def _belt_prio(it: data_pb2.ItemData) -> int | None:
                if it._iMiscId in pot_prio:
                    return pot_prio[it._iMiscId]
                if not config.use_cursor_skill_protocol and it._iMiscId in SCROLL_MISC_IDS and (
                    it._iSpell == SpellID.HEALING or "healing" in (it._iName or "").lower()
                ):
                    return 4
                return None
            inv_pots = [
                items_by_id[iid]
                for iid in p.InvList
                if iid >= 0 and iid in items_by_id and _belt_prio(items_by_id[iid]) is not None
            ]
            if inv_pots:
                inv_pots.sort(key=lambda it: (_belt_prio(it) or 99, it.ID))
                chosen_pot = inv_pots[0]
                if p._pClass == HeroClass.WARRIOR:
                    belt_emerg = sum(
                        1
                        for v in p.SpdList
                        if v >= 0
                        and v in items_by_id
                        and items_by_id[v]._iMiscId in {
                            ItemMiscId.IMISC_FULLREJUV,
                            ItemMiscId.IMISC_REJUV,
                            ItemMiscId.IMISC_FULLHEAL,
                        }
                    )
                    belt_small = sum(
                        1
                        for v in p.SpdList
                        if v >= 0
                        and v in items_by_id
                        and items_by_id[v]._iMiscId == ItemMiscId.IMISC_HEAL
                    )
                    if belt_emerg >= 2 and belt_small < 2:
                        small_inv_pot = next(
                            (it for it in inv_pots if it._iMiscId == ItemMiscId.IMISC_HEAL),
                            None,
                        )
                        if small_inv_pot is not None:
                            chosen_pot = small_inv_pot
                free_belt = next((i for i, v in enumerate(p.SpdList) if v < 0), None)
                if free_belt is not None:
                    if not frame.invflag:
                        self.pending_actions.append(cmd_toggle_inventory())
                    self.pending_actions.append(cmd_put_in_cursor(chosen_pot.ID))
                    self.pending_actions.append(cmd_put_cursor_item(EquipSlot.BELT1 + free_belt))
                    self.pending_actions.append(cmd_toggle_inventory())
                    return self.pending_actions.popleft()
                if p._pClass != HeroClass.SORCERER:
                    mana_belt_slot = next(
                        (
                            i
                            for i, v in enumerate(p.SpdList)
                            if v >= 0
                            and v in items_by_id
                            and items_by_id[v]._iMiscId in {ItemMiscId.IMISC_MANA, ItemMiscId.IMISC_FULLMANA}
                        ),
                        None,
                    )
                    if mana_belt_slot is not None:
                        free_inv_for_mana = next((i for i, v in enumerate(p.InvList) if v == -1 or v == chosen_pot.ID), None)
                        has_useful_spell_b = bool(int(p._pMemSpells) & ((1 << (SpellID.HEALING - 1)) | (1 << (SpellID.FIREBALL - 1)) | (1 << (SpellID.MANA_SHIELD - 1))))
                        if not frame.invflag:
                            self.pending_actions.append(cmd_toggle_inventory())
                        self.pending_actions.append(cmd_put_in_cursor(chosen_pot.ID))
                        self.pending_actions.append(cmd_put_cursor_item(EquipSlot.BELT1 + mana_belt_slot))
                        if has_useful_spell_b and free_inv_for_mana is not None:
                            self.pending_actions.append(cmd_put_cursor_item(EquipSlot.INV1 + free_inv_for_mana))
                        else:
                            self.pending_actions.append(cmd_drop_cursor_item())
                        self.pending_actions.append(cmd_toggle_inventory())
                        return self.pending_actions.popleft()

        # 4. Purge broken (dur == 0) gear, confirmed cursed gear, inferior excess armor, and excess weapons
        for iid in p.InvList:
            if iid < 0 or iid not in items_by_id:
                continue
            brk = items_by_id[iid]
            if (
                brk._itype in (WEAPON_ITEM_TYPES | {ItemType.SHIELD, ItemType.LIGHT_ARMOR, ItemType.MEDIUM_ARMOR, ItemType.HEAVY_ARMOR, ItemType.HELM})
                and brk._iMaxDur != DUR_INDESTRUCTIBLE
                and brk._iMaxDur > 0
                and brk._iDurability <= 0
            ):
                self._queue_drop_inv_item(frame, iid)
                return self.pending_actions.popleft()

        if any(cell < 0 for cell in p.InvGrid):
            occupied = sum(1 for cell in p.InvGrid if cell >= 0)
        else:
            occupied = sum(1 for cell in p.InvGrid if cell != 0)
        fill_ratio_now = occupied / float(INV_GRID_CELLS)
        free_inv_slots = sum(1 for v in p.InvList if v == -1)

        # 4a. Drop excess Mana potions on non-Sorcerers so bag space isn't starved
        if p._pClass != HeroClass.SORCERER and (fill_ratio_now >= 0.65 or free_inv_slots < 8):
            has_any_caster_spell = bool(int(p._pMemSpells) & ((1 << (SpellID.HEALING - 1)) | (1 << (SpellID.FIREBALL - 1)) | (1 << (SpellID.MANA_SHIELD - 1)) | (1 << (SpellID.STONE_CURSE - 1))))
            mana_cap = 8 if has_any_caster_spell else 2
            inv_mana_ids = [
                iid
                for iid in p.InvList
                if iid >= 0
                and iid in items_by_id
                and items_by_id[iid]._iMiscId in {ItemMiscId.IMISC_MANA, ItemMiscId.IMISC_FULLMANA}
            ]
            total_mana_count = len(inv_mana_ids) + sum(
                1
                for iid in p.SpdList
                if iid >= 0
                and iid in items_by_id
                and items_by_id[iid]._iMiscId in {ItemMiscId.IMISC_MANA, ItemMiscId.IMISC_FULLMANA}
            )
            if total_mana_count > mana_cap and inv_mana_ids:
                inv_mana_ids.sort(key=lambda mid: 0 if items_by_id[mid]._iMiscId == ItemMiscId.IMISC_MANA else 1)
                self._queue_drop_inv_item(frame, inv_mana_ids[0])
                return self.pending_actions.popleft()

        if p._pClass == HeroClass.WARRIOR and (fill_ratio_now >= 0.45 or free_inv_slots < 10):
            for iid in p.InvList:
                if iid < 0 or iid not in items_by_id:
                    continue
                b_it = items_by_id[iid]
                if b_it._iMiscId == ItemMiscId.IMISC_BOOK and (
                    int(b_it._iSpell) != int(SpellID.HEALING)
                    or (warrior_knows_healing and int(b_it._iMinMag) > int(p._pMagic))
                ):
                    self._queue_drop_inv_item(frame, iid)
                    return self.pending_actions.popleft()

        if fill_ratio_now >= 0.55 or free_inv_slots < 8:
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
            best_backup_by_slot: dict[int, int] = {}
            rogue_keep_shield_ids: set[int] = set()
            if not has_repair_skill and free_inv_slots >= 4 and fill_ratio_now < 0.85:
                rogue_shield_cands: list[data_pb2.ItemData] = []
                for iid in p.InvList:
                    if iid < 0 or iid not in items_by_id:
                        continue
                    bit = items_by_id[iid]
                    if bit._itype not in slot_map or not _is_known_safe(bit) or not _meets_reqs(bit):
                        continue
                    if bit._iMaxDur != DUR_INDESTRUCTIBLE and bit._iMaxDur > 0 and bit._iDurability <= 2:
                        continue
                    bslot = slot_map[bit._itype]
                    if bslot not in best_backup_by_slot or _armor_score(bit) > _armor_score(items_by_id[best_backup_by_slot[bslot]]):
                        best_backup_by_slot[bslot] = iid
                    if p._pClass == HeroClass.ROGUE and bit._itype == ItemType.SHIELD:
                        rogue_shield_cands.append(bit)
                if p._pClass == HeroClass.ROGUE and rogue_shield_cands and fill_ratio_now < 0.80:
                    rogue_shield_cands.sort(key=_armor_score, reverse=True)
                    best_sh_ref = shield_it if (shield_it is not None and shield_it._itype == ItemType.SHIELD) else rogue_shield_cands[0]
                    sh_low_dur = (
                        best_sh_ref._iMaxDur != DUR_INDESTRUCTIBLE
                        and best_sh_ref._iMaxDur > 0
                        and (
                            best_sh_ref._iDurability <= 10
                            or (best_sh_ref._iDurability / float(best_sh_ref._iMaxDur)) <= 0.60
                            or (frame.currlevel >= 2 and best_sh_ref._iMaxDur <= 18)
                        )
                    )
                    if sh_low_dur:
                        for s_keep in rogue_shield_cands[:2]:
                            rogue_keep_shield_ids.add(s_keep.ID)
            seen_unid_slots: set[int] = set()
            seen_unid_acc: set[int] = set()
            for iid in p.InvList:
                if iid < 0 or iid not in items_by_id:
                    continue
                cand = items_by_id[iid]
                if cand._itype in {ItemType.RING, ItemType.AMULET}:
                    if has_pending_mag_book and cand._iPLMag > 0:
                        continue
                    # Retain high-resist swap jewelry (>=20% Fire/Light/Magic) for Caves/Hell resist-cap swaps
                    if _is_known_safe(cand) and max(int(cand._iPLFR), int(cand._iPLLR), int(cand._iPLMR)) >= 20 and fill_ratio_now < 0.88:
                        continue
                    if _is_known_safe(cand):
                        if cand._itype == ItemType.AMULET:
                            eq_id = p.InvBody[EquipSlot.AMULET] if len(p.InvBody) > EquipSlot.AMULET else -1
                            eq_it = items_by_id.get(eq_id)
                            if eq_it is not None and _armor_score(cand) <= _armor_score(eq_it) - 0.5:
                                self._queue_drop_inv_item(frame, iid)
                                return self.pending_actions.popleft()
                        else:
                            lr_it = items_by_id.get(p.InvBody[EquipSlot.LEFTRING] if len(p.InvBody) > EquipSlot.LEFTRING else -1)
                            rr_it = items_by_id.get(p.InvBody[EquipSlot.RIGHTRING] if len(p.InvBody) > EquipSlot.RIGHTRING else -1)
                            if lr_it is not None and rr_it is not None:
                                worst_ring_score = min(_armor_score(lr_it), _armor_score(rr_it))
                                if _armor_score(cand) <= worst_ring_score - 0.5:
                                    self._queue_drop_inv_item(frame, iid)
                                    return self.pending_actions.popleft()
                    else:
                        if int(cand._itype) in seen_unid_acc:
                            self._queue_drop_inv_item(frame, iid)
                            return self.pending_actions.popleft()
                        seen_unid_acc.add(int(cand._itype))
                    continue
                if cand._itype not in slot_map:
                    continue
                if unique_item_bonus(cand) >= 20.0:
                    continue
                if has_pending_mag_book and cand._iPLMag > 0:
                    continue
                if is_fast_block_shield(cand) and p._pClass in {HeroClass.ROGUE, HeroClass.WARRIOR}:
                    continue
                slot = slot_map[cand._itype]
                if best_backup_by_slot.get(slot) == iid or iid in rogue_keep_shield_ids:
                    continue
                eq_id = p.InvBody[slot] if slot < len(p.InvBody) else -1
                eq_it = items_by_id.get(eq_id)
                eq_broken = (
                    eq_it is not None
                    and eq_it._iMaxDur != DUR_INDESTRUCTIBLE
                    and eq_it._iMaxDur > 0
                    and eq_it._iDurability <= 0
                )
                if _is_known_safe(cand):
                    if eq_it is not None and not eq_broken and _armor_score(cand) <= _armor_score(eq_it) - 0.5:
                        self._queue_drop_inv_item(frame, iid)
                        return self.pending_actions.popleft()
                else:
                    # Keep at most 1 unidentified magic armor/shield/helm per slot when inventory is filling up
                    if slot in seen_unid_slots:
                        self._queue_drop_inv_item(frame, iid)
                        return self.pending_actions.popleft()
                    seen_unid_slots.add(slot)

        inv_weapons = [
            items_by_id[iid]
            for iid in p.InvList
            if iid >= 0
            and iid in items_by_id
            and items_by_id[iid]._itype in WEAPON_ITEM_TYPES
            and _is_known_safe(items_by_id[iid])
        ]
        if p._pClass == HeroClass.WARRIOR:
            has_usable_shield_ev = (
                shield_it is not None
                and (shield_it._iMaxDur == DUR_INDESTRUCTIBLE or shield_it._iMaxDur <= 0 or shield_it._iDurability > 0)
            ) or any(
                iid >= 0
                and iid in items_by_id
                and items_by_id[iid]._itype == ItemType.SHIELD
                and _meets_reqs(items_by_id[iid])
                and (items_by_id[iid]._iMaxDur == DUR_INDESTRUCTIBLE or items_by_id[iid]._iMaxDur <= 0 or items_by_id[iid]._iDurability > 0)
                for iid in p.InvList
            )
            if has_usable_shield_ev:
                for w_ev in inv_weapons:
                    if int(w_ev._iMagical) != ItemQuality.UNIQUE and is_two_handed_weapon(w_ev):
                        self._queue_drop_inv_item(frame, w_ev.ID)
                        return self.pending_actions.popleft()
        elif p._pClass == HeroClass.ROGUE and fill_ratio_now >= 0.55:
            for w_ev in inv_weapons:
                if (
                    int(w_ev._iMagical) != ItemQuality.UNIQUE
                    and is_two_handed_weapon(w_ev)
                    and w_ev._itype != ItemType.BOW
                ):
                    self._queue_drop_inv_item(frame, w_ev.ID)
                    return self.pending_actions.popleft()
        if len(inv_weapons) > 2:
            inv_weapons.sort(key=lambda it: (1 if _is_healthy_dur(it) else 0, _weapon_score(it)), reverse=True)
            best_mace = next((it.ID for it in inv_weapons if it._itype == ItemType.MACE and _is_healthy_dur(it)), None)
            best_sword = next((it.ID for it in inv_weapons if it._itype == ItemType.SWORD and _is_healthy_dur(it)), None)
            keep_ids = {inv_weapons[0].ID, inv_weapons[1].ID}
            if best_mace is not None:
                keep_ids.add(best_mace)
            if best_sword is not None:
                keep_ids.add(best_sword)
            if p._pClass == HeroClass.ROGUE:
                rogue_inv_bows = [it for it in inv_weapons if it._itype == ItemType.BOW and _is_healthy_dur(it)]
                rogue_inv_1h = [
                    it for it in inv_weapons
                    if it._itype in {ItemType.MACE, ItemType.SWORD}
                    and not is_two_handed_weapon(it)
                    and _is_healthy_dur(it)
                ]
                if rogue_inv_bows:
                    keep_ids.add(rogue_inv_bows[0].ID)
                best_bow_ref = weapon if (weapon is not None and not weapon_broken and weapon._itype == ItemType.BOW) else (rogue_inv_bows[0] if rogue_inv_bows else None)
                bow_low_dur = (
                    best_bow_ref is not None
                    and best_bow_ref._iMaxDur != DUR_INDESTRUCTIBLE
                    and best_bow_ref._iMaxDur > 0
                    and (best_bow_ref._iDurability <= 12 or (best_bow_ref._iDurability / float(best_bow_ref._iMaxDur)) <= 0.45)
                )
                if bow_low_dur and fill_ratio_now < 0.80 and len(rogue_inv_bows) >= 2:
                    keep_ids.add(rogue_inv_bows[1].ID)
                best_1h_ref = weapon if (weapon is not None and not weapon_broken and weapon._itype in {ItemType.MACE, ItemType.SWORD} and not is_two_handed_weapon(weapon)) else (rogue_inv_1h[0] if rogue_inv_1h else None)
                melee_low_dur = (
                    best_1h_ref is not None
                    and best_1h_ref._iMaxDur != DUR_INDESTRUCTIBLE
                    and best_1h_ref._iMaxDur > 0
                    and (best_1h_ref._iDurability <= 8 or (best_1h_ref._iDurability / float(best_1h_ref._iMaxDur)) <= 0.40)
                )
                if melee_low_dur and fill_ratio_now < 0.80 and len(rogue_inv_1h) >= 2:
                    keep_ids.add(rogue_inv_1h[1].ID)
            if p._pClass == HeroClass.SORCERER:
                kept_staff_spells: set[int] = set()
                for st_it in inv_weapons:
                    can_recharge_st = (
                        has_recharge_skill
                        and st_it._iMaxDur != DUR_INDESTRUCTIBLE
                        and st_it._iMaxDur > 2
                        and st_it._iMaxCharges > 2
                    )
                    if st_it._itype == ItemType.STAFF and (st_it._iCharges > 0 or can_recharge_st) and _is_healthy_dur(st_it):
                        sp_id = int(st_it._iSpell)
                        if sp_id not in kept_staff_spells and len(kept_staff_spells) < 4:
                            kept_staff_spells.add(sp_id)
                            keep_ids.add(st_it.ID)
            best_mag_w = next(
                (it.ID for it in sorted(inv_weapons, key=lambda x: x._iPLMag, reverse=True) if it._iPLMag > 0),
                None,
            )
            if best_mag_w is not None:
                keep_ids.add(best_mag_w)
            anchor = inv_weapons[1]
            anchor_score = _weapon_score(anchor)
            anchor_dur = 999 if anchor._iMaxDur == DUR_INDESTRUCTIBLE else int(anchor._iDurability)
            for spare in inv_weapons[2:]:
                if spare.ID in keep_ids:
                    continue
                spare_dur = 999 if spare._iMaxDur == DUR_INDESTRUCTIBLE else int(spare._iDurability)
                if _weapon_score(spare) < anchor_score and (
                    spare_dur <= anchor_dur
                    or (has_repair_skill and _weapon_score(spare) < anchor_score - 5.0)
                ):
                    self._queue_drop_inv_item(frame, spare.ID)
                    return self.pending_actions.popleft()

        # Careful gold-pile drop when inventory is genuinely cramped (free_cells <= 2)
        if len(p.InvGrid) == 40:
            free_cells = sum(1 for v in p.InvGrid if v == -1)
        else:
            free_cells = sum(1 for v in p.InvList if v == -1)
        if free_cells <= 2:
            gold_piles = [
                items_by_id[iid]
                for iid in p.InvList
                if iid >= 0 and iid in items_by_id and items_by_id[iid]._itype == ItemType.GOLD
            ]
            if gold_piles:
                gold_piles.sort(key=lambda it: int(it._iValue))
                smallest = gold_piles[0]
                smallest_val = int(smallest._iValue)
                total_gold = sum(int(it._iValue) for it in gold_piles)
                # Case A: multiple piles with >= 5000g already banked -> shed tiny stray pile (<= 500g)
                if len(gold_piles) >= 2 and total_gold >= 5000 and smallest_val <= 500:
                    self._queue_drop_inv_item(frame, smallest.ID)
                    return self.pending_actions.popleft()
                # Case B: zero free cells in dungeon -> shed trivial stray pile (<= 50g, less than 1 potion)
                if free_cells == 0 and int(frame.currlevel) >= 3 and smallest_val <= 50:
                    self._queue_drop_inv_item(frame, smallest.ID)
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
        cooldown_old: bool = True,
        drop_old: bool = False,
        swap_cooldown: int = 60,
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
        cd_ticks = max(1, int(swap_cooldown))
        if cooldown_old and cur_body_id >= 0:
            self._equip_swap_cooldowns[cur_body_id] = cd_ticks
        self._equip_swap_cooldowns[item_id] = cd_ticks

        if cur_body_id >= 0:
            if drop_old:
                self.dropped_item_ids.add(cur_body_id)
                self.pending_actions.append(cmd_drop_cursor_item())
            else:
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

        # Prefer free Staff of Identify charges before spending finite scrolls
        eq_lh_id = p.InvBody[EquipSlot.LEFTHAND] if len(p.InvBody) > EquipSlot.LEFTHAND else -1
        eq_lh = items_by_id.get(eq_lh_id)
        if (
            eq_lh is not None
            and eq_lh._itype == ItemType.STAFF
            and (eq_lh._iSpell == SpellID.IDENTIFY or "identify" in (eq_lh._iName or "").lower())
            and eq_lh._iCharges > 0
        ):
            self._active_identify_item_id = candidates[0].ID
            if p._pRSpell != SpellID.IDENTIFY or p._pRsplType != SpellType.CHARGES:
                return cmd_set_spell(SpellID.IDENTIFY, SpellType.CHARGES)
            return cmd_cast_xy(int(p._px), int(p._py))
        id_staff = next(
            (
                items_by_id[iid]
                for iid in p.InvList
                if iid >= 0
                and iid in items_by_id
                and iid not in self._equip_swap_cooldowns
                and items_by_id[iid]._itype == ItemType.STAFF
                and (items_by_id[iid]._iSpell == SpellID.IDENTIFY or "identify" in (items_by_id[iid]._iName or "").lower())
                and items_by_id[iid]._iCharges > 0
                and items_by_id[iid]._iMinStr <= p._pStrength
                and items_by_id[iid]._iMinDex <= p._pDexterity
                and items_by_id[iid]._iMinMag <= p._pMagic
            ),
            None,
        )
        if id_staff is not None:
            self._active_identify_item_id = candidates[0].ID
            self._queue_equip_swap(
                frame,
                id_staff.ID,
                EquipSlot.LEFTHAND,
                old_item_id=eq_lh_id,
                items_by_id=items_by_id,
                config=config,
            )
            return self.pending_actions.popleft() if self.pending_actions else None

        scroll_sources: list[tuple[str, int]] = []
        for slot, iid in enumerate(p.SpdList):
            if iid >= 0 and iid in items_by_id:
                it = items_by_id[iid]
                if it._itype != ItemType.STAFF and (it._iSpell == SpellID.IDENTIFY or "identify" in it._iName.lower()):
                    scroll_sources.append(("belt", slot))
        for iid in p.InvList:
            if iid >= 0 and iid in items_by_id:
                it = items_by_id[iid]
                if it._itype != ItemType.STAFF and (it._iSpell == SpellID.IDENTIFY or "identify" in it._iName.lower()):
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
                    and items_by_id[iid]._iMagical != ItemQuality.UNIQUE
                    and items_by_id[iid]._iIdentified
                    and (
                        items_by_id[iid]._iPLToHit < 0
                        or items_by_id[iid]._iPLAC < 0
                        or items_by_id[iid]._iPLDam < 0
                        or items_by_id[iid]._iPLStr < 0
                        or items_by_id[iid]._iPLDex < 0
                        or items_by_id[iid]._iPLVit < 0
                        or items_by_id[iid]._iPLMag < 0
                        or items_by_id[iid]._iPLHP < 0
                        or items_by_id[iid]._iPLMana < 0
                    )
                )
                and (items_by_id[iid]._iMaxDur == DUR_INDESTRUCTIBLE or items_by_id[iid]._iDurability > 1)
                for iid in p.InvList
            )
            emergency_weapon_need = weapon_actually_broken and not has_id_backup
            body_id = p.InvBody[EquipSlot.BODY] if len(p.InvBody) > EquipSlot.BODY else -1
            body_it = items_by_id.get(body_id)
            body_broken_or_empty = body_it is None or (
                body_it._iMaxDur != DUR_INDESTRUCTIBLE and body_it._iMaxDur > 0 and body_it._iDurability <= 0
            )
            body_about_to_break = body_broken_or_empty or (
                body_it._iMaxDur != DUR_INDESTRUCTIBLE and body_it._iMaxDur > 0 and body_it._iDurability <= 2
            )
            body_weak = body_broken_or_empty or (effective_item_ac(body_it) <= 7)
            _armor_types = {ItemType.LIGHT_ARMOR, ItemType.MEDIUM_ARMOR, ItemType.HEAVY_ARMOR}
            has_id_armor_backup = any(
                iid >= 0
                and iid in items_by_id
                and items_by_id[iid]._itype in _armor_types
                and (int(items_by_id[iid]._iMagical) == ItemQuality.NORMAL or items_by_id[iid]._iIdentified)
                and (items_by_id[iid]._iMaxDur == DUR_INDESTRUCTIBLE or items_by_id[iid]._iDurability > 1)
                and int(items_by_id[iid]._iMinStr) <= int(p._pStrength)
                for iid in p.InvList
            )
            emergency_armor_need = (
                frame.currlevel >= 2
                and body_about_to_break
                and not has_id_armor_backup
                and any(it._itype in _armor_types and int(it._iMinStr) <= int(p._pStrength) for it in candidates)
            )
            shield_id = p.InvBody[EquipSlot.RIGHTHAND] if len(p.InvBody) > EquipSlot.RIGHTHAND else -1
            shield_it = items_by_id.get(shield_id)
            holding_2h_now = is_two_handed_weapon(weapon)
            shield_broken_or_unrep = shield_it is None or (
                shield_it._iMaxDur != DUR_INDESTRUCTIBLE
                and shield_it._iMaxDur > 0
                and (shield_it._iDurability <= 0 or shield_it._iMaxDur <= 2)
            )
            has_id_shield_backup = any(
                iid >= 0
                and iid in items_by_id
                and items_by_id[iid]._itype == ItemType.SHIELD
                and (int(items_by_id[iid]._iMagical) == ItemQuality.NORMAL or items_by_id[iid]._iIdentified)
                and (items_by_id[iid]._iMaxDur == DUR_INDESTRUCTIBLE or items_by_id[iid]._iMaxDur > 2)
                and (items_by_id[iid]._iMaxDur == DUR_INDESTRUCTIBLE or items_by_id[iid]._iDurability > 1)
                and int(items_by_id[iid]._iMinStr) <= int(p._pStrength)
                for iid in p.InvList
            )
            emergency_shield_need = (
                p._pClass == HeroClass.WARRIOR
                and not holding_2h_now
                and shield_broken_or_unrep
                and not has_id_shield_backup
                and any(it._itype == ItemType.SHIELD and int(it._iMinStr) <= int(p._pStrength) for it in candidates)
            )
            _low_tier_weapons = {
                "dagger",
                "club",
                "short sword",
                "sabre",
                "scimitar",
                "small axe",
                "short bow",
                "hunter's bow",
                "short staff",
            }
            _strong_1h_warrior_weapons = {
                "mace",
                "morning star",
                "war hammer",
                "flail",
                "spiked club",
                "falchion",
                "blade",
                "broad sword",
                "long sword",
                "bastard sword",
            }
            _low_tier_armors = {"rags", "cape", "cloak", "robe", "quilted armor"}
            _low_tier_helm_shields = {"cap", "skull cap", "buckler"}
            _all_low_tier_names = _low_tier_weapons | _low_tier_armors | _low_tier_helm_shields

            def _is_class_relevant(it: data_pb2.ItemData) -> bool:
                if it._iMagical == ItemQuality.UNIQUE:
                    return True
                if p._pClass == HeroClass.WARRIOR:
                    if it._itype in {ItemType.BOW, ItemType.STAFF}:
                        return False
                    if (not shield_broken_or_unrep) and is_two_handed_weapon(it):
                        return False
                elif p._pClass == HeroClass.ROGUE:
                    if it._itype == ItemType.STAFF:
                        return False
                    if it._itype in {ItemType.AXE, ItemType.SWORD} and is_two_handed_weapon(it):
                        return False
                elif p._pClass == HeroClass.SORCERER:
                    if it._itype in {ItemType.BOW, ItemType.AXE}:
                        return False
                return True

            def _is_low_tier_base(it: data_pb2.ItemData) -> bool:
                if it._iMagical == ItemQuality.UNIQUE or int(it._iValue) >= config.identify_min_value:
                    return False
                return (it._iName or "").strip().lower() in _all_low_tier_names

            empty_acc_slot = any(
                sl < len(p.InvBody) and p.InvBody[sl] < 0
                for sl in (EquipSlot.AMULET, EquipSlot.LEFTRING, EquipSlot.RIGHTRING)
            )
            starter_weapon = weapon is None or (0 < int(weapon._iMaxDam) <= 6)
            equipped_ids = {iid for iid in p.InvBody if iid >= 0}
            urgent_equipped_unid_weapon = (
                frame.currlevel >= 2
                and weapon is not None
                and int(weapon._iMagical) != ItemQuality.NORMAL
                and not bool(weapon._iIdentified)
                and any(it.ID == weapon.ID for it in candidates)
            )
            urgent_body_weak_armor = (
                frame.currlevel >= 2
                and body_weak
                and not has_id_armor_backup
                and any(
                    it._itype in _armor_types
                    and not _is_low_tier_base(it)
                    and int(it._iMinStr) <= int(p._pStrength)
                    for it in candidates
                )
            )
            helm_id = p.InvBody[EquipSlot.HEAD] if len(p.InvBody) > EquipSlot.HEAD else -1
            helm_it = items_by_id.get(helm_id)
            cur_weap_max = _est_raw_item_stats(weapon)[1] if weapon is not None else 0
            cur_body_ac = _est_raw_item_stats(body_it)[2] if body_it is not None else 0
            cur_shield_low = (
                shield_it is None
                or int(shield_it._iMagical) == ItemQuality.NORMAL
                or (shield_it._iName or "").strip().lower() == "buckler"
            )
            cur_helm_low = (
                helm_it is None
                or (helm_it._iName or "").strip().lower() in {"cap", "skull cap"}
            )

            def _is_warrior_l3_upgrade(it: data_pb2.ItemData) -> bool:
                if p._pClass != HeroClass.WARRIOR or frame.currlevel < 3:
                    return False
                if not _is_class_relevant(it):
                    return False
                fills_empty_def_slot = (
                    (it._itype == ItemType.HELM and helm_it is None)
                    or (it._itype == ItemType.SHIELD and shield_it is None)
                    or (it._itype in _armor_types and body_it is None)
                )
                if _is_low_tier_base(it) and not fills_empty_def_slot:
                    return False
                if (
                    int(it._iMinStr) > int(p._pStrength)
                    or int(it._iMinDex) > int(p._pDexterity)
                    or int(it._iMinMag) > int(p._pMagic)
                ):
                    return False
                lname_u = (it._iName or "").strip().lower()
                _, cand_max_d, cand_ac, _ = _est_raw_item_stats(it)
                if it._itype in WEAPON_ITEM_TYPES and not is_two_handed_weapon(it) and lname_u in _strong_1h_warrior_weapons:
                    return weapon is None or int(weapon._iMagical) == ItemQuality.NORMAL or cand_max_d > cur_weap_max
                if it._itype == ItemType.SHIELD:
                    return cur_shield_low
                if it._itype == ItemType.HELM:
                    return cur_helm_low
                if it._itype in _armor_types:
                    return body_it is None or int(body_it._iMagical) == ItemQuality.NORMAL or cand_ac > cur_body_ac
                return False

            urgent_warrior_l3_upgrade = any(_is_warrior_l3_upgrade(it) for it in candidates)
            urgent_candidates = [
                it
                for it in candidates
                if it._iMagical == ItemQuality.UNIQUE
                or (frame.currlevel >= 2 and weapon is not None and it.ID == weapon.ID)
                or (empty_acc_slot and it._itype in {ItemType.AMULET, ItemType.RING})
                or (emergency_shield_need and it._itype == ItemType.SHIELD and int(it._iMinStr) <= int(p._pStrength))
                or (emergency_armor_need and it._itype in _armor_types and int(it._iMinStr) <= int(p._pStrength))
                or _is_warrior_l3_upgrade(it)
                or (
                    frame.currlevel >= 2
                    and body_weak
                    and not has_id_armor_backup
                    and it._itype in _armor_types
                    and not _is_low_tier_base(it)
                    and int(it._iMinStr) <= int(p._pStrength)
                )
                or (
                    starter_weapon
                    and (
                        (
                            p._pClass == HeroClass.ROGUE
                            and it._itype == ItemType.BOW
                            and (weapon is None or int(it._iMaxDam) >= int(weapon._iMaxDam))
                        )
                        or (
                            p._pClass == HeroClass.WARRIOR
                            and it._itype in {ItemType.SWORD, ItemType.MACE}
                            and not is_two_handed_weapon(it)
                            and int(it._iMinStr) <= int(p._pStrength)
                            and (it._iName or "").strip().lower() not in _low_tier_weapons
                            and (
                                weapon is None
                                or int(it._iMaxDam) > int(weapon._iMaxDam)
                                or (
                                    int(it._iMaxDam) < 0
                                    and (it._iName or "").strip().lower() in _strong_1h_warrior_weapons
                                )
                            )
                        )
                    )
                )
            ]
            urgent_bow_upgrade = (
                p._pClass == HeroClass.ROGUE
                and starter_weapon
                and any(
                    it._itype == ItemType.BOW
                    and (weapon is None or int(it._iMaxDam) > int(weapon._iMaxDam))
                    for it in candidates
                )
            )
            urgent_warrior_weapon_upgrade = (
                p._pClass == HeroClass.WARRIOR
                and starter_weapon
                and any(
                    it._itype in {ItemType.SWORD, ItemType.MACE}
                    and not is_two_handed_weapon(it)
                    and int(it._iMinStr) <= int(p._pStrength)
                    and (it._iName or "").strip().lower() not in _low_tier_weapons
                    and (
                        weapon is None
                        or int(it._iMaxDam) > int(weapon._iMaxDam)
                        or (
                            int(it._iMaxDam) < 0
                            and (it._iName or "").strip().lower() in _strong_1h_warrior_weapons
                        )
                    )
                    for it in candidates
                )
            )
            urgent_empty_acc = (
                empty_acc_slot
                and frame.currlevel >= 2
                and any(
                    it._itype in {ItemType.AMULET, ItemType.RING}
                    and (int(it._iValue) < 0 or int(it._iValue) >= 1000)
                    for it in candidates
                )
            )
            has_critical_id = (
                emergency_weapon_need
                or emergency_armor_need
                or emergency_shield_need
                or urgent_equipped_unid_weapon
                or urgent_body_weak_armor
                or urgent_bow_upgrade
                or urgent_warrior_weapon_upgrade
                or urgent_warrior_l3_upgrade
                or urgent_empty_acc
                or any(it._iMagical == ItemQuality.UNIQUE for it in candidates)
            )
            if scroll_count <= 1 and not has_critical_id:
                return None

            # Disciplined: save Identify scrolls for Unique drops, urgent slot upgrades, or high-tier Magic items
            high_tier = [
                it
                for it in candidates
                if it._iMagical == ItemQuality.UNIQUE
                or (
                    it._iMagical == ItemQuality.MAGIC
                    and _is_class_relevant(it)
                    and not _is_low_tier_base(it)
                    and (
                        it._itype
                        in (
                            WEAPON_ITEM_TYPES
                            | {
                                ItemType.RING,
                                ItemType.AMULET,
                                ItemType.HELM,
                                ItemType.SHIELD,
                                ItemType.MEDIUM_ARMOR,
                                ItemType.HEAVY_ARMOR,
                                ItemType.LIGHT_ARMOR,
                            }
                        )
                    )
                    and (it._iValue < 0 or it._iValue >= config.identify_min_value)
                )
            ]
            if urgent_candidates:
                urgent_candidates.sort(
                    key=lambda it: (1 if it.ID in equipped_ids else 0, it._iMagical, it._iValue),
                    reverse=True,
                )
                chosen_target = urgent_candidates[0]
            elif high_tier:
                high_tier.sort(
                    key=lambda it: (1 if it.ID in equipped_ids else 0, it._iMagical, it._iValue),
                    reverse=True,
                )
                chosen_target = high_tier[0]
            elif candidates and (
                scroll_count >= 3
                or (scroll_count >= 2 and any(it.ID in equipped_ids for it in candidates))
            ):
                # Spend surplus Identify scrolls (keeping 1-2 in reserve) on equipped or relevant magic gear
                surplus_cands = [
                    it
                    for it in candidates
                    if it.ID in equipped_ids
                    or scroll_count >= 5
                    or (_is_class_relevant(it) and not _is_low_tier_base(it))
                ]
                if surplus_cands:
                    def _id_prio(it: data_pb2.ItemData) -> tuple[int, int, int]:
                        in_body = 1 if it.ID in equipped_ids else 0
                        is_wep_acc = 1 if (
                            it._itype in (WEAPON_ITEM_TYPES | {ItemType.RING, ItemType.AMULET})
                        ) else 0
                        return (in_body, is_wep_acc, int(it._iValue))

                    surplus_cands.sort(key=_id_prio, reverse=True)
                    chosen_target = surplus_cands[0]

        if chosen_target is None:
            return None
        if not config.use_cursor_skill_protocol:
            return cmd_identify_item(chosen_target.ID)

        self._active_identify_item_id = chosen_target.ID
        kind, val = scroll_sources[0]
        if kind == "belt":
            if p._pRSpell != SpellID.IDENTIFY or p._pRsplType != SpellType.SCROLL:
                return cmd_set_spell(SpellID.IDENTIFY, SpellType.SCROLL)
            return cmd_cast_xy(int(p._px), int(p._py))
        return cmd_use_item(val)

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
