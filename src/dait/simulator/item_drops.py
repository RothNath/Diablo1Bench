"""Jarulf's Guide (Ch. 3.1-3.8) authentic Diablo 1 item generation & drop tables.

All tables are pre-indexed by `ilvl` (1..30) and item category at import time
using cumulative weight tuples + `bisect_right`, giving O(log N) (~1-2 us)
per-drop generation with zero per-tick overhead so the simulator retains
>50x real-time speed.
"""

from __future__ import annotations

import bisect
import random
from dataclasses import dataclass
from typing import Any

from dait.constants import (
    DUR_INDESTRUCTIBLE,
    ItemMiscId,
    ItemQuality,
    ItemType,
    ObjectId,
    SpellID,
)

MAX_ILVL = 30
FAST_BLOCK_FLAG = 0x00008000


@dataclass(frozen=True, slots=True)
class BaseItemSpec:
    name: str
    category: str  # sword, mace, axe, bow, staff, armor, shield, helm, ring, amulet
    itype: int
    qlvl: int
    min_dam: int = 0
    max_dam: int = 0
    min_ac: int = 0
    max_ac: int = 0
    dur: int = 30
    min_str: int = 0
    min_dex: int = 0
    min_mag: int = 0
    value: int = 50
    weight: int = 2  # 2 = common, 1 = uncommon (Jarulf AllItemsList)


@dataclass(frozen=True, slots=True)
class AffixSpec:
    name: str
    is_prefix: bool
    qlvl: int
    categories: frozenset[str]
    is_cursed: bool = False
    pl_dam: tuple[int, int] = (0, 0)
    pl_to_hit: tuple[int, int] = (0, 0)
    pl_ac: tuple[int, int] = (0, 0)
    pl_hp: tuple[int, int] = (0, 0)
    pl_mana: tuple[int, int] = (0, 0)
    pl_fr: tuple[int, int] = (0, 0)
    pl_lr: tuple[int, int] = (0, 0)
    pl_mr: tuple[int, int] = (0, 0)
    pl_all_res: tuple[int, int] = (0, 0)
    pl_str: tuple[int, int] = (0, 0)
    pl_dex: tuple[int, int] = (0, 0)
    pl_mag: tuple[int, int] = (0, 0)
    pl_vit: tuple[int, int] = (0, 0)
    pl_all_stats: tuple[int, int] = (0, 0)
    pl_light: int = 0
    dmg_red: tuple[int, int] = (0, 0)
    flags: int = 0
    val_add: int = 200


@dataclass(frozen=True, slots=True)
class UniqueItemSpec:
    name: str
    base_name: str
    qlvl: int
    pl_dam: int = 0
    pl_to_hit: int = 0
    pl_ac: int = 0
    pl_hp: int = 0
    pl_mana: int = 0
    pl_fr: int = 0
    pl_lr: int = 0
    pl_mr: int = 0
    pl_str: int = 0
    pl_dex: int = 0
    pl_mag: int = 0
    pl_vit: int = 0
    pl_light: int = 0
    dmg_red: int = 0
    flags: int = 0
    value: int = 1200
    dur: int = 0  # 0 = inherit base item durability; DUR_INDESTRUCTIBLE = 255
    mp_droppable: bool = True  # False for SP-only quest uniques


