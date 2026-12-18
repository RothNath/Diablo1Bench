"""Authentic DevilutionX & DAPI constants verified against NiteKat/devilutionX PR #7983."""

from __future__ import annotations

from enum import Enum, IntEnum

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

# Anti-stall watchdog, run time caps, and town window caps (P1 defaults — Track B Expert)
DEFAULT_STALL_MAX_SECONDS = 300.0        # 5 minutes without XP, new tiles, or floor change
DEFAULT_STALL_MAX_TICKS = 6000           # 6,000 game ticks without XP, new tiles, or floor change
DEFAULT_MAX_RUN_WALL_SECONDS = 10800.0   # 3-hour total wall-clock cap (configurable 2-4 hours)
DEFAULT_MAX_THINK_TIME_SECONDS = 1200.0  # 20-minute cumulative socket wait think-time bank
DEFAULT_THINK_TIME_PER_FLOOR_SECONDS = 0.0  # Flat think-time bank for Track B Expert
DEFAULT_MAX_TOWN_WINDOW_TICKS = 6000     # Town window tick cap (Rules #2 / #5)

# Track A (Direct LLM Play) chess-clock think-time & stall defaults (still enforces all 11 Ironman rules)
LLM_DEFAULT_STALL_MAX_SECONDS = 300.0              # 5 minutes without XP, new tiles, or floor change
LLM_DEFAULT_MAX_RUN_WALL_SECONDS = 43200.0         # 12-hour outer wall-clock safety cap
LLM_DEFAULT_MAX_THINK_TIME_SECONDS = 1200.0        # 20-minute starting think-time bank (L1)
LLM_DEFAULT_THINK_TIME_PER_FLOOR_SECONDS = 600.0   # +10 minutes earned per new floor descended (L2..L48)


class CompetitionTrack(str, Enum):
    """Distinct DAIT leaderboard & execution pathways.

    - ``llm`` (Track A): Autonomous LLM plays directly from Rule #8 sanitized
      observations via primitive commands, with zero tactical/strategic heuristics.
    - ``expert`` (Track B): Programmatic expert-system, RL, or hybrid bot driving
      the raw TCP Protobuf DAPI stream tick-by-tick.
    """

    LLM = "llm"
    EXPERT = "expert"


def normalize_track(track: str | CompetitionTrack | None) -> str:
    """Validate and normalize a track string to `'llm'` or `'expert'`."""
    if track is None:
        return CompetitionTrack.EXPERT.value
    if isinstance(track, CompetitionTrack):
        return track.value
    val = str(track).strip().lower()
    if val in {"llm", "track_a", "track-a", "direct", "direct_llm", "direct-llm"}:
        return CompetitionTrack.LLM.value
    if val in {"expert", "track_b", "track-b", "bot", "expert_system", "expert-system"}:
        return CompetitionTrack.EXPERT.value
    raise ValueError(f"Unknown competition track {track!r}; expected 'llm' or 'expert'")

# Live /dev/shm rolling ffmpeg death-clip capture defaults
DEFAULT_VIDEO_WIDTH = 640
DEFAULT_VIDEO_HEIGHT = 480
DEFAULT_VIDEO_FPS = 20
DEFAULT_RING_SEGMENT_SECONDS = 10
DEFAULT_RING_SEGMENT_WRAP = 5
DEFAULT_DEATH_CLIP_PRE_SECONDS = 30.0
DEFAULT_DEATH_CLIP_POST_SECONDS = 3.0
DEFAULT_DEATH_CLIP_MAX_BYTES = 2_000_000
DEFAULT_SHM_RING_ROOT = "/dev/shm/dait_clips"

# Authoritative DAIT Engine specification
EXPECTED_ENGINE_NAME = "DevilutionX"
SIMULATOR_ENGINE_NAME = "DAIT-Simulator"
EXPECTED_PROTOCOL_SPEC = "DAPI-Protobuf-v1"


def is_official_devilutionx_engine(engine_name: str | None) -> bool:
    """Return True only when engine_name identifies a real DevilutionX build (never a simulator)."""
    if not engine_name:
        return False
    lower = engine_name.strip().lower()
    if "simulator" in lower or lower == SIMULATOR_ENGINE_NAME.lower():
        return False
    return "devilutionx" in lower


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

