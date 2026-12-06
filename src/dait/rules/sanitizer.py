"""Rule #8 (No Maphacks) Fog-of-War & Engine Leak Sanitizer.

Upstream DevilutionX DAPI PR #7983 (`Source/dapi/Server.cpp`) has three real
information leaks that violate strict Ironman partial observability:
1. Quest triggers (`TriggerType.WM_DIABSETLVL == 1029`) are emitted globally for
   the whole floor regardless of `isOnScreen(x, y)`.
2. Off-screen ground items (`emptyFillItemInfo`) still populate `itemData` with
   `_ix`, `_iy`, `_itype`, and `IDidx`.
3. `stashItems`, `stashGold`, and `StoreOption.ACCESSSTORAGE` (`12`) expose
   shared DevilutionX stash state prohibited under Ironman Rules #2 and #7.

`sanitize_frame()` deep-copies the raw authoritative `FrameUpdate` (preserving the
raw message for telemetry) and returns a strictly Fog-of-War-compliant copy to
the competing agent.
"""

from __future__ import annotations

from dait.constants import ItemQuality, ItemType, StoreOption
from dait.proto import game_pb2
from dait.protocol.adapter import is_tile_on_screen
from dait.rules.models import SanitizationReport

# Hidden magical/cursed fields stripped whenever `_iIdentified == 0`
_UNIDENTIFIED_ZERO_FIELDS: tuple[str, ...] = (
    "_iFlags",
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
    "_iSplLvlAdd",
    "_iFMinDam",
    "_iFMaxDam",
    "_iLMinDam",
    "_iLMaxDam",
)
# Prefix/suffix effect IDs use -1 (IPL_INVALID) so 0 (IPL_TOHIT) cannot collide
_UNIDENTIFIED_POWER_FIELDS: tuple[str, ...] = ("_iPrePower", "_iSufPower")
# Magical/unique items only reveal base item damage/AC/durability/charges once identified
_UNIDENTIFIED_MAGIC_MASK_FIELDS: tuple[str, ...] = (
    "_iMinDam",
    "_iMaxDam",
    "_iAC",
    "_iDurability",
    "_iMaxDur",
    "_iCharges",
    "_iMaxCharges",
)


def _sanitize_unidentified_item(it, *, is_store_item: bool) -> bool:
    """Strip hidden magical/cursed metadata from an unidentified `ItemData`.

    Returns True if any non-sentinel metadata leak was present and scrubbed.
    """
    if it._iIdentified:
        return False

    leaked = False
    if it._iIName:
        it._iIName = ""
        leaked = True

    for fname in _UNIDENTIFIED_POWER_FIELDS:
        val = int(getattr(it, fname))
        if val not in (0, -1):
            leaked = True
        setattr(it, fname, -1)

    for fname in _UNIDENTIFIED_ZERO_FIELDS:
        val = int(getattr(it, fname))
        if val not in (0, -1):
            leaked = True
        setattr(it, fname, 0)

    if int(it._iMagical) != ItemQuality.NORMAL:
        for fname in _UNIDENTIFIED_MAGIC_MASK_FIELDS:
            if int(getattr(it, fname)) > 0:
                leaked = True
                setattr(it, fname, -1)
        if not is_store_item and int(it._itype) != ItemType.GOLD:
            if int(it._iValue) > 0:
                leaked = True
                it._iValue = -1
        if int(it._itype) != ItemType.MISC:
            if int(it._iSpell) > 0:
                leaked = True
                it._iSpell = 0

    return leaked