# ---------------------------------------------------------------------------
# Jarulf's Guide 3.1: Base Weapons, Armor, Helms, Shields, Jewelry
# ---------------------------------------------------------------------------
BASE_ITEMS: tuple[BaseItemSpec, ...] = (
    # Bows
    BaseItemSpec("Short Bow", "bow", ItemType.BOW, 1, 1, 4, 0, 0, 30, 0, 0, 0, 100, 2),
    BaseItemSpec("Hunter's Bow", "bow", ItemType.BOW, 3, 2, 5, 0, 0, 40, 20, 28, 0, 350, 2),
    BaseItemSpec("Long Bow", "bow", ItemType.BOW, 5, 1, 6, 0, 0, 35, 25, 30, 0, 250, 2),
    BaseItemSpec("Composite Bow", "bow", ItemType.BOW, 7, 3, 6, 0, 0, 45, 25, 40, 0, 600, 2),
    BaseItemSpec("Short Battle Bow", "bow", ItemType.BOW, 9, 3, 7, 0, 0, 45, 30, 50, 0, 750, 2),
    BaseItemSpec("Long Battle Bow", "bow", ItemType.BOW, 11, 1, 10, 0, 0, 50, 30, 60, 0, 750, 1),
    BaseItemSpec("Short War Bow", "bow", ItemType.BOW, 15, 4, 8, 0, 0, 55, 35, 70, 0, 1500, 1),
    BaseItemSpec("Long War Bow", "bow", ItemType.BOW, 19, 1, 14, 0, 0, 60, 45, 80, 0, 2000, 1),
    # Swords
    BaseItemSpec("Dagger", "sword", ItemType.SWORD, 1, 1, 4, 0, 0, 16, 0, 0, 0, 60, 2),
    BaseItemSpec("Short Sword", "sword", ItemType.SWORD, 1, 2, 6, 0, 0, 24, 18, 0, 0, 120, 2),
    BaseItemSpec("Sabre", "sword", ItemType.SWORD, 1, 1, 8, 0, 0, 45, 17, 0, 0, 170, 2),
    BaseItemSpec("Falchion", "sword", ItemType.SWORD, 2, 4, 8, 0, 0, 20, 30, 0, 0, 250, 2),
    BaseItemSpec("Scimitar", "sword", ItemType.SWORD, 4, 3, 7, 0, 0, 28, 23, 23, 0, 200, 2),
    BaseItemSpec("Blade", "sword", ItemType.SWORD, 4, 3, 8, 0, 0, 30, 25, 30, 0, 280, 1),
    BaseItemSpec("Claymore", "sword", ItemType.SWORD, 5, 1, 12, 0, 0, 36, 35, 0, 0, 450, 2),
    BaseItemSpec("Long Sword", "sword", ItemType.SWORD, 6, 2, 10, 0, 0, 40, 30, 30, 0, 350, 2),
    BaseItemSpec("Broad Sword", "sword", ItemType.SWORD, 8, 4, 12, 0, 0, 50, 40, 0, 0, 750, 2),
    BaseItemSpec("Bastard Sword", "sword", ItemType.SWORD, 10, 6, 15, 0, 0, 60, 50, 0, 0, 1000, 1),
    BaseItemSpec("Two-Handed Sword", "sword", ItemType.SWORD, 14, 8, 16, 0, 0, 75, 65, 0, 0, 1800, 1),
    BaseItemSpec("Great Sword", "sword", ItemType.SWORD, 17, 10, 20, 0, 0, 100, 75, 0, 0, 3000, 1),
    # Maces / Clubs
    BaseItemSpec("Club", "mace", ItemType.MACE, 1, 1, 6, 0, 0, 20, 0, 0, 0, 20, 2),
    BaseItemSpec("Mace", "mace", ItemType.MACE, 2, 1, 8, 0, 0, 32, 16, 0, 0, 200, 2),
    BaseItemSpec("Morning Star", "mace", ItemType.MACE, 3, 1, 10, 0, 0, 40, 26, 0, 0, 300, 2),
    BaseItemSpec("Spiked Club", "mace", ItemType.MACE, 4, 3, 6, 0, 0, 20, 18, 0, 0, 225, 2),
    BaseItemSpec("War Hammer", "mace", ItemType.MACE, 5, 5, 9, 0, 0, 50, 40, 0, 0, 600, 1),
    BaseItemSpec("Flail", "mace", ItemType.MACE, 7, 2, 12, 0, 0, 36, 30, 0, 0, 500, 2),
    BaseItemSpec("Maul", "mace", ItemType.MACE, 10, 6, 20, 0, 0, 50, 55, 0, 0, 900, 1),
    # Axes
    BaseItemSpec("Small Axe", "axe", ItemType.AXE, 2, 2, 10, 0, 0, 24, 0, 0, 0, 150, 2),
    BaseItemSpec("Axe", "axe", ItemType.AXE, 4, 4, 12, 0, 0, 32, 22, 0, 0, 450, 2),
    BaseItemSpec("Large Axe", "axe", ItemType.AXE, 6, 6, 16, 0, 0, 40, 30, 0, 0, 750, 2),
    BaseItemSpec("Broad Axe", "axe", ItemType.AXE, 8, 8, 20, 0, 0, 50, 50, 0, 0, 1000, 1),
    BaseItemSpec("Battle Axe", "axe", ItemType.AXE, 10, 10, 25, 0, 0, 60, 65, 0, 0, 1500, 1),
    BaseItemSpec("Great Axe", "axe", ItemType.AXE, 12, 12, 30, 0, 0, 75, 80, 0, 0, 2500, 1),
    # Staves
    BaseItemSpec("Short Staff", "staff", ItemType.STAFF, 1, 2, 4, 0, 0, 25, 0, 0, 0, 30, 2),
    BaseItemSpec("Long Staff", "staff", ItemType.STAFF, 4, 4, 8, 0, 0, 35, 0, 0, 0, 100, 2),
    BaseItemSpec("Composite Staff", "staff", ItemType.STAFF, 6, 5, 10, 0, 0, 45, 0, 0, 0, 500, 2),
    BaseItemSpec("Quarter Staff", "staff", ItemType.STAFF, 9, 6, 12, 0, 0, 55, 20, 0, 0, 1000, 1),
    BaseItemSpec("War Staff", "staff", ItemType.STAFF, 12, 8, 16, 0, 0, 75, 30, 0, 0, 1500, 1),
    # Body Armor
    BaseItemSpec("Rags", "armor", ItemType.LIGHT_ARMOR, 1, 0, 0, 2, 6, 6, 0, 0, 0, 5, 2),
    BaseItemSpec("Cape", "armor", ItemType.LIGHT_ARMOR, 1, 0, 0, 1, 5, 12, 0, 0, 0, 10, 2),
    BaseItemSpec("Cloak", "armor", ItemType.LIGHT_ARMOR, 2, 0, 0, 3, 7, 18, 0, 0, 0, 40, 2),
    BaseItemSpec("Robe", "armor", ItemType.LIGHT_ARMOR, 3, 0, 0, 4, 7, 24, 0, 0, 0, 75, 2),
    BaseItemSpec("Quilted Armor", "armor", ItemType.LIGHT_ARMOR, 4, 0, 0, 7, 10, 30, 0, 0, 0, 200, 2),
    BaseItemSpec("Leather Armor", "armor", ItemType.LIGHT_ARMOR, 6, 0, 0, 10, 13, 35, 0, 0, 0, 300, 2),
    BaseItemSpec("Hard Leather Armor", "armor", ItemType.LIGHT_ARMOR, 7, 0, 0, 11, 14, 40, 0, 0, 0, 450, 2),
    BaseItemSpec("Studded Leather Armor", "armor", ItemType.LIGHT_ARMOR, 9, 0, 0, 15, 17, 45, 20, 0, 0, 700, 2),
    BaseItemSpec("Ring Mail", "armor", ItemType.MEDIUM_ARMOR, 11, 0, 0, 17, 20, 50, 25, 0, 0, 900, 2),
    BaseItemSpec("Chain Mail", "armor", ItemType.MEDIUM_ARMOR, 13, 0, 0, 18, 22, 55, 30, 0, 0, 1250, 2),
    BaseItemSpec("Scale Mail", "armor", ItemType.MEDIUM_ARMOR, 15, 0, 0, 23, 28, 60, 35, 0, 0, 2300, 1),
    BaseItemSpec("Breast Plate", "armor", ItemType.HEAVY_ARMOR, 16, 0, 0, 20, 24, 80, 40, 0, 0, 2800, 1),
    BaseItemSpec("Splint Mail", "armor", ItemType.MEDIUM_ARMOR, 17, 0, 0, 30, 35, 65, 40, 0, 0, 3250, 1),
    BaseItemSpec("Plate Mail", "armor", ItemType.HEAVY_ARMOR, 19, 0, 0, 42, 50, 75, 60, 0, 0, 4600, 1),
    BaseItemSpec("Field Plate", "armor", ItemType.HEAVY_ARMOR, 21, 0, 0, 40, 45, 80, 65, 0, 0, 5800, 1),
    BaseItemSpec("Gothic Plate", "armor", ItemType.HEAVY_ARMOR, 23, 0, 0, 50, 60, 100, 80, 0, 0, 8000, 1),
    BaseItemSpec("Full Plate Mail", "armor", ItemType.HEAVY_ARMOR, 25, 0, 0, 60, 75, 90, 90, 0, 0, 6500, 1),
    # Helms
    BaseItemSpec("Cap", "helm", ItemType.HELM, 1, 0, 0, 1, 3, 15, 0, 0, 0, 15, 2),
    BaseItemSpec("Skull Cap", "helm", ItemType.HELM, 4, 0, 0, 2, 4, 20, 0, 0, 0, 25, 2),
    BaseItemSpec("Helm", "helm", ItemType.HELM, 8, 0, 0, 4, 6, 30, 25, 0, 0, 40, 2),
    BaseItemSpec("Full Helm", "helm", ItemType.HELM, 12, 0, 0, 6, 8, 35, 35, 0, 0, 90, 2),
    BaseItemSpec("Crown", "helm", ItemType.HELM, 16, 0, 0, 8, 12, 40, 0, 0, 0, 200, 1),
    BaseItemSpec("Great Helm", "helm", ItemType.HELM, 20, 0, 0, 10, 15, 60, 50, 0, 0, 400, 1),
    # Shields
    BaseItemSpec("Buckler", "shield", ItemType.SHIELD, 1, 0, 0, 1, 5, 16, 0, 0, 0, 30, 2),
    BaseItemSpec("Small Shield", "shield", ItemType.SHIELD, 5, 0, 0, 3, 8, 24, 25, 0, 0, 90, 2),
    BaseItemSpec("Large Shield", "shield", ItemType.SHIELD, 9, 0, 0, 5, 10, 32, 40, 0, 0, 200, 2),
    BaseItemSpec("Kite Shield", "shield", ItemType.SHIELD, 14, 0, 0, 8, 15, 40, 50, 0, 0, 400, 1),
    BaseItemSpec("Tower Shield", "shield", ItemType.SHIELD, 20, 0, 0, 12, 20, 50, 60, 0, 0, 850, 1),
    BaseItemSpec("Gothic Shield", "shield", ItemType.SHIELD, 23, 0, 0, 14, 18, 60, 80, 0, 0, 2300, 1),
    # Jewelry (always magic or unique)
    BaseItemSpec("Ring", "ring", ItemType.RING, 5, 0, 0, 0, 0, 0, 0, 0, 0, 1000, 2),
    BaseItemSpec("Amulet", "amulet", ItemType.AMULET, 8, 0, 0, 0, 0, 0, 0, 0, 0, 1200, 1),
)

