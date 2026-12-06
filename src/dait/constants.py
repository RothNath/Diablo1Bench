"""Authentic DevilutionX & DAPI constants verified against NiteKat/devilutionX PR #7983."""

from __future__ import annotations

from enum import IntEnum

# Fixed-point HP/Mana representation in DevilutionX (1 display HP = 64 internal units)
HP_FIXED_SHIFT = 6
HP_FIXED_SCALE = 1 << HP_FIXED_SHIFT

# Indestructible durability sentinel in Source/items.h
DUR_INDESTRUCTIBLE = 255

# Inventory & Stash bounds in Source/dapi/Player.h & Server.h
NUM_INVLOC = 7
MAX_INV_LIST = 40
MAX_BELT_SLOTS = 8
INV_GRID_COLS = 10
INV_GRID_ROWS = 4
INV_GRID_CELLS = INV_GRID_COLS * INV_GRID_ROWS

# Maximum Ironman depth (16 floors x 3 difficulties)
LEVELS_PER_DIFFICULTY = 16
MAX_DAIT_DEPTH = 48

# Authoritative DAIT Engine specification
EXPECTED_ENGINE_NAME = "DevilutionX"
EXPECTED_PROTOCOL_SPEC = "DAPI-Protobuf-v1"

# Default DAPI network ports (Source/dapi/Backend/DAPIBackendCore/DAPIProtoClient.cpp)
DEFAULT_DAPI_DISCOVERY_PORT = 1024
DEFAULT_DAPI_TCP_PORT = 1025


def to_signed_int32(val: int) -> int:
    """Convert an unsigned 32-bit wire integer to a signed two's-complement int32."""
    val &= 0xFFFFFFFF
    if val >= 0x80000000:
        return val - 0x100000000
    return val


def raw_to_display_hp(raw: int) -> int:
    """Convert raw 1/64th fixed-point HP/Mana (including negative uint32 wrap) to display units."""
    signed = to_signed_int32(raw)
    if signed < 0:
        # Arithmetic right shift preserves sign for negative overkill values
        return -((-signed) >> HP_FIXED_SHIFT) if (-signed) % HP_FIXED_SCALE == 0 else -(((-signed) >> HP_FIXED_SHIFT) + 1)
    return signed >> HP_FIXED_SHIFT


def display_to_raw_hp(display_hp: int) -> int:
    """Convert display HP/Mana to raw 1/64th fixed-point uint32 wire value."""
    raw = display_hp * HP_FIXED_SCALE
    return raw & 0xFFFFFFFF


def canonical_depth(difficulty: int, currlevel: int) -> int:
    """Map (gnDifficulty, currlevel) to DAIT canonical depth 0..48.

    Returns 0 when in Town (`currlevel == 0`), else `difficulty * 16 + currlevel`:
      - Normal (0): 1..16
      - Nightmare (1): 17..32
      - Hell (2): 33..48
    """
    if currlevel <= 0:
        return 0
    return difficulty * LEVELS_PER_DIFFICULTY + currlevel


def depth_to_difficulty_level(depth: int) -> tuple[int, int]:
    """Inverse of `canonical_depth` for depths 1..48."""
    if depth <= 0:
        return (0, 0)
    difficulty = (depth - 1) // LEVELS_PER_DIFFICULTY
    level = ((depth - 1) % LEVELS_PER_DIFFICULTY) + 1
    return (difficulty, level)


class HeroClass(IntEnum):
    WARRIOR = 0
    ROGUE = 1
    SORCERER = 2
    MONK = 3
    BARD = 4
    BARBARIAN = 5


LEGAL_IRONMAN_CLASSES: frozenset[int] = frozenset(
    {HeroClass.WARRIOR, HeroClass.ROGUE, HeroClass.SORCERER}
)

