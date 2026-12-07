"""Pre-death "Morgue Snapshot" capture and <15 KB serialization for DAIT post-mortems."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field

from dait.constants import (
    CURSED_EFFECT_TYPES,
    DIFFICULTY_NAMES,
    DUR_INDESTRUCTIBLE,
    HERO_CLASS_NAMES,
    INV_GRID_CELLS,
    INV_GRID_COLS,
    INV_GRID_ROWS,
    EquipSlot,
    ItemQuality,
    ItemType,
    SpellID,
    canonical_depth,
    raw_to_display_hp,
    to_signed_int32,
)
from dait.proto import game_pb2

MAX_DEATH_SNAPSHOT_BYTES = 15_360

_EQUIP_SLOT_NAMES: dict[int, str] = {
    EquipSlot.HEAD: "HEAD",
    EquipSlot.RIGHTRING: "RIGHTRING",
    EquipSlot.LEFTRING: "LEFTRING",
    EquipSlot.AMULET: "AMULET",
    EquipSlot.LEFTHAND: "LEFTHAND",
    EquipSlot.RIGHTHAND: "RIGHTHAND",
    EquipSlot.BODY: "BODY",
}

_QUALITY_NAMES: dict[int, str] = {
    ItemQuality.NORMAL: "NORMAL",
    ItemQuality.MAGIC: "MAGIC",
    ItemQuality.UNIQUE: "UNIQUE",
}

_AFFIX_INT_FIELDS: tuple[tuple[str, str], ...] = (
    ("pre_power", "_iPrePower"),
    ("suf_power", "_iSufPower"),
    ("flags", "_iFlags"),
    ("pl_dam", "_iPLDam"),
    ("pl_to_hit", "_iPLToHit"),
    ("pl_ac", "_iPLAC"),
    ("pl_str", "_iPLStr"),
    ("pl_mag", "_iPLMag"),
    ("pl_dex", "_iPLDex"),
    ("pl_vit", "_iPLVit"),
    ("pl_fr", "_iPLFR"),
    ("pl_lr", "_iPLLR"),
    ("pl_mr", "_iPLMR"),
    ("pl_mana", "_iPLMana"),
    ("pl_hp", "_iPLHP"),
    ("pl_dam_mod", "_iPLDamMod"),
    ("pl_get_hit", "_iPLGetHit"),
    ("pl_light", "_iPLLight"),
    ("spl_lvl_add", "_iSplLvlAdd"),
)

_CURSE_MOD_ATTRS: tuple[str, ...] = (
    "_iPLDam",
    "_iPLToHit",
    "_iPLAC",
    "_iPLStr",
    "_iPLMag",
    "_iPLDex",
    "_iPLVit",
    "_iPLFR",
    "_iPLLR",
    "_iPLMR",
    "_iPLMana",
    "_iPLHP",
    "_iPLDamMod",
    "_iPLGetHit",
    "_iPLLight",
)


def _spell_name(spell_id: int) -> str:
    try:
        return SpellID(spell_id).name
    except ValueError:
        return f"SPELL_{spell_id}"


def _item_type_name(itype: int) -> str:
    try:
        return ItemType(itype).name
    except ValueError:
        return f"TYPE_{itype}"


def _serialize_morgue_item(it: Any) -> dict[str, Any]:
    """Serialize a pre-sanitized ItemData message, preserving unidentified true affixes."""
    itype = to_signed_int32(int(it._itype))
    quality_val = to_signed_int32(int(it._iMagical))
    identified = bool(it._iIdentified)
    name = str(it._iName or "")
    iname = str(it._iIName or "")

    out: dict[str, Any] = {
        "id": int(it.ID),
        "name": name or _item_type_name(itype),
        "identified": identified,
        "quality": _QUALITY_NAMES.get(quality_val, str(quality_val)),
        "type": _item_type_name(itype),
    }
    if iname and iname != name:
        out["true_name"] = iname

    ac = to_signed_int32(int(it._iAC))
    min_dam = to_signed_int32(int(it._iMinDam))
    max_dam = to_signed_int32(int(it._iMaxDam))
    dur = to_signed_int32(int(it._iDurability))
    max_dur = to_signed_int32(int(it._iMaxDur))
    charges = to_signed_int32(int(it._iCharges))
    max_charges = to_signed_int32(int(it._iMaxCharges))
    val = to_signed_int32(int(it._iValue))
    spell_val = to_signed_int32(int(it._iSpell))

    if ac > 0:
        out["ac"] = ac
    if min_dam > 0 or max_dam > 0:
        out["min_dam"] = max(0, min_dam)
        out["max_dam"] = max(0, max_dam)
    if max_dur == DUR_INDESTRUCTIBLE or dur == DUR_INDESTRUCTIBLE:
        out["indestructible"] = True
        out["dur"] = DUR_INDESTRUCTIBLE
        out["max_dur"] = DUR_INDESTRUCTIBLE
    elif max_dur > 0:
        out["dur"] = max(0, dur)
        out["max_dur"] = max_dur
    if max_charges > 0:
        out["charges"] = max(0, charges)
        out["max_charges"] = max_charges
    if val > 0:
        out["value"] = val
    if spell_val > 0:
        out["spell"] = _spell_name(spell_val)

    # Extract true hidden/magical affixes directly from the pre-sanitized ItemData
    affixes: dict[str, Any] = {}
    for key, attr in _AFFIX_INT_FIELDS:
        raw_val = to_signed_int32(int(getattr(it, attr)))
        if raw_val not in (0, -1):
            affixes[key] = raw_val

    fmin = to_signed_int32(int(it._iFMinDam))
    fmax = to_signed_int32(int(it._iFMaxDam))
    if (fmin not in (0, -1)) or (fmax not in (0, -1)):
        affixes["fire_dam"] = [max(0, fmin), max(0, fmax)]

    lmin = to_signed_int32(int(it._iLMinDam))
    lmax = to_signed_int32(int(it._iLMaxDam))
    if (lmin not in (0, -1)) or (lmax not in (0, -1)):
        affixes["light_dam"] = [max(0, lmin), max(0, lmax)]

    pre_p = to_signed_int32(int(it._iPrePower))
    suf_p = to_signed_int32(int(it._iSufPower))
    signed_mods = [to_signed_int32(int(getattr(it, attr))) for attr in _CURSE_MOD_ATTRS]
    is_sentinel_unidentified = (not identified) and all(v == -1 for v in signed_mods)
    has_negative_mod = (not is_sentinel_unidentified) and any(
        v < 0 and v != -1 for v in signed_mods
    )
    has_explicit_minus_one_curse = identified and any(v < 0 for v in signed_mods)
    if (
        quality_val != ItemQuality.NORMAL
        and (
            pre_p in CURSED_EFFECT_TYPES
            or suf_p in CURSED_EFFECT_TYPES
            or has_negative_mod
            or has_explicit_minus_one_curse
        )
    ):
        affixes["cursed"] = True

    if affixes:
        out["true_affixes"] = affixes
    return out


class DeathSnapshot(BaseModel):
    run_id: str
    agent_id: str
    hero_class: str
    captured_tick: int
    death_tick: int
    depth: int
    difficulty: int
    difficulty_name: str
    currlevel: int
    level: int
    xp: int
    gold: int
    hp: int
    current_max_hp: int
    base_max_hp: int
    permanent_hp_lost: int = 0
    mana: int
    current_max_mana: int
    base_max_mana: int
    permanent_mana_lost: int = 0
    stats: dict[str, int] = Field(default_factory=dict)
    resistances: dict[str, int] = Field(default_factory=dict)
    spell_levels: dict[str, int] = Field(default_factory=dict)
    equipped: list[dict[str, Any]] = Field(default_factory=list)
    inventory: list[dict[str, Any]] = Field(default_factory=list)
    inventory_grid_occupied: int = 0
    inventory_grid: list[list[int]] | None = None
    belt: list[dict[str, Any]] = Field(default_factory=list)
    hold_item: dict[str, Any] | None = None


def build_death_snapshot(
    raw_frame: game_pb2.FrameUpdate,
    *,
    run_id: str,
    agent_id: str,
    captured_tick: int,
    death_tick: int,
    permanent_hp_lost: int = 0,
    permanent_mana_lost: int = 0,
) -> DeathSnapshot:
    """Capture pre-death gear, belt, 10x4 inventory, stats, resists, spells, and true affixes."""
    player = None
    for p in raw_frame.playerData:
        if p.pnum == raw_frame.player:
            player = p
            break
    if player is None and raw_frame.playerData:
        player = raw_frame.playerData[0]

    diff = int(raw_frame.gnDifficulty)
    lvl = int(raw_frame.currlevel)
    depth = 0 if raw_frame.setlevel else canonical_depth(diff, lvl)
    diff_name = DIFFICULTY_NAMES.get(diff, str(diff))

    if player is None:
        return DeathSnapshot(
            run_id=run_id,
            agent_id=agent_id,
            hero_class="Unknown",
            captured_tick=captured_tick,
            death_tick=death_tick,
            depth=depth,
            difficulty=diff,
            difficulty_name=diff_name,
            currlevel=lvl,
            level=1,
            xp=0,
            gold=0,
            hp=0,
            current_max_hp=0,
            base_max_hp=max(0, int(permanent_hp_lost)),
            permanent_hp_lost=max(0, int(permanent_hp_lost)),
            mana=0,
            current_max_mana=0,
            base_max_mana=max(0, int(permanent_mana_lost)),
            permanent_mana_lost=max(0, int(permanent_mana_lost)),
        )

    hero_class = HERO_CLASS_NAMES.get(int(player._pClass), f"Class({player._pClass})")
    items_by_id = {int(it.ID): it for it in raw_frame.itemData}

    hp = max(0, raw_to_display_hp(player._pHitPoints))
    curr_mhp = max(0, raw_to_display_hp(player._pMaxHP))
    perm_hp = max(0, int(permanent_hp_lost))
    base_mhp = curr_mhp + perm_hp

    mana = max(0, raw_to_display_hp(player._pMana))
    curr_mmp = max(0, raw_to_display_hp(player._pMaxMana))
    perm_mana = max(0, int(permanent_mana_lost))
    base_mmp = curr_mmp + perm_mana

    stats = {
        "str": to_signed_int32(int(player._pStrength)),
        "base_str": to_signed_int32(int(player._pBaseStr)),
        "mag": to_signed_int32(int(player._pMagic)),
        "base_mag": to_signed_int32(int(player._pBaseMag)),
        "dex": to_signed_int32(int(player._pDexterity)),
        "base_dex": to_signed_int32(int(player._pBaseDex)),
        "vit": to_signed_int32(int(player._pVitality)),
        "base_vit": to_signed_int32(int(player._pBaseVit)),
        "ac": to_signed_int32(int(player._pArmorClass)),
        "min_dam": to_signed_int32(int(player._pIMinDam)),
        "max_dam": to_signed_int32(int(player._pIMaxDam)),
    }
    resistances = {
        "magic": to_signed_int32(int(player._pMagResist)),
        "fire": to_signed_int32(int(player._pFireResist)),
        "lightning": to_signed_int32(int(player._pLightResist)),
    }

    spell_levels: dict[str, int] = {}
    for idx, slvl in enumerate(player._pSplLvl):
        s_val = to_signed_int32(int(slvl))
        if s_val > 0:
            spell_levels[_spell_name(idx)] = s_val

    equipped: list[dict[str, Any]] = []
    for slot_idx, iid in enumerate(player.InvBody):
        if int(iid) < 0:
            continue
        it = items_by_id.get(int(iid))
        entry = _serialize_morgue_item(it) if it is not None else {"id": int(iid), "name": f"Item#{iid}"}
        entry["slot"] = slot_idx
        entry["slot_name"] = _EQUIP_SLOT_NAMES.get(slot_idx, f"SLOT_{slot_idx}")
        equipped.append(entry)

    raw_grid = [to_signed_int32(int(c)) for c in list(player.InvGrid)[:INV_GRID_CELLS]]
    while len(raw_grid) < INV_GRID_CELLS:
        raw_grid.append(0)
    uses_neg_empty = any(c < 0 for c in raw_grid)
    if uses_neg_empty:
        occupied_cells = sum(1 for c in raw_grid if c >= 0)
        norm_grid = [c if c >= 0 else 0 for c in raw_grid]
    else:
        occupied_cells = sum(1 for c in raw_grid if c != 0)
        norm_grid = [abs(c) for c in raw_grid]
    grid_rows = [
        norm_grid[r * INV_GRID_COLS : (r + 1) * INV_GRID_COLS]
        for r in range(INV_GRID_ROWS)
    ]

    inventory: list[dict[str, Any]] = []
    for inv_idx, iid in enumerate(player.InvList):
        if int(iid) < 0:
            continue
        it = items_by_id.get(int(iid))
        entry = _serialize_morgue_item(it) if it is not None else {"id": int(iid), "name": f"Item#{iid}"}
        entry["inv_index"] = inv_idx
        if uses_neg_empty:
            cells = [ci for ci, val in enumerate(raw_grid) if val == int(iid)]
        else:
            cells = [ci for ci, val in enumerate(raw_grid) if abs(val) == (inv_idx + 1)]
        if cells:
            entry["cells"] = cells
        inventory.append(entry)

    belt: list[dict[str, Any]] = []
    for slot_idx, iid in enumerate(player.SpdList):
        if int(iid) < 0:
            continue
        it = items_by_id.get(int(iid))
        entry = _serialize_morgue_item(it) if it is not None else {"id": int(iid), "name": f"Item#{iid}"}
        entry["slot"] = slot_idx
        belt.append(entry)

    hold_item: dict[str, Any] | None = None
    if int(player.HoldItem) >= 0:
        it = items_by_id.get(int(player.HoldItem))
        hold_item = (
            _serialize_morgue_item(it)
            if it is not None
            else {"id": int(player.HoldItem), "name": f"Item#{player.HoldItem}"}
        )

    return DeathSnapshot(
        run_id=run_id,
        agent_id=agent_id,
        hero_class=hero_class,
        captured_tick=int(captured_tick),
        death_tick=int(death_tick),
        depth=depth,
        difficulty=diff,
        difficulty_name=diff_name,
        currlevel=lvl,
        level=int(player._pLevel),
        xp=int(player._pExperience),
        gold=max(0, to_signed_int32(int(player._pGold))),
        hp=hp,
        current_max_hp=curr_mhp,
        base_max_hp=base_mhp,
        permanent_hp_lost=perm_hp,
        mana=mana,
        current_max_mana=curr_mmp,
        base_max_mana=base_mmp,
        permanent_mana_lost=perm_mana,
        stats=stats,
        resistances=resistances,
        spell_levels=spell_levels,
        equipped=equipped,
        inventory=inventory,
        inventory_grid_occupied=occupied_cells,
        inventory_grid=grid_rows,
        belt=belt,
        hold_item=hold_item,
    )


def serialize_death_snapshot_json(
    snapshot: DeathSnapshot,
    max_bytes: int = MAX_DEATH_SNAPSHOT_BYTES,
) -> str:
    """Serialize `DeathSnapshot` strictly under `max_bytes` (15 KB default)."""
    data = snapshot.model_dump()
    pretty = json.dumps(data, indent=2)
    if len(pretty.encode("utf-8")) < max_bytes:
        return pretty

    compact = json.dumps(data, separators=(",", ":"))
    if len(compact.encode("utf-8")) < max_bytes:
        return compact

    # Drop matrix view while preserving per-item inventory + occupancy count
    trimmed = dict(data)
    trimmed.pop("inventory_grid", None)
    compact2 = json.dumps(trimmed, separators=(",", ":"))
    if len(compact2.encode("utf-8")) < max_bytes:
        return compact2

    # Strip per-item cell coordinates next
    inv_no_cells = []
    for item in trimmed.get("inventory", []):
        copy_it = dict(item)
        copy_it.pop("cells", None)
        inv_no_cells.append(copy_it)
    trimmed["inventory"] = inv_no_cells
    compact3 = json.dumps(trimmed, separators=(",", ":"))
    if len(compact3.encode("utf-8")) < max_bytes:
        return compact3

    def _dump_compact(payload: dict[str, Any]) -> str:
        return json.dumps(payload, separators=(",", ":"))

    def _iter_items(groups: tuple[str, ...], *, include_hold: bool = False):
        for group_key in groups:
            for item in trimmed.get(group_key, []):
                if isinstance(item, dict):
                    yield item
        if include_hold and isinstance(trimmed.get("hold_item"), dict):
            yield trimmed["hold_item"]

    # Tier 4: drop non-essential metadata (value/charges/spell) across inventory/belt/equipped/hold_item
    for item in _iter_items(("inventory", "belt", "equipped"), include_hold=True):
        item.pop("value", None)
        item.pop("charges", None)
        item.pop("max_charges", None)
        item.pop("spell", None)
        if isinstance(item.get("name"), str) and len(item["name"]) > 40:
            item["name"] = item["name"][:40]
        if isinstance(item.get("true_name"), str) and len(item["true_name"]) > 48:
            item["true_name"] = item["true_name"][:48]
    compact4 = _dump_compact(trimmed)
    if len(compact4.encode("utf-8")) < max_bytes:
        return compact4

    # Tier 5: strip raw internal affix IDs (pre_power/suf_power/flags) on non-equipped items
    for item in _iter_items(("inventory", "belt"), include_hold=True):
        ta = item.get("true_affixes")
        if isinstance(ta, dict):
            for raw_key in ("pre_power", "suf_power", "flags"):
                ta.pop(raw_key, None)
            if not ta:
                item.pop("true_affixes", None)
    compact5 = _dump_compact(trimmed)
    if len(compact5.encode("utf-8")) < max_bytes:
        return compact5

    # Tier 6: cap inventory and belt true_affixes to at most 3 stat keys plus cursed
    for item in _iter_items(("inventory", "belt")):
        ta = item.get("true_affixes")
        if isinstance(ta, dict):
            stat_keys = [k for k in ta.keys() if k != "cursed"][:3]
            kept_ta = {k: ta[k] for k in stat_keys}
            if "cursed" in ta:
                kept_ta["cursed"] = ta["cursed"]
            if kept_ta:
                item["true_affixes"] = kept_ta
            else:
                item.pop("true_affixes", None)
    compact6 = _dump_compact(trimmed)
    if len(compact6.encode("utf-8")) < max_bytes:
        return compact6

    # Tier 7: drop secondary display keys on inventory and belt while keeping identity, dur, slot, and affixes
    for item in _iter_items(("inventory", "belt")):
        for sec_key in ("type", "quality", "id", "ac", "min_dam", "max_dam"):
            item.pop(sec_key, None)
    compact7 = _dump_compact(trimmed)
    if len(compact7.encode("utf-8")) < max_bytes:
        return compact7

    # Tier 8 (hard fallback): collapse true_affixes on inventory, then belt, then hold_item
    for group_items in (
        list(_iter_items(("inventory",))),
        list(_iter_items(("belt",))),
        list(_iter_items((), include_hold=True)),
    ):
        for item in group_items:
            ta = item.get("true_affixes")
            if isinstance(ta, dict):
                if ta.get("cursed"):
                    item["true_affixes"] = {"cursed": True}
                else:
                    item.pop("true_affixes", None)
        compact8 = _dump_compact(trimmed)
        if len(compact8.encode("utf-8")) < max_bytes:
            return compact8

    return _dump_compact(trimmed)