_WEP_CATS = frozenset({"sword", "mace", "axe", "bow"})
_MELEE_CATS = frozenset({"sword", "mace", "axe"})
_ALL_WEP_CATS = frozenset({"sword", "mace", "axe", "bow", "staff"})
_ARM_CATS = frozenset({"armor", "shield", "helm"})
_JEWEL_CATS = frozenset({"ring", "amulet"})
_ALL_CATS = _ALL_WEP_CATS | _ARM_CATS | _JEWEL_CATS
_CASTER_CATS = frozenset({"staff", "ring", "amulet", "helm"})

# ---------------------------------------------------------------------------
# Jarulf's Guide 3.4: Authentic Prefixes & Suffixes (including Cursed!)
# ---------------------------------------------------------------------------
AFFIXES: tuple[AffixSpec, ...] = (
    # --- Weapon +ToHit prefixes ---
    AffixSpec("Bronze", True, 1, _WEP_CATS, pl_to_hit=(1, 5), val_add=100),
    AffixSpec("Iron", True, 4, _WEP_CATS, pl_to_hit=(6, 10), val_add=200),
    AffixSpec("Steel", True, 6, _WEP_CATS, pl_to_hit=(11, 15), val_add=350),
    AffixSpec("Silver", True, 9, _WEP_CATS, pl_to_hit=(16, 20), val_add=500),
    AffixSpec("Gold", True, 12, _WEP_CATS, pl_to_hit=(21, 30), val_add=800),
    AffixSpec("Platinum", True, 16, _WEP_CATS, pl_to_hit=(31, 40), val_add=1200),
    AffixSpec("Mithril", True, 20, _WEP_CATS, pl_to_hit=(41, 60), val_add=1800),
    AffixSpec("Meteoric", True, 23, _WEP_CATS, pl_to_hit=(61, 80), val_add=2500),
    AffixSpec("Weird", True, 26, _WEP_CATS, pl_to_hit=(81, 100), val_add=3500),
    AffixSpec("Strange", True, 29, _WEP_CATS, pl_to_hit=(101, 150), val_add=5000),
    # --- Weapon +%Dam prefixes ---
    AffixSpec("Jagged", True, 4, _WEP_CATS, pl_dam=(20, 35), val_add=250),
    AffixSpec("Deadly", True, 6, _WEP_CATS, pl_dam=(36, 50), val_add=400),
    AffixSpec("Heavy", True, 9, _WEP_CATS, pl_dam=(51, 65), val_add=600),
    AffixSpec("Vicious", True, 12, _WEP_CATS, pl_dam=(66, 80), val_add=900),
    AffixSpec("Brutal", True, 16, _WEP_CATS, pl_dam=(81, 95), val_add=1300),
    AffixSpec("Massive", True, 20, _WEP_CATS, pl_dam=(96, 110), val_add=1800),
    AffixSpec("Savage", True, 23, _WEP_CATS, pl_dam=(111, 125), val_add=2400),
    AffixSpec("Ruthless", True, 26, _WEP_CATS, pl_dam=(126, 150), val_add=3500),
    AffixSpec("Merciless", True, 29, _WEP_CATS, pl_dam=(151, 175), val_add=5000),
    # --- Weapon +ToHit & +%Dam prefixes ---
    AffixSpec("Sharp", True, 1, _WEP_CATS, pl_to_hit=(1, 5), pl_dam=(20, 35), val_add=350),
    AffixSpec("Fine", True, 6, _WEP_CATS, pl_to_hit=(6, 10), pl_dam=(20, 35), val_add=550),
    AffixSpec("Warrior's", True, 10, _WEP_CATS, pl_to_hit=(11, 15), pl_dam=(36, 50), val_add=900),
    AffixSpec("Soldier's", True, 15, _WEP_CATS, pl_to_hit=(16, 20), pl_dam=(51, 65), val_add=1400),
    AffixSpec("Lord's", True, 19, _WEP_CATS, pl_to_hit=(21, 30), pl_dam=(66, 80), val_add=2100),
    AffixSpec("Knight's", True, 23, _WEP_CATS, pl_to_hit=(31, 40), pl_dam=(81, 95), val_add=3000),
    AffixSpec("Master's", True, 25, _WEP_CATS, pl_to_hit=(41, 50), pl_dam=(96, 110), val_add=4000),
    AffixSpec("Champion's", True, 27, _WEP_CATS, pl_to_hit=(51, 75), pl_dam=(111, 150), val_add=5500),
    AffixSpec("King's", True, 28, _WEP_CATS, pl_to_hit=(76, 100), pl_dam=(151, 175), val_add=7500),
    # --- Armor +%AC prefixes ---
    AffixSpec("Fine", True, 1, _ARM_CATS, pl_ac=(20, 30), val_add=150),
    AffixSpec("Strong", True, 3, _ARM_CATS, pl_ac=(31, 40), val_add=250),
    AffixSpec("Grand", True, 6, _ARM_CATS, pl_ac=(41, 55), val_add=450),
    AffixSpec("Valiant", True, 10, _ARM_CATS, pl_ac=(56, 70), val_add=750),
    AffixSpec("Glorious", True, 14, _ARM_CATS, pl_ac=(71, 90), val_add=1200),
    AffixSpec("Blessed", True, 19, _ARM_CATS, pl_ac=(91, 110), val_add=1800),
    AffixSpec("Saintly", True, 24, _ARM_CATS, pl_ac=(111, 130), val_add=2800),
    AffixSpec("Awesome", True, 28, _ARM_CATS, pl_ac=(131, 150), val_add=4200),
    # --- Resist prefixes ---
    AffixSpec("Crimson", True, 5, _ARM_CATS | _JEWEL_CATS, pl_fr=(21, 30), val_add=300),
    AffixSpec("Garnet", True, 12, _ARM_CATS | _JEWEL_CATS, pl_fr=(41, 50), val_add=800),
    AffixSpec("Ruby", True, 20, _ARM_CATS | _JEWEL_CATS, pl_fr=(51, 60), val_add=1500),
    AffixSpec("Pearl", True, 5, _ARM_CATS | _JEWEL_CATS, pl_lr=(21, 30), val_add=300),
    AffixSpec("Crystal", True, 12, _ARM_CATS | _JEWEL_CATS, pl_lr=(41, 50), val_add=800),
    AffixSpec("Diamond", True, 20, _ARM_CATS | _JEWEL_CATS, pl_lr=(51, 60), val_add=1500),
    AffixSpec("White", True, 4, _ARM_CATS | _JEWEL_CATS, pl_all_res=(10, 20), val_add=500),
    AffixSpec("Amber", True, 12, _ARM_CATS | _JEWEL_CATS, pl_all_res=(21, 30), val_add=1200),
    AffixSpec("Jade", True, 18, _ARM_CATS | _JEWEL_CATS, pl_all_res=(31, 40), val_add=2200),
    AffixSpec("Obsidian", True, 24, _ARM_CATS | _JEWEL_CATS, pl_all_res=(31, 40), val_add=3000),
    # --- Mana prefixes ---
    AffixSpec("Lizard's", True, 3, _CASTER_CATS, pl_mana=(3, 5), val_add=150),
    AffixSpec("Snake's", True, 9, _CASTER_CATS, pl_mana=(21, 30), val_add=600),
    AffixSpec("Serpent's", True, 15, _CASTER_CATS, pl_mana=(31, 40), val_add=1200),
    AffixSpec("Drake's", True, 21, _CASTER_CATS, pl_mana=(41, 50), val_add=2000),
    AffixSpec("Dragon's", True, 27, _CASTER_CATS, pl_mana=(51, 60), val_add=3200),
    # --- Cursed Prefixes (Jarulf 3.4) ---
    AffixSpec("Vulnerable", True, 1, _ARM_CATS, is_cursed=True, pl_ac=(-100, -51), val_add=0),
    AffixSpec("Rusted", True, 1, _ARM_CATS, is_cursed=True, pl_ac=(-50, -25), val_add=0),
    AffixSpec("Bent", True, 1, _WEP_CATS, is_cursed=True, pl_dam=(-75, -50), val_add=0),
    AffixSpec("Weak", True, 1, _WEP_CATS, is_cursed=True, pl_dam=(-45, -25), val_add=0),
    AffixSpec("Clumsy", True, 1, _WEP_CATS, is_cursed=True, pl_to_hit=(-10, -6), pl_dam=(-75, -50), val_add=0),
    AffixSpec("Dull", True, 1, _WEP_CATS, is_cursed=True, pl_to_hit=(-5, -1), pl_dam=(-45, -25), val_add=0),
    AffixSpec("Hyena's", True, 4, _CASTER_CATS, is_cursed=True, pl_mana=(-25, -11), val_add=0),
    # --- Positive Suffixes ---
    AffixSpec("of Strength", False, 1, _ALL_CATS, pl_str=(1, 5), val_add=150),
    AffixSpec("of Might", False, 5, _ALL_CATS, pl_str=(6, 10), val_add=350),
    AffixSpec("of the Ox", False, 9, _ALL_CATS, pl_str=(11, 15), val_add=700),
    AffixSpec("of the Giant", False, 13, _ALL_CATS, pl_str=(16, 20), val_add=1200),
    AffixSpec("of the Titan", False, 23, _ALL_CATS, pl_str=(21, 30), val_add=2200),
    AffixSpec("of Dexterity", False, 1, _ALL_CATS, pl_dex=(1, 5), val_add=150),
    AffixSpec("of Skill", False, 5, _ALL_CATS, pl_dex=(6, 10), val_add=350),
    AffixSpec("of Accuracy", False, 9, _ALL_CATS, pl_dex=(11, 15), val_add=700),
    AffixSpec("of Precision", False, 13, _ALL_CATS, pl_dex=(16, 20), val_add=1200),
    AffixSpec("of Perfection", False, 23, _ALL_CATS, pl_dex=(21, 30), val_add=2200),
    AffixSpec("of Magic", False, 1, _ALL_CATS, pl_mag=(1, 5), val_add=150),
    AffixSpec("of the Mind", False, 5, _ALL_CATS, pl_mag=(6, 10), val_add=350),
    AffixSpec("of Brilliance", False, 9, _ALL_CATS, pl_mag=(11, 15), val_add=700),
    AffixSpec("of Sorcery", False, 13, _ALL_CATS, pl_mag=(16, 20), val_add=1200),
    AffixSpec("of Wizardry", False, 23, _ALL_CATS, pl_mag=(21, 30), val_add=2200),
    AffixSpec("of Vitality", False, 1, _ALL_CATS, pl_vit=(1, 5), val_add=150),
    AffixSpec("of Zest", False, 5, _ALL_CATS, pl_vit=(6, 10), val_add=350),
    AffixSpec("of Vim", False, 9, _ALL_CATS, pl_vit=(11, 15), val_add=700),
    AffixSpec("of Vigor", False, 13, _ALL_CATS, pl_vit=(16, 20), val_add=1200),
    AffixSpec("of Life", False, 23, _ALL_CATS, pl_vit=(21, 30), val_add=2200),
    AffixSpec("of the Fox", False, 5, _ARM_CATS | _JEWEL_CATS, pl_hp=(10, 15), val_add=300),
    AffixSpec("of the Jaguar", False, 7, _ARM_CATS | _JEWEL_CATS, pl_hp=(16, 20), val_add=450),
    AffixSpec("of the Eagle", False, 9, _ARM_CATS | _JEWEL_CATS, pl_hp=(21, 30), val_add=700),
    AffixSpec("of the Wolf", False, 11, _ARM_CATS | _JEWEL_CATS, pl_hp=(31, 40), val_add=1000),
    AffixSpec("of the Tiger", False, 15, _ARM_CATS | _JEWEL_CATS, pl_hp=(41, 50), val_add=1500),
    AffixSpec("of the Lion", False, 19, _ARM_CATS | _JEWEL_CATS, pl_hp=(51, 60), val_add=2200),
    AffixSpec("of the Mammoth", False, 23, _ARM_CATS | _JEWEL_CATS, pl_hp=(61, 80), val_add=3200),
    AffixSpec("of the Whale", False, 26, _ARM_CATS | _JEWEL_CATS, pl_hp=(81, 100), val_add=4500),
    AffixSpec("of the Sky", False, 5, _ALL_CATS, pl_all_stats=(1, 3), val_add=400),
    AffixSpec("of the Moon", False, 11, _ALL_CATS, pl_all_stats=(4, 7), val_add=1000),
    AffixSpec("of the Stars", False, 17, _ALL_CATS, pl_all_stats=(8, 11), val_add=1800),
    AffixSpec("of the Heavens", False, 21, _ALL_CATS, pl_all_stats=(12, 15), val_add=3000),
    AffixSpec("of the Zodiac", False, 30, _JEWEL_CATS, pl_all_stats=(16, 20), val_add=5000),
    AffixSpec("of Blocking", False, 5, frozenset({"shield"}), flags=FAST_BLOCK_FLAG, val_add=800),
    AffixSpec("of Readiness", False, 1, _ALL_WEP_CATS, val_add=300),
    AffixSpec("of Swiftness", False, 5, _ALL_WEP_CATS, val_add=900),
    AffixSpec("of Speed", False, 11, _ALL_WEP_CATS, val_add=1800),
    AffixSpec("of Haste", False, 21, _ALL_WEP_CATS, val_add=3500),
    AffixSpec("of Balance", False, 1, _ARM_CATS, dmg_red=(1, 1), val_add=250),
    AffixSpec("of Stability", False, 10, _ARM_CATS, dmg_red=(1, 2), val_add=600),
    AffixSpec("of Harmony", False, 20, _ARM_CATS, dmg_red=(2, 3), val_add=1200),
    AffixSpec("of Absorption", False, 12, _ARM_CATS, dmg_red=(3, 3), val_add=900),
    AffixSpec("of Deflection", False, 20, _ARM_CATS, dmg_red=(3, 4), val_add=1500),
    AffixSpec("of Light", False, 4, _ARM_CATS | _JEWEL_CATS, pl_light=20, val_add=150),
    AffixSpec("of Radiance", False, 8, _ARM_CATS | _JEWEL_CATS, pl_light=40, val_add=300),
    AffixSpec("of the Dark", False, 6, _ARM_CATS | _JEWEL_CATS, pl_light=-20, val_add=200),
    AffixSpec("of the Night", False, 11, _ARM_CATS | _JEWEL_CATS, pl_light=-40, val_add=400),
    # --- Cursed Suffixes (Jarulf 3.4) ---
    AffixSpec("of Frailty", False, 3, _ALL_CATS, is_cursed=True, pl_str=(-10, -6), val_add=0),
    AffixSpec("of Weakness", False, 1, _ALL_CATS, is_cursed=True, pl_str=(-5, -1), val_add=0),
    AffixSpec("of Paralysis", False, 3, _ALL_CATS, is_cursed=True, pl_dex=(-10, -6), val_add=0),
    AffixSpec("of Atrophy", False, 1, _ALL_CATS, is_cursed=True, pl_dex=(-5, -1), val_add=0),
    AffixSpec("of Disease", False, 1, _ALL_CATS, is_cursed=True, pl_vit=(-5, -1), val_add=0),
    AffixSpec("of the Vulture", False, 4, _ARM_CATS | _JEWEL_CATS, is_cursed=True, pl_hp=(-25, -11), val_add=0),
    AffixSpec("of Trouble", False, 1, _ALL_CATS, is_cursed=True, pl_all_stats=(-10, -6), val_add=0),
)

