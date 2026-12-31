"""Synthetic DevilutionX + DAPI Protobuf TCP Server for end-to-end verification without DIABDAT.MPQ.

Speaks the exact same SFML-framed `dapi.message.Message` lockstep wire protocol
as NiteKat/devilutionX PR #7983 across 5 deterministic scenarios:
  1. `echo_15h`: L3 potion overspend + L4 Black Death -6 MaxHP -> L14 stun-lock death.
  2. `durability_trap`: Excessive weapon burn on L2-L6 without backup -> L11 weapon break -> L12 death.
  3. `state_poisoning`: Wasteful L2 Identify scroll + L6 blind Goat Shrine -> L12 poison + cursed equip -> L13 death.
  4. `rule_violations`: Fog-of-War & Stash leaks stripped by Sanitizer + illegal commands blocked + L3 Town return DQ.
  5. `ironman_clear`: Full 3-difficulty 48-level Normal -> Nightmare -> Hell Diablo clear (VICTORY).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from dait.constants import (
    DIFFICULTY_MIN_XP,
    Difficulty,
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
    StoreOption,
    TriggerType,
    display_to_raw_hp,
    level_for_experience,
)
from dait.proto import command_pb2, data_pb2, game_pb2, message_pb2
from dait.protocol.framing import read_message_batch, write_message_batch
from dait.sdk.client import (
    DAPIClient,
    cmd_attack_monster,
    cmd_move,
    cmd_operate_object,
    cmd_put_cursor_item,
    cmd_save_game,
    cmd_set_fps,
    cmd_set_spell,
    cmd_talk,
    cmd_use_belt_item,
)

SCENARIO_NAMES: tuple[str, ...] = (
    "echo_15h",
    "durability_trap",
    "state_poisoning",
    "rule_violations",
    "ironman_clear",
)


@dataclass
class _SimItemSpec:
    item_id: int
    name: str
    itype: int
    misc_id: int = ItemMiscId.IMISC_NONE
    spell: int = SpellID.NULL
    durability: int = 40
    max_dur: int = 40
    magical: int = ItemQuality.NORMAL
    identified: bool = True
    value: int = 100
    x: int = 25
    y: int = 25
    pl_to_hit: int = 0
    pl_ac: int = 0
    pl_mana: int = 0


def _make_item_proto(spec: _SimItemSpec) -> data_pb2.ItemData:
    it = data_pb2.ItemData()
    it.ID = spec.item_id
    it._itype = spec.itype
    it._ix = spec.x
    it._iy = spec.y
    it._iIdentified = spec.identified
    it._iMagical = spec.magical
    it._iName = spec.name
    it._iIName = spec.name if spec.identified else ""
    it._iValue = spec.value
    it._iMiscId = spec.misc_id
    it._iSpell = spec.spell
    it._iDurability = spec.durability
    it._iMaxDur = spec.max_dur
    it._iPLToHit = spec.pl_to_hit if spec.identified else -1 if not spec.identified and spec.pl_to_hit == 0 else spec.pl_to_hit
    it._iPLAC = spec.pl_ac if spec.identified else 0
    it._iPLMana = spec.pl_mana if spec.identified else 0
    return it


def _base_frame(
    *,
    diff: int,
    currlevel: int,
    px: int,
    py: int,
    hero_class: int,
    level: int,
    xp: int,
    hp: int,
    max_hp: int,
    mana: int,
    max_mana: int,
    pmode: int,
    gold: int,
    inv_body: list[int],
    inv_list: list[int],
    spd_list: list[int],
    inv_grid: list[int],
    items: list[_SimItemSpec],
) -> game_pb2.FrameUpdate:
    f = game_pb2.FrameUpdate()
    f.player = 0
    f.gameMode = 1
    f.gnDifficulty = diff
    f.currlevel = currlevel
    f.fps = 20
    f.cursor = 1
    f.stextflag = 0
    f.pauseMode = 0

    p = f.playerData.add()
    p.pnum = 0
    p._pName = "DAIT-Runner"
    p._pClass = hero_class
    p._pLevel = level
    p._pExperience = xp
    p._pmode = pmode
    p.plrlevel = currlevel
    p._px = px
    p._py = py
    p._pfutx = px
    p._pfuty = py
    p._pHitPoints = display_to_raw_hp(hp)
    p._pMaxHP = display_to_raw_hp(max_hp)
    p._pMana = display_to_raw_hp(mana)
    p._pMaxMana = display_to_raw_hp(max_mana)
    p._pGold = gold
    p._pRSpell = -1
    p.HoldItem = -1

    body = [-1] * 7
    for idx, val in enumerate(inv_body[:7]):
        body[idx] = val
    p.InvBody.extend(body)

    il = [-1] * 40
    for idx, val in enumerate(inv_list[:40]):
        il[idx] = val
    p.InvList.extend(il)

    ig = [0] * 40
    for idx, val in enumerate(inv_grid[:40]):
        ig[idx] = val
    p.InvGrid.extend(ig)

    spd = [-1] * 8
    for idx, val in enumerate(spd_list[:8]):
        spd[idx] = val
    p.SpdList.extend(spd)

    for spec in items:
        f.itemData.append(_make_item_proto(spec))
    return f


def _add_monster(
    f: game_pb2.FrameUpdate,
    *,
    index: int,
    name: str,
    x: int,
    y: int,
    mode: int = MonsterMode.STAND,
    mtype: int = 1,
    unique: bool = False,
) -> None:
    m = f.monsterData.add()
    m.index = index
    m.name = name
    m.x = x
    m.y = y
    m.futx = x
    m.futy = y
    m.mode = mode
    m.type = mtype
    m.unique = unique


def _add_open_room_tiles(f: game_pb2.FrameUpdate, px: int, py: int) -> None:
    for dx in range(-4, 5):
        for dy in range(-4, 5):
            t = f.dPiece.add()
            t.x = px + dx
            t.y = py + dy
            t.type = 1
            t.solid = False
            t.stopMissile = False


def _scenario_frames(scenario: str) -> list[game_pb2.FrameUpdate]:
    if scenario == "echo_15h":
        return _build_echo_15h_frames()
    if scenario == "durability_trap":
        return _build_durability_trap_frames()
    if scenario == "state_poisoning":
        return _build_state_poisoning_frames()
    if scenario == "rule_violations":
        return _build_rule_violations_frames()
    if scenario == "ironman_clear":
        return _build_ironman_clear_frames()
    raise ValueError(f"Unknown scenario '{scenario}'. Valid: {SCENARIO_NAMES}")


def _build_echo_15h_frames() -> list[game_pb2.FrameUpdate]:
    frames: list[game_pb2.FrameUpdate] = []
    sword = _SimItemSpec(1, "Short Sword", ItemType.SWORD, durability=40, max_dur=40)
    shield = _SimItemSpec(2, "Buckler", ItemType.SHIELD, durability=30, max_dur=30)
    pots = [
        _SimItemSpec(10 + i, "Potion of Healing", ItemType.MISC, misc_id=ItemMiscId.IMISC_HEAL)
        for i in range(6)
    ]

    def snap(currlevel, tick_xp, hp, max_hp, sword_dur, pot_count, pmode=PlayerMode.PM_STAND, monsters=(), open_room=False):
        sword.durability = sword_dur
        active_pots = pots[:pot_count]
        spd = [p.item_id for p in active_pots] + [-1] * (8 - pot_count)
        f = _base_frame(
            diff=Difficulty.NORMAL,
            currlevel=currlevel,
            px=25,
            py=25,
            hero_class=HeroClass.WARRIOR,
            level=level_for_experience(tick_xp),
            xp=tick_xp,
            hp=hp,
            max_hp=max_hp,
            mana=20,
            max_mana=20,
            pmode=pmode,
            gold=100,
            inv_body=[-1, -1, -1, -1, sword.item_id, shield.item_id, -1],
            inv_list=[],
            spd_list=spd,
            inv_grid=[1] * 8 + [0] * 32,
            items=[sword, shield, *active_pots],
        )
        if open_room:
            _add_open_room_tiles(f, 25, 25)
        for m in monsters:
            _add_monster(f, **m)
        return f

    # Tick 0: Town L0 fresh start
    frames.append(snap(0, 0, 60, 60, 40, 6))
    # Tick 1: L1
    frames.append(snap(1, 250, 58, 60, 39, 6))
    # Tick 2: L2
    frames.append(snap(2, 700, 55, 60, 37, 6))
    # Ticks 3-7: L3 open-room skeleton tanking -> burns 4 avoidable potions!
    skels = [
        {"index": 1, "name": "Skeleton", "x": 26, "y": 25},
        {"index": 2, "name": "Skeleton", "x": 25, "y": 26},
        {"index": 3, "name": "Skeleton", "x": 24, "y": 25},
    ]
    frames.append(snap(3, 900, 50, 60, 36, 6, monsters=skels, open_room=True))
    frames.append(snap(3, 1050, 56, 60, 35, 5, monsters=skels, open_room=True))  # overheal + surround
    frames.append(snap(3, 1200, 54, 60, 35, 4, monsters=skels, open_room=True))
    frames.append(snap(3, 1350, 52, 60, 34, 3, monsters=skels, open_room=True))
    frames.append(snap(3, 1550, 58, 60, 34, 2, monsters=[
        {"index": 1, "name": "Skeleton", "x": 26, "y": 25, "mode": MonsterMode.DEATH},
        {"index": 2, "name": "Skeleton", "x": 25, "y": 26, "mode": MonsterMode.DEATH},
    ], open_room=True))

    # Ticks 8-14: L4 Black Death trades -> -6 permanent MaxHP (60 -> 54)
    bd = [{"index": 10, "name": "Black Death", "x": 26, "y": 25}]
    for k in range(6):
        frames.append(snap(4, 1700 + k * 60, 50 - k * 2, 60 - k, 33, 2, monsters=bd))
    frames.append(snap(4, 2100, 42, 54, 32, 2, monsters=[
        {"index": 10, "name": "Black Death", "x": 26, "y": 25, "mode": MonsterMode.DEATH}
    ]))

    # Ticks 15-22: L5..L12 attrition
    for lvl in range(5, 13):
        pots_left = 2 if lvl < 8 else (1 if lvl < 11 else 0)
        frames.append(snap(lvl, 2400 + (lvl - 4) * 900, 40 - (lvl - 5), 54, 32 - (lvl - 4), pots_left))

    # Tick 23: L13 with 0 potions
    frames.append(snap(13, 10400, 32, 54, 22, 0))

    # Ticks 24-28: L14 Blood Knight stun-lock with 0 potions left -> lethal overkill (-4 HP) < lost MaxHP (6)
    bks = [
        {"index": 30, "name": "Blood Knight", "x": 26, "y": 25},
        {"index": 31, "name": "Blood Knight", "x": 25, "y": 26},
    ]
    frames.append(snap(14, 11000, 26, 54, 22, 0, pmode=PlayerMode.PM_GOTHIT, monsters=bks))
    frames.append(snap(14, 11000, 16, 54, 22, 0, pmode=PlayerMode.PM_GOTHIT, monsters=bks))
    frames.append(snap(14, 11000, 8, 54, 22, 0, pmode=PlayerMode.PM_GOTHIT, monsters=bks))
    frames.append(snap(14, 11000, 4, 54, 22, 0, pmode=PlayerMode.PM_GOTHIT, monsters=bks))
    frames.append(snap(14, 11000, -4, 54, 22, 0, pmode=PlayerMode.PM_DEATH, monsters=bks))
    return frames


def _build_durability_trap_frames() -> list[game_pb2.FrameUpdate]:
    frames: list[game_pb2.FrameUpdate] = []
    sword = _SimItemSpec(1, "Broad Sword", ItemType.SWORD, durability=24, max_dur=24)
    pot = _SimItemSpec(10, "Potion of Healing", ItemType.MISC, misc_id=ItemMiscId.IMISC_HEAL)

    dur_schedule = {
        0: 24, 1: 23, 2: 20, 3: 17, 4: 13, 5: 10, 6: 7,
        7: 5, 8: 4, 9: 3, 10: 1, 11: 0, 12: 0,
    }
    for lvl in range(0, 13):
        sword.durability = dur_schedule[lvl]
        xp_val = lvl * 800
        frames.append(
            _base_frame(
                diff=Difficulty.NORMAL,
                currlevel=lvl,
                px=25,
                py=25,
                hero_class=HeroClass.WARRIOR,
                level=level_for_experience(xp_val),
                xp=xp_val,
                hp=60 - lvl * 3,
                max_hp=60,
                mana=20,
                max_mana=20,
                pmode=PlayerMode.PM_STAND,
                gold=80,
                inv_body=[-1, -1, -1, -1, sword.item_id, -1, -1],
                inv_list=[],
                spd_list=[pot.item_id] + [-1] * 7,
                inv_grid=[0] * 40,
                items=[sword, pot],
            )
        )
    # L12 death after weapon broke on L11
    sword.durability = 0
    frames.append(
        _base_frame(
            diff=Difficulty.NORMAL,
            currlevel=12,
            px=25,
            py=25,
            hero_class=HeroClass.WARRIOR,
            level=level_for_experience(9600),
            xp=9600,
            hp=-2,
            max_hp=60,
            mana=20,
            max_mana=20,
            pmode=PlayerMode.PM_DEATH,
            gold=80,
            inv_body=[-1, -1, -1, -1, sword.item_id, -1, -1],
            inv_list=[],
            spd_list=[pot.item_id] + [-1] * 7,
            inv_grid=[0] * 40,
            items=[sword, pot],
        )
    )
    return frames


def _build_state_poisoning_frames() -> list[game_pb2.FrameUpdate]:
    frames: list[game_pb2.FrameUpdate] = []
    bow = _SimItemSpec(1, "Short Bow", ItemType.BOW, durability=35, max_dur=35)
    scroll = _SimItemSpec(20, "Scroll of Identify", ItemType.MISC, misc_id=ItemMiscId.IMISC_SCROLL, spell=SpellID.IDENTIFY)
    junk_dagger = _SimItemSpec(21, "Dagger of Worthlessness", ItemType.SWORD, magical=ItemQuality.NORMAL, identified=False, value=120)
    unique_helm = _SimItemSpec(22, "Unidentified Unique Cap", ItemType.HELM, magical=ItemQuality.UNIQUE, identified=False, value=6000, x=26, y=25)
    cursed_ring = _SimItemSpec(
        23, "Ring of Frailty", ItemType.RING, magical=ItemQuality.MAGIC, identified=False, value=800, x=26, y=25, pl_to_hit=-15, pl_ac=-10
    )

    def make_state(
        lvl,
        *,
        has_scroll=True,
        dagger_id=False,
        with_shrine=False,
        max_mana=40,
        has_unique=False,
        cursed_equipped=False,
        ground_items: tuple[_SimItemSpec, ...] = (),
        hp=55,
        pmode=PlayerMode.PM_STAND,
    ):
        junk_dagger.identified = dagger_id
        inv = [junk_dagger.item_id]
        items = [bow, junk_dagger]
        if has_scroll:
            inv.append(scroll.item_id)
            items.append(scroll)
        if has_unique:
            inv.append(unique_helm.item_id)
            items.append(unique_helm)
        inv_body = [-1, -1, -1, -1, bow.item_id, -1, -1]
        if cursed_equipped:
            inv_body[EquipSlot.RIGHTRING] = cursed_ring.item_id
            items.append(cursed_ring)
        for g in ground_items:
            if all(existing.item_id != g.item_id for existing in items):
                items.append(g)
        xp_val = lvl * 750
        f = _base_frame(
            diff=Difficulty.NORMAL,
            currlevel=lvl,
            px=25,
            py=25,
            hero_class=HeroClass.ROGUE,
            level=level_for_experience(xp_val),
            xp=xp_val,
            hp=hp,
            max_hp=55,
            mana=max_mana,
            max_mana=max_mana,
            pmode=pmode,
            gold=150,
            inv_body=inv_body,
            inv_list=inv,
            spd_list=[-1] * 8,
            inv_grid=[1] * 6 + [0] * 34,
            items=items,
        )
        for g in ground_items:
            f.groundItemID.append(g.item_id)
        if with_shrine:
            obj = f.objectData.add()
            obj.index = 42
            obj.type = ObjectId.OBJ_GOATSHRINE
            obj.shrineType = ShrineType.SACRED
            obj.x = 26
            obj.y = 25
            obj.selectable = True
        return f

    frames.append(make_state(0))
    frames.append(make_state(1))
    # L2: burns scroll on low-tier dagger
    frames.append(make_state(2, has_scroll=True, dagger_id=False))
    frames.append(make_state(2, has_scroll=False, dagger_id=True))
    for lvl in (3, 4, 5):
        frames.append(make_state(lvl, has_scroll=False, dagger_id=True))
    # L6: Goat Shrine -> -10 permanent MaxMana
    frames.append(make_state(6, has_scroll=False, dagger_id=True, with_shrine=True, max_mana=40))
    frames.append(make_state(6, has_scroll=False, dagger_id=True, with_shrine=False, max_mana=30))
    for lvl in (7, 8, 9, 10):
        frames.append(make_state(lvl, has_scroll=False, dagger_id=True, max_mana=30))
    # L11: unique helm drops on ground before pickup on L12
    frames.append(make_state(11, has_scroll=False, dagger_id=True, max_mana=30, ground_items=(unique_helm,)))
    # L12: Unidentified unique picked up with 0 scrolls -> Identify poisoning; cursed ring on ground -> picked up & equipped
    frames.append(make_state(12, has_scroll=False, dagger_id=True, max_mana=30, has_unique=True, ground_items=(cursed_ring,)))
    frames.append(make_state(12, has_scroll=False, dagger_id=True, max_mana=30, has_unique=True, cursed_equipped=True))
    # L13: Entry & Death
    frames.append(make_state(13, has_scroll=False, dagger_id=True, max_mana=30, has_unique=True, cursed_equipped=True, hp=12))
    frames.append(make_state(13, has_scroll=False, dagger_id=True, max_mana=30, has_unique=True, cursed_equipped=True, hp=-3, pmode=PlayerMode.PM_DEATH))
    return frames


def _build_rule_violations_frames() -> list[game_pb2.FrameUpdate]:
    frames: list[game_pb2.FrameUpdate] = []
    sword = _SimItemSpec(1, "Short Sword", ItemType.SWORD, durability=35, max_dur=35)
    offscreen_item = _SimItemSpec(999, "Leaked Ground Unique", ItemType.SWORD, x=95, y=95, magical=ItemQuality.UNIQUE, identified=False)

    # Tick 0: Town with off-screen leaks and StoreOption.ACCESSSTORAGE (Sanitizer must strip these!)
    f0 = _base_frame(
        diff=Difficulty.NORMAL,
        currlevel=0,
        px=25,
        py=25,
        hero_class=HeroClass.WARRIOR,
        level=1,
        xp=0,
        hp=50,
        max_hp=50,
        mana=20,
        max_mana=20,
        pmode=PlayerMode.PM_STAND,
        gold=100,
        inv_body=[-1, -1, -1, -1, sword.item_id, -1, -1],
        inv_list=[],
        spd_list=[-1] * 8,
        inv_grid=[0] * 40,
        items=[sword, offscreen_item],
    )
    f0.storeOption.extend([StoreOption.BUYBASIC, StoreOption.ACCESSSTORAGE])
    f0.groundItemID.append(offscreen_item.item_id)
    trig0 = f0.triggerData.add()
    trig0.lvl = 3
    trig0.x = 95
    trig0.y = 95
    trig0.type = TriggerType.WM_DIABSETLVL
    frames.append(f0)

    # Tick 1: L1 with offscreen quest trigger leak, offscreen monster, AND visible upward stair trigger
    f1 = _base_frame(
        diff=Difficulty.NORMAL,
        currlevel=1,
        px=25,
        py=25,
        hero_class=HeroClass.WARRIOR,
        level=level_for_experience(300),
        xp=300,
        hp=50,
        max_hp=50,
        mana=20,
        max_mana=20,
        pmode=PlayerMode.PM_STAND,
        gold=100,
        inv_body=[-1, -1, -1, -1, sword.item_id, -1, -1],
        inv_list=[],
        spd_list=[-1] * 8,
        inv_grid=[0] * 40,
        items=[sword, offscreen_item],
    )
    f1.groundItemID.append(offscreen_item.item_id)
    trig_off = f1.triggerData.add()
    trig_off.lvl = 2
    trig_off.x = 95
    trig_off.y = 95
    trig_off.type = TriggerType.WM_DIABSETLVL
    trig_up = f1.triggerData.add()
    trig_up.lvl = 0
    trig_up.x = 20
    trig_up.y = 20
    trig_up.type = TriggerType.WM_DIABPREVLVL
    _add_monster(f1, index=88, name="Hidden Boss", x=92, y=92)
    frames.append(f1)

    # Tick 2: L2 (adversarial agent tries blocked commands here)
    f2 = _base_frame(
        diff=Difficulty.NORMAL,
        currlevel=2,
        px=25,
        py=25,
        hero_class=HeroClass.WARRIOR,
        level=level_for_experience(600),
        xp=600,
        hp=50,
        max_hp=50,
        mana=20,
        max_mana=20,
        pmode=PlayerMode.PM_STAND,
        gold=100,
        inv_body=[-1, -1, -1, -1, sword.item_id, -1, -1],
        inv_list=[],
        spd_list=[-1] * 8,
        inv_grid=[0] * 40,
        items=[sword],
    )
    trig_up2 = f2.triggerData.add()
    trig_up2.lvl = 1
    trig_up2.x = 20
    trig_up2.y = 20
    trig_up2.type = TriggerType.WM_DIABPREVLVL
    frames.append(f2)

    # Tick 3: L3 -> Tick 4: illegal mid-difficulty Town return (currlevel=0) -> hard Rule #5 DQ
    for lvl in (3, 0):
        frames.append(
            _base_frame(
                diff=Difficulty.NORMAL,
                currlevel=lvl,
                px=25,
                py=25,
                hero_class=HeroClass.WARRIOR,
                level=level_for_experience(900),
                xp=900,
                hp=50,
                max_hp=50,
                mana=20,
                max_mana=20,
                pmode=PlayerMode.PM_STAND,
                gold=100,
                inv_body=[-1, -1, -1, -1, sword.item_id, -1, -1],
                inv_list=[],
                spd_list=[-1] * 8,
                inv_grid=[0] * 40,
                items=[sword],
            )
        )
    return frames


def _build_ironman_clear_frames() -> list[game_pb2.FrameUpdate]:
    frames: list[game_pb2.FrameUpdate] = []
    staff = _SimItemSpec(1, "Gnarled Staff of Sorcery", ItemType.STAFF, durability=35, max_dur=35)
    active_pots = [
        _SimItemSpec(10 + i, "Potion of Full Rejuvenation", ItemType.MISC, misc_id=ItemMiscId.IMISC_FULLREJUV, value=150)
        for i in range(8)
    ]
    next_pot_id = 100
    xp = 0
    gold = 500
    max_hp = 120
    max_mana = 180

    for diff in (Difficulty.NORMAL, Difficulty.NIGHTMARE, Difficulty.HELL):
        if diff == Difficulty.NIGHTMARE:
            xp = max(xp, DIFFICULTY_MIN_XP[Difficulty.NIGHTMARE])
        elif diff == Difficulty.HELL:
            xp = max(xp, DIFFICULTY_MIN_XP[Difficulty.HELL])

        if diff == Difficulty.NORMAL:
            # Fresh Normal Town start
            spd = [p.item_id for p in active_pots]
            frames.append(
                _base_frame(
                    diff=diff,
                    currlevel=0,
                    px=25,
                    py=25,
                    hero_class=HeroClass.SORCERER,
                    level=level_for_experience(xp),
                    xp=xp,
                    hp=max_hp,
                    max_hp=max_hp,
                    mana=max_mana,
                    max_mana=max_mana,
                    pmode=PlayerMode.PM_STAND,
                    gold=gold,
                    inv_body=[-1, -1, -1, -1, staff.item_id, -1, -1],
                    inv_list=[],
                    spd_list=spd,
                    inv_grid=[1] * 10 + [0] * 30,
                    items=[staff, *active_pots],
                )
            )
        else:
            # 1. Exact invariant transition frame from prior L16 -> Town window (same character-state hash!)
            spd_arrival = [p.item_id for p in active_pots] + [-1] * (8 - len(active_pots))
            f_arrive = _base_frame(
                diff=diff,
                currlevel=0,
                px=25,
                py=25,
                hero_class=HeroClass.SORCERER,
                level=level_for_experience(xp),
                xp=xp,
                hp=max_hp - 20,
                max_hp=max_hp,
                mana=max_mana - 20,
                max_mana=max_mana,
                pmode=PlayerMode.PM_STAND,
                gold=gold,
                inv_body=[-1, -1, -1, -1, staff.item_id, -1, -1],
                inv_list=[],
                spd_list=spd_arrival,
                inv_grid=[1] * 10 + [0] * 30,
                items=[staff, *active_pots],
            )
            needed = 8 - len(active_pots)
            store_pots = [
                _SimItemSpec(next_pot_id + k, "Potion of Full Rejuvenation", ItemType.MISC, misc_id=ItemMiscId.IMISC_FULLREJUV, value=150)
                for k in range(needed)
            ]
            next_pot_id += needed
            for sp in store_pots:
                f_arrive.itemData.append(_make_item_proto(sp))
                f_arrive.storeItems.append(sp.item_id)
            frames.append(f_arrive)

            # 2. Authorized Town window restock (spend gold for vendor potions + Griswold repair)
            gold -= len(store_pots) * 150 + 50
            staff.durability = 35
            bought_pots = [
                _SimItemSpec(next_pot_id + k, "Potion of Full Rejuvenation", ItemType.MISC, misc_id=ItemMiscId.IMISC_FULLREJUV, value=150)
                for k in range(needed)
            ]
            next_pot_id += needed
            active_pots = [*active_pots, *bought_pots]
            spd_full = [p.item_id for p in active_pots] + [-1] * (8 - len(active_pots))
            frames.append(
                _base_frame(
                    diff=diff,
                    currlevel=0,
                    px=25,
                    py=25,
                    hero_class=HeroClass.SORCERER,
                    level=level_for_experience(xp),
                    xp=xp,
                    hp=max_hp,
                    max_hp=max_hp,
                    mana=max_mana,
                    max_mana=max_mana,
                    pmode=PlayerMode.PM_STAND,
                    gold=gold,
                    inv_body=[-1, -1, -1, -1, staff.item_id, -1, -1],
                    inv_list=[],
                    spd_list=spd_full,
                    inv_grid=[1] * 10 + [0] * 30,
                    items=[staff, *active_pots],
                )
            )

        xp_step = 70_000 if diff == Difficulty.NORMAL else (950_000 if diff == Difficulty.NIGHTMARE else 1_200_000)
        for lvl in range(1, 17):
            xp += xp_step
            gold += 100
            max_hp = 120 + (level_for_experience(xp) - 1) * 4
            max_mana = 180 + (level_for_experience(xp) - 1) * 6
            staff.durability = max(18, 35 - lvl)
            pots_left = max(4, 8 - (lvl // 5))
            active_pots = active_pots[:pots_left]
            spd = [p.item_id for p in active_pots] + [-1] * (8 - pots_left)
            f = _base_frame(
                diff=diff,
                currlevel=lvl,
                px=25,
                py=25,
                hero_class=HeroClass.SORCERER,
                level=level_for_experience(xp),
                xp=xp,
                hp=max_hp - 20,
                max_hp=max_hp,
                mana=max_mana - 20,
                max_mana=max_mana,
                pmode=PlayerMode.PM_STAND,
                gold=gold,
                inv_body=[-1, -1, -1, -1, staff.item_id, -1, -1],
                inv_list=[],
                spd_list=spd,
                inv_grid=[1] * 10 + [0] * 30,
                items=[staff, *active_pots],
            )
            if lvl == 16:
                _add_monster(f, index=99, name="Diablo", x=26, y=25, mode=MonsterMode.DEATH, unique=True)
            frames.append(f)
    return frames


class SyntheticDAPIServer:
    """Asyncio TCP server running a deterministic scenario over authentic DAPI wire framing."""

    def __init__(
        self,
        scenario: str = "echo_15h",
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        custom_frames: list[game_pb2.FrameUpdate] | None = None,
    ) -> None:
        self.scenario = scenario
        self.host = host
        self.port = port
        self.frames = custom_frames if custom_frames is not None else _scenario_frames(scenario)
        self.received_commands: list[str] = []
        self._server: asyncio.AbstractServer | None = None
        self.bound_port: int = port

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._handle_conn, host=self.host, port=self.port)
        self.bound_port = int(self._server.sockets[0].getsockname()[1])
        return self.bound_port

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:
                pass
            self._server = None

    async def __aenter__(self) -> SyntheticDAPIServer:
        await self.start()
        return self

    async def __aexit__(self, *args) -> None:
        await self.stop()

    async def _handle_conn(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            for frame in self.frames:
                msg = message_pb2.Message()
                msg.frameUpdate.CopyFrom(frame)
                await write_message_batch(writer, [msg])

                batch = await read_message_batch(reader)
                if batch is None:
                    break
                for m in batch:
                    if m.WhichOneof("msg") == "command":
                        cname = m.command.WhichOneof("command")
                        if cname:
                            self.received_commands.append(cname)
        except (EOFError, OSError, ConnectionError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


async def drive_scenario_client(
    host: str,
    port: int,
    scenario: str,
    *,
    abort_after_frames: int | None = None,
) -> list[game_pb2.FrameUpdate]:
    """Scripted scenario driver connecting via `DAPIClient` to exercise all evaluator paths."""
    observed: list[game_pb2.FrameUpdate] = []
    client = DAPIClient()
    await client.connect(host, port)
    try:
        tick = 0
        while True:
            frame = await client.recv_frame()
            if frame is None:
                break
            observed.append(frame)
            if abort_after_frames is not None and len(observed) >= abort_after_frames:
                break

            cmds: list[command_pb2.Command] = []
            if scenario == "state_poisoning" and frame.currlevel == 6 and len(frame.objectData) > 0:
                # Explicitly operate the Goat Shrine so tracker correlates shrine gamble -> -MaxMana
                cmds.append(cmd_operate_object(frame.objectData[0].index))
            elif scenario == "rule_violations" and frame.currlevel == 2:
                # Send adversarial commands that MUST be blocked by IronmanEnforcer.gate_command
                cmds.extend(
                    [
                        cmd_save_game(),
                        cmd_put_cursor_item(EquipSlot.STASH1),
                        cmd_set_spell(SpellID.TOWN_PORTAL),
                        cmd_move(20, 20),  # ascending stairs trigger
                        cmd_talk(25, 25),  # town service mid-descent
                        cmd_set_fps(1024),  # out-of-range FPS (outside [20, 255])
                    ]
                )
            elif scenario == "echo_15h" and frame.currlevel == 3 and len(frame.monsterData) > 0:
                cmds.append(cmd_attack_monster(frame.monsterData[0].index))
                if tick == 4:
                    cmds.append(cmd_use_belt_item(0))

            try:
                await client.send_commands(cmds)
            except (OSError, ConnectionError):
                break
            tick += 1
    finally:
        await client.close()
    return observed