# Authentic Diablo 1 / DevilutionX level & experience progression (ExpLvlsTbl)
MAX_PLAYER_LEVEL = 50
EXP_LEVEL_THRESHOLDS: tuple[int, ...] = (
    0,
    2_000,
    4_620,
    8_040,
    12_489,
    18_258,
    25_712,
    35_309,
    47_622,
    63_364,
    83_419,
    108_879,
    141_086,
    181_683,
    231_075,
    313_656,
    424_067,
    571_190,
    766_569,
    1_025_154,
    1_366_227,
    1_814_568,
    2_401_895,
    3_168_651,
    4_166_200,
    5_459_523,
    7_130_496,
    9_281_874,
    12_042_092,
    15_571_031,
    20_066_900,
    25_774_405,
    32_994_399,
    42_095_202,
    53_525_811,
    67_831_218,
    85_670_061,
    107_834_823,
    135_274_799,
    169_122_009,
    210_720_231,
    261_657_253,
    323_800_420,
    399_335_440,
    490_808_349,
    601_170_414,
    733_825_617,
    892_680_222,
    1_082_908_612,
    1_310_707_109,
    1_583_495_809,
)
MAX_EXPERIENCE = EXP_LEVEL_THRESHOLDS[MAX_PLAYER_LEVEL]

# Multiplayer difficulty entry gates (DevilutionX / Diablo 1: clvl 20 Nightmare, clvl 30 Hell)
DIFFICULTY_MIN_LEVEL: dict[int, int] = {
    Difficulty.NORMAL: 1,
    Difficulty.NIGHTMARE: 20,
    Difficulty.HELL: 30,
}

DIFFICULTY_MIN_XP: dict[int, int] = {
    Difficulty.NORMAL: EXP_LEVEL_THRESHOLDS[0],
    Difficulty.NIGHTMARE: EXP_LEVEL_THRESHOLDS[19],  # 1,025,154 XP (clvl 20)
    Difficulty.HELL: EXP_LEVEL_THRESHOLDS[29],       # 15,571,031 XP (clvl 30)
}

# Authentic Diablo 1 / DevilutionX base attribute caps (MaxStats)
CLASS_MAX_BASE_STATS: dict[int, dict[str, int]] = {
    HeroClass.WARRIOR: {"str": 250, "mag": 50, "dex": 60, "vit": 100},
    HeroClass.ROGUE: {"str": 55, "mag": 70, "dex": 250, "vit": 80},
    HeroClass.SORCERER: {"str": 45, "mag": 250, "dex": 85, "vit": 80},
    HeroClass.MONK: {"str": 150, "mag": 80, "dex": 150, "vit": 80},
    HeroClass.BARD: {"str": 120, "mag": 120, "dex": 120, "vit": 100},
    HeroClass.BARBARIAN: {"str": 255, "mag": 0, "dex": 55, "vit": 150},
}


def min_xp_for_level(level: int) -> int:
    """Return the minimum Diablo 1 cumulative XP required for `level` (1..50)."""
    if level < 1 or level > MAX_PLAYER_LEVEL:
        raise ValueError(f"Diablo 1 character level must be 1..{MAX_PLAYER_LEVEL}, got {level}")
    return EXP_LEVEL_THRESHOLDS[level - 1]


def level_for_experience(xp: int) -> int:
    """Return the authentic Diablo 1 character level (1..50) corresponding to `xp`."""
    if xp <= 0:
        return 1
    for lvl in range(MAX_PLAYER_LEVEL, 0, -1):
        if xp >= EXP_LEVEL_THRESHOLDS[lvl - 1]:
            return lvl
    return 1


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