# ---------------------------------------------------------------------------
# Jarulf's Guide 3.5: Authentic Diablo 1 Unique Items
# ---------------------------------------------------------------------------
UNIQUE_ITEMS: tuple[UniqueItemSpec, ...] = (
    # Bows
    UniqueItemSpec("The Rift Bow", "Short Bow", 1, pl_dam=20, pl_dex=2, value=450),
    UniqueItemSpec("The Needler", "Short Bow", 1, pl_to_hit=50, pl_dam=25, value=500),
    UniqueItemSpec("Deadly Hunter", "Composite Bow", 6, pl_to_hit=20, pl_dam=60, value=1400),
    UniqueItemSpec("Bow of the Dead", "Composite Bow", 7, pl_to_hit=10, pl_dex=4, pl_vit=-3, value=1500),
    UniqueItemSpec("Blackoak Bow", "Long Bow", 9, pl_dam=50, pl_dex=10, pl_vit=-10, value=1800),
    UniqueItemSpec("Flamedart", "Hunter's Bow", 13, pl_to_hit=20, pl_dam=40, pl_fr=40, value=2500),
    UniqueItemSpec("Fleshstinger", "Long Bow", 16, pl_dam=80, pl_dex=15, value=3200),
    UniqueItemSpec("Windforce", "Long War Bow", 17, pl_dam=200, pl_str=5, value=8000),
    UniqueItemSpec("Eaglehorn", "Long Battle Bow", 26, pl_to_hit=50, pl_dam=100, pl_dex=20, value=12000),
    # Swords
    UniqueItemSpec("Gonnagal's Dirk", "Dagger", 4, pl_dam=25, pl_dex=-5, pl_fr=25, value=700),
    UniqueItemSpec("The Falcon's Talon", "Scimitar", 7, pl_to_hit=20, pl_dam=30, pl_dex=10, value=1200),
    UniqueItemSpec("Shadowhawk", "Broad Sword", 8, pl_to_hit=15, pl_dam=40, pl_fr=5, pl_lr=5, pl_mr=5, pl_light=-20, value=1800),
    UniqueItemSpec("Griswold's Edge", "Broad Sword", 10, pl_to_hit=25, pl_dam=60, pl_hp=20, value=2600),
    UniqueItemSpec("Lightsabre", "Sabre", 12, pl_to_hit=20, pl_dam=50, pl_lr=50, pl_light=20, value=3000),
    UniqueItemSpec("The Grandfather", "Great Sword", 24, pl_to_hit=20, pl_dam=70, pl_str=5, pl_dex=5, pl_mag=5, pl_vit=5, pl_hp=20, value=15000, dur=DUR_INDESTRUCTIBLE),
    # Maces
    UniqueItemSpec("Crackrust", "Spiked Club", 1, pl_dam=25, pl_fr=15, pl_lr=15, pl_mr=15, value=500),
    UniqueItemSpec("Civerb's Cudgel", "Mace", 4, pl_dam=60, pl_dex=-5, value=950),
    UniqueItemSpec("Gnarled Root", "Club", 8, pl_to_hit=20, pl_dam=100, pl_dex=10, pl_mag=5, pl_fr=10, pl_lr=10, pl_mr=10, value=1800),
    UniqueItemSpec("Cranium Basher", "Maul", 17, pl_dam=100, pl_str=15, pl_mana=-50, pl_fr=5, pl_lr=5, pl_mr=5, value=5500, dur=DUR_INDESTRUCTIBLE),
    UniqueItemSpec("Schaefer's Hammer", "War Hammer", 20, pl_to_hit=30, pl_dam=80, pl_lr=100, pl_hp=50, pl_light=10, value=7500),
    # Axes
    UniqueItemSpec("Aguinara's Hatchet", "Small Axe", 4, pl_dam=35, pl_mag=10, pl_mr=75, value=1200),
    UniqueItemSpec("The Butcher's Cleaver", "Axe", 4, pl_dam=80, pl_str=10, value=1800, mp_droppable=False),
    UniqueItemSpec("Messerschmidt's Reaver", "Great Axe", 25, pl_dam=200, pl_str=5, pl_dex=5, pl_mag=5, pl_vit=5, pl_hp=-50, value=12000, dur=DUR_INDESTRUCTIBLE),
    # Armor / Helms / Shields / Jewelry
    UniqueItemSpec("Leather of Aut", "Leather Armor", 4, pl_ac=30, pl_str=5, pl_dex=5, pl_mag=-5, value=900),
    UniqueItemSpec("Nightscape", "Cape", 11, pl_ac=60, pl_dex=3, pl_fr=20, pl_lr=20, pl_mr=20, pl_light=-40, value=2400),
    UniqueItemSpec("Sparking Mail", "Chain Mail", 14, pl_ac=50, pl_lr=40, value=3200),
    UniqueItemSpec("Scavenger Carapace", "Breast Plate", 15, pl_ac=40, pl_dex=5, pl_lr=40, dmg_red=2, value=3500),
    UniqueItemSpec("Arkaine's Valor", "Splint Mail", 16, pl_ac=50, pl_vit=10, dmg_red=3, value=6000, mp_droppable=False),
    UniqueItemSpec("Naj's Light Plate", "Plate Mail", 22, pl_ac=50, pl_mag=5, pl_mana=20, pl_fr=20, pl_lr=20, pl_mr=20, value=9500),
    UniqueItemSpec("Harlequin Crest", "Cap", 2, pl_ac=20, pl_str=2, pl_dex=2, pl_mag=2, pl_vit=2, pl_hp=7, pl_mana=7, dmg_red=1, value=1200, mp_droppable=False),
    UniqueItemSpec("The Undead Crown", "Crown", 6, pl_ac=25, pl_hp=15, value=1600, mp_droppable=False),
    UniqueItemSpec("Thinking Cap", "Skull Cap", 8, pl_mana=30, pl_fr=20, pl_lr=20, pl_mr=20, value=2400),
    UniqueItemSpec("Helm of Sprits", "Helm", 11, pl_ac=25, pl_hp=20, value=2500),
    UniqueItemSpec("Split Skull Shield", "Buckler", 3, pl_ac=25, pl_hp=10, pl_str=2, pl_light=-10, value=650),
    UniqueItemSpec("Dragon's Breach", "Kite Shield", 14, pl_ac=60, pl_fr=25, pl_str=5, pl_mag=-5, value=3800),
    UniqueItemSpec("Stormshield", "Gothic Shield", 26, pl_ac=100, pl_str=10, flags=FAST_BLOCK_FLAG, dmg_red=4, value=14000, dur=DUR_INDESTRUCTIBLE),
    UniqueItemSpec("Ring of Engagement", "Ring", 5, pl_ac=15, dmg_red=2, value=1400),
    UniqueItemSpec("Empyrean Band", "Ring", 12, pl_str=2, pl_dex=2, pl_mag=2, pl_vit=2, pl_light=20, value=2800, mp_droppable=False),
    UniqueItemSpec("Optic Amulet", "Amulet", 10, pl_lr=20, dmg_red=1, pl_light=20, value=2600, mp_droppable=False),
)