def sanitize_frame(raw_frame: game_pb2.FrameUpdate) -> tuple[game_pb2.FrameUpdate, SanitizationReport]:
    """Return `(sanitized_frame, report)` with all off-screen, stash, and unidentified leaks removed."""
    sanitized = game_pb2.FrameUpdate()
    sanitized.CopyFrom(raw_frame)
    report = SanitizationReport()

    # 1. Strip DevilutionX shared stash state (forbidden in Ironman)
    if len(sanitized.stashItems) > 0:
        report.stripped_stash_items = len(sanitized.stashItems)
        del sanitized.stashItems[:]
    if sanitized.stashGold != 0:
        report.cleared_stash_gold = True
        sanitized.stashGold = 0

    kept_options = [opt for opt in sanitized.storeOption if opt != StoreOption.ACCESSSTORAGE]
    if len(kept_options) != len(sanitized.storeOption):
        report.stripped_store_options = len(sanitized.storeOption) - len(kept_options)
        del sanitized.storeOption[:]
        sanitized.storeOption.extend(kept_options)

    # Locate local player for visibility geometry and remote-player masking
    local_player = None
    for p in sanitized.playerData:
        if p.pnum == sanitized.player:
            local_player = p
        else:
            mask_u32 = 0xFFFFFFFF
            # Verify remote players do not leak hidden attributes/inventories
            leaked = (
                p._pStrength != mask_u32
                or p._pMagic != mask_u32
                or p._pDexterity != mask_u32
                or p._pVitality != mask_u32
                or p._pGold != mask_u32
                or p._pExperience != mask_u32
                or any(slot != -1 for slot in p.InvBody)
                or any(slot != -1 for slot in p.InvList)
                or any(slot != -1 for slot in p.SpdList)
                or p.HoldItem != -1
            )
            if leaked:
                report.masked_remote_players += 1
                p._pStrength = mask_u32
                p._pBaseStr = mask_u32
                p._pMagic = mask_u32
                p._pBaseMag = mask_u32
                p._pDexterity = mask_u32
                p._pBaseDex = mask_u32
                p._pVitality = mask_u32
                p._pBaseVit = mask_u32
                p._pStatPts = mask_u32
                p._pDamageMod = mask_u32
                p._pMana = -1
                p._pMaxMana = mask_u32
                p._pExperience = mask_u32
                p._pArmorClass = mask_u32
                p._pMagResist = mask_u32
                p._pFireResist = mask_u32
                p._pLightResist = mask_u32
                p._pGold = mask_u32
                p._pIAC = mask_u32
                p._pIMinDam = mask_u32
                p._pIMaxDam = mask_u32
                p._pIBonusDam = mask_u32
                p._pIBonusToHit = mask_u32
                p._pIBonusAC = mask_u32
                p._pIBonusDamMod = mask_u32
                p._pISplLvlAdd = -1
                p.HoldItem = -1
                for idx in range(len(p.InvBody)):
                    p.InvBody[idx] = -1
                for idx in range(len(p.InvList)):
                    p.InvList[idx] = -1
                for idx in range(len(p.InvGrid)):
                    p.InvGrid[idx] = -1
                for idx in range(len(p.SpdList)):
                    p.SpdList[idx] = -1

    if local_player is None:
        return sanitized, report

    px = local_player._px
    py = local_player._py
    char_open = bool(sanitized.chrflag) ^ bool(sanitized.invflag)

    # 2. Strip off-screen triggers (specifically catches Server.cpp quest trigger 1029 leak)
    if sanitized.triggerData:
        kept_triggers = [t for t in sanitized.triggerData if is_tile_on_screen(px, py, t.x, t.y, char_panel_open=char_open)]
        if len(kept_triggers) != len(sanitized.triggerData):
            report.stripped_triggers = len(sanitized.triggerData) - len(kept_triggers)
            del sanitized.triggerData[:]
            sanitized.triggerData.extend(kept_triggers)

    # 3. Strip off-screen monsters, objects, missiles, portals
    if sanitized.monsterData:
        kept_monsters = [m for m in sanitized.monsterData if is_tile_on_screen(px, py, m.x, m.y, char_panel_open=char_open)]
        if len(kept_monsters) != len(sanitized.monsterData):
            report.stripped_monsters = len(sanitized.monsterData) - len(kept_monsters)
            del sanitized.monsterData[:]
            sanitized.monsterData.extend(kept_monsters)

    if sanitized.objectData:
        kept_objects = [o for o in sanitized.objectData if is_tile_on_screen(px, py, o.x, o.y, char_panel_open=char_open)]
        if len(kept_objects) != len(sanitized.objectData):
            report.stripped_objects = len(sanitized.objectData) - len(kept_objects)
            del sanitized.objectData[:]
            sanitized.objectData.extend(kept_objects)

    if sanitized.missileData:
        kept_missiles = [ms for ms in sanitized.missileData if is_tile_on_screen(px, py, ms.x, ms.y, char_panel_open=char_open)]
        if len(kept_missiles) != len(sanitized.missileData):
            report.stripped_missiles = len(sanitized.missileData) - len(kept_missiles)
            del sanitized.missileData[:]
            sanitized.missileData.extend(kept_missiles)

    if sanitized.portalData:
        kept_portals = [pt for pt in sanitized.portalData if is_tile_on_screen(px, py, pt.x, pt.y, char_panel_open=char_open)]
        if len(kept_portals) != len(sanitized.portalData):
            report.stripped_portals = len(sanitized.portalData) - len(kept_portals)
            del sanitized.portalData[:]
            sanitized.portalData.extend(kept_portals)

    # 4. Strip off-screen ground items & unreferenced itemData (emptyFillItemInfo leak)
    items_by_id = {it.ID: it for it in sanitized.itemData}
    visible_ground_ids: list[int] = []
    if sanitized.groundItemID:
        for gid in sanitized.groundItemID:
            it = items_by_id.get(gid)
            if it is not None and is_tile_on_screen(px, py, it._ix, it._iy, char_panel_open=char_open):
                visible_ground_ids.append(gid)
            else:
                report.stripped_ground_items += 1
        if report.stripped_ground_items > 0:
            del sanitized.groundItemID[:]
            sanitized.groundItemID.extend(visible_ground_ids)

    allowed_item_ids: set[int] = set(visible_ground_ids)
    allowed_item_ids.update(sanitized.storeItems)
    for slot_val in local_player.InvBody:
        if slot_val >= 0:
            allowed_item_ids.add(slot_val)
    for slot_val in local_player.InvList:
        if slot_val >= 0:
            allowed_item_ids.add(slot_val)
    for slot_val in local_player.SpdList:
        if slot_val >= 0:
            allowed_item_ids.add(slot_val)
    if local_player.HoldItem >= 0:
        allowed_item_ids.add(local_player.HoldItem)

    kept_items = [it for it in sanitized.itemData if it.ID in allowed_item_ids]
    if len(kept_items) != len(sanitized.itemData):
        report.stripped_item_data = len(sanitized.itemData) - len(kept_items)
        del sanitized.itemData[:]
        sanitized.itemData.extend(kept_items)

    # 5. Strip hidden magical/cursed metadata from all kept unidentified items (`_iIdentified == 0`)
    store_item_ids = set(sanitized.storeItems)
    for it in sanitized.itemData:
        if _sanitize_unidentified_item(it, is_store_item=(it.ID in store_item_ids)):
            report.masked_unidentified_items += 1

    return sanitized, report