HERO_CLASS_NAMES: dict[int, str] = {
    HeroClass.WARRIOR: "Warrior",
    HeroClass.ROGUE: "Rogue",
    HeroClass.SORCERER: "Sorcerer",
    HeroClass.MONK: "Monk",
    HeroClass.BARD: "Bard",
    HeroClass.BARBARIAN: "Barbarian",
}


class Difficulty(IntEnum):
    NORMAL = 0
    NIGHTMARE = 1
    HELL = 2


DIFFICULTY_NAMES: dict[int, str] = {
    Difficulty.NORMAL: "Normal",
    Difficulty.NIGHTMARE: "Nightmare",
    Difficulty.HELL: "Hell",
}


class PlayerMode(IntEnum):
    PM_STAND = 0
    PM_WALK_NORTHWARDS = 1
    PM_WALK_SOUTHWARDS = 2
    PM_WALK_SIDEWAYS = 3
    PM_ATTACK = 4
    PM_RATTACK = 5
    PM_BLOCK = 6
    PM_GOTHIT = 7
    PM_DEATH = 8
    PM_SPELL = 9
    PM_NEWLVL = 10
    PM_QUIT = 11


class MonsterMode(IntEnum):
    STAND = 0
    MOVE_NORTHWARDS = 1
    MOVE_SOUTHWARDS = 2
    MOVE_SIDEWAYS = 3
    MELEE_ATTACK = 4
    HIT_RECOVERY = 5
    DEATH = 6
    SPECIAL_MELEE_ATTACK = 7
    FADE_IN = 8
    FADE_OUT = 9
    RANGED_ATTACK = 10
    SPECIAL_STAND = 11
    SPECIAL_RANGED_ATTACK = 12
    DELAY = 13
    CHARGE = 14
    PETRIFIED = 15
    HEAL = 16
    TALK = 17


class SpellID(IntEnum):
    NULL = 0
    FIREBOLT = 1
    HEALING = 2
    LIGHTNING = 3
    FLASH = 4
    IDENTIFY = 5
    FIREWALL = 6
    TOWN_PORTAL = 7
    STONE_CURSE = 8
    INFRAVISION = 9
    PHASING = 10
    MANA_SHIELD = 11
    FIREBALL = 12
    GUARDIAN = 13
    CHAIN_LIGHTNING = 14
    FLAME_WAVE = 15
    DOOM_SERPENTS = 16
    BLOOD_RITUAL = 17
    NOVA = 18
    INVISIBILITY = 19
    INFERNO = 20
    GOLEM = 21
    RAGE = 22
    TELEPORT = 23
    APOCALYPSE = 24
    ETHEREALIZE = 25
    ITEM_REPAIR = 26
    STAFF_RECHARGE = 27
    TRAP_DISARM = 28
    ELEMENTAL = 29
    CHARGED_BOLT = 30
    HOLY_BOLT = 31
    RESURRECT = 32
    TELEKINESIS = 33
    HEAL_OTHER = 34
    BLOOD_STAR = 35
    BONE_SPIRIT = 36
    MANA = 37
    MAGI = 38
    JESTER = 39
    LIGHTNING_WALL = 40
    IMMOLATION = 41
    WARP = 42
    REFLECT = 43
    BERSERK = 44
    RING_OF_FIRE = 45
    SEARCH = 46


# Spells that violate Rule #5 (No Mid-Difficulty Town Visits)
FORBIDDEN_DESCENT_SPELLS: frozenset[int] = frozenset({SpellID.TOWN_PORTAL, SpellID.WARP})


class SpellType(IntEnum):
    """Verified SpellType values from Source/tables/spelldat.h."""

    SKILL = 0
    SPELL = 1
    SCROLL = 2
    CHARGES = 3
    INVALID = 4


class StatCommand(IntEnum):
    """Verified CommandType values from Source/dapi/Server.h for IncreaseStat."""

    ADDSTR = 3
    ADDMAG = 4
    ADDDEX = 5
    ADDVIT = 6