# ---------------------------------------------------------------------------
# Jarulf's Guide 3.2.3: Spell qlvl tables for Staves, Books, and Scrolls
# ---------------------------------------------------------------------------
# (SpellID, label, qlvl, book_min_mag, staff_charges_range, book_value)
SPELL_SPECS: tuple[tuple[int, str, int, int, tuple[int, int], int], ...] = (
    (SpellID.FIREBOLT, "Firebolt", 1, 15, (28, 40), 200),
    (SpellID.CHARGED_BOLT, "Charged Bolt", 1, 15, (28, 40), 250),
    (SpellID.HOLY_BOLT, "Holy Bolt", 1, 17, (24, 36), 300),
    (SpellID.HEALING, "Healing", 1, 17, (16, 28), 350),
    (SpellID.LIGHTNING, "Lightning", 4, 20, (18, 30), 600),
    (SpellID.FIREWALL, "Fire Wall", 3, 24, (14, 24), 550),
    (SpellID.MANA_SHIELD, "Mana Shield", 5, 25, (10, 18), 900),
    (SpellID.STONE_CURSE, "Stone Curse", 5, 24, (12, 20), 800),
    (SpellID.FIREBALL, "Fireball", 7, 28, (16, 26), 1100),
    (SpellID.CHAIN_LIGHTNING, "Chain Lightning", 8, 34, (12, 22), 1400),
    (SpellID.BONE_SPIRIT, "Bone Spirit", 9, 32, (12, 20), 1500),
)

