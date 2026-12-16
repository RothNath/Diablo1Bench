"""Pre-indexed Jarulf's Guide (Ch. 5) monster classifications, AI archetypes, resistances, and Unique mods.

All classification happens once at monster spawn so per-tick combat and AI loops
use O(1) integer comparisons/bitmasks instead of repeated string scans.
"""

from __future__ import annotations

from dataclasses import dataclass
import random


class Race:
    UNDEAD = 1
    DEMON = 2
    ANIMAL = 3


class AIKind:
    MELEE = 0
    FALLEN = 1       # MAI_Fallen: scatters briefly when a nearby packmate dies
    SCAVENGER = 2    # MAI_Scav: flees at low HP to eat a nearby corpse and heal
    SKEL_BOW = 3     # MAI_SkelBow: slow-moving Skeleton/Corpse/Burning Dead/Horror Archer
    GOAT_BOW = 4     # MAI_GoatBow: faster Clan/Goat Archer
    SHAMAN = 5       # Fallen Shaman: casts Firebolt & raises fallen packmates
    ACID = 6         # MAI_Acid: Acid Beast / Poison Spitter / Lava Maw (leaves puddles)
    GARGOYLE = 7     # MAI_Garg: stone form (high DR + regen) until approached/attacked
    HORNED = 8       # MAI_Horned: linear charge attack in Caves
    SUCCUBUS = 9     # MAI_Succ: Blood Star kiting caster
    MAGE = 10        # MAI_Mage: Advocate / Cabalist / Lazarus (blinks away when closed on)
    BUTCHER = 11     # Fast melee quest boss
    LEORIC = 12      # Skeleton King (raises skeletons)
    DIABLO = 13      # Lord of Terror


class UniqueMod:
    NONE = 0
    EXTRA_FAST = 1 << 0
    EXTRA_STRONG = 1 << 1
    FIRE_ENCHANTED = 1 << 2
    LIGHT_ENCHANTED = 1 << 3
    MAGIC_RESISTANT = 1 << 4
    STONE_SKIN = 1 << 5


@dataclass(frozen=True, slots=True)
class MonsterProfile:
    race: int
    ai_kind: int
    fire_res: int          # 0 = none, 50 = resist, 100 = immune
    light_res: int         # 0 = none, 50 = resist, 100 = immune
    magic_res: int         # 0 = none, 50 = resist, 100 = immune
    ac_bonus: int          # additive AC modifier relative to mlvl baseline
    to_hit_bonus: int      # additive To-Hit modifier relative to mlvl baseline
    is_spell_caster: bool
    is_splash_spell: bool
    is_acid: bool
    immune_stone_curse: bool
    starts_stone: bool = False


