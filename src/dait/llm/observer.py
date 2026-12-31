"""Pure, zero-heuristic observation renderer for Track A (Direct LLM Play).

Operates strictly on Rule #8-sanitized `FrameUpdate` messages delivered by
`IronmanEvaluatorProxy` (works identically for both `dait sim-server` and live
DevilutionX + DAPI).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from dait.constants import (
    DUR_INDESTRUCTIBLE,
    HERO_CLASS_NAMES,
    ItemMiscId,
    ItemQuality,
    ItemType,
    MonsterMode,
    ObjectId,
    PlayerMode,
    TriggerType,
    canonical_depth,
    raw_to_display_hp,
)
from dait.proto import game_pb2

SLOT_NAMES: tuple[str, ...] = (
    "HEAD",
    "RING_R",
    "RING_L",
    "AMULET",
    "HAND_L",
    "HAND_R",
    "BODY",
)

DOOR_IDS: frozenset[int] = frozenset(
    {
        ObjectId.OBJ_L1LDOOR,
        ObjectId.OBJ_L1RDOOR,
        ObjectId.OBJ_L2LDOOR,
        ObjectId.OBJ_L2RDOOR,
        ObjectId.OBJ_L3LDOOR,
        ObjectId.OBJ_L3RDOOR,
    }
)
CHEST_IDS: frozenset[int] = frozenset(
    {
        ObjectId.OBJ_CHEST1,
        ObjectId.OBJ_CHEST2,
        ObjectId.OBJ_CHEST3,
        ObjectId.OBJ_TCHEST1,
        ObjectId.OBJ_TCHEST2,
        ObjectId.OBJ_TCHEST3,
    }
)
SHRINE_IDS: frozenset[int] = frozenset({ObjectId.OBJ_SHRINEL, ObjectId.OBJ_SHRINER})


@dataclass
class DirectPlayMemory:
    """Client-side memory of tiles already revealed by sanitized frames (zero FoW leakage)."""

    explored: dict[tuple[int, int, int], dict[tuple[int, int], int]] = field(default_factory=dict)

    def update(self, frame: game_pb2.FrameUpdate) -> None:
        key = (int(frame.gnDifficulty), int(frame.currlevel), 1 if frame.setlevel else 0)
        grid = self.explored.setdefault(key, {})
        for td in frame.dPiece:
            grid[(int(td.x), int(td.y))] = 0 if bool(td.solid) else 1

    def get_floor_grid(self, frame: game_pb2.FrameUpdate) -> dict[tuple[int, int], int]:
        key = (int(frame.gnDifficulty), int(frame.currlevel), 1 if frame.setlevel else 0)
        return self.explored.get(key, {})


def get_local_player(frame: game_pb2.FrameUpdate) -> game_pb2.PlayerData | None:
    for p in frame.playerData:
        if p.pnum == frame.player:
            return p
    return frame.playerData[0] if frame.playerData else None


def fmt_item(it: Any) -> str:
    name = it._iIName if it._iIdentified and it._iIName else (it._iName or f"Item#{it.ID}")
    tags: list[str] = []
    if it._iMagical == ItemQuality.MAGIC:
        tags.append("MAGIC")
    elif it._iMagical == ItemQuality.UNIQUE:
        tags.append("UNIQUE")
    if not it._iIdentified and it._iMagical > 0:
        tags.append("UNID")
    if it._itype == ItemType.GOLD:
        tags.append(f"{it._iValue}g")
    if it._iMaxDam > 0:
        tags.append(f"dmg={it._iMinDam}-{it._iMaxDam}")
    if it._iAC > 0:
        tags.append(f"AC={it._iAC}")
    if it._itype not in {ItemType.MISC, ItemType.GOLD, ItemType.RING, ItemType.AMULET}:
        if it._iMaxDur == DUR_INDESTRUCTIBLE:
            tags.append("dur=IND")
        elif it._iMaxDur > 0:
            tags.append(f"dur={it._iDurability}/{it._iMaxDur}")
    if it._iMaxCharges > 0:
        tags.append(f"chg={it._iCharges}/{it._iMaxCharges}")
    if it._iMiscId == ItemMiscId.IMISC_STAFF and it._iSpell > 0:
        tags.append(f"spl={it._iSpell}")
    tag_s = f" ({','.join(tags)})" if tags else ""
    return f"[{it.ID}] {name}{tag_s}"


def _item_to_dict(it: Any) -> dict[str, Any]:
    return {
        "id": int(it.ID),
        "name": it._iIName if it._iIdentified and it._iIName else (it._iName or f"Item#{it.ID}"),
        "type": int(it._itype),
        "misc_id": int(it._iMiscId),
        "magical": int(it._iMagical),
        "identified": bool(it._iIdentified),
        "x": int(it._ix),
        "y": int(it._iy),
        "min_dam": int(it._iMinDam),
        "max_dam": int(it._iMaxDam),
        "ac": int(it._iAC),
        "durability": int(it._iDurability),
        "max_dur": int(it._iMaxDur),
        "charges": int(it._iCharges),
        "max_charges": int(it._iMaxCharges),
        "gold_value": int(it._iValue),
        "spell": int(it._iSpell),
    }


def _build_ascii_map(
    frame: game_pb2.FrameUpdate,
    memory: DirectPlayMemory,
    *,
    radius: int = 11,
) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    p = get_local_player(frame)
    if p is None:
        return [], [], [], [], []
    px, py = int(p._px), int(p._py)
    grid = memory.get_floor_grid(frame)

    mobs_by_pos: dict[tuple[int, int], str] = {}
    mob_entries: list[dict[str, Any]] = []
    live_mobs = sorted(
        [m for m in frame.monsterData if m.mode != MonsterMode.DEATH],
        key=lambda m: (max(abs(int(m.x) - px), abs(int(m.y) - py)), int(m.index)),
    )
    for idx_i, m in enumerate(live_mobs):
        label = chr(ord("A") + idx_i) if idx_i < 26 else "M"
        mx, my = int(m.x), int(m.y)
        dist = max(abs(mx - px), abs(my - py))
        mobs_by_pos.setdefault((mx, my), label)
        mob_entries.append(
            {
                "label": label,
                "index": int(m.index),
                "name": str(m.name or f"Monster#{m.type}"),
                "type": int(m.type),
                "unique": bool(m.unique),
                "mode": int(m.mode),
                "x": mx,
                "y": my,
                "distance": dist,
            }
        )

    objs_by_pos: dict[tuple[int, int], str] = {}
    obj_entries: list[dict[str, Any]] = []
    for o in sorted(frame.objectData, key=lambda o: max(abs(int(o.x) - px), abs(int(o.y) - py))):
        ox, oy = int(o.x), int(o.y)
        dist = max(abs(ox - px), abs(oy - py))
        oid = int(o.type)
        if oid in DOOR_IDS:
            # In DevilutionX, closed doors report doorState==0 with solid=False and
            # selectable=True; in the simulator closed doors have doorState==0 and
            # solid=True. Open doors have doorState!=0.
            is_closed = (int(o.doorState) == 0) and (bool(o.selectable) or bool(o.solid))
            ch = "+" if is_closed else "/"
            desc = "ClosedDoor" if is_closed else "Door"
            objs_by_pos[(ox, oy)] = ch
            if is_closed or o.selectable:
                obj_entries.append(
                    {
                        "index": int(o.index),
                        "kind": desc,
                        "type": oid,
                        "x": ox,
                        "y": oy,
                        "distance": dist,
                        "solid": is_closed,
                        "door_state": int(o.doorState),
                    }
                )
        elif oid in CHEST_IDS and o.selectable:
            objs_by_pos[(ox, oy)] = "C"
            obj_entries.append(
                {"index": int(o.index), "kind": "Chest", "type": oid, "x": ox, "y": oy, "distance": dist, "solid": bool(o.solid)}
            )
        elif oid in SHRINE_IDS and o.selectable:
            objs_by_pos[(ox, oy)] = "S"
            obj_entries.append(
                {
                    "index": int(o.index),
                    "kind": "Shrine",
                    "type": oid,
                    "shrine_type": int(o.shrineType),
                    "x": ox,
                    "y": oy,
                    "distance": dist,
                    "solid": bool(o.solid),
                }
            )
        elif o.selectable:
            objs_by_pos[(ox, oy)] = "O"
            obj_entries.append(
                {
                    "index": int(o.index),
                    "kind": f"Obj({oid})",
                    "type": oid,
                    "shrine_type": int(o.shrineType),
                    "x": ox,
                    "y": oy,
                    "distance": dist,
                    "solid": bool(o.solid),
                }
            )

    trigs_by_pos: dict[tuple[int, int], str] = {}
    trig_entries: list[dict[str, Any]] = []
    for t in frame.triggerData:
        tx, ty = int(t.x), int(t.y)
        dist = max(abs(tx - px), abs(ty - py))
        if t.type == TriggerType.WM_DIABNEXTLVL:
            trigs_by_pos[(tx, ty)] = ">"
            kind = "DOWN_STAIRS"
        elif t.type in (TriggerType.WM_DIABPREVLVL, TriggerType.WM_DIABTOWNWARP):
            trigs_by_pos[(tx, ty)] = "<"
            kind = "UP_STAIRS"
        elif t.type == TriggerType.WM_DIABRTNLVL:
            trigs_by_pos[(tx, ty)] = "^"
            kind = "PORTAL"
        else:
            trigs_by_pos[(tx, ty)] = "T"
            kind = f"TRIGGER({int(t.type)})"
        trig_entries.append({"kind": kind, "type": int(t.type), "x": tx, "y": ty, "distance": dist})

    items_by_id = {int(it.ID): it for it in frame.itemData}
    owned_ids = set(p.InvBody) | set(p.InvList) | set(p.SpdList)
    if int(p.HoldItem) >= 0:
        owned_ids.add(int(p.HoldItem))

    gitems_by_pos: dict[tuple[int, int], str] = {}
    gitem_entries: list[dict[str, Any]] = []
    for it in frame.itemData:
        iid = int(it.ID)
        if iid in owned_ids or it._ix <= 0 or it._iy <= 0:
            continue
        ix, iy = int(it._ix), int(it._iy)
        dist = max(abs(ix - px), abs(iy - py))
        ch = "$" if it._itype == ItemType.GOLD else ("*" if it._iMagical > 0 else "!")
        gitems_by_pos.setdefault((ix, iy), ch)
        d = _item_to_dict(it)
        d["distance"] = dist
        d["label"] = fmt_item(it)
        gitem_entries.append(d)
    gitem_entries.sort(key=lambda d: (d["distance"], d["id"]))

    x0, x1 = max(0, px - radius), min(111, px + radius)
    y0, y1 = max(0, py - radius), min(111, py + radius)
    lines: list[str] = []
    lines.append(f"Map centered on @=({px},{py}) [x={x0}..{x1}, y={y0}..{y1}]:")
    lines.append("    " + "".join(str(x % 10) for x in range(x0, x1 + 1)))
    for y in range(y0, y1 + 1):
        row_chars: list[str] = []
        for x in range(x0, x1 + 1):
            if (x, y) == (px, py):
                row_chars.append("@")
            elif (x, y) in mobs_by_pos:
                row_chars.append(mobs_by_pos[(x, y)])
            elif (x, y) in trigs_by_pos:
                row_chars.append(trigs_by_pos[(x, y)])
            elif (x, y) in objs_by_pos:
                row_chars.append(objs_by_pos[(x, y)])
            elif (x, y) in gitems_by_pos:
                row_chars.append(gitems_by_pos[(x, y)])
            elif (x, y) in grid:
                row_chars.append("." if grid[(x, y)] == 1 else "#")
            else:
                row_chars.append(" ")
        lines.append(f"{y:3d} " + "".join(row_chars))

    return lines, mob_entries, obj_entries, trig_entries, gitem_entries


def _fmt_duration(seconds: float) -> str:
    total = int(max(0.0, seconds))
    if total >= 3600:
        return f"{total // 3600}h{(total % 3600) // 60:02d}m"
    if total >= 60:
        return f"{total // 60}m{total % 60:02d}s"
    return f"{total}s"


def _fmt_increment(seconds: float) -> str:
    total = int(max(0.0, seconds))
    if total >= 3600 and total % 3600 == 0:
        return f"{total // 3600}h"
    if total >= 60 and total % 60 == 0:
        return f"{total // 60}m"
    return _fmt_duration(seconds)


def format_clock_line(clock: dict[str, Any] | None) -> str | None:
    """Format a compact one-line summary of proxy clock budgets for Track A."""
    if not clock:
        return None
    parts: list[str] = []
    if clock.get("think_remaining_s") is not None and clock.get("think_budget_s") is not None:
        think_s = (
            f"think={_fmt_duration(clock['think_remaining_s'])}"
            f"/{_fmt_duration(clock['think_budget_s'])}"
        )
        per_flr = float(clock.get("think_per_floor_s") or 0.0)
        if per_flr > 0:
            think_s += f" (+{_fmt_increment(per_flr)}/floor)"
        parts.append(think_s)
    if clock.get("wall_remaining_s") is not None and clock.get("wall_budget_s") is not None:
        parts.append(
            f"wall={_fmt_duration(clock['wall_remaining_s'])}"
            f"/{_fmt_duration(clock['wall_budget_s'])}"
        )
    stall_bits: list[str] = []
    if clock.get("stall_wall_remaining_s") is not None:
        stall_bits.append(_fmt_duration(clock["stall_wall_remaining_s"]))
    if clock.get("stall_ticks_remaining") is not None:
        stall_bits.append(f"{int(clock['stall_ticks_remaining'])}t")
    if stall_bits:
        parts.append("stall=" + "|".join(stall_bits))
    if clock.get("in_town_window") and clock.get("town_ticks_remaining") is not None:
        if clock.get("town_ticks_budget") is not None:
            parts.append(f"town={int(clock['town_ticks_remaining'])}/{int(clock['town_ticks_budget'])}t")
        else:
            parts.append(f"town={int(clock['town_ticks_remaining'])}t")
    return ("Clock: " + " | ".join(parts)) if parts else None


def build_observation_dict(
    frame: game_pb2.FrameUpdate,
    memory: DirectPlayMemory,
    *,
    turn: int = 0,
    ticks: int = 0,
    events: list[str] | None = None,
    radius: int = 11,
    clock: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a structured JSON-serializable observation from a sanitized frame."""
    memory.update(frame)
    p = get_local_player(frame)
    if p is None:
        err: dict[str, Any] = {
            "turn": turn,
            "ticks": ticks,
            "alive": False,
            "events": list(events or []),
            "error": "No playerData",
        }
        if clock is not None:
            err["clock"] = dict(clock)
        return err

    items_by_id = {int(it.ID): it for it in frame.itemData}
    hp = raw_to_display_hp(p._pHitPoints)
    max_hp = raw_to_display_hp(p._pMaxHP)
    mp = raw_to_display_hp(p._pMana)
    max_mp = raw_to_display_hp(p._pMaxMana)
    depth = 0 if frame.setlevel else canonical_depth(int(frame.gnDifficulty), int(frame.currlevel))
    cls_name = HERO_CLASS_NAMES.get(int(p._pClass), f"Class{int(p._pClass)}")
    dead = int(p._pmode) == PlayerMode.PM_DEATH or hp <= 0

    map_lines, mob_entries, obj_entries, trig_entries, gitem_entries = _build_ascii_map(
        frame, memory, radius=radius
    )

    equipped: dict[str, dict[str, Any] | None] = {}
    for i, iid in enumerate(p.InvBody):
        slot_name = SLOT_NAMES[i] if i < len(SLOT_NAMES) else f"SLOT_{i}"
        equipped[slot_name] = _item_to_dict(items_by_id[int(iid)]) if int(iid) in items_by_id else None

    belt: list[dict[str, Any]] = []
    for i, iid in enumerate(p.SpdList):
        if int(iid) >= 0 and int(iid) in items_by_id:
            d = _item_to_dict(items_by_id[int(iid)])
            d["slot"] = i
            belt.append(d)

    pack: list[dict[str, Any]] = []
    for iid in p.InvList:
        if int(iid) >= 0 and int(iid) in items_by_id:
            pack.append(_item_to_dict(items_by_id[int(iid)]))

    grid_used = sum(1 for v in p.InvGrid if int(v) > 0)

    obs: dict[str, Any] = {
        "turn": turn,
        "ticks": ticks,
        "alive": not dead,
        "hero": {
            "class": cls_name,
            "class_id": int(p._pClass),
            "difficulty": int(frame.gnDifficulty),
            "currlevel": int(frame.currlevel),
            "depth": depth,
            "clvl": int(p._pLevel),
            "xp": int(p._pExperience),
            "hp": hp,
            "max_hp": max_hp,
            "mp": mp,
            "max_mp": max_mp,
            "ac": int(p._pArmorClass) + int(p._pIAC),
            "str": int(p._pStrength),
            "mag": int(p._pMagic),
            "dex": int(p._pDexterity),
            "vit": int(p._pVitality),
            "stat_pts": int(p._pStatPts),
            "gold": int(p._pGold),
            "x": int(p._px),
            "y": int(p._py),
            "pmode": int(p._pmode),
            "inv_open": bool(frame.invflag),
            "cursor": int(frame.cursor),
            "hold_item": int(p.HoldItem),
            "store_open": bool(frame.stextflag),
        },
        "events": list(events or []),
        "ascii_map": "\n".join(map_lines),
        "monsters": mob_entries,
        "objects": obj_entries[:12],
        "triggers": trig_entries,
        "ground_items": gitem_entries[:12],
        "equipped": equipped,
        "belt": belt,
        "pack": pack,
        "pack_cells_used": grid_used,
        "pack_cells_total": 40,
    }
    if clock is not None:
        obs["clock"] = dict(clock)
    return obs