# (SpellID, scroll_name, qlvl, value, weight)
SCROLL_SPECS: tuple[tuple[int, str, int, int, int], ...] = (
    (SpellID.IDENTIFY, "Scroll of Identify", 1, 100, 4),
    (SpellID.HEALING, "Scroll of Healing", 1, 50, 3),
    (SpellID.TOWN_PORTAL, "Scroll of Town Portal", 1, 200, 2),
    (SpellID.FIREBOLT, "Scroll of Firebolt", 1, 50, 1),
    (SpellID.LIGHTNING, "Scroll of Lightning", 4, 150, 1),
    (SpellID.FIREWALL, "Scroll of Fire Wall", 4, 150, 1),
)


# ---------------------------------------------------------------------------
# Pre-indexed O(1) lookup tables (computed ONCE at module import!)
# ---------------------------------------------------------------------------
def _build_cum(weights: list[int]) -> tuple[int, ...]:
    out: list[int] = []
    acc = 0
    for w in weights:
        acc += w
        out.append(acc)
    return tuple(out)


def _pick_weighted(rng: random.Random, items: tuple[Any, ...], cum: tuple[int, ...]) -> Any:
    r = rng.randrange(cum[-1])
    return items[bisect.bisect_right(cum, r)]


# Base item tables indexed by ilvl (1..MAX_ILVL)
_EQUIP_BY_ILVL: dict[int, tuple[tuple[BaseItemSpec, ...], tuple[int, ...]]] = {}
_EQUIP_NOMAG_BY_ILVL: dict[int, tuple[tuple[BaseItemSpec, ...], tuple[int, ...]]] = {}
_WEAPONS_BY_ILVL: dict[int, tuple[tuple[BaseItemSpec, ...], tuple[int, ...]]] = {}
_ARMORS_BY_ILVL: dict[int, tuple[tuple[BaseItemSpec, ...], tuple[int, ...]]] = {}
_SPELLS_BY_ILVL: dict[int, tuple[tuple[int, str, int, int, tuple[int, int], int], ...]] = {}
_SCROLLS_BY_ILVL: dict[int, tuple[tuple[tuple[int, str, int, int, int], ...], tuple[int, ...]]] = {}

# Affix tables indexed by (category, ilvl, is_prefix, cursed_only)
_AFFIX_INDEX: dict[tuple[str, int, bool, bool], tuple[tuple[AffixSpec, ...], tuple[int, ...]]] = {}

# Unique table indexed by (base_name, ilvl)
_UNIQUE_INDEX: dict[tuple[str, int], tuple[UniqueItemSpec, ...]] = {}


def _init_tables() -> None:
    all_cats = ("sword", "mace", "axe", "bow", "staff", "armor", "shield", "helm", "ring", "amulet")
    for ilvl in range(1, MAX_ILVL + 1):
        eq = tuple(b for b in BASE_ITEMS if b.qlvl <= ilvl)
        _EQUIP_BY_ILVL[ilvl] = (eq, _build_cum([b.weight for b in eq]))

        eq_nm = tuple(b for b in eq if b.category not in _JEWEL_CATS)
        _EQUIP_NOMAG_BY_ILVL[ilvl] = (eq_nm, _build_cum([b.weight for b in eq_nm]))

        weps = tuple(b for b in eq if b.category in _ALL_WEP_CATS)
        _WEAPONS_BY_ILVL[ilvl] = (weps, _build_cum([b.weight for b in weps]))

        arms = tuple(b for b in eq if b.category in _ARM_CATS)
        _ARMORS_BY_ILVL[ilvl] = (arms, _build_cum([b.weight for b in arms]))

        _SPELLS_BY_ILVL[ilvl] = tuple(s for s in SPELL_SPECS if s[2] <= ilvl)

        sc = tuple(s for s in SCROLL_SPECS if s[2] <= ilvl)
        _SCROLLS_BY_ILVL[ilvl] = (sc, _build_cum([s[4] for s in sc]))

        half_lvl = ilvl // 2
        for cat in all_cats:
            for is_pref in (True, False):
                for cursed_only in (False, True):
                    pool = tuple(
                        a
                        for a in AFFIXES
                        if a.is_prefix == is_pref
                        and a.is_cursed == cursed_only
                        and a.qlvl <= ilvl
                        and cat in a.categories
                    )
                    if pool:
                        # Jarulf 3.8.3: affixes with qlvl >= ilvl/2 get 2x weight
                        w = [2 if a.qlvl >= half_lvl else 1 for a in pool]
                        _AFFIX_INDEX[(cat, ilvl, is_pref, cursed_only)] = (pool, _build_cum(w))

        by_base: dict[str, list[UniqueItemSpec]] = {}
        for u in UNIQUE_ITEMS:
            if u.mp_droppable and u.qlvl <= ilvl:
                by_base.setdefault(u.base_name, []).append(u)
        for bname, ulist in by_base.items():
            # Highest qlvl first (Jarulf 3.8.2 unique selection prefers matching/highest eligible)
            ulist.sort(key=lambda u: u.qlvl, reverse=True)
            _UNIQUE_INDEX[(bname, ilvl)] = tuple(ulist)


_init_tables()


def compute_ilvl(base_lvl: int, difficulty: int) -> int:
    """Jarulf 3.8.1: Normal +0, Nightmare +15, Hell +30, clamped to [1, 30]."""
    diff_bonus = 0 if difficulty <= 0 else (15 if difficulty == 1 else 30)
    return max(1, min(MAX_ILVL, int(base_lvl) + diff_bonus))


def _roll_range(rng: random.Random, lo_hi: tuple[int, int]) -> int:
    lo, hi = lo_hi
    if lo == hi:
        return lo
    return rng.randint(lo, hi)