class CursorId(IntEnum):
    """Verified cursor_id values from DevilutionX Source/cursor.h."""

    CURSOR_NONE = 0
    CURSOR_HAND = 1
    CURSOR_IDENTIFY = 2
    CURSOR_REPAIR = 3
    CURSOR_RECHARGE = 4
    CURSOR_DISARM = 5
    CURSOR_OIL = 6
    CURSOR_TELEKINESIS = 7
    CURSOR_RESURRECT = 8
    CURSOR_TELEPORT = 9
    CURSOR_HEALOTHER = 10
    CURSOR_HOURGLASS = 11
    CURSOR_FIRSTITEM = 12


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
ELIXIR_MISC_IDS: frozenset[int] = frozenset(
    {
        ItemMiscId.IMISC_ELIXSTR,
        ItemMiscId.IMISC_ELIXMAG,
        ItemMiscId.IMISC_ELIXDEX,
        ItemMiscId.IMISC_ELIXVIT,
    }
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
    OBJ_LEVER = 3
    OBJ_CHEST1 = 5
    OBJ_CHEST2 = 6
    OBJ_CHEST3 = 7
    OBJ_CRUX1 = 20
    OBJ_CRUX2 = 21
    OBJ_CRUX3 = 22
    OBJ_BOOK2L = 25
    OBJ_BOOK2R = 41
    OBJ_L2LDOOR = 42
    OBJ_L2RDOOR = 43
    OBJ_SARC = 48
    OBJ_BOOKLVR = 52
    OBJ_BOOKSHELF = 55
    OBJ_WEAPRACK = 56
    OBJ_BARREL = 57
    OBJ_BARRELEX = 58
    OBJ_SHRINEL = 59
    OBJ_SHRINER = 60
    OBJ_SKELBOOK = 61
    OBJ_BOOKCASEL = 62
    OBJ_BOOKCASER = 63
    OBJ_BOOKSTAND = 64
    OBJ_BOOKCANDLE = 65
    OBJ_BLOODFTN = 66
    OBJ_TCHEST1 = 68
    OBJ_TCHEST2 = 69
    OBJ_TCHEST3 = 70
    OBJ_L3LDOOR = 74
    OBJ_L3RDOOR = 75
    OBJ_PURIFYINGFTN = 76
    OBJ_ARMORSTAND = 77
    OBJ_ARMORSTANDN = 78
    OBJ_GOATSHRINE = 79
    OBJ_CAULDRON = 80
    OBJ_MURKYFTN = 81
    OBJ_TEARFTN = 82
    OBJ_SWITCHSKL = 82
    OBJ_STORYBOOK = 86
    OBJ_STEELTOME = 88
    OBJ_WEAPONRACK = 92
    OBJ_WEAPONRACKN = 93
    OBJ_BOOKSHELFR = 98
    OBJ_POD = 99
    OBJ_PODEX = 100
    OBJ_URN = 101
    OBJ_URNEX = 102
    OBJ_L5BOOKS = 103
    OBJ_L5LDOOR = 105
    OBJ_L5RDOOR = 106
    OBJ_L5SARC = 108


SHRINE_OBJECT_IDS: frozenset[int] = frozenset(
    {
        ObjectId.OBJ_SHRINEL,
        ObjectId.OBJ_SHRINER,
        ObjectId.OBJ_GOATSHRINE,
        ObjectId.OBJ_CAULDRON,
    }
)
FOUNTAIN_OBJECT_IDS: frozenset[int] = frozenset(
    {
        ObjectId.OBJ_BLOODFTN,
        ObjectId.OBJ_PURIFYINGFTN,
    }
)
BOOK_OBJECT_IDS: frozenset[int] = frozenset(
    {
        ObjectId.OBJ_BOOK2L,
        ObjectId.OBJ_BOOK2R,
        ObjectId.OBJ_BOOKSHELF,
        ObjectId.OBJ_SKELBOOK,
        ObjectId.OBJ_BOOKCASEL,
        ObjectId.OBJ_BOOKCASER,
        ObjectId.OBJ_BOOKSTAND,
        ObjectId.OBJ_BOOKCANDLE,
        ObjectId.OBJ_STORYBOOK,
        ObjectId.OBJ_STEELTOME,
        ObjectId.OBJ_BOOKSHELFR,
        ObjectId.OBJ_L5BOOKS,
    }
)
TRAPPABLE_CONTAINER_OBJECT_IDS: frozenset[int] = frozenset(
    {
        ObjectId.OBJ_TCHEST1,
        ObjectId.OBJ_TCHEST2,
        ObjectId.OBJ_TCHEST3,
    }
)
LOOT_CONTAINER_OBJECT_IDS: frozenset[int] = frozenset(
    {
        ObjectId.OBJ_CHEST1,
        ObjectId.OBJ_CHEST2,
        ObjectId.OBJ_CHEST3,
        ObjectId.OBJ_SARC,
        ObjectId.OBJ_BARREL,
        ObjectId.OBJ_POD,
        ObjectId.OBJ_URN,
        ObjectId.OBJ_ARMORSTAND,
        ObjectId.OBJ_WEAPONRACK,
        ObjectId.OBJ_WEAPRACK,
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
LEVER_OBJECT_IDS: frozenset[int] = frozenset(
    {
        ObjectId.OBJ_LEVER,
        ObjectId.OBJ_SWITCHSKL,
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