class ItemType(IntEnum):
    NONE = -1
    MISC = 0
    SWORD = 1
    AXE = 2
    BOW = 3
    MACE = 4
    SHIELD = 5
    LIGHT_ARMOR = 6
    HELM = 7
    MEDIUM_ARMOR = 8
    HEAVY_ARMOR = 9
    STAFF = 10
    GOLD = 11
    RING = 12
    AMULET = 13


WEAPON_ITEM_TYPES: frozenset[int] = frozenset(
    {ItemType.SWORD, ItemType.AXE, ItemType.BOW, ItemType.MACE, ItemType.STAFF}
)
ARMOR_ITEM_TYPES: frozenset[int] = frozenset(
    {ItemType.SHIELD, ItemType.LIGHT_ARMOR, ItemType.HELM, ItemType.MEDIUM_ARMOR, ItemType.HEAVY_ARMOR}
)


class ItemMiscId(IntEnum):
    IMISC_INVALID = -1
    IMISC_NONE = 0
    IMISC_FULLHEAL = 2
    IMISC_HEAL = 3
    IMISC_MANA = 6
    IMISC_FULLMANA = 7
    IMISC_ELIXSTR = 10
    IMISC_ELIXMAG = 11
    IMISC_ELIXDEX = 12
    IMISC_ELIXVIT = 13
    IMISC_REJUV = 18
    IMISC_FULLREJUV = 19
    IMISC_SCROLL = 21
    IMISC_SCROLLT = 22
    IMISC_STAFF = 23
    IMISC_BOOK = 24
    IMISC_RING = 25
    IMISC_AMULET = 26
    IMISC_UNIQUE = 27


POTION_MISC_IDS: frozenset[int] = frozenset(
    {
        ItemMiscId.IMISC_FULLHEAL,
        ItemMiscId.IMISC_HEAL,
        ItemMiscId.IMISC_MANA,
        ItemMiscId.IMISC_FULLMANA,
        ItemMiscId.IMISC_REJUV,
        ItemMiscId.IMISC_FULLREJUV,
    }
)
HEALING_POTION_MISC_IDS: frozenset[int] = frozenset(
    {
        ItemMiscId.IMISC_FULLHEAL,
        ItemMiscId.IMISC_HEAL,
        ItemMiscId.IMISC_REJUV,
        ItemMiscId.IMISC_FULLREJUV,
    }
)
SCROLL_MISC_IDS: frozenset[int] = frozenset(
    {ItemMiscId.IMISC_SCROLL, ItemMiscId.IMISC_SCROLLT}
)


class ItemQuality(IntEnum):
    NORMAL = 0
    MAGIC = 1
    UNIQUE = 2


# Cursed item_effect_type values from Source/tables/itemdat.h
CURSED_EFFECT_TYPES: frozenset[int] = frozenset(
    {1, 3, 5, 7, 20, 22, 24, 26, 28, 29, 32, 34, 36, 39, 46, 70, 79, 80, 81, 82}
)


class TriggerType(IntEnum):
    """DAPI TriggerData.type = static_cast<int>(interface_mode) + 0x402 (1026)."""

    WM_DIABNEXTLVL = 1026
    WM_DIABPREVLVL = 1027
    WM_DIABRTNLVL = 1028
    WM_DIABSETLVL = 1029
    WM_DIABWARPLVL = 1030
    WM_DIABTOWNWARP = 1031
    WM_DIABTWARPUP = 1032
    WM_DIABRETOWN = 1033


FORBIDDEN_DESCENT_TRIGGERS: frozenset[int] = frozenset(
    {
        TriggerType.WM_DIABPREVLVL,
        TriggerType.WM_DIABWARPLVL,
        TriggerType.WM_DIABTWARPUP,
        TriggerType.WM_DIABRETOWN,
    }
)