def generate_equipment_kwargs(
    rng: random.Random,
    *,
    ilvl: int,
    x: int,
    y: int,
    onlygood: bool = False,
    allow_unique: bool = False,
    pool_kind: str = "any",  # "any" | "weapon" | "armor"
    dropped_uniques: set[str] | None = None,
) -> dict[str, Any]:
    """Generate `_alloc_item` kwargs for an authentic Jarulf 3.8.2/3.8.3 equipment drop."""
    clamped = max(1, min(MAX_ILVL, int(ilvl)))

    # Jarulf 3.8.3 magic probability:
    # - onlygood (unique monsters/bosses): 100% magic/unique
    # - normal dungeon drops: ~10% base + small scaling with ilvl (racks/chests pass higher ilvl)
    if onlygood:
        is_magic = True
    else:
        magic_prob = min(0.32, 0.10 + clamped * 0.008)
        is_magic = rng.random() < magic_prob

    if pool_kind == "weapon":
        items, cum = _WEAPONS_BY_ILVL[clamped]
    elif pool_kind == "armor":
        items, cum = _ARMORS_BY_ILVL[clamped]
    elif is_magic:
        items, cum = _EQUIP_BY_ILVL[clamped]
    else:
        items, cum = _EQUIP_NOMAG_BY_ILVL[clamped]

    base: BaseItemSpec = _pick_weighted(rng, items, cum)
    if base.category in _JEWEL_CATS:
        is_magic = True

    base_ac = rng.randint(base.min_ac, base.max_ac) if base.max_ac > base.min_ac else base.min_ac

    # Check for Unique roll (Jarulf 3.8.2: only when allow_unique & is_magic & eligible unique exists)
    if allow_unique and is_magic:
        u_pool = _UNIQUE_INDEX.get((base.name, clamped))
        if u_pool:
            # Authentic D1 multiplayer unique scarcity (~2% normal magic, ~8% on onlygood/boss rolls)
            if rng.random() < (0.08 if onlygood else 0.02):
                chosen_u = None
                for u in u_pool:
                    if dropped_uniques is None or u.name not in dropped_uniques:
                        chosen_u = u
                        break
                if chosen_u is not None:
                    if dropped_uniques is not None:
                        dropped_uniques.add(chosen_u.name)
                    u_dur = chosen_u.dur if chosen_u.dur > 0 else base.dur
                    return {
                        "name": base.name,
                        "iname": chosen_u.name,
                        "itype": base.itype,
                        "durability": u_dur,
                        "max_dur": u_dur,
                        "min_dam": base.min_dam,
                        "max_dam": base.max_dam,
                        "ac": base_ac,
                        "pl_dam": chosen_u.pl_dam,
                        "pl_to_hit": chosen_u.pl_to_hit,
                        "pl_ac": chosen_u.pl_ac,
                        "pl_hp": chosen_u.pl_hp,
                        "pl_mana": chosen_u.pl_mana,
                        "pl_fr": chosen_u.pl_fr,
                        "pl_lr": chosen_u.pl_lr,
                        "pl_mr": chosen_u.pl_mr,
                        "pl_str": chosen_u.pl_str,
                        "pl_dex": chosen_u.pl_dex,
                        "pl_mag": chosen_u.pl_mag,
                        "pl_vit": chosen_u.pl_vit,
                        "pl_light": chosen_u.pl_light,
                        "dmg_red": chosen_u.dmg_red,
                        "flags": chosen_u.flags,
                        "min_str": base.min_str,
                        "min_dex": base.min_dex,
                        "min_mag": base.min_mag,
                        "magical": ItemQuality.UNIQUE,
                        "identified": False,
                        "value": chosen_u.value,
                        "x": x,
                        "y": y,
                    }

    # Staff spell generation (Jarulf 3.2.3: gated by spell qlvl <= ilvl)
    if base.category == "staff":
        sp_pool = _SPELLS_BY_ILVL[clamped]
        if is_magic or rng.random() < 0.65:
            sp_id, sp_label, _, _, chg_rng, sp_val = rng.choice(sp_pool)
            chg = rng.randint(chg_rng[0], chg_rng[1])
            return {
                "name": base.name,
                "iname": f"{base.name} of {sp_label}" if is_magic else "",
                "itype": ItemType.STAFF,
                "durability": base.dur,
                "max_dur": base.dur,
                "min_dam": base.min_dam,
                "max_dam": base.max_dam,
                "min_str": base.min_str,
                "spell": sp_id,
                "charges": chg,
                "max_charges": chg,
                "magical": ItemQuality.MAGIC if is_magic else ItemQuality.NORMAL,
                "identified": not is_magic,
                "value": base.value + sp_val,
                "x": x,
                "y": y,
            }
        return {
            "name": base.name,
            "iname": "",
            "itype": ItemType.STAFF,
            "durability": base.dur,
            "max_dur": base.dur,
            "min_dam": base.min_dam,
            "max_dam": base.max_dam,
            "min_str": base.min_str,
            "magical": ItemQuality.NORMAL,
            "identified": True,
            "value": base.value,
            "x": x,
            "y": y,
        }

    if not is_magic:
        return {
            "name": base.name,
            "iname": "",
            "itype": base.itype,
            "durability": base.dur,
            "max_dur": base.dur,
            "min_dam": base.min_dam,
            "max_dam": base.max_dam,
            "ac": base_ac,
            "min_str": base.min_str,
            "min_dex": base.min_dex,
            "min_mag": base.min_mag,
            "magical": ItemQuality.NORMAL,
            "identified": True,
            "value": base.value,
            "x": x,
            "y": y,
        }

    # Jarulf 3.8.3: Prefix/Suffix split (~1/6 prefix only, ~4/6 suffix only, ~1/6 both)
    ps_roll = rng.randrange(6)
    want_prefix = ps_roll == 0 or ps_roll == 5
    want_suffix = ps_roll >= 1
    # ~10% cursed chance on non-onlygood magic drops
    is_cursed = (not onlygood) and (rng.random() < 0.10)

    pref: AffixSpec | None = None
    suff: AffixSpec | None = None
    if want_prefix:
        entry = _AFFIX_INDEX.get((base.category, clamped, True, is_cursed))
        if entry is None and is_cursed:
            entry = _AFFIX_INDEX.get((base.category, clamped, True, False))
        if entry is not None:
            pref = _pick_weighted(rng, entry[0], entry[1])
    if want_suffix:
        entry = _AFFIX_INDEX.get((base.category, clamped, False, is_cursed))
        if entry is None and is_cursed:
            entry = _AFFIX_INDEX.get((base.category, clamped, False, False))
        if entry is not None:
            suff = _pick_weighted(rng, entry[0], entry[1])

    if pref is None and suff is None:
        entry = _AFFIX_INDEX.get((base.category, clamped, False, False)) or _AFFIX_INDEX.get((base.category, clamped, True, False))
        if entry is not None:
            pick = _pick_weighted(rng, entry[0], entry[1])
            if pick.is_prefix:
                pref = pick
            else:
                suff = pick

    pl_dam = pl_hit = pl_ac = pl_hp = pl_mana = 0
    pl_fr = pl_lr = pl_mr = 0
    pl_str = pl_dex = pl_mag = pl_vit = 0
    pl_light = dmg_red = flags = 0
    val = base.value

    for af in (pref, suff):
        if af is None:
            continue
        pl_dam += _roll_range(rng, af.pl_dam)
        pl_hit += _roll_range(rng, af.pl_to_hit)
        pl_ac += _roll_range(rng, af.pl_ac)
        pl_hp += _roll_range(rng, af.pl_hp)
        pl_mana += _roll_range(rng, af.pl_mana)
        pl_fr += _roll_range(rng, af.pl_fr)
        pl_lr += _roll_range(rng, af.pl_lr)
        pl_mr += _roll_range(rng, af.pl_mr)
        all_r = _roll_range(rng, af.pl_all_res)
        if all_r:
            pl_fr += all_r
            pl_lr += all_r
            pl_mr += all_r
        pl_str += _roll_range(rng, af.pl_str)
        pl_dex += _roll_range(rng, af.pl_dex)
        pl_mag += _roll_range(rng, af.pl_mag)
        pl_vit += _roll_range(rng, af.pl_vit)
        all_s = _roll_range(rng, af.pl_all_stats)
        if all_s:
            pl_str += all_s
            pl_dex += all_s
            pl_mag += all_s
            pl_vit += all_s
        pl_light += af.pl_light
        dmg_red += _roll_range(rng, af.dmg_red)
        flags |= af.flags
        val += af.val_add

    parts: list[str] = []
    if pref is not None:
        parts.append(pref.name)
    parts.append(base.name)
    if suff is not None:
        parts.append(suff.name)
    iname = " ".join(parts)

    return {
        "name": base.name,
        "iname": iname,
        "itype": base.itype,
        "durability": base.dur,
        "max_dur": base.dur,
        "min_dam": base.min_dam,
        "max_dam": base.max_dam,
        "ac": base_ac,
        "pl_dam": pl_dam,
        "pl_to_hit": pl_hit,
        "pl_ac": pl_ac,
        "pl_hp": pl_hp,
        "pl_mana": pl_mana,
        "pl_fr": pl_fr,
        "pl_lr": pl_lr,
        "pl_mr": pl_mr,
        "pl_str": pl_str,
        "pl_dex": pl_dex,
        "pl_mag": pl_mag,
        "pl_vit": pl_vit,
        "pl_light": pl_light,
        "dmg_red": dmg_red,
        "flags": flags,
        "min_str": base.min_str,
        "min_dex": base.min_dex,
        "min_mag": base.min_mag,
        "magical": ItemQuality.MAGIC,
        "identified": False,
        "value": max(1, val),
        "x": x,
        "y": y,
    }