def render_observation_text(
    frame: game_pb2.FrameUpdate,
    memory: DirectPlayMemory,
    *,
    turn: int = 0,
    ticks: int = 0,
    events: list[str] | None = None,
    radius: int = 11,
    clock: dict[str, Any] | None = None,
) -> str:
    """Render a compact, human/LLM-readable text observation from a sanitized frame."""
    obs = build_observation_dict(
        frame, memory, turn=turn, ticks=ticks, events=events, radius=radius, clock=clock
    )
    if "error" in obs:
        return f"=== TURN {turn} | TICKS {ticks} | ERROR: {obs['error']} ==="

    h = obs["hero"]
    items_by_id = {int(it.ID): it for it in frame.itemData}
    p = get_local_player(frame)
    out: list[str] = []
    out.append(
        f"=== TURN {turn} | TICKS {ticks} | {h['class'].upper()} L{h['currlevel']} (diff={h['difficulty']}, depth={h['depth']}/48) | "
        f"clvl={h['clvl']} XP={h['xp']} | HP={h['hp']}/{h['max_hp']} MP={h['mp']}/{h['max_mp']} AC={h['ac']} | "
        f"STR={h['str']} MAG={h['mag']} DEX={h['dex']} VIT={h['vit']} statPts={h['stat_pts']} Gold={h['gold']} ==="
    )
    clock_line = format_clock_line(clock)
    if clock_line:
        out.append(clock_line)
    if not obs["alive"]:
        out.append("!!! PLAYER IS DEAD (PM_DEATH) !!!")
    if obs["events"]:
        out.append("Events: " + " | ".join(obs["events"]))
    if obs["ascii_map"]:
        out.append(obs["ascii_map"])

    if obs["monsters"]:
        out.append("Visible Monsters:")
        for m in obs["monsters"]:
            utag = "*UNIQUE* " if m["unique"] else ""
            out.append(
                f"  {m['label']} [idx={m['index']}] {utag}{m['name']} mode={m['mode']} pos=({m['x']},{m['y']}) d={m['distance']}"
            )
    else:
        out.append("Visible Monsters: NONE")

    if obs["triggers"]:
        out.append(
            "Triggers: "
            + " ; ".join(f"{t['kind']} pos=({t['x']},{t['y']}) d={t['distance']}" for t in obs["triggers"])
        )
    if obs["objects"]:
        out.append(
            "Objects: "
            + " ; ".join(
                f"[obj={o['index']}] {o['kind']} pos=({o['x']},{o['y']}) d={o['distance']}"
                for o in obs["objects"][:8]
            )
        )
    if obs["ground_items"]:
        out.append("Ground Items:")
        for gi in obs["ground_items"][:10]:
            out.append(f"  {gi['label']} pos=({gi['x']},{gi['y']}) d={gi['distance']}")

    if p is not None:
        eq_parts = []
        for i, iid in enumerate(p.InvBody):
            sname = SLOT_NAMES[i] if i < len(SLOT_NAMES) else f"SLOT_{i}"
            if int(iid) >= 0 and int(iid) in items_by_id:
                eq_parts.append(f"{sname}={fmt_item(items_by_id[int(iid)])}")
            else:
                eq_parts.append(f"{sname}=EMPTY")
        out.append("Equipped: " + " | ".join(eq_parts))

        belt_parts = [
            f"b{i}:{fmt_item(items_by_id[int(iid)])}"
            for i, iid in enumerate(p.SpdList)
            if int(iid) >= 0 and int(iid) in items_by_id
        ]
        out.append("Belt: " + (", ".join(belt_parts) if belt_parts else "EMPTY"))

        inv_parts = [
            fmt_item(items_by_id[int(iid)])
            for iid in p.InvList
            if int(iid) >= 0 and int(iid) in items_by_id
        ]
        out.append(
            f"Pack ({len(inv_parts)} items, {obs['pack_cells_used']}/{obs['pack_cells_total']} cells): "
            + (", ".join(inv_parts) if inv_parts else "EMPTY")
        )

    return "\n".join(out)