def classify_monster(
    name: str,
    *,
    is_ranged: bool = False,
    is_shaman: bool = False,
    unique: bool = False,
) -> MonsterProfile:
    """Classify a monster once at spawn into O(1) integer flags & Jarulf resistances."""
    n = name.lower()

    # 1. Race (Jarulf Ch. 5: blunt +50% vs Undead, edged +50% vs Animal, Holy Bolt Undead-only)
    if any(
        k in n
        for k in (
            "skeleton",
            "corpse",
            "zombie",
            "ghoul",
            "rotting",
            "black death",
            "burning dead",
            "horror",
            "leoric",
            "knight",
            "doom guard",
            "steel lord",
            "blood knight",
        )
    ):
        race = Race.UNDEAD
    elif any(
        k in n
        for k in (
            "scavenger",
            "plague eater",
            "shadow beast",
            "bone gasher",
            "acid",
            "spitter",
            "pit beast",
            "lava maw",
            "clan",
            "goat",
            "viper",
            "storm",
            "horned",
            "mud runner",
            "frost charger",
            "obsidian lord",
        )
    ):
        race = Race.ANIMAL
    else:
        race = Race.DEMON

    # 2. AI archetype
    starts_stone = False
    if "diablo" in n:
        ai_kind = AIKind.DIABLO
    elif "leoric" in n:
        ai_kind = AIKind.LEORIC
    elif "butcher" in n:
        ai_kind = AIKind.BUTCHER
    elif is_shaman or "shaman" in n:
        ai_kind = AIKind.SHAMAN
    elif any(k in n for k in ("advocate", "cabalist", "magistrate", "counsellor", "counselor", "lazarus")):
        ai_kind = AIKind.MAGE
    elif any(k in n for k in ("succub", "witch", "hell spawn", "soul burner", "blackjade", "red vex")):
        ai_kind = AIKind.SUCCUBUS
    elif any(k in n for k in ("acid", "spitter", "pit beast", "lava maw")):
        ai_kind = AIKind.ACID
    elif any(k in n for k in ("gargoyle", "winged fiend", "blood claw", "gore stone")):
        ai_kind = AIKind.GARGOYLE
        starts_stone = not unique
    elif any(k in n for k in ("horned", "mud runner", "frost charger", "obsidian lord")):
        ai_kind = AIKind.HORNED
    elif is_ranged and any(k in n for k in ("skeleton archer", "corpse bow", "burning dead archer", "horror archer")):
        ai_kind = AIKind.SKEL_BOW
    elif is_ranged and any(k in n for k in ("clan archer", "goat archer")):
        ai_kind = AIKind.GOAT_BOW
    elif any(k in n for k in ("scavenger", "plague eater", "shadow beast", "bone gasher")):
        ai_kind = AIKind.SCAVENGER
    elif "fallen" in n or "carver" in n or "devil kin" in n or "dark one" in n:
        ai_kind = AIKind.FALLEN
    else:
        ai_kind = AIKind.MELEE

    # 3. Elemental resistances / immunities (Jarulf Ch. 5: 0=none, 50=resist, 100=immune)
    fire_res = 0
    light_res = 0
    magic_res = 0

    if any(
        k in n
        for k in (
            "burning dead",
            "magma demon",
            "lava lord",
            "lava maw",
            "balrog",
            "hell spawn",
            "obsidian lord",
            "soul burner",
            "advocate",
            "lazarus",
            "diablo",
        )
    ):
        fire_res = 100 if any(k in n for k in ("balrog", "lava lord", "magma demon", "advocate", "diablo")) else 50
    elif "fire clan" in n:
        fire_res = 50

    if any(k in n for k in ("lightning demon", "storm rider", "storm lord", "viper", "horror", "lazarus", "diablo")):
        light_res = 100 if any(k in n for k in ("lightning demon", "storm rider", "storm lord")) else 50
    elif "night clan" in n or "black knight" in n or "blood knight" in n:
        light_res = 50

    if any(k in n for k in ("advocate", "cabalist", "magistrate", "counsellor", "counselor", "leoric", "lazarus", "diablo")):
        magic_res = 100 if any(k in n for k in ("advocate", "lazarus")) else 50
    elif any(k in n for k in ("succub", "witch", "soul burner", "gargoyle", "obsidian lord")):
        magic_res = 50

    # 4. AC / To-Hit tier adjustments
    ac_bonus = 0
    to_hit_bonus = 0
    if "diablo" in n:
        ac_bonus, to_hit_bonus = 30, 35
    elif "lazarus" in n:
        ac_bonus, to_hit_bonus = 20, 22
    elif "leoric" in n:
        ac_bonus, to_hit_bonus = 10, 14
    elif "butcher" in n:
        ac_bonus, to_hit_bonus = 8, 12
    elif any(k in n for k in ("black knight", "blood knight", "advocate", "snow witch", "hell spawn")):
        ac_bonus, to_hit_bonus = 14, 16
    elif any(k in n for k in ("balrog", "storm rider", "storm lord", "obsidian lord")):
        ac_bonus, to_hit_bonus = 10, 12
    elif any(k in n for k in ("lava maw", "viper", "horned", "gargoyle")):
        ac_bonus, to_hit_bonus = 6, 8

    is_spell_caster = ai_kind in {AIKind.SHAMAN, AIKind.ACID, AIKind.SUCCUBUS, AIKind.MAGE, AIKind.DIABLO} or any(
        k in n for k in ("viper", "lightning demon", "storm rider")
    )
    is_splash_spell = ai_kind in {AIKind.MAGE, AIKind.DIABLO}
    is_acid = ai_kind == AIKind.ACID
    immune_stone_curse = ai_kind == AIKind.DIABLO or "lazarus" in n

    return MonsterProfile(
        race=race,
        ai_kind=ai_kind,
        fire_res=fire_res,
        light_res=light_res,
        magic_res=magic_res,
        ac_bonus=ac_bonus,
        to_hit_bonus=to_hit_bonus,
        is_spell_caster=is_spell_caster,
        is_splash_spell=is_splash_spell,
        is_acid=is_acid,
        immune_stone_curse=immune_stone_curse,
        starts_stone=starts_stone,
    )


def roll_unique_mods(rng: random.Random, name: str) -> int:
    """Assign 1-2 authentic Unique boss affixes to non-quest Uniques."""
    n = name.lower()
    if any(k in n for k in ("butcher", "leoric", "lazarus", "diablo")):
        return UniqueMod.NONE
    pool = (
        UniqueMod.EXTRA_FAST,
        UniqueMod.EXTRA_STRONG,
        UniqueMod.FIRE_ENCHANTED,
        UniqueMod.LIGHT_ENCHANTED,
        UniqueMod.MAGIC_RESISTANT,
        UniqueMod.STONE_SKIN,
    )
    count = 2 if rng.random() < 0.35 else 1
    mods = 0
    for m in rng.sample(pool, count):
        mods |= m
    return mods