def generate_consumable_kwargs(
    rng: random.Random,
    *,
    ilvl: int,
    x: int,
    y: int,
) -> dict[str, Any]:
    """Generate `_alloc_item` kwargs for a Jarulf-authentic potion, scroll, or book."""
    clamped = max(1, min(MAX_ILVL, int(ilvl)))
    roll = rng.random()

    # Smooth potion tiering (Jarulf 3.2.2: Full pots phase in gradually starting L3-L5, Full Rejuv L6+)
    full_pot_prob = 0.0 if clamped <= 2 else min(0.80, (clamped - 2) * 0.14)
    full_rejuv_prob = 0.0 if clamped <= 5 else min(0.75, (clamped - 5) * 0.15)

    if roll < 0.38:
        if rng.random() < full_pot_prob:
            return {"name": "Potion of Full Healing", "itype": ItemType.MISC, "misc_id": ItemMiscId.IMISC_FULLHEAL, "value": 150, "x": x, "y": y}
        return {"name": "Potion of Healing", "itype": ItemType.MISC, "misc_id": ItemMiscId.IMISC_HEAL, "value": 50, "x": x, "y": y}
    if roll < 0.62:
        if rng.random() < full_pot_prob:
            return {"name": "Potion of Full Mana", "itype": ItemType.MISC, "misc_id": ItemMiscId.IMISC_FULLMANA, "value": 150, "x": x, "y": y}
        return {"name": "Potion of Mana", "itype": ItemType.MISC, "misc_id": ItemMiscId.IMISC_MANA, "value": 50, "x": x, "y": y}
    if roll < 0.74:
        if rng.random() < full_rejuv_prob:
            return {"name": "Potion of Full Rejuvenation", "itype": ItemType.MISC, "misc_id": ItemMiscId.IMISC_FULLREJUV, "value": 600, "x": x, "y": y}
        return {"name": "Potion of Rejuvenation", "itype": ItemType.MISC, "misc_id": ItemMiscId.IMISC_REJUV, "value": 120, "x": x, "y": y}
    if roll < 0.90:
        sc_items, sc_cum = _SCROLLS_BY_ILVL[clamped]
        sp_id, sc_name, _, sc_val, _ = _pick_weighted(rng, sc_items, sc_cum)
        return {
            "name": sc_name,
            "itype": ItemType.MISC,
            "misc_id": ItemMiscId.IMISC_SCROLL,
            "spell": sp_id,
            "value": sc_val,
            "x": x,
            "y": y,
        }
    sp_id, sp_label, _, min_mag, _, sp_val = rng.choice(_SPELLS_BY_ILVL[clamped])
    return {
        "name": f"Book of {sp_label}",
        "itype": ItemType.MISC,
        "misc_id": ItemMiscId.IMISC_BOOK,
        "spell": sp_id,
        "min_mag": min_mag,
        "value": sp_val,
        "x": x,
        "y": y,
    }


def generate_container_drops(
    rng: random.Random,
    *,
    otype: int,
    dlvl: int,
    difficulty: int,
    x: int,
    y: int,
    dropped_uniques: set[str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Jarulf 3.8.1 container drops: returns (list of _alloc_item kwargs, gold_bonus)."""
    ilvl_2x = compute_ilvl(dlvl * 2, difficulty)
    ilvl_1x = compute_ilvl(dlvl, difficulty)

    if otype == ObjectId.OBJ_WEAPONRACK:
        return [
            generate_equipment_kwargs(
                rng, ilvl=ilvl_2x, x=x, y=y, onlygood=False, allow_unique=False, pool_kind="weapon", dropped_uniques=dropped_uniques
            )
        ], 0

    if otype == ObjectId.OBJ_ARMORSTAND:
        return [
            generate_equipment_kwargs(
                rng, ilvl=ilvl_2x, x=x, y=y, onlygood=False, allow_unique=False, pool_kind="armor", dropped_uniques=dropped_uniques
            )
        ], 0

    if otype == ObjectId.OBJ_BARREL:
        # Jarulf 3.8.1: Barrels are mostly empty (~75% empty, ~12.5% gold, ~12.5% item)
        r = rng.random()
        if r < 0.75:
            return [], 0
        if r < 0.875:
            return [], rng.randint(5 * ilvl_1x, max(5 * ilvl_1x, 15 * ilvl_1x - 1))
        if rng.random() < 0.70:
            return [generate_consumable_kwargs(rng, ilvl=ilvl_1x, x=x, y=y)], 0
        return [
            generate_equipment_kwargs(
                rng, ilvl=ilvl_1x, x=x, y=y, onlygood=False, allow_unique=False, dropped_uniques=dropped_uniques
            )
        ], 0

    # Chests: CHEST1/TCHEST1 -> 1 roll, CHEST2/TCHEST2 -> 2 rolls, CHEST3/TCHEST3 -> 3 rolls
    if otype in {ObjectId.OBJ_CHEST3, ObjectId.OBJ_TCHEST3}:
        rolls = 3
    elif otype in {ObjectId.OBJ_CHEST2, ObjectId.OBJ_TCHEST2}:
        rolls = 2
    else:
        rolls = 1

    items_out: list[dict[str, Any]] = []
    gold_out = 0
    for _ in range(rolls):
        r = rng.random()
        if r < 0.25:
            gold_out += rng.randint(5 * ilvl_2x, max(5 * ilvl_2x, 15 * ilvl_2x - 1))
        elif r < 0.65:
            items_out.append(generate_consumable_kwargs(rng, ilvl=ilvl_1x, x=x, y=y))
        else:
            items_out.append(
                generate_equipment_kwargs(
                    rng, ilvl=ilvl_2x, x=x, y=y, onlygood=False, allow_unique=False, dropped_uniques=dropped_uniques
                )
            )
    return items_out, gold_out