class StoreOption(IntEnum):
    TALK = 0
    IDENTIFYANITEM = 1
    EXIT = 2
    HEAL = 3
    BUYITEMS = 4
    WIRTPEEK = 5
    BUYBASIC = 6
    BUYPREMIUM = 7
    SELL = 8
    REPAIR = 9
    RECHARGE = 10
    BACK = 11
    ACCESSSTORAGE = 12


class EquipSlot(IntEnum):
    HEAD = 0
    RIGHTRING = 1
    LEFTRING = 2
    AMULET = 3
    LEFTHAND = 4
    RIGHTHAND = 5
    BODY = 6
    INV1 = 7
    INV40 = 46
    BELT1 = 47
    BELT8 = 54
    STASH1 = 55
    STASH100 = 154


class ObjectId(IntEnum):
    """Verified _object_id values from Source/tables/objdat.h."""

    OBJ_L1LDOOR = 1
    OBJ_L1RDOOR = 2
    OBJ_L2LDOOR = 42
    OBJ_L2RDOOR = 43
    OBJ_BARREL = 57
    OBJ_BARRELEX = 58
    OBJ_SHRINEL = 59
    OBJ_SHRINER = 60
    OBJ_L3LDOOR = 74
    OBJ_L3RDOOR = 75
    OBJ_GOATSHRINE = 79
    OBJ_CAULDRON = 80
    OBJ_L5LDOOR = 105
    OBJ_L5RDOOR = 106


SHRINE_OBJECT_IDS: frozenset[int] = frozenset(
    {
        ObjectId.OBJ_SHRINEL,
        ObjectId.OBJ_SHRINER,
        ObjectId.OBJ_GOATSHRINE,
        ObjectId.OBJ_CAULDRON,
    }
)
DOOR_OBJECT_IDS: frozenset[int] = frozenset(
    {
        ObjectId.OBJ_L1LDOOR,
        ObjectId.OBJ_L1RDOOR,
        ObjectId.OBJ_L2LDOOR,
        ObjectId.OBJ_L2RDOOR,
        ObjectId.OBJ_L3LDOOR,
        ObjectId.OBJ_L3RDOOR,
        ObjectId.OBJ_L5LDOOR,
        ObjectId.OBJ_L5RDOOR,
    }
)


class ShrineType(IntEnum):
    """Verified shrine_type values from Source/objects.cpp."""

    MYSTERIOUS = 0
    HIDDEN = 1
    GLOOMY = 2
    WEIRD = 3
    MAGICAL = 4
    STONE = 5
    RELIGIOUS = 6
    ENCHANTED = 7
    THAUMATURGIC = 8
    FASCINATING = 9
    CRYPTIC = 10
    MAGICAL2 = 11
    ELDRITCH = 12
    EERIE = 13
    DIVINE = 14
    HOLY = 15
    SACRED = 16
    SPIRITUAL = 17
    SPOOKY = 18
    ABANDONED = 19
    CREEPY = 20
    QUIET = 21
    SECLUDED = 22
    ORNATE = 23
    GLIMMERING = 24
    TAINTED = 25
    OILY = 26
    GLOWING = 27
    MENDICANT = 28
    SPARKLING = 29
    TOWN = 30
    SHIMMERING = 31
    SOLAR = 32
    MURPHYS = 33


SHRINE_TYPE_NAMES: dict[int, str] = {s.value: s.name.title() for s in ShrineType}
# Shrines that reduce Max Mana / Max HP / permanently mutate stats negatively
RISKY_SHRINES: frozenset[int] = frozenset(
    {
        ShrineType.MYSTERIOUS,
        ShrineType.HIDDEN,
        ShrineType.FASCINATING,
        ShrineType.SACRED,
        ShrineType.ORNATE,
        ShrineType.TAINTED,
    }
)

# Monster name substrings associated with permanent stat mutation
BLACK_DEATH_SUBSTR = "black death"
DIABLO_BOSS_NAME = "diablo"
