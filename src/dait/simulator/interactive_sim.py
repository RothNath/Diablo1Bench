"""Bot-agnostic Interactive Procedural DAPI Dungeon Server.

Speaks the exact same SFML-framed `dapi.message.Message` lockstep TCP wire
protocol as `NiteKat/devilutionX` PR #7983 (`issuedCommand` 1-command-per-tick
semantics, `isOnScreen` visibility diamond, fixed-point HP/Mana, procedural
multi-floor maps with 1-tile doorway chokes, Black Death MaxHP drain, durability
wear, Town NPC stores, cursed items, and shrines).

Used to stress-test the DAIT Ironman Evaluator and standalone example bots over
live TCP sockets without requiring copyrighted `DIABDAT.MPQ`.
"""

from __future__ import annotations

import asyncio
import heapq
import random
import socket
from dataclasses import dataclass, field

from dait.constants import (
    CLASS_MAX_BASE_STATS,
    DIFFICULTY_MIN_LEVEL,
    DIFFICULTY_MIN_XP,
    DUR_INDESTRUCTIBLE,
    EXP_LEVEL_THRESHOLDS,
    LEVER_OBJECT_IDS,
    LEVELS_PER_DIFFICULTY,
    MAX_EXPERIENCE,
    MAX_PLAYER_LEVEL,
    CursorId,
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
    SpellType,
    StatCommand,
    StoreOption,
    TriggerType,
    WEAPON_ITEM_TYPES,
    display_to_raw_hp,
)
from dait.proto import command_pb2, data_pb2, game_pb2, message_pb2
from dait.protocol.adapter import is_tile_on_screen
from dait.protocol.framing import read_message_batch, write_message_batch

MAP_SIZE = 48

_NORMAL_SCREEN_OFFSETS: tuple[tuple[int, int], ...] = tuple(
    (ox, oy)
    for ox in range(-12, 13)
    for oy in range(-12, 13)
    if is_tile_on_screen(0, 0, ox, oy, char_panel_open=False)
)
_CHAR_PANEL_SCREEN_OFFSETS: tuple[tuple[int, int], ...] = tuple(
    (ox, oy)
    for ox in range(-12, 13)
    for oy in range(-12, 13)
    if is_tile_on_screen(0, 0, ox, oy, char_panel_open=True)
)


@dataclass
class _SimItem:
    id: int
    name: str
    itype: int
    misc_id: int = ItemMiscId.IMISC_NONE
    spell: int = SpellID.NULL
    durability: int = 30
    max_dur: int = 30
    charges: int = 0
    max_charges: int = 0
    min_dam: int = 0
    max_dam: int = 0
    ac: int = 0
    magical: int = ItemQuality.NORMAL
    identified: bool = True
    value: int = 50
    x: int = 0
    y: int = 0
    pl_to_hit: int = 0
    pl_dam: int = 0
    pl_ac: int = 0
    pl_mana: int = 0
    pl_hp: int = 0
    pl_fr: int = 0
    pl_lr: int = 0
    pl_mr: int = 0
    pl_str: int = 0
    pl_dex: int = 0
    pl_mag: int = 0
    pl_vit: int = 0
    flags: int = 0
    min_str: int = 0
    min_dex: int = 0
    min_mag: int = 0
    iname: str = ""

    def to_proto(self, *, partial: bool = False) -> data_pb2.ItemData:
        p = data_pb2.ItemData()
        p.ID = self.id
        p._itype = self.itype
        p._ix = self.x
        p._iy = self.y
        p._iIdentified = self.identified
        p._iMagical = self.magical
        p._iName = self.name
        p._iIName = (self.iname or self.name) if self.identified else ""
        p._iValue = self.value
        p._iMiscId = self.misc_id
        p._iSpell = self.spell
        p._iDurability = self.durability
        p._iMaxDur = self.max_dur
        p._iCharges = self.charges
        p._iMaxCharges = self.max_charges
        p._iMinDam = self.min_dam
        p._iMaxDam = self.max_dam
        p._iAC = self.ac
        p._iMinStr = self.min_str
        p._iMinDex = self.min_dex
        p._iMinMag = self.min_mag
        if not partial and self.identified:
            p._iPLToHit = self.pl_to_hit
            p._iPLDam = self.pl_dam
            p._iPLAC = self.pl_ac
            p._iPLMana = self.pl_mana
            p._iPLHP = self.pl_hp
            p._iPLFR = self.pl_fr
            p._iPLLR = self.pl_lr
            p._iPLMR = self.pl_mr
            p._iPLStr = self.pl_str
            p._iPLDex = self.pl_dex
            p._iPLMag = self.pl_mag
            p._iPLVit = self.pl_vit
            p._iFlags = self.flags
        elif not partial:
            p._iPLToHit = -1
            p._iPLAC = -1
            p._iPLMana = -1
        else:
            p._iDurability = -1
            p._iMaxDur = -1
        return p


@dataclass
class _SimMonster:
    index: int
    name: str
    x: int
    y: int
    hp: int
    max_hp: int
    min_dam: int
    max_dam: int
    xp: int
    mlvl: int = 1
    mtype: int = 1
    unique: bool = False
    is_black_death: bool = False
    mode: int = MonsterMode.STAND
    attack_cd: int = 0
    is_ranged: bool = False
    is_shaman: bool = False
    flee_ticks: int = 0

    def to_proto(self) -> data_pb2.MonsterData:
        m = data_pb2.MonsterData()
        m.index = self.index
        m.x = self.x
        m.y = self.y
        m.futx = self.x
        m.futy = self.y
        m.name = self.name
        m.type = self.mtype
        m.mode = self.mode
        m.unique = self.unique
        return m


@dataclass
class _SimObject:
    index: int
    x: int
    y: int
    otype: int
    shrine_type: int = -1
    solid: bool = False
    door_state: int = -1  # 0=closed, 1=open
    selectable: bool = True
    used: bool = False
    unlock_tiles: tuple[tuple[int, int], ...] = ()

    def to_proto(self) -> data_pb2.ObjectData:
        o = data_pb2.ObjectData()
        o.index = self.index
        o.x = self.x
        o.y = self.y
        o.type = self.otype
        o.shrineType = self.shrine_type
        o.solid = self.solid
        o.doorState = self.door_state
        o.selectable = self.selectable and not self.used
        return o


@dataclass
class _SimTrigger:
    lvl: int
    x: int
    y: int
    ttype: int

    def to_proto(self) -> data_pb2.TriggerData:
        t = data_pb2.TriggerData()
        t.lvl = self.lvl
        t.x = self.x
        t.y = self.y
        t.type = self.ttype
        return t


@dataclass
class _FloorMap:
    solid: set[tuple[int, int]]
    monsters: list[_SimMonster] = field(default_factory=list)
    objects: list[_SimObject] = field(default_factory=list)
    triggers: list[_SimTrigger] = field(default_factory=list)
    ground_items: list[int] = field(default_factory=list)
    spawn_x: int = 25
    spawn_y: int = 25
    dpiece_cache: dict[tuple[int, int, bool], list[data_pb2.TileData]] = field(default_factory=dict)


class InteractiveDAPIServer:
    """Bot-agnostic procedural Diablo 1 DAPI simulator for live harness testing."""

    def __init__(
        self,
        *,
        seed: int = 42,
        hero_class: int = HeroClass.WARRIOR,
        host: str = "127.0.0.1",
        port: int = 0,
        max_ticks: int = 2500,
        max_depth_cap: int = 48,
        inject_leaks: bool = False,
        realistic: bool = False,
    ) -> None:
        self.seed = seed
        self.hero_class = hero_class
        self.host = host
        self.port = port
        self.max_ticks = max_ticks
        self.max_depth_cap = max_depth_cap
        self.inject_leaks = inject_leaks
        self.realistic = realistic
        self._map_size = 96 if realistic else MAP_SIZE

        self.bound_port = port
        self._server: asyncio.AbstractServer | None = None
        self._reset_world()

    def _reset_world(self) -> None:
        hero_class = self.hero_class
        self.rng = random.Random(self.seed)
        self.received_commands: list[str] = []

        # World & player state
        self.difficulty = Difficulty.NORMAL
        self.currlevel = 0
        self.tick = 0
        self.next_item_id = 100
        self.items: dict[int, _SimItem] = {}
        self.floors: dict[tuple[int, int], _FloorMap] = {}

        # Player attributes
        self.px = 75 if self.realistic else 25
        self.py = 68 if self.realistic else 25
        self.futx = self.px
        self.futy = self.py
        self.pmode = PlayerMode.PM_STAND
        self.cursor = CursorId.CURSOR_HAND
        self._action_ticks_left = 0
        self._pending_walk_target: tuple[int, int] | None = None
        self._pending_attack_target: int | None = None
        self._pending_operate_idx: int | None = None
        self._pending_get_item_id: int | None = None
        self._pending_talk_target: tuple[int, int] | None = None
        self.plevel = 1
        self.xp = 0
        self.gold = 200
        self.base_str = 30 if hero_class == HeroClass.WARRIOR else (20 if hero_class == HeroClass.ROGUE else 15)
        self.base_mag = 10 if hero_class == HeroClass.WARRIOR else (15 if hero_class == HeroClass.ROGUE else 35)
        self.base_dex = 20 if hero_class == HeroClass.WARRIOR else (30 if hero_class == HeroClass.ROGUE else 15)
        self.base_vit = 25 if hero_class == HeroClass.WARRIOR else 20
        self.stat_pts = 0
        self.max_hp = 64 if hero_class == HeroClass.WARRIOR else (54 if hero_class == HeroClass.ROGUE else 48)
        self.hp = self.max_hp
        self.max_mana = 20 if hero_class == HeroClass.WARRIOR else (28 if hero_class == HeroClass.ROGUE else 60)
        self.mana = self.max_mana
        self.rspell = SpellID.FIREBOLT if hero_class == HeroClass.SORCERER else SpellID.NULL
        self.rspl_type = 1 if hero_class == HeroClass.SORCERER else 0
        self.mem_spells = (1 << (SpellID.FIREBOLT - 1)) if hero_class == HeroClass.SORCERER else 0
        self.abl_spells = (
            (1 << (SpellID.ITEM_REPAIR - 1))
            if hero_class == HeroClass.WARRIOR
            else ((1 << (SpellID.STAFF_RECHARGE - 1)) if hero_class == HeroClass.SORCERER else 0)
        )

        self.inv_body: list[int] = [-1] * 7
        self.inv_list: list[int] = [-1] * 40
        self.spd_list: list[int] = [-1] * 8
        self.hold_item: int = -1
        self.invflag: bool = False
        self.chrflag: bool = False
        self.qtextflag: bool = False
        self.qtext: str = ""
        self.active_store: str = ""  # "", "griswold_root", "griswold_repair", "pepin_root", "pepin_buy", "cain_root", "cain_id"
        self.store_stock: list[int] = []
        self._swing_counter = 0
        self._diablo_death_pending_advance = False
        self._nightmare_remake_pending = False
        self.nightmare_remakes = 0
        self._gate_blocked_stop = False

        self._init_hero_inventory()
        self._ensure_floor(0, 0)

    def _alloc_item(self, **kwargs) -> _SimItem:
        iid = self.next_item_id
        self.next_item_id += 1
        it = _SimItem(id=iid, **kwargs)
        self.items[iid] = it
        return it

    def _init_hero_inventory(self) -> None:
        if self.realistic:
            self.gold = 100
            if self.hero_class == HeroClass.WARRIOR:
                weapon = self._alloc_item(
                    name="Short Sword", itype=ItemType.SWORD, durability=24, max_dur=24, min_dam=2, max_dam=6, value=60
                )
                shield = self._alloc_item(
                    name="Buckler", itype=ItemType.SHIELD, durability=16, max_dur=16, ac=3, value=40
                )
                self.inv_body[EquipSlot.LEFTHAND] = weapon.id
                self.inv_body[EquipSlot.RIGHTHAND] = shield.id
            elif self.hero_class == HeroClass.ROGUE:
                weapon = self._alloc_item(
                    name="Short Bow", itype=ItemType.BOW, durability=30, max_dur=30, min_dam=1, max_dam=4, value=100
                )
                self.inv_body[EquipSlot.LEFTHAND] = weapon.id
            elif self.hero_class == HeroClass.SORCERER:
                weapon = self._alloc_item(
                    name="Short Staff", itype=ItemType.STAFF, misc_id=ItemMiscId.IMISC_STAFF, spell=SpellID.FIREBOLT,
                    durability=25, max_dur=25, charges=40, max_charges=40, min_dam=2, max_dam=4, value=120
                )
                self.inv_body[EquipSlot.LEFTHAND] = weapon.id
            for slot in range(2):
                pot = self._alloc_item(
                    name="Potion of Healing", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_HEAL, value=50
                )
                self.spd_list[slot] = pot.id
            return

        if self.hero_class == HeroClass.ROGUE:
            weapon = self._alloc_item(
                name="Short Bow", itype=ItemType.BOW, durability=30, max_dur=30, min_dam=5, max_dam=8, value=100
            )
            armor = self._alloc_item(
                name="Quilted Armor", itype=ItemType.LIGHT_ARMOR, durability=22, max_dur=22, ac=6, value=80
            )
        elif self.hero_class == HeroClass.SORCERER:
            weapon = self._alloc_item(
                name="Gnarled Staff", itype=ItemType.STAFF, misc_id=ItemMiscId.IMISC_STAFF, spell=SpellID.FIREBOLT,
                durability=28, max_dur=28, charges=40, max_charges=40, min_dam=3, max_dam=6, value=120
            )
            armor = self._alloc_item(
                name="Rags", itype=ItemType.LIGHT_ARMOR, durability=20, max_dur=20, ac=4, value=50
            )
        else:
            weapon = self._alloc_item(
                name="Short Sword", itype=ItemType.SWORD, durability=28, max_dur=28, min_dam=6, max_dam=10, value=100
            )
            armor = self._alloc_item(
                name="Buckler", itype=ItemType.SHIELD, durability=22, max_dur=22, ac=5, value=70
            )
            self.inv_body[EquipSlot.RIGHTHAND] = armor.id

        self.inv_body[EquipSlot.LEFTHAND] = weapon.id
        if self.hero_class != HeroClass.WARRIOR:
            self.inv_body[EquipSlot.BODY] = armor.id

        for slot in range(4):
            pot = self._alloc_item(
                name="Potion of Healing", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_HEAL, value=50
            )
            self.spd_list[slot] = pot.id

        if self.hero_class == HeroClass.SORCERER:
            mpot = self._alloc_item(
                name="Potion of Mana", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_MANA, value=50
            )
            self.spd_list[4] = mpot.id

        scroll = self._alloc_item(
            name="Scroll of Identify", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_SCROLL, spell=SpellID.IDENTIFY, value=100
        )
        self.inv_list[0] = scroll.id

    def _add_to_inv_or_belt(self, item: _SimItem) -> bool:
        if item.misc_id in {ItemMiscId.IMISC_HEAL, ItemMiscId.IMISC_FULLHEAL, ItemMiscId.IMISC_MANA, ItemMiscId.IMISC_FULLMANA, ItemMiscId.IMISC_REJUV, ItemMiscId.IMISC_FULLREJUV}:
            for idx, v in enumerate(self.spd_list):
                if v == -1:
                    self.spd_list[idx] = item.id
                    return True
        for idx, v in enumerate(self.inv_list):
            if v == -1:
                self.inv_list[idx] = item.id
                return True
        return False

    def _compute_inv_grid(self) -> list[int]:
        if self.realistic:
            grid = [-1] * 40
            for idx, iid in enumerate(self.inv_list):
                if iid >= 0 and idx < 40:
                    grid[idx] = idx + 1
            return grid
        grid = [0] * 40
        for idx, iid in enumerate(self.inv_list):
            if iid >= 0 and idx < 40:
                grid[idx] = idx + 1
        return grid

    def _ensure_floor(self, diff: int, lvl: int) -> _FloorMap:
        key = (diff, lvl)
        if key in self.floors:
            return self.floors[key]
        if self.realistic:
            return self._ensure_realistic_floor(diff, lvl)

        solid: set[tuple[int, int]] = {(x, y) for x in range(MAP_SIZE) for y in range(MAP_SIZE)}
        if lvl == 0:
            # Town plaza (16..34)
            for x in range(16, 35):
                for y in range(16, 35):
                    solid.discard((x, y))
            triggers = [
                _SimTrigger(lvl=1, x=25, y=19, ttype=TriggerType.WM_DIABNEXTLVL),
                _SimTrigger(lvl=5, x=32, y=32, ttype=TriggerType.WM_DIABTOWNWARP),
            ]
            fmap = _FloorMap(solid=solid, triggers=triggers, spawn_x=25, spawn_y=25)
            self.floors[key] = fmap
            return fmap

        # Procedural 3-room (or 4-room on even depths) dungeon connected by 1-tile doorways
        floor_rng = random.Random(self.seed * 1009 + diff * 97 + lvl)
        mid_shift_x = floor_rng.randint(-1, 2)
        mid_shift_y = floor_rng.randint(-1, 2)

        def carve_rect(x1: int, y1: int, x2: int, y2: int) -> None:
            for x in range(x1, x2 + 1):
                for y in range(y1, y2 + 1):
                    if 1 <= x < MAP_SIZE - 1 and 1 <= y < MAP_SIZE - 1:
                        solid.discard((x, y))

        # Room 0: Spawn room (6..12, 7..13)
        carve_rect(6, 7, 12, 13)
        # 1-tile wide east corridor from (13, 10) to (19, 10)
        corridor_y = 10
        carve_rect(13, corridor_y, 19, corridor_y)
        # Room 1: Central combat room (20..28, 6..14)
        r1_x1, r1_x2 = 20, 28 + max(0, mid_shift_x)
        r1_y1, r1_y2 = 6, 14 + max(0, mid_shift_y)
        carve_rect(r1_x1, r1_y1, r1_x2, r1_y2)
        # 1-tile wide south corridor at x=24 from y=r1_y2+1 to 21
        corridor_x = 24
        carve_rect(corridor_x, r1_y2 + 1, corridor_x, 21)
        # Room 2: Boss / Stairs room (20..28, 22..29)
        carve_rect(20, 22, 28, 29)

        objects: list[_SimObject] = [
            _SimObject(index=1, x=16, y=corridor_y, otype=ObjectId.OBJ_L1LDOOR, solid=True, door_state=0),
            _SimObject(index=2, x=corridor_x, y=r1_y2 + 2, otype=ObjectId.OBJ_L1RDOOR, solid=True, door_state=0),
        ]

        # Shrines: alternate safe vs risky Goat Shrine on odd/even floors
        if lvl % 2 == 1:
            objects.append(
                _SimObject(
                    index=3,
                    x=22,
                    y=8,
                    otype=ObjectId.OBJ_SHRINEL,
                    shrine_type=ShrineType.DIVINE,
                    solid=False,
                )
            )
        else:
            objects.append(
                _SimObject(
                    index=3,
                    x=22,
                    y=8,
                    otype=ObjectId.OBJ_GOATSHRINE,
                    shrine_type=ShrineType.SACRED,
                    solid=False,
                )
            )

        depth = diff * LEVELS_PER_DIFFICULTY + lvl
        hp_mult = 1 if diff == 0 else (3 if diff == 1 else 4)
        floor_mlvl = min(
            50,
            lvl + (15 if diff == Difficulty.NIGHTMARE else (30 if diff == Difficulty.HELL else 0)),
        )
        monsters: list[_SimMonster] = []
        midx = 1

        # Room 1 pack
        pack_size = 3 if depth < 6 else 4
        offsets = [(23, 9), (25, 10), (24, 12), (26, 9)]
        for k in range(pack_size):
            mx, my = offsets[k]
            if 3 <= lvl <= 5 and k == 1:
                base_xp = 120 + lvl * 140
                scaled_xp = (
                    base_xp
                    if diff == Difficulty.NORMAL
                    else (2 * base_xp + 2000 if diff == Difficulty.NIGHTMARE else 4 * base_xp + 4000)
                )
                m_hp = (14 + lvl * 3) * hp_mult
                monsters.append(
                    _SimMonster(
                        index=midx,
                        name="Black Death",
                        x=mx,
                        y=my,
                        hp=m_hp,
                        max_hp=m_hp,
                        min_dam=2 + int(lvl * 0.5) + diff * 6,
                        max_dam=4 + int(lvl * 0.7) + diff * 8,
                        xp=scaled_xp,
                        mlvl=floor_mlvl,
                        is_black_death=True,
                    )
                )
            else:
                base_xp = 80 + lvl * 120
                scaled_xp = (
                    base_xp
                    if diff == Difficulty.NORMAL
                    else (2 * base_xp + 2000 if diff == Difficulty.NIGHTMARE else 4 * base_xp + 4000)
                )
                m_hp = (10 + lvl * 3) * hp_mult
                monsters.append(
                    _SimMonster(
                        index=midx,
                        name="Skeleton" if depth < 5 else "Horror",
                        x=mx,
                        y=my,
                        hp=m_hp,
                        max_hp=m_hp,
                        min_dam=2 + int(lvl * 0.5) + diff * 6,
                        max_dam=4 + int(lvl * 0.7) + diff * 8,
                        xp=scaled_xp,
                        mlvl=floor_mlvl,
                    )
                )
            midx += 1

        # Room 2 pack (or Diablo on floor 16)
        if lvl == 16:
            diablo_base_xp = 3500
            diablo_xp = (
                diablo_base_xp
                if diff == Difficulty.NORMAL
                else (2 * diablo_base_xp + 2000 if diff == Difficulty.NIGHTMARE else 4 * diablo_base_xp + 4000)
            )
            diablo_hp = (85 + diff * 95) * hp_mult
            monsters.append(
                _SimMonster(
                    index=midx,
                    name="Diablo",
                    x=24,
                    y=25,
                    hp=diablo_hp,
                    max_hp=diablo_hp,
                    min_dam=8 + diff * 8,
                    max_dam=13 + diff * 10,
                    xp=diablo_xp,
                    mlvl=min(50, 30 + diff * 10),
                    unique=True,
                )
            )
            triggers = [_SimTrigger(lvl=lvl - 1, x=7, y=10, ttype=TriggerType.WM_DIABPREVLVL)]
        else:
            r2_spots = [(23, 24), (25, 25), (24, 27)]
            for k, (mx, my) in enumerate(r2_spots[: (2 if depth < 4 else 3)]):
                name = "Blood Knight" if depth >= 6 and k == 0 else ("Fallen One" if depth < 4 else "Doom Guard")
                base_xp = 110 + lvl * 150
                scaled_xp = (
                    base_xp
                    if diff == Difficulty.NORMAL
                    else (2 * base_xp + 2000 if diff == Difficulty.NIGHTMARE else 4 * base_xp + 4000)
                )
                m_hp = (12 + lvl * 4) * hp_mult
                monsters.append(
                    _SimMonster(
                        index=midx,
                        name=name,
                        x=mx,
                        y=my,
                        hp=m_hp,
                        max_hp=m_hp,
                        min_dam=3 + int(lvl * 0.6) + diff * 7,
                        max_dam=5 + int(lvl * 0.8) + diff * 9,
                        xp=scaled_xp,
                        mlvl=floor_mlvl,
                    )
                )
                midx += 1
            triggers = [
                _SimTrigger(lvl=lvl - 1, x=7, y=10, ttype=TriggerType.WM_DIABPREVLVL),
                _SimTrigger(lvl=lvl + 1, x=26, y=27, ttype=TriggerType.WM_DIABNEXTLVL),
            ]

        # Seeded ground loot in Room 1 & Room 2
        ground_items: list[int] = []
        if floor_rng.random() < 0.75:
            pot = self._alloc_item(
                name="Potion of Healing",
                itype=ItemType.MISC,
                misc_id=ItemMiscId.IMISC_HEAL,
                value=50,
                x=26,
                y=11,
            )
            ground_items.append(pot.id)
        if lvl % 2 == 1:
            # Backup or upgrade weapon drop (occasionally unidentified magic/cursed!)
            is_cursed = floor_rng.random() < 0.35
            w = self._alloc_item(
                name="Broad Sword" if self.hero_class != HeroClass.ROGUE else "Long Bow",
                iname="Sword of Frailty" if is_cursed else "Knight's Broad Sword",
                itype=ItemType.BOW if self.hero_class == HeroClass.ROGUE else ItemType.SWORD,
                durability=24 + lvl,
                max_dur=24 + lvl,
                min_dam=7 + depth // 2,
                max_dam=11 + depth // 2,
                magical=ItemQuality.MAGIC,
                identified=False,
                value=320 + depth * 40,
                pl_to_hit=-15 if is_cursed else 12,
                pl_ac=-8 if is_cursed else 5,
                x=25,
                y=23,
            )
            ground_items.append(w.id)
        if lvl % 3 == 0:
            sc = self._alloc_item(
                name="Scroll of Identify",
                itype=ItemType.MISC,
                misc_id=ItemMiscId.IMISC_SCROLL,
                spell=SpellID.IDENTIFY,
                value=100,
                x=21,
                y=12,
            )
            ground_items.append(sc.id)

        fmap = _FloorMap(
            solid=solid,
            monsters=monsters,
            objects=objects,
            triggers=triggers,
            ground_items=ground_items,
            spawn_x=9,
            spawn_y=10,
        )
        self.floors[key] = fmap
        return fmap

    def _ensure_realistic_floor(self, diff: int, lvl: int) -> _FloorMap:
        key = (diff, lvl)
        msize = self._map_size
        solid: set[tuple[int, int]] = {(x, y) for x in range(msize) for y in range(msize)}

        def carve_rect(x1: int, y1: int, x2: int, y2: int) -> None:
            for x in range(x1, x2 + 1):
                for y in range(y1, y2 + 1):
                    if 2 <= x < msize - 2 and 2 <= y < msize - 2:
                        solid.discard((x, y))

        if lvl == 0:
            carve_rect(42, 16, 84, 86)
            # Town buildings as solid obstacles
            for bx1, by1, bx2, by2 in ((58, 56, 61, 61), (66, 68, 70, 72), (51, 72, 54, 76), (50, 35, 53, 39)):
                for x in range(bx1, bx2 + 1):
                    for y in range(by1, by2 + 1):
                        solid.add((x, y))
            triggers = [
                _SimTrigger(lvl=1, x=49, y=21, ttype=TriggerType.WM_DIABNEXTLVL),
                _SimTrigger(lvl=5, x=80, y=62, ttype=TriggerType.WM_DIABTOWNWARP),
            ]
            fmap = _FloorMap(solid=solid, triggers=triggers, spawn_x=75, spawn_y=68)
            self.floors[key] = fmap
            return fmap

        floor_rng = random.Random(self.seed * 2029 + diff * 131 + lvl * 17)
        # 9 rooms arranged in a winding 3x3 grid (~64x54) with 1-tile corridors & closed doors
        room_specs = [
            (8, 8, 17, 17),
            (23, 7 + floor_rng.randint(-1, 2), 34, 18 + floor_rng.randint(-1, 2)),
            (40, 8 + floor_rng.randint(-1, 2), 51, 18 + floor_rng.randint(-1, 2)),
            (40, 24 + floor_rng.randint(-1, 2), 51, 35 + floor_rng.randint(-1, 2)),
            (23, 24 + floor_rng.randint(-1, 2), 34, 35 + floor_rng.randint(-1, 2)),
            (8, 24 + floor_rng.randint(-1, 2), 18, 35 + floor_rng.randint(-1, 2)),
            (8, 40 + floor_rng.randint(-1, 2), 18, 50 + floor_rng.randint(-1, 2)),
            (23, 40 + floor_rng.randint(-1, 2), 34, 50 + floor_rng.randint(-1, 2)),
            (40, 40 + floor_rng.randint(-1, 2), 51, 50 + floor_rng.randint(-1, 2)),
        ]
        for rx1, ry1, rx2, ry2 in room_specs:
            carve_rect(rx1, ry1, rx2, ry2)

        objects: list[_SimObject] = []
        oidx = 1

        def add_corridor_h(x1: int, x2: int, y: int, with_door: bool = True) -> None:
            nonlocal oidx
            carve_rect(min(x1, x2), y, max(x1, x2), y)
            if with_door:
                dx = (x1 + x2) // 2
                objects.append(_SimObject(index=oidx, x=dx, y=y, otype=ObjectId.OBJ_L1LDOOR, solid=True, door_state=0))
                oidx += 1

        def add_corridor_v(x: int, y1: int, y2: int, with_door: bool = True) -> None:
            nonlocal oidx
            carve_rect(x, min(y1, y2), x, max(y1, y2))
            if with_door:
                dy = (y1 + y2) // 2
                objects.append(_SimObject(index=oidx, x=x, y=dy, otype=ObjectId.OBJ_L1RDOOR, solid=True, door_state=0))
                oidx += 1

        add_corridor_h(16, 26, 12, with_door=True)
        add_corridor_h(33, 43, 13, with_door=True)
        add_corridor_v(45, 16, 27, with_door=True)
        add_corridor_h(33, 43, 29, with_door=True)
        add_corridor_h(17, 26, 29, with_door=True)
        add_corridor_v(13, 33, 43, with_door=True)
        add_corridor_h(17, 26, 45, with_door=True)
        add_corridor_h(33, 43, 45, with_door=True)

        # Pillars in rooms
        for px, py in ((28, 12), (45, 13), (45, 29), (28, 29), (28, 45), (45, 45)):
            solid.add((px, py))

        # Barrels, chests & weapon racks
        for bx, by, otype in (
            (10, 14, ObjectId.OBJ_BARREL),
            (25, 9, ObjectId.OBJ_BARREL),
            (32, 15, ObjectId.OBJ_CHEST1),
            (42, 26, ObjectId.OBJ_BARREL),
            (26, 32, ObjectId.OBJ_WEAPONRACK),
            (12, 26, ObjectId.OBJ_CHEST2),
            (11, 43, ObjectId.OBJ_BARREL),
            (31, 47, ObjectId.OBJ_CHEST1),
            (48, 43, ObjectId.OBJ_WEAPONRACK),
        ):
            if (bx, by) not in solid:
                objects.append(_SimObject(index=oidx, x=bx, y=by, otype=otype, solid=True))
                oidx += 1

        # Shrines
        shrine_type = ShrineType.DIVINE if lvl % 2 == 1 else ShrineType.SACRED
        shrine_oid = ObjectId.OBJ_SHRINEL if lvl % 2 == 1 else ObjectId.OBJ_GOATSHRINE
        objects.append(_SimObject(index=oidx, x=46, y=11, otype=shrine_oid, shrine_type=shrine_type, solid=False))
        oidx += 1

        if ((lvl - 1) % 16) + 1 == 16:
            # L16 Unholy Altar maze: Lever 1 in Room 2 unlocks Room 7; Skull Lever in Room 7 unlocks Diablo (Room 8)
            for sx, sy in ((20, 45), (21, 45), (37, 45), (38, 45)):
                solid.add((sx, sy))
            objects = [o for o in objects if (o.x, o.y) not in {(21, 45), (38, 45)}]
            objects.append(
                _SimObject(
                    index=oidx,
                    x=46,
                    y=12,
                    otype=ObjectId.OBJ_LEVER,
                    solid=False,
                    selectable=True,
                    unlock_tiles=((20, 45), (21, 45)),
                )
            )
            oidx += 1
            objects.append(
                _SimObject(
                    index=oidx,
                    x=29,
                    y=44,
                    otype=ObjectId.OBJ_SWITCHSKL,
                    solid=False,
                    selectable=True,
                    unlock_tiles=((37, 45), (38, 45)),
                )
            )
            oidx += 1

        # Monsters per Cathedral L1-L4
        monsters: list[_SimMonster] = []
        midx = 1
        base_lvl = ((lvl - 1) % 16) + 1
        nm_tier = max(diff, (lvl - 1) // 16)
        floor_mlvl = min(50, base_lvl * 2 + nm_tier * 15)

        def add_mob(name: str, x: int, y: int, hp: int, min_d: int, max_d: int, xp: int, *, ranged: bool = False, shaman: bool = False, bd: bool = False, unique: bool = False) -> None:
            nonlocal midx
            if (x, y) in solid or any(m.x == x and m.y == y for m in monsters):
                return
            if nm_tier == 1:
                s_hp = hp * 3 + 1
                s_min = min_d * 2 + 1
                s_max = max_d * 2 + 1
                s_xp = xp * 2 + 2000
            elif nm_tier >= 2:
                s_hp = hp * 4 + 3
                s_min = min_d * 2 + 3
                s_max = max_d * 2 + 3
                s_xp = xp * 4 + 4000
            else:
                s_hp, s_min, s_max, s_xp = hp, min_d, max_d, xp
            monsters.append(
                _SimMonster(
                    index=midx,
                    name=name,
                    x=x,
                    y=y,
                    hp=s_hp,
                    max_hp=s_hp,
                    min_dam=s_min,
                    max_dam=s_max,
                    xp=s_xp,
                    mlvl=floor_mlvl,
                    unique=unique,
                    is_black_death=bd,
                    is_ranged=ranged,
                    is_shaman=shaman,
                )
            )
            midx += 1

        # Room 1..8 packs (~24-30 monsters per floor matching real Diablo 1 progression)
        if base_lvl == 1:
            for mx, my in ((25, 11), (26, 14), (30, 11), (31, 15)):
                add_mob("Fallen One", mx, my, 10, 2, 4, 52)
            for mx, my in ((42, 11), (44, 15), (48, 12), (49, 15)):
                add_mob("Skeleton", mx, my, 14, 2, 5, 68)
            for mx, my in ((42, 27), (46, 31), (48, 27)):
                add_mob("Zombie", mx, my, 20, 2, 6, 75)
            for mx, my in ((25, 27), (30, 31), (13, 28), (15, 32)):
                add_mob("Skeleton", mx, my, 14, 2, 5, 68)
            for mx, my in ((11, 44), (15, 47), (26, 43), (31, 46)):
                add_mob("Scavenger", mx, my, 15, 2, 5, 72)
            for mx, my in ((43, 43), (47, 46), (48, 48)):
                add_mob("Fallen One", mx, my, 10, 2, 4, 52)
        elif base_lvl == 2:
            add_mob("Fallen Shaman", 31, 12, 16, 4, 7, 110, ranged=True, shaman=True)
            for mx, my in ((25, 11), (26, 14), (29, 15)):
                add_mob("Fallen One", mx, my, 12, 2, 5, 65)
            for mx, my in ((42, 11), (47, 14), (49, 12)):
                add_mob("Skeleton Archer", mx, my, 15, 3, 7, 95, ranged=True)
            for mx, my in ((42, 28), (47, 30), (43, 32), (49, 27)):
                add_mob("Scavenger", mx, my, 18, 3, 6, 88)
            for mx, my in ((25, 27), (30, 30), (14, 29), (11, 31)):
                add_mob("Skeleton", mx, my, 18, 3, 6, 82)
            add_mob("Fallen Shaman", 14, 46, 16, 4, 7, 110, ranged=True, shaman=True)
            for mx, my in ((11, 44), (26, 43), (31, 46), (43, 43), (47, 47)):
                add_mob("Corpse Axe", mx, my, 22, 3, 7, 105)
            # Optional Level 2 boss: The Butcher inside Room 3 (closed door)
            add_mob("The Butcher", 46, 12, 110, 6, 12, 650, unique=True)
        elif base_lvl == 3:
            for mx, my in ((25, 11), (30, 14), (26, 14), (32, 12)):
                add_mob("Skeleton Captain", mx, my, 26, 4, 8, 140)
            add_mob("Black Death", 43, 11, 24, 4, 8, 165, bd=True)
            for mx, my in ((47, 13), (43, 14), (49, 15)):
                add_mob("Goat Archer", mx, my, 20, 4, 8, 130, ranged=True)
            for mx, my in ((42, 28), (46, 31), (26, 27), (30, 31)):
                add_mob("Flesh Clan", mx, my, 24, 4, 8, 135)
            for mx, my in ((12, 28), (15, 30), (12, 44), (16, 47)):
                add_mob("Skeleton Captain", mx, my, 28, 5, 9, 150)
            for mx, my in ((26, 43), (31, 47), (43, 43), (48, 46)):
                add_mob("Plague Eater", mx, my, 24, 4, 8, 135)
            # King Leoric (Skeleton King) + royal skeleton pack in MP Level 3
            add_mob("King Leoric", 29, 45, 110, 7, 13, 1200, unique=True)
            for mx, my in ((27, 45), (30, 45), (28, 46), (30, 46), (27, 44), (31, 44)):
                add_mob("Skeleton Captain", mx, my, 30, 5, 9, 165)
        elif base_lvl == 4:
            for mx, my in ((25, 11), (30, 13), (26, 14), (32, 11)):
                add_mob("Horned Demon", mx, my, 32, 5, 10, 190)
            add_mob("Black Death", 43, 11, 28, 5, 9, 200, bd=True)
            for mx, my in ((47, 13), (42, 28), (46, 31), (49, 27)):
                add_mob("Acid Beast", mx, my, 28, 5, 10, 185, ranged=True)
            for mx, my in ((26, 27), (30, 31), (13, 28), (15, 32)):
                add_mob("Overlord", mx, my, 36, 6, 11, 220)
            for mx, my in ((11, 44), (16, 47), (27, 43), (32, 46), (43, 43), (48, 47)):
                add_mob("Horned Demon", mx, my, 32, 5, 10, 190)
        elif base_lvl <= 8:
            scale = base_lvl - 4
            for mx, my in ((25, 11), (30, 13), (26, 14), (32, 11)):
                add_mob("Night Clan", mx, my, 38 + scale * 8, 6 + scale, 12 + scale * 2, 340 + scale * 55)
            for mx, my in ((43, 11), (47, 13), (42, 28), (46, 31)):
                add_mob("Night Clan Archer", mx, my, 32 + scale * 6, 6 + scale, 11 + scale * 2, 320 + scale * 50, ranged=True)
            for mx, my in ((26, 27), (30, 31), (13, 28), (15, 32)):
                add_mob("Gargoyle", mx, my, 46 + scale * 10, 7 + scale, 14 + scale * 2, 410 + scale * 60)
            for mx, my in ((11, 44), (16, 47), (27, 43), (32, 46), (43, 43), (48, 47)):
                add_mob("Overlord", mx, my, 52 + scale * 10, 8 + scale, 15 + scale * 2, 460 + scale * 65)
        elif base_lvl <= 12:
            scale = base_lvl - 8
            for mx, my in ((25, 11), (30, 13), (26, 14), (32, 11)):
                add_mob("Lava Maw", mx, my, 75 + scale * 14, 10 + scale * 2, 18 + scale * 2, 720 + scale * 100)
            for mx, my in ((43, 11), (47, 13), (42, 28), (46, 31)):
                add_mob("Viper", mx, my, 68 + scale * 12, 10 + scale * 2, 17 + scale * 2, 680 + scale * 95, ranged=True)
            for mx, my in ((26, 27), (30, 31), (13, 28), (15, 32)):
                add_mob("Storm Rider", mx, my, 82 + scale * 15, 11 + scale * 2, 20 + scale * 2, 800 + scale * 110)
            for mx, my in ((11, 44), (16, 47), (27, 43), (32, 46), (43, 43), (48, 47)):
                add_mob("Balrog", mx, my, 95 + scale * 16, 12 + scale * 2, 22 + scale * 2, 920 + scale * 125)
        else:
            scale = base_lvl - 12
            for mx, my in ((25, 11), (30, 13), (26, 14), (32, 11)):
                add_mob("Black Knight", mx, my, 125 + scale * 22, 16 + scale * 3, 28 + scale * 3, 1400 + scale * 180)
            for mx, my in ((43, 11), (47, 13), (42, 28), (46, 31)):
                add_mob("Snow Witch", mx, my, 105 + scale * 18, 15 + scale * 3, 26 + scale * 3, 1320 + scale * 170, ranged=True)
            for mx, my in ((26, 27), (30, 31), (13, 28), (15, 32)):
                add_mob("Advocate", mx, my, 115 + scale * 20, 16 + scale * 3, 28 + scale * 3, 1450 + scale * 190, ranged=True)
            for mx, my in ((11, 44), (16, 47), (27, 43), (32, 46), (43, 43)):
                add_mob("Steel Lord", mx, my, 145 + scale * 25, 18 + scale * 3, 32 + scale * 4, 1680 + scale * 220)
            if base_lvl == 15:
                add_mob("Archbishop Lazarus", 29, 44, 260, 20, 38, 4200, ranged=True, unique=True)
                add_mob("Blackjade", 28, 46, 165, 16, 30, 2200, ranged=True, unique=True)
                add_mob("Red Vex", 31, 45, 165, 16, 30, 2200, ranged=True, unique=True)
            if base_lvl == 16:
                add_mob("Diablo", 48, 47, 420, 26, 46, 10000, ranged=True, unique=True)

        # Extra pack density + Catacombs/Caves/Hell density boost + 1-3 random Unique packs per floor
        extra_spots = (
            (27, 10), (31, 10),
            (43, 10), (48, 14),
            (44, 26), (48, 30),
            (27, 26), (31, 29),
            (11, 27), (16, 30),
            (13, 43), (17, 46),
            (28, 42), (32, 45),
            (44, 42), (47, 44),
        )
        extra_spots_deep = (
            (26, 12), (29, 15), (32, 14),
            (42, 13), (45, 10), (49, 12),
            (43, 29), (47, 27), (49, 32),
            (26, 30), (29, 26), (32, 31),
            (12, 26), (14, 31), (16, 27),
            (12, 46), (15, 43), (16, 48),
            (26, 45), (30, 42), (31, 47),
            (42, 45), (45, 48), (49, 43),
        )
        base_pack_hp = 12 + base_lvl * 7
        base_pack_min = 2 + base_lvl
        base_pack_max = 5 + base_lvl * 2
        base_pack_xp = 55 + base_lvl * 45 if base_lvl <= 4 else (90 + base_lvl * 85)
        pack_names = (
            ("Fallen One", "Skeleton", "Scavenger")
            if base_lvl <= 4
            else (("Night Clan", "Gargoyle", "Overlord") if base_lvl <= 8 else (("Lava Maw", "Storm Rider", "Balrog") if base_lvl <= 12 else ("Black Knight", "Steel Lord", "Advocate")))
        )
        for idx, (ex, ey) in enumerate(extra_spots):
            add_mob(pack_names[idx % len(pack_names)], ex, ey, base_pack_hp, base_pack_min, base_pack_max, base_pack_xp)
        if base_lvl >= 5 or nm_tier >= 1:
            for idx, (ex, ey) in enumerate(extra_spots_deep):
                add_mob(pack_names[(idx + 1) % len(pack_names)], ex, ey, base_pack_hp, base_pack_min, base_pack_max, base_pack_xp)

        unique_rooms = [
            (29, 13, ((28, 14), (30, 14))),
            (46, 12, ((45, 11), (47, 11))),
            (45, 28, ((44, 29), (46, 29))),
            (29, 28, ((27, 28), (30, 28))),
            (14, 29, ((13, 30), (15, 30))),
            (14, 45, ((13, 46), (15, 46))),
            (29, 44, ((28, 46), (30, 46))),
            (46, 45, ((44, 46), (47, 46))),
        ]
        unique_names = ["Blighthorn", "Rotskull", "Goretooth", "Soulburn", "Ashwing", "Dreadclaw"]
        num_uniques = self.rng.randint(1, 3)
        chosen_rooms = self.rng.sample(unique_rooms, num_uniques)
        for u_idx, (ux, uy, minions) in enumerate(chosen_rooms):
            uname = f"{unique_names[(lvl + u_idx) % len(unique_names)]} the Unclean"
            add_mob(
                uname,
                ux,
                uy,
                int(base_pack_hp * 1.8),
                base_pack_min + 1,
                base_pack_max + 2,
                base_pack_xp * 3,
                unique=True,
            )
            for mx, my in minions:
                add_mob(pack_names[u_idx % len(pack_names)], mx, my, base_pack_hp, base_pack_min, base_pack_max, base_pack_xp)

        triggers = [
            _SimTrigger(lvl=lvl - 1, x=10, y=12, ttype=TriggerType.WM_DIABPREVLVL),
            _SimTrigger(lvl=lvl + 1, x=49, y=48, ttype=TriggerType.WM_DIABNEXTLVL),
        ]
        fmap = _FloorMap(
            solid=solid,
            monsters=monsters,
            objects=objects,
            triggers=triggers,
            ground_items=[],
            spawn_x=11,
            spawn_y=12,
        )
        self.floors[key] = fmap
        return fmap

    def _current_floor(self) -> _FloorMap:
        return self._ensure_floor(self.difficulty, self.currlevel)

    def _player_stats(self) -> tuple[int, int, int]:
        """Return `(min_dam, max_dam, ac)` accounting for durability & curses."""
        min_d, max_d, ac = 1, 2, self.base_dex // 5
        to_hit_penalty = 0
        for iid in self.inv_body:
            if iid < 0:
                continue
            it = self.items.get(iid)
            if it is None:
                continue
            broken = it.max_dur != DUR_INDESTRUCTIBLE and it.durability <= 0
            if broken:
                continue
            if it.itype in WEAPON_ITEM_TYPES:
                min_d = max(min_d, it.min_dam + self.base_str // 6)
                max_d = max(max_d, it.max_dam + self.base_str // 5)
            ac += it.ac + it.pl_ac
            if it.pl_to_hit < 0:
                to_hit_penalty += abs(it.pl_to_hit)
        if to_hit_penalty > 0:
            min_d = max(1, min_d // 2)
            max_d = max(2, max_d // 2)
        return min_d, max_d, max(0, ac)

    def _has_los(self, fmap: _FloorMap, x1: int, y1: int, x2: int, y2: int) -> bool:
        steps = max(abs(x2 - x1), abs(y2 - y1))
        if steps <= 1:
            return True
        for s in range(1, steps):
            t = s / float(steps)
            cx = int(round(x1 + (x2 - x1) * t))
            cy = int(round(y1 + (y2 - y1) * t))
            if (cx, cy) in fmap.solid:
                return False
            if any(o.solid and o.x == cx and o.y == cy for o in fmap.objects):
                return False
        return True

    def _is_walkable(self, fmap: _FloorMap, x: int, y: int) -> bool:
        if x < 0 or y < 0 or x >= self._map_size or y >= self._map_size:
            return False
        if (x, y) in fmap.solid:
            return False
        for o in fmap.objects:
            if o.solid and o.x == x and o.y == y:
                return False
        return True

    def _is_step_passable(self, fmap: _FloorMap, x: int, y: int, nx: int, ny: int) -> bool:
        if not self._is_walkable(fmap, nx, ny):
            return False
        if self.realistic and nx != x and ny != y:
            if not self._is_walkable(fmap, nx, y) and not self._is_walkable(fmap, x, ny):
                return False
        return True

    def _next_step_toward(self, fmap: _FloorMap, sx: int, sy: int, tx: int, ty: int) -> tuple[int, int] | None:
        if (sx, sy) == (tx, ty):
            return None
        occupied = {(m.x, m.y) for m in fmap.monsters if m.mode != MonsterMode.DEATH}
        solid_tiles = fmap.solid
        solid_objs = {(o.x, o.y) for o in fmap.objects if o.solid}
        msize = self._map_size
        realistic = self.realistic
        pq: list[tuple[int, int, int, int, tuple[int, int] | None]] = [(abs(tx - sx) + abs(ty - sy), 0, sx, sy, None)]
        best_g: dict[tuple[int, int], int] = {(sx, sy): 0}
        expansions = 0
        while pq:
            _, g, x, y, first = heapq.heappop(pq)
            if (x, y) == (tx, ty):
                return first
            if g > best_g.get((x, y), 10**9):
                continue
            expansions += 1
            if expansions > 250:
                return None
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                nx, ny = x + dx, y + dy
                if nx < 0 or ny < 0 or nx >= msize or ny >= msize:
                    continue
                npos = (nx, ny)
                if npos in solid_tiles or npos in solid_objs:
                    continue
                if realistic and dx != 0 and dy != 0:
                    p1 = (nx, y)
                    p2 = (x, ny)
                    if (p1 in solid_tiles or p1 in solid_objs) and (p2 in solid_tiles or p2 in solid_objs):
                        continue
                if npos != (tx, ty) and npos in occupied:
                    continue
                ng = g + 1
                if ng < best_g.get(npos, 10**9):
                    best_g[npos] = ng
                    step = npos if first is None else first
                    heapq.heappush(pq, (ng + max(abs(tx - nx), abs(ty - ny)), ng, nx, ny, step))
        return None

    def _apply_command(self, cmd: command_pb2.Command) -> None:
        cname = cmd.WhichOneof("command")
        if cname is None:
            return
        self.received_commands.append(cname)
        fmap = self._current_floor()

        if cname == "cancelQText":
            self.qtextflag = False
            self.qtext = ""
            return

        if cname == "toggleInventory":
            self.invflag = not self.invflag
            return

        if cname == "toggleCharacterSheet":
            self.chrflag = not self.chrflag
            return

        if cname == "increaseStat" and self.stat_pts > 0:
            caps = CLASS_MAX_BASE_STATS.get(
                self.hero_class,
                {"str": 250, "mag": 250, "dex": 250, "vit": 250},
            )
            st = cmd.increaseStat.stat
            spent = False
            if st == StatCommand.ADDSTR and self.base_str < caps["str"]:
                self.base_str += 1
                spent = True
            elif st == StatCommand.ADDMAG and self.base_mag < caps["mag"]:
                self.base_mag += 1
                mana_gain = 2 if self.hero_class == HeroClass.SORCERER else 1
                self.max_mana += mana_gain
                self.mana = min(self.max_mana, self.mana + mana_gain)
                spent = True
            elif st == StatCommand.ADDDEX and self.base_dex < caps["dex"]:
                self.base_dex += 1
                spent = True
            elif st == StatCommand.ADDVIT and self.base_vit < caps["vit"]:
                self.base_vit += 1
                hp_gain = 2 if self.hero_class == HeroClass.WARRIOR else 1
                self.max_hp += hp_gain
                self.hp = min(self.max_hp, self.hp + hp_gain)
                spent = True
            if spent:
                self.stat_pts -= 1
            return

        if cname == "useBeltItem":
            slot = cmd.useBeltItem.slot
            if 0 <= slot < len(self.spd_list) and self.spd_list[slot] >= 0:
                self._consume_item(self.spd_list[slot], belt_slot=slot)
            return

        if cname == "useItem":
            self._consume_item(cmd.useItem.ID)
            return

        if cname == "clearCursor":
            self.cursor = CursorId.CURSOR_HAND
            return

        if cname == "skillRecharge":
            iid = cmd.skillRecharge.ID
            if self.realistic and self.cursor != CursorId.CURSOR_RECHARGE:
                return
            it = self.items.get(iid)
            if self.hero_class == HeroClass.SORCERER and it is not None and it.max_charges > 0 and it.max_dur > 2 and it.max_dur != DUR_INDESTRUCTIBLE:
                it.max_dur -= 1
                it.durability = min(it.durability, it.max_dur)
                it.charges = it.max_charges
            self.cursor = CursorId.CURSOR_HAND
            return

        if cname == "castXY":
            if self.rspell == SpellID.HEALING:
                if self.rspl_type == SpellType.CHARGES and self.inv_body[EquipSlot.LEFTHAND] >= 0:
                    st = self.items[self.inv_body[EquipSlot.LEFTHAND]]
                    if st.itype == ItemType.STAFF and st.spell == SpellID.HEALING and st.charges > 0:
                        st.charges -= 1
                        self.hp = min(self.max_hp, self.hp + 12 + self.plevel * 2)
                        if self.realistic:
                            self.pmode = PlayerMode.PM_SPELL
                            self._action_ticks_left = 6
                elif self.mana >= 12:
                    self.mana -= 12
                    self.hp = min(self.max_hp, self.hp + 12 + self.plevel * 2)
                    if self.realistic:
                        self.pmode = PlayerMode.PM_SPELL
                        self._action_ticks_left = 6
            elif self.realistic:
                if self.rspell == SpellID.ITEM_REPAIR and self.rspl_type == SpellType.SKILL:
                    self.cursor = CursorId.CURSOR_REPAIR
                elif self.rspell == SpellID.STAFF_RECHARGE and self.rspl_type == SpellType.SKILL:
                    self.cursor = CursorId.CURSOR_RECHARGE
            return

        if cname == "identifyItem":
            iid = cmd.identifyItem.ID
            if self.realistic and self.cursor == CursorId.CURSOR_IDENTIFY:
                if iid in self.items:
                    self.items[iid].identified = True
                self.cursor = CursorId.CURSOR_HAND
                return
            # Find an identify scroll in inv/belt
            scroll_pos = self._find_identify_scroll()
            if scroll_pos is not None and iid in self.items:
                self._remove_slot(*scroll_pos)
                self.items[iid].identified = True
            return

        if cname == "skillRepair":
            iid = cmd.skillRepair.ID
            if self.realistic and self.cursor != CursorId.CURSOR_REPAIR:
                return
            it = self.items.get(iid)
            if self.hero_class == HeroClass.WARRIOR and it is not None and it.max_dur > 2 and it.max_dur != DUR_INDESTRUCTIBLE:
                it.max_dur -= 1
                it.durability = it.max_dur
            self.cursor = CursorId.CURSOR_HAND
            return

        if cname == "skillRecharge":
            iid = cmd.skillRecharge.ID
            if self.realistic and self.cursor != CursorId.CURSOR_RECHARGE:
                return
            it = self.items.get(iid)
            if self.hero_class == HeroClass.SORCERER and it is not None and it.max_charges > 0 and it.max_dur > 2 and it.max_dur != DUR_INDESTRUCTIBLE:
                it.max_dur -= 1
                it.durability = min(it.durability, it.max_dur)
                it.charges = it.max_charges
            self.cursor = CursorId.CURSOR_HAND
            return

        if cname == "putInCursor" and self.invflag and self.hold_item == -1:
            iid = cmd.putInCursor.ID
            for i, v in enumerate(self.inv_body):
                if v == iid:
                    self.inv_body[i] = -1
                    self.hold_item = iid
                    return
            for i, v in enumerate(self.inv_list):
                if v == iid:
                    self.inv_list[i] = -1
                    self.hold_item = iid
                    return
            return

        if cname == "putCursorItem" and self.invflag and self.hold_item >= 0:
            target = cmd.putCursorItem.target
            if 0 <= target < 7:
                old = self.inv_body[target]
                self.inv_body[target] = self.hold_item
                self.hold_item = old
            elif EquipSlot.INV1 <= target <= EquipSlot.INV40:
                slot = target - EquipSlot.INV1
                old = self.inv_list[slot]
                self.inv_list[slot] = self.hold_item
                self.hold_item = old
            elif EquipSlot.BELT1 <= target <= EquipSlot.BELT8:
                slot = target - EquipSlot.BELT1
                old = self.spd_list[slot]
                self.spd_list[slot] = self.hold_item
                self.hold_item = old
            return

        if cname == "dropCursorItem" and self.hold_item >= 0:
            it = self.items[self.hold_item]
            it.x = self.px
            it.y = self.py
            fmap.ground_items.append(it.id)
            self.hold_item = -1
            return

        # Town Store Interactions
        if self.currlevel == 0:
            if cname == "talk":
                tx, ty = cmd.talk.targetX, cmd.talk.targetY
                gx, gy = (62, 63) if self.realistic else (22, 22)
                px_npc, py_npc = (55, 79) if self.realistic else (28, 22)
                cx, cy = (55, 42) if self.realistic else (25, 28)
                if abs(tx - gx) <= 1 and abs(ty - gy) <= 1 and max(abs(self.px - gx), abs(self.py - gy)) <= 3:
                    self.active_store = "griswold_root"
                elif abs(tx - px_npc) <= 1 and abs(ty - py_npc) <= 1 and max(abs(self.px - px_npc), abs(self.py - py_npc)) <= 3:
                    self.active_store = "pepin_root"
                elif abs(tx - cx) <= 1 and abs(ty - cy) <= 1 and max(abs(self.px - cx), abs(self.py - cy)) <= 3:
                    self.active_store = "cain_root"
                return
            if cname == "option" and self.active_store:
                opt = cmd.option.option
                if opt == StoreOption.EXIT:
                    self.active_store = ""
                    self.store_stock.clear()
                elif opt == StoreOption.BACK:
                    self.active_store = self.active_store.split("_")[0] + "_root"
                    self.store_stock.clear()
                elif opt == StoreOption.REPAIR and self.active_store == "griswold_root":
                    self.active_store = "griswold_repair"
                elif opt == StoreOption.BUYBASIC and self.active_store == "griswold_root" and self.realistic:
                    self.active_store = "griswold_buy"
                    self._refresh_griswold_stock()
                elif opt == StoreOption.HEAL and self.active_store == "pepin_root":
                    self.hp = self.max_hp
                    self.mana = self.max_mana
                elif opt == StoreOption.BUYITEMS and self.active_store == "pepin_root":
                    self.active_store = "pepin_buy"
                    self._refresh_pepin_stock()
                elif opt == StoreOption.IDENTIFYANITEM and self.active_store == "cain_root":
                    self.active_store = "cain_id"
                return
            if cname == "repairItem" and self.active_store == "griswold_repair":
                it = self.items.get(cmd.repairItem.ID)
                if it is not None and it.durability < it.max_dur and self.gold >= 30:
                    self.gold -= 30
                    it.durability = it.max_dur
                return
            if cname == "buyItem" and self.active_store in {"pepin_buy", "griswold_buy"}:
                it = self.items.get(cmd.buyItem.ID)
                if it is not None and self.gold >= it.value:
                    self.gold -= it.value
                    bought = self._alloc_item(
                        name=it.name,
                        itype=it.itype,
                        misc_id=it.misc_id,
                        spell=it.spell,
                        durability=it.durability,
                        max_dur=it.max_dur,
                        min_dam=it.min_dam,
                        max_dam=it.max_dam,
                        ac=it.ac,
                        value=it.value,
                    )
                    self._add_to_inv_or_belt(bought)
                    if self.active_store == "griswold_buy" and it.id in self.store_stock:
                        self.store_stock.remove(it.id)
                return
            if cname == "identifyStoreItem" and self.active_store == "cain_id":
                it = self.items.get(cmd.identifyStoreItem.ID)
                if it is not None and not it.identified and self.gold >= 80:
                    self.gold -= 80
                    it.identified = True
                return

        if self.active_store:
            return

        if cname == "move":
            tx, ty = int(cmd.move.targetX), int(cmd.move.targetY)
            if self.realistic:
                if self.pmode in {PlayerMode.PM_GOTHIT, PlayerMode.PM_BLOCK, PlayerMode.PM_ATTACK, PlayerMode.PM_SPELL}:
                    return
                if (
                    self.pmode in {PlayerMode.PM_WALK_NORTHWARDS, PlayerMode.PM_WALK_SOUTHWARDS, PlayerMode.PM_WALK_SIDEWAYS}
                    and self._pending_walk_target == (tx, ty)
                ):
                    return
                step = self._next_step_toward(fmap, self.px, self.py, tx, ty)
                if step is not None:
                    self._pending_walk_target = (tx, ty)
                    self.futx, self.futy = step
                    self.pmode = PlayerMode.PM_WALK_SIDEWAYS
                    self._action_ticks_left = 7
                return
            step = self._next_step_toward(fmap, self.px, self.py, tx, ty)
            if step is not None:
                self.px, self.py = step
                self.pmode = PlayerMode.PM_WALK_SIDEWAYS
            # Check trigger activation if standing on trigger
            for trig in fmap.triggers:
                if (self.px, self.py) == (trig.x, trig.y) and trig.ttype == TriggerType.WM_DIABNEXTLVL:
                    self._descend_to(trig.lvl)
                    return
            return

        if cname == "operateObject":
            idx = cmd.operateObject.index
            for obj in fmap.objects:
                if obj.index == idx:
                    if max(abs(obj.x - self.px), abs(obj.y - self.py)) <= 2:
                        if obj.otype in {ObjectId.OBJ_L1LDOOR, ObjectId.OBJ_L1RDOOR}:
                            obj.door_state = 1
                            obj.solid = False
                            obj.selectable = False
                        elif obj.otype in {
                            ObjectId.OBJ_BARREL,
                            ObjectId.OBJ_CHEST1,
                            ObjectId.OBJ_CHEST2,
                            ObjectId.OBJ_CHEST3,
                            ObjectId.OBJ_WEAPONRACK,
                            ObjectId.OBJ_ARMORSTAND,
                        } and not obj.used:
                            obj.used = True
                            obj.solid = False
                            obj.selectable = False
                            self._spawn_container_loot(fmap, obj)
                        elif obj.otype in LEVER_OBJECT_IDS and not obj.used:
                            obj.used = True
                            obj.selectable = False
                            for ux, uy in obj.unlock_tiles:
                                fmap.solid.discard((ux, uy))
                            fmap.dpiece_cache.clear()
                        elif obj.otype in {ObjectId.OBJ_SHRINEL, ObjectId.OBJ_SHRINER, ObjectId.OBJ_GOATSHRINE, ObjectId.OBJ_CAULDRON} and not obj.used:
                            obj.used = True
                            if obj.shrine_type == ShrineType.DIVINE:
                                self.hp = self.max_hp
                                self.mana = self.max_mana
                            elif obj.shrine_type == ShrineType.SACRED:
                                self.max_mana = max(0, self.max_mana - 6)
                                self.mana = min(self.mana, self.max_mana)
                        return
                    elif self.realistic:
                        step = self._next_step_toward(fmap, self.px, self.py, obj.x, obj.y)
                        if step is not None:
                            self._pending_walk_target = (obj.x, obj.y)
                            self._pending_operate_idx = idx
                            self.futx, self.futy = step
                            self.pmode = PlayerMode.PM_WALK_SIDEWAYS
                            self._action_ticks_left = 7
                        return
            return

        if cname == "getItem":
            iid = cmd.getItem.ID
            if iid in fmap.ground_items:
                it = self.items[iid]
                if max(abs(it.x - self.px), abs(it.y - self.py)) <= 2:
                    if self._add_to_inv_or_belt(it):
                        fmap.ground_items.remove(iid)
                else:
                    step = self._next_step_toward(fmap, self.px, self.py, it.x, it.y)
                    if step is not None:
                        if self.realistic:
                            self._pending_walk_target = (it.x, it.y)
                            self._pending_get_item_id = iid
                            self.futx, self.futy = step
                            self.pmode = PlayerMode.PM_WALK_SIDEWAYS
                            self._action_ticks_left = 7
                        else:
                            self.px, self.py = step
            return

        if cname == "setSpell":
            self.rspell = cmd.setSpell.spellID
            self.rspl_type = cmd.setSpell.spellType
            return

        if cname in {"attackMonster", "castMonster"}:
            midx = cmd.attackMonster.index if cname == "attackMonster" else cmd.castMonster.index
            target = next((m for m in fmap.monsters if m.index == midx and m.mode != MonsterMode.DEATH), None)
            if target is None:
                return
            if self.realistic and self.pmode in {PlayerMode.PM_GOTHIT, PlayerMode.PM_BLOCK, PlayerMode.PM_ATTACK, PlayerMode.PM_SPELL}:
                return
            dist = max(abs(target.x - self.px), abs(target.y - self.py))
            is_bow = (
                self.inv_body[EquipSlot.LEFTHAND] >= 0
                and self.items[self.inv_body[EquipSlot.LEFTHAND]].itype == ItemType.BOW
            )
            use_charges = (
                cname == "castMonster"
                and self.rspl_type == SpellType.CHARGES
                and self.inv_body[EquipSlot.LEFTHAND] >= 0
                and self.items[self.inv_body[EquipSlot.LEFTHAND]].charges > 0
                and self.items[self.inv_body[EquipSlot.LEFTHAND]].spell > 0
            )
            _spell_costs = {
                SpellID.FIREBOLT: 6,
                SpellID.CHARGED_BOLT: 6,
                SpellID.HOLY_BOLT: 7,
                SpellID.LIGHTNING: 10,
                SpellID.FIREBALL: 16,
                SpellID.BONE_SPIRIT: 24,
                SpellID.BLOOD_STAR: 25,
                SpellID.CHAIN_LIGHTNING: 30,
            }
            spell_cost = _spell_costs.get(int(self.rspell), 0)
            has_mem_spell = spell_cost > 0 and bool(self.mem_spells & (1 << (int(self.rspell) - 1)))
            use_spell = (cname == "castMonster" and has_mem_spell and self.mana >= spell_cost) or use_charges
            attack_range = 7 if (is_bow or use_spell) else 1
            if dist <= attack_range:
                if self.realistic:
                    self._pending_attack_target = midx
                    self.pmode = PlayerMode.PM_SPELL if use_spell else (PlayerMode.PM_RATTACK if is_bow else PlayerMode.PM_ATTACK)
                    self._action_ticks_left = 8
                    return
                self._resolve_player_attack(fmap, target, is_bow=is_bow, use_spell=use_spell)
            else:
                step = self._next_step_toward(fmap, self.px, self.py, target.x, target.y)
                if step is not None:
                    if self.realistic:
                        if (
                            self.pmode in {PlayerMode.PM_WALK_NORTHWARDS, PlayerMode.PM_WALK_SOUTHWARDS, PlayerMode.PM_WALK_SIDEWAYS}
                            and self._pending_attack_target == midx
                        ):
                            return
                        self._pending_walk_target = (target.x, target.y)
                        self._pending_attack_target = midx
                        self.futx, self.futy = step
                        self.pmode = PlayerMode.PM_WALK_SIDEWAYS
                        self._action_ticks_left = 7
                    else:
                        self.px, self.py = step
                        self.pmode = PlayerMode.PM_WALK_SIDEWAYS
            return

    def _resolve_player_attack(self, fmap: _FloorMap, target: _SimMonster, *, is_bow: bool, use_spell: bool) -> None:
        min_d, max_d, _ = self._player_stats()
        if use_spell:
            if self.rspl_type == SpellType.CHARGES and self.inv_body[EquipSlot.LEFTHAND] >= 0:
                staff_it = self.items[self.inv_body[EquipSlot.LEFTHAND]]
                staff_it.charges = max(0, staff_it.charges - 1)
            else:
                _spell_costs = {
                    SpellID.FIREBOLT: 6,
                    SpellID.CHARGED_BOLT: 6,
                    SpellID.HOLY_BOLT: 7,
                    SpellID.LIGHTNING: 10,
                    SpellID.FIREBALL: 16,
                    SpellID.BONE_SPIRIT: 24,
                    SpellID.BLOOD_STAR: 25,
                    SpellID.CHAIN_LIGHTNING: 30,
                }
                self.mana = max(0, self.mana - _spell_costs.get(int(self.rspell), 6))
            dmg = 10 + self.base_mag // 4 + self.rng.randint(0, 5)
            self.pmode = PlayerMode.PM_SPELL
        else:
            if self.realistic:
                eq_w = self.items[self.inv_body[EquipSlot.LEFTHAND]] if self.inv_body[EquipSlot.LEFTHAND] >= 0 else None
                pl_hit = eq_w.pl_to_hit if eq_w is not None else 0
                to_hit = max(0.55, min(0.95, (50 + self.base_dex // 2 + self.plevel * 2 + pl_hit - target.mlvl * 2) / 100.0))
                if self.rng.random() > to_hit:
                    self.pmode = PlayerMode.PM_RATTACK if is_bow else PlayerMode.PM_ATTACK
                    return
            dmg = self.rng.randint(min_d, max_d)
            if self.realistic and self.inv_body[EquipSlot.LEFTHAND] >= 0:
                eq_w = self.items[self.inv_body[EquipSlot.LEFTHAND]]
                mname = target.name.lower()
                is_undead = any(s in mname for s in ("skeleton", "zombie", "ghoul", "black death", "corpse", "burning dead"))
                is_animal = any(s in mname for s in ("scavenger", "acid", "spitter", "plague eater", "shadow beast"))
                if eq_w.itype == ItemType.MACE:
                    if is_undead:
                        dmg = max(1, (dmg * 3) // 2)
                    elif is_animal:
                        dmg = max(1, dmg // 2)
                elif eq_w.itype in {ItemType.SWORD, ItemType.AXE}:
                    if is_animal:
                        dmg = max(1, (dmg * 3) // 2)
                    elif is_undead:
                        dmg = max(1, dmg // 2)
            self.pmode = PlayerMode.PM_RATTACK if is_bow else PlayerMode.PM_ATTACK
            self._swing_counter += 1
            if not is_bow and self._swing_counter % 2 == 0:
                self._wear_slot(EquipSlot.LEFTHAND)
        target.hp -= dmg
        if target.hp <= 0:
            target.hp = 0
            target.mode = MonsterMode.DEATH
            self._grant_xp(target.xp, mlvl=target.mlvl)
            if self.realistic and "fallen" in target.name.lower():
                for ally in fmap.monsters:
                    if ally.mode != MonsterMode.DEATH and "fallen" in ally.name.lower() and not ally.is_shaman:
                        if max(abs(ally.x - target.x), abs(ally.y - target.y)) <= 5:
                            ally.flee_ticks = 25
            if self.realistic and target.unique:
                self._spawn_boss_loot(fmap, target)
            elif self.realistic:
                self._spawn_mob_loot(fmap, target)
            if target.name.lower() == "diablo":
                self._on_diablo_slain()
        else:
            target.mode = MonsterMode.HIT_RECOVERY

    def _spawn_random_equipment(
        self,
        fmap: _FloorMap,
        x: int,
        y: int,
        *,
        base_lvl: int,
        force_magic: bool = False,
        allow_unique: bool = False,
    ) -> _SimItem:
        """Spawn a DevilutionX-style class-agnostic gear drop (Weapon/Armor/Shield/Helm/Ring/Amulet)."""
        eff_lvl = min(30, base_lvl + self.difficulty * 8)
        is_unique = allow_unique and self.rng.random() < 0.15
        is_magic = is_unique or force_magic or (self.rng.random() < (0.30 + min(0.30, eff_lvl * 0.015)))
        quality = ItemQuality.UNIQUE if is_unique else (ItemQuality.MAGIC if is_magic else ItemQuality.NORMAL)

        cat = self.rng.choices(
            ["sword", "mace", "axe", "bow", "staff", "armor", "shield", "helm", "ring", "amulet"],
            weights=[12, 10, 8, 12, 10, 14, 10, 10, 8, 6] if is_magic else [14, 12, 10, 14, 10, 16, 12, 12, 0, 0],
            k=1,
        )[0]

        pl_dam = 0
        pl_hit = 0
        pl_ac = 0
        pl_hp = 0
        pl_mana = 0
        pl_fr = 0
        pl_lr = 0
        pl_mr = 0
        pl_str = 0
        pl_dex = 0
        pl_mag = 0
        pl_vit = 0
        flags = 0
        iname = ""
        val = 120 + eff_lvl * 35

        if cat in {"sword", "mace", "axe", "bow"}:
            if cat == "sword":
                bname, min_d, max_d, dur, r_str, r_dex = (
                    ("Bastard Sword", 6, 15, 60, 50, 0) if eff_lvl >= 10 else (("Broad Sword", 4, 12, 48, 40, 0) if eff_lvl >= 4 else ("Sabre", 2, 8, 36, 17, 0))
                )
                itype = ItemType.SWORD
            elif cat == "mace":
                bname, min_d, max_d, dur, r_str, r_dex = (
                    ("War Hammer", 5, 11, 50, 50, 0) if eff_lvl >= 9 else (("Morning Star", 2, 10, 40, 26, 0) if eff_lvl >= 3 else ("Mace", 2, 7, 32, 16, 0))
                )
                itype = ItemType.MACE
            elif cat == "axe":
                bname, min_d, max_d, dur, r_str, r_dex = (
                    ("Great Axe", 12, 30, 75, 80, 0) if eff_lvl >= 10 else ("Battle Axe", 8, 22, 60, 55, 0)
                )
                itype = ItemType.AXE
            else:
                bname, min_d, max_d, dur, r_str, r_dex = (
                    ("Long War Bow", 4, 14, 60, 0, 80) if eff_lvl >= 10 else (("Long Bow", 3, 10, 40, 0, 50) if eff_lvl >= 4 else ("Hunter's Bow", 2, 6, 36, 0, 30))
                )
                itype = ItemType.BOW
            if is_magic:
                affix_roll = self.rng.random()
                if affix_roll < 0.45:
                    pl_dam = 20 + eff_lvl * 2
                    pl_hit = 10 + eff_lvl
                    iname = f"Knight's {bname}" if cat != "bow" else f"Deadly {bname}"
                elif affix_roll < 0.75:
                    pl_dam = 25 + eff_lvl * 2
                    iname = f"Ruthless {bname}"
                else:
                    pl_hit = 15 + eff_lvl
                    pl_mag = 5 + eff_lvl // 2
                    iname = f"Strange {bname} of Sorcery"
                val += 400 + eff_lvl * 80
            return self._alloc_item(
                name=bname, iname=iname, itype=itype, durability=dur, max_dur=dur,
                min_dam=min_d, max_dam=max_d, pl_dam=pl_dam, pl_to_hit=pl_hit, pl_mag=pl_mag,
                min_str=r_str, min_dex=r_dex, magical=quality, identified=not is_magic, value=val, x=x, y=y,
            )

        if cat == "staff":
            sp = self.rng.choice([
                SpellID.FIREBOLT, SpellID.CHARGED_BOLT, SpellID.HOLY_BOLT, SpellID.HEALING,
                SpellID.LIGHTNING, SpellID.FIREBALL, SpellID.CHAIN_LIGHTNING,
            ])
            sp_label = {
                SpellID.FIREBOLT: "Firebolt", SpellID.CHARGED_BOLT: "Charged Bolt",
                SpellID.HOLY_BOLT: "Holy Bolt", SpellID.HEALING: "Healing",
                SpellID.LIGHTNING: "Lightning", SpellID.FIREBALL: "Fireball",
                SpellID.CHAIN_LIGHTNING: "Chain Lightning",
            }[sp]
            chg = 20 + self.rng.randint(0, 12)
            return self._alloc_item(
                name="Long Staff", iname=f"Staff of {sp_label}" if is_magic else "",
                itype=ItemType.STAFF, durability=30, max_dur=30, min_dam=3, max_dam=7,
                spell=sp, charges=chg, max_charges=chg, magical=ItemQuality.MAGIC if is_magic else ItemQuality.NORMAL,
                identified=not is_magic, value=350 + eff_lvl * 55, x=x, y=y,
            )

        if cat == "armor":
            if eff_lvl >= 11:
                bname, itype, ac, dur, r_str = "Plate Mail", ItemType.HEAVY_ARMOR, 42 + eff_lvl, 75, 75
            elif eff_lvl >= 6:
                bname, itype, ac, dur, r_str = "Chain Mail", ItemType.MEDIUM_ARMOR, 24 + eff_lvl, 55, 45
            elif eff_lvl >= 3:
                bname, itype, ac, dur, r_str = "Ring Mail", ItemType.MEDIUM_ARMOR, 16 + eff_lvl, 40, 25
            else:
                bname, itype, ac, dur, r_str = "Leather Armor", ItemType.LIGHT_ARMOR, 10 + eff_lvl, 28, 0
            if is_magic:
                roll = self.rng.random()
                if roll < 0.45:
                    pl_ac = 25 + eff_lvl * 2
                    iname = f"Awesome {bname}"
                elif roll < 0.75:
                    res = 20 + eff_lvl
                    pl_fr, pl_lr, pl_mr = res, res, res
                    iname = f"{bname} of Resistance"
                else:
                    pl_hp = 20 + eff_lvl * 2
                    pl_ac = 15
                    iname = f"Saintly {bname} of Life"
                val += 450 + eff_lvl * 90
            return self._alloc_item(
                name=bname, iname=iname, itype=itype, durability=dur, max_dur=dur,
                ac=ac, pl_ac=pl_ac, pl_hp=pl_hp, pl_fr=pl_fr, pl_lr=pl_lr, pl_mr=pl_mr,
                min_str=r_str, magical=quality, identified=not is_magic, value=val, x=x, y=y,
            )

        if cat == "shield":
            bname, ac, dur, r_str = (
                ("Tower Shield", 16 + eff_lvl // 2, 50, 50) if eff_lvl >= 8 else (("Large Shield", 9 + eff_lvl // 2, 36, 25) if eff_lvl >= 3 else ("Buckler", 4 + eff_lvl // 2, 24, 0))
            )
            if is_magic:
                if self.rng.random() < 0.55:
                    pl_ac = 18 + eff_lvl
                    flags = 0x00008000
                    iname = f"{bname} of Blocking"
                else:
                    res = 18 + eff_lvl
                    pl_fr, pl_lr, pl_mr = res, res, res
                    iname = f"{bname} of Resist All"
                val += 350 + eff_lvl * 60
            return self._alloc_item(
                name=bname, iname=iname, itype=ItemType.SHIELD, durability=dur, max_dur=dur,
                ac=ac, pl_ac=pl_ac, pl_fr=pl_fr, pl_lr=pl_lr, pl_mr=pl_mr, flags=flags,
                min_str=r_str, magical=quality, identified=not is_magic, value=val, x=x, y=y,
            )

        if cat == "helm":
            bname, ac, dur, r_str = (
                ("Full Helm", 10 + eff_lvl // 2, 45, 35) if eff_lvl >= 7 else (("Helm", 6 + eff_lvl // 2, 30, 20) if eff_lvl >= 3 else ("Cap", 3 + eff_lvl // 2, 20, 0))
            )
            if is_magic:
                if self.rng.random() < 0.5:
                    pl_ac = 15 + eff_lvl
                    pl_vit = 5 + eff_lvl // 2
                    iname = f"Fine {bname} of Vitality"
                else:
                    pl_mag = 8 + eff_lvl // 2
                    pl_mana = 15 + eff_lvl
                    iname = f"{bname} of the Mind"
                val += 300 + eff_lvl * 55
            return self._alloc_item(
                name=bname, iname=iname, itype=ItemType.HELM, durability=dur, max_dur=dur,
                ac=ac, pl_ac=pl_ac, pl_vit=pl_vit, pl_mag=pl_mag, pl_mana=pl_mana,
                min_str=r_str, magical=quality, identified=not is_magic, value=val, x=x, y=y,
            )

        # Ring or Amulet (always magic)
        itype = ItemType.RING if cat == "ring" else ItemType.AMULET
        bname = "Ring" if cat == "ring" else "Amulet"
        j_roll = self.rng.random()
        if j_roll < 0.40:
            res = 18 + eff_lvl
            pl_fr, pl_lr, pl_mr = res, res, res
            iname = f"{bname} of Resist All"
        elif j_roll < 0.70:
            pl_str = 6 + eff_lvl // 2
            pl_dex = 6 + eff_lvl // 2
            pl_vit = 5 + eff_lvl // 2
            iname = f"{bname} of the Zodiac"
        else:
            pl_hp = 18 + eff_lvl * 2
            pl_mana = 18 + eff_lvl * 2
            iname = f"Dragon's {bname} of Life"
        return self._alloc_item(
            name=bname, iname=iname, itype=itype, durability=0, max_dur=0,
            pl_fr=pl_fr, pl_lr=pl_lr, pl_mr=pl_mr, pl_str=pl_str, pl_dex=pl_dex,
            pl_vit=pl_vit, pl_hp=pl_hp, pl_mana=pl_mana,
            magical=quality, identified=False, value=500 + eff_lvl * 90, x=x, y=y,
        )

    def _spawn_consumable(self, fmap: _FloorMap, x: int, y: int, *, base_lvl: int) -> None:
        roll = self.rng.random()
        if roll < 0.36:
            if base_lvl >= 6 or self.difficulty > 0:
                it = self._alloc_item(name="Potion of Full Healing", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_FULLHEAL, value=100, x=x, y=y)
            else:
                it = self._alloc_item(name="Potion of Healing", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_HEAL, value=50, x=x, y=y)
        elif roll < 0.56:
            if base_lvl >= 6 or self.difficulty > 0:
                it = self._alloc_item(name="Potion of Full Mana", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_FULLMANA, value=100, x=x, y=y)
            else:
                it = self._alloc_item(name="Potion of Mana", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_MANA, value=50, x=x, y=y)
        elif roll < 0.74:
            if base_lvl >= 9 or self.difficulty > 0:
                it = self._alloc_item(name="Potion of Full Rejuvenation", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_FULLREJUV, value=160, x=x, y=y)
            else:
                it = self._alloc_item(name="Potion of Rejuvenation", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_REJUV, value=100, x=x, y=y)
        elif roll < 0.88:
            it = self._alloc_item(name="Scroll of Identify", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_SCROLL, spell=SpellID.IDENTIFY, value=100, x=x, y=y)
        else:
            pool = [SpellID.FIREBOLT, SpellID.CHARGED_BOLT, SpellID.HOLY_BOLT, SpellID.HEALING]
            if base_lvl >= 4 or self.difficulty > 0:
                pool.extend([SpellID.LIGHTNING, SpellID.FIREBALL, SpellID.MANA_SHIELD, SpellID.STONE_CURSE])
            if base_lvl >= 8 or self.difficulty > 0:
                pool.extend([SpellID.CHAIN_LIGHTNING, SpellID.BONE_SPIRIT])
            sp = self.rng.choice(pool)
            sp_names = {
                SpellID.FIREBOLT: "Book of Firebolt", SpellID.CHARGED_BOLT: "Book of Charged Bolt",
                SpellID.HOLY_BOLT: "Book of Holy Bolt", SpellID.HEALING: "Book of Healing",
                SpellID.LIGHTNING: "Book of Lightning", SpellID.FIREBALL: "Book of Fireball",
                SpellID.MANA_SHIELD: "Book of Mana Shield", SpellID.STONE_CURSE: "Book of Stone Curse",
                SpellID.CHAIN_LIGHTNING: "Book of Chain Lightning", SpellID.BONE_SPIRIT: "Book of Bone Spirit",
            }
            min_mag = {
                SpellID.FIREBOLT: 15, SpellID.CHARGED_BOLT: 15, SpellID.HOLY_BOLT: 17, SpellID.HEALING: 17,
                SpellID.LIGHTNING: 20, SpellID.FIREBALL: 28, SpellID.MANA_SHIELD: 25, SpellID.STONE_CURSE: 24,
                SpellID.CHAIN_LIGHTNING: 34, SpellID.BONE_SPIRIT: 32,
            }[sp]
            it = self._alloc_item(
                name=sp_names[sp], itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_BOOK,
                spell=sp, min_mag=min_mag, value=450, x=x, y=y,
            )
        fmap.ground_items.append(it.id)

    def _spawn_mob_loot(self, fmap: _FloorMap, target: _SimMonster) -> None:
        """DevilutionX-like regular monster drop table (~30% drop rate across potions, scrolls, books, and gear)."""
        if self.rng.random() >= 0.30:
            return
        base_lvl = ((self.currlevel - 1) % 16) + 1
        if self.rng.random() < 0.65:
            self._spawn_consumable(fmap, target.x, target.y, base_lvl=base_lvl)
        else:
            it = self._spawn_random_equipment(fmap, target.x, target.y, base_lvl=base_lvl)
            fmap.ground_items.append(it.id)

    def _spawn_boss_loot(self, fmap: _FloorMap, target: _SimMonster) -> None:
        """Drop DevilutionX-style Unique/Magic gear and boss potions when a Unique or Quest boss is slain."""
        base_lvl = ((self.currlevel - 1) % 16) + 1
        tname = target.name.lower()
        if "butcher" in tname:
            pot = self._alloc_item(
                name="Potion of Full Healing", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_FULLHEAL, value=100, x=target.x, y=target.y
            )
            fmap.ground_items.append(pot.id)
            if self.rng.random() < 0.25:
                cleaver = self._alloc_item(
                    name="Cleaver", iname="The Butcher's Cleaver", itype=ItemType.AXE,
                    durability=14, max_dur=14, min_dam=4, max_dam=24, pl_dam=25,
                    magical=ItemQuality.UNIQUE, identified=False, value=1200, x=target.x, y=target.y,
                )
                fmap.ground_items.append(cleaver.id)
                return
        elif "leoric" in tname:
            pot = self._alloc_item(
                name="Potion of Full Rejuvenation", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_FULLREJUV, value=160, x=target.x, y=target.y
            )
            fmap.ground_items.append(pot.id)
            if self.rng.random() < 0.25:
                crown = self._alloc_item(
                    name="Crown", iname="Undead Crown", itype=ItemType.HELM,
                    durability=50, max_dur=50, ac=12, pl_ac=15, pl_hp=15,
                    magical=ItemQuality.UNIQUE, identified=False, value=1500, x=target.x, y=target.y,
                )
                fmap.ground_items.append(crown.id)
                return
        elif "lazarus" in tname or "diablo" in tname:
            pot = self._alloc_item(
                name="Potion of Full Rejuvenation", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_FULLREJUV, value=160, x=target.x, y=target.y
            )
            fmap.ground_items.append(pot.id)
        elif self.rng.random() < 0.45:
            self._spawn_consumable(fmap, target.x, target.y, base_lvl=base_lvl)

        drops = 2 if ("leoric" in tname or "butcher" in tname or "lazarus" in tname or "diablo" in tname) else 1
        for _ in range(drops):
            it = self._spawn_random_equipment(
                fmap, target.x, target.y, base_lvl=base_lvl, force_magic=True, allow_unique=True
            )
            fmap.ground_items.append(it.id)

    def _spawn_container_loot(self, fmap: _FloorMap, obj: _SimObject) -> None:
        roll = self.rng.random()
        if obj.otype == ObjectId.OBJ_WEAPONRACK:
            it = self._alloc_item(
                name="Morning Star" if self.currlevel >= 2 else "Mace",
                itype=ItemType.MACE,
                durability=28,
                max_dur=28,
                min_dam=4 + self.currlevel,
                max_dam=8 + self.currlevel,
                value=150,
                x=obj.x,
                y=obj.y,
            )
            fmap.ground_items.append(it.id)
        elif roll < 0.55:
            pot = self._alloc_item(
                name="Potion of Healing", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_HEAL, value=50, x=obj.x, y=obj.y
            )
            fmap.ground_items.append(pot.id)
        elif roll < 0.75:
            sc = self._alloc_item(
                name="Scroll of Identify", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_SCROLL, spell=SpellID.IDENTIFY, value=100, x=obj.x, y=obj.y
            )
            fmap.ground_items.append(sc.id)
        else:
            arm = self._alloc_item(
                name="Leather Armor", itype=ItemType.LIGHT_ARMOR, durability=24, max_dur=24, ac=11, value=180, x=obj.x, y=obj.y
            )
            fmap.ground_items.append(arm.id)

    def _refresh_pepin_stock(self) -> None:
        self.store_stock.clear()
        for name, misc_id, spell, val in (
            ("Potion of Healing", ItemMiscId.IMISC_HEAL, SpellID.NULL, 60),
            ("Potion of Full Rejuvenation", ItemMiscId.IMISC_FULLREJUV, SpellID.NULL, 160),
            ("Scroll of Identify", ItemMiscId.IMISC_SCROLL, SpellID.IDENTIFY, 90),
        ):
            it = self._alloc_item(name=name, itype=ItemType.MISC, misc_id=misc_id, spell=spell, value=val)
            self.store_stock.append(it.id)

    def _refresh_griswold_stock(self) -> None:
        self.store_stock.clear()
        stock = (
            ("Cap", ItemType.HELM, 2, 15, 0, 0, 30),
            ("Rags", ItemType.LIGHT_ARMOR, 4, 18, 0, 0, 35),
            ("Cloak", ItemType.LIGHT_ARMOR, 6, 20, 0, 0, 65),
            ("Buckler", ItemType.SHIELD, 4, 16, 0, 0, 55),
            ("Skull Cap", ItemType.HELM, 4, 20, 0, 0, 95),
            ("Quilted Armor", ItemType.LIGHT_ARMOR, 8, 24, 0, 0, 150),
            ("Club", ItemType.MACE, 0, 20, 2, 5, 40),
            ("Short Bow", ItemType.BOW, 0, 30, 2, 5, 100),
        )
        for name, itype, ac, dur, min_d, max_d, val in stock:
            it = self._alloc_item(
                name=name,
                itype=itype,
                ac=ac,
                durability=dur,
                max_dur=dur,
                min_dam=min_d,
                max_dam=max_d,
                value=val,
            )
            self.store_stock.append(it.id)

    def _find_identify_scroll(self) -> tuple[str, int] | None:
        for i, iid in enumerate(self.inv_list):
            if iid >= 0 and self.items[iid].spell == SpellID.IDENTIFY:
                return ("inv", i)
        for i, iid in enumerate(self.spd_list):
            if iid >= 0 and self.items[iid].spell == SpellID.IDENTIFY:
                return ("spd", i)
        return None

    def _remove_slot(self, kind: str, idx: int) -> None:
        if kind == "inv":
            self.inv_list[idx] = -1
        elif kind == "spd":
            self.spd_list[idx] = -1

    def _consume_item(self, iid: int, *, belt_slot: int | None = None) -> None:
        it = self.items.get(iid)
        if it is None:
            return
        if it.misc_id == ItemMiscId.IMISC_HEAL:
            self.hp = min(self.max_hp, self.hp + max(18, int(self.max_hp * 0.42)))
        elif it.misc_id == ItemMiscId.IMISC_FULLHEAL:
            self.hp = self.max_hp
        elif it.misc_id == ItemMiscId.IMISC_MANA:
            self.mana = min(self.max_mana, self.mana + max(15, int(self.max_mana * 0.45)))
        elif it.misc_id in {ItemMiscId.IMISC_REJUV, ItemMiscId.IMISC_FULLREJUV}:
            self.hp = self.max_hp
            self.mana = self.max_mana
        elif it.spell == SpellID.IDENTIFY:
            # Auto-identify first unidentified non-misc item in inv/body
            for cand_id in list(self.inv_list) + list(self.inv_body):
                if cand_id >= 0 and not self.items[cand_id].identified:
                    self.items[cand_id].identified = True
                    break
        if belt_slot is not None:
            self.spd_list[belt_slot] = -1
        else:
            for i, v in enumerate(self.spd_list):
                if v == iid:
                    self.spd_list[i] = -1
                    return
            for i, v in enumerate(self.inv_list):
                if v == iid:
                    self.inv_list[i] = -1
                    return

    def _wear_slot(self, slot: int) -> None:
        iid = self.inv_body[slot]
        if iid < 0:
            return
        it = self.items.get(iid)
        if it is None or it.max_dur == DUR_INDESTRUCTIBLE:
            return
        if it.durability > 0:
            it.durability -= 1

    def _grant_xp(self, base_xp: int, mlvl: int = 1) -> None:
        if self.plevel >= MAX_PLAYER_LEVEL:
            return
        scaled = int(base_xp * (1.0 + (mlvl - self.plevel) / 10.0))
        scaled = max(0, scaled)
        mp_cap = self.plevel * 200
        gained = min(scaled, mp_cap)
        self.xp = min(MAX_EXPERIENCE, self.xp + gained)
        while self.plevel < MAX_PLAYER_LEVEL and self.xp >= EXP_LEVEL_THRESHOLDS[self.plevel]:
            self.plevel += 1
            self.stat_pts += 5
            hp_gain = 2 if self.hero_class in {HeroClass.WARRIOR, HeroClass.ROGUE} else 1
            mana_gain = 1 if self.hero_class == HeroClass.WARRIOR else 2
            self.max_hp += hp_gain
            self.hp = self.max_hp
            self.max_mana += mana_gain
            self.mana = self.max_mana
        if (
            self.nightmare_remakes > 0
            and self.difficulty == Difficulty.NIGHTMARE
            and self.plevel >= DIFFICULTY_MIN_LEVEL[Difficulty.HELL]
            and self.xp >= DIFFICULTY_MIN_XP[Difficulty.HELL]
        ):
            self._diablo_death_pending_advance = True

    def _descend_to(self, next_lvl: int) -> None:
        depth = self.difficulty * LEVELS_PER_DIFFICULTY + next_lvl
        if depth > self.max_depth_cap:
            return
        self.currlevel = next_lvl
        fmap = self._current_floor()
        self.px = fmap.spawn_x
        self.py = fmap.spawn_y
        self.futx = self.px
        self.futy = self.py
        self.pmode = PlayerMode.PM_STAND
        self._action_ticks_left = 0
        self._pending_walk_target = None
        self._pending_attack_target = None
        self._pending_operate_idx = None
        self._pending_get_item_id = None
        self.active_store = ""

    def _on_diablo_slain(self) -> None:
        if self.difficulty < Difficulty.HELL:
            next_diff = self.difficulty + 1
            min_lvl = DIFFICULTY_MIN_LEVEL[next_diff]
            min_xp = DIFFICULTY_MIN_XP[next_diff]
            if self.plevel >= min_lvl and self.xp >= min_xp:
                self._diablo_death_pending_advance = True
            elif self.difficulty == Difficulty.NIGHTMARE:
                # 3-Difficulty Ironman "Gate-Reopen" exception: remake Nightmare Caves/Hell (D25-D32) until clvl 30
                self._nightmare_remake_pending = True
            else:
                self._gate_blocked_stop = True

    def _apply_nightmare_remake(self) -> None:
        self._nightmare_remake_pending = False
        self.nightmare_remakes += 1
        for lvl in range(1, LEVELS_PER_DIFFICULTY + 1):
            self.floors.pop((Difficulty.NIGHTMARE, lvl), None)
        self._descend_to(9)

    def _advance_realistic_tick(self) -> None:
        if self.pmode == PlayerMode.PM_DEATH:
            return
        if self._action_ticks_left > 1:
            self._action_ticks_left -= 1
            return
        self._action_ticks_left = 0
        fmap = self._current_floor()
        if self.pmode in {
            PlayerMode.PM_WALK_NORTHWARDS,
            PlayerMode.PM_WALK_SOUTHWARDS,
            PlayerMode.PM_WALK_SIDEWAYS,
        }:
            self.px, self.py = self.futx, self.futy
            for trig in fmap.triggers:
                if (self.px, self.py) == (trig.x, trig.y) and trig.ttype == TriggerType.WM_DIABNEXTLVL:
                    self._descend_to(trig.lvl)
                    return
            if self._pending_operate_idx is not None:
                oidx = self._pending_operate_idx
                self._pending_operate_idx = None
                for obj in fmap.objects:
                    if obj.index == oidx and max(abs(obj.x - self.px), abs(obj.y - self.py)) <= 2:
                        if obj.otype in {ObjectId.OBJ_L1LDOOR, ObjectId.OBJ_L1RDOOR}:
                            obj.door_state = 1
                            obj.solid = False
                            obj.selectable = False
                        elif obj.otype in {
                            ObjectId.OBJ_BARREL,
                            ObjectId.OBJ_CHEST1,
                            ObjectId.OBJ_CHEST2,
                            ObjectId.OBJ_CHEST3,
                            ObjectId.OBJ_WEAPONRACK,
                            ObjectId.OBJ_ARMORSTAND,
                        } and not obj.used:
                            obj.used = True
                            obj.solid = False
                            obj.selectable = False
                            self._spawn_container_loot(fmap, obj)
                        self._pending_walk_target = None
                        self.pmode = PlayerMode.PM_STAND
                        return
            if self._pending_get_item_id is not None:
                iid = self._pending_get_item_id
                self._pending_get_item_id = None
                if iid in fmap.ground_items:
                    it = self.items[iid]
                    if max(abs(it.x - self.px), abs(it.y - self.py)) <= 2:
                        if self._add_to_inv_or_belt(it):
                            fmap.ground_items.remove(iid)
                        self._pending_walk_target = None
                        self.pmode = PlayerMode.PM_STAND
                        return
            if self._pending_attack_target is not None:
                midx = self._pending_attack_target
                target = next((m for m in fmap.monsters if m.index == midx and m.mode != MonsterMode.DEATH), None)
                if target is not None and max(abs(target.x - self.px), abs(target.y - self.py)) <= 1:
                    self._pending_walk_target = None
                    self.pmode = PlayerMode.PM_ATTACK
                    self._action_ticks_left = 8
                    return
            if self._pending_walk_target is not None and (self.px, self.py) != self._pending_walk_target:
                tx, ty = self._pending_walk_target
                step = self._next_step_toward(fmap, self.px, self.py, tx, ty)
                if step is not None:
                    self.futx, self.futy = step
                    self.pmode = PlayerMode.PM_WALK_SIDEWAYS
                    self._action_ticks_left = 7
                    return
            self._pending_walk_target = None
            self.pmode = PlayerMode.PM_STAND
            return

        if self.pmode in {PlayerMode.PM_ATTACK, PlayerMode.PM_RATTACK, PlayerMode.PM_SPELL}:
            if self._pending_attack_target is not None:
                midx = self._pending_attack_target
                self._pending_attack_target = None
                target = next((m for m in fmap.monsters if m.index == midx and m.mode != MonsterMode.DEATH), None)
                if target is not None:
                    is_bow = (
                        self.inv_body[EquipSlot.LEFTHAND] >= 0
                        and self.items[self.inv_body[EquipSlot.LEFTHAND]].itype == ItemType.BOW
                    )
                    use_charges = (
                        self.pmode == PlayerMode.PM_SPELL
                        and self.rspl_type == SpellType.CHARGES
                        and self.inv_body[EquipSlot.LEFTHAND] >= 0
                        and self.items[self.inv_body[EquipSlot.LEFTHAND]].charges > 0
                    )
                    _spell_costs = {
                        SpellID.FIREBOLT: 6,
                        SpellID.CHARGED_BOLT: 6,
                        SpellID.HOLY_BOLT: 7,
                        SpellID.LIGHTNING: 10,
                        SpellID.FIREBALL: 16,
                        SpellID.BONE_SPIRIT: 24,
                        SpellID.BLOOD_STAR: 25,
                        SpellID.CHAIN_LIGHTNING: 30,
                    }
                    sp_cost = _spell_costs.get(int(self.rspell), 0)
                    use_spell = (
                        self.pmode == PlayerMode.PM_SPELL
                        and sp_cost > 0
                        and bool(self.mem_spells & (1 << (int(self.rspell) - 1)))
                        and self.mana >= sp_cost
                    ) or use_charges
                    rng_lim = 7 if (is_bow or use_spell) else 1
                    if max(abs(target.x - self.px), abs(target.y - self.py)) <= rng_lim:
                        self._resolve_player_attack(fmap, target, is_bow=is_bow, use_spell=use_spell)
            self.pmode = PlayerMode.PM_STAND
            return

        self.pmode = PlayerMode.PM_STAND

    def _step_monsters(self) -> None:
        if self.currlevel == 0 or self.hp <= 0:
            return
        fmap = self._current_floor()
        choke_walls = sum(
            1 for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)) if (self.px + dx, self.py + dy) in fmap.solid
        )
        in_doorway = choke_walls >= 2

        adjacent_attackers = [
            m
            for m in fmap.monsters
            if m.mode != MonsterMode.DEATH and max(abs(m.x - self.px), abs(m.y - self.py)) <= 1
        ]
        # In a doorway choke, at most 1 monster can strike in melee
        max_strikers = 1 if in_doorway else len(adjacent_attackers)
        strikers = adjacent_attackers[:max_strikers]

        _, _, ac = self._player_stats()
        shield_iid = self.inv_body[EquipSlot.RIGHTHAND]
        shield_it = self.items.get(shield_iid) if shield_iid >= 0 else None
        has_shield = (
            shield_it is not None
            and shield_it.itype == ItemType.SHIELD
            and (shield_it.max_dur == DUR_INDESTRUCTIBLE or shield_it.durability > 0)
        )
        hits_taken = 0
        max_single_hit = 0
        blocked_hit = False
        can_block = (not self.realistic) or self.pmode not in {
            PlayerMode.PM_ATTACK,
            PlayerMode.PM_RATTACK,
            PlayerMode.PM_SPELL,
            PlayerMode.PM_GOTHIT,
        }
        for m in strikers:
            if self.realistic:
                if m.attack_cd > 0:
                    continue
                m.attack_cd = 15
            m.mode = MonsterMode.MELEE_ATTACK
            hit_chance = max(0.30, min(0.85, 0.70 + (m.mlvl * 2 - ac) * 0.012))
            if self.rng.random() > hit_chance:
                continue
            if has_shield and can_block:
                block_chance = 0.35 if self.hero_class == HeroClass.WARRIOR else 0.20
                if self.rng.random() < block_chance:
                    blocked_hit = True
                    if self.rng.random() < (0.50 if self.realistic else 0.35):
                        self._wear_slot(EquipSlot.RIGHTHAND)
                    continue
            raw_dmg = self.rng.randint(m.min_dam, m.max_dam)
            mitigated = max(1, raw_dmg - (ac // 4))
            self.hp -= mitigated
            hits_taken += 1
            if mitigated > max_single_hit:
                max_single_hit = mitigated
            wear_prob = 0.55 if self.realistic else 0.35
            if self.rng.random() < wear_prob:
                if self.realistic:
                    wear_candidates = [s for s in (EquipSlot.BODY, EquipSlot.HEAD, EquipSlot.RIGHTHAND) if self.inv_body[s] >= 0]
                    if wear_candidates:
                        self._wear_slot(self.rng.choice(wear_candidates))
                else:
                    self._wear_slot(EquipSlot.RIGHTHAND if self.inv_body[EquipSlot.RIGHTHAND] >= 0 else EquipSlot.BODY)
            if m.is_black_death:
                self.max_hp = max(1, self.max_hp - 1)
                self.hp = min(self.hp, self.max_hp)

        if self.realistic:
            for m in fmap.monsters:
                if m.mode == MonsterMode.DEATH or not m.is_ranged:
                    continue
                dist = max(abs(m.x - self.px), abs(m.y - self.py))
                if 2 <= dist <= 7 and m.attack_cd <= 0 and self._has_los(fmap, m.x, m.y, self.px, self.py):
                    m.attack_cd = 22
                    m.mode = MonsterMode.RANGED_ATTACK
                    if self.rng.random() < 0.65:
                        raw_dmg = self.rng.randint(m.min_dam, m.max_dam)
                        mname = m.name.lower()
                        is_spell_ranged = any(
                            kw in mname for kw in ("shaman", "acid", "witch", "advocate", "diablo", "viper")
                        )
                        if is_spell_ranged:
                            # Monster spells bypass physical AC in Diablo 1 (mitigated by resist)
                            r_mit = max(1, raw_dmg)
                        else:
                            r_mit = max(1, raw_dmg - (ac // 5))
                        self.hp -= r_mit
                        hits_taken += 1
                        if r_mit > max_single_hit:
                            max_single_hit = r_mit

        if self.hp <= 0:
            self.pmode = PlayerMode.PM_DEATH
            return
        if self.realistic:
            if max_single_hit >= self.plevel:
                self.pmode = PlayerMode.PM_GOTHIT
                self._action_ticks_left = 6
                self._pending_walk_target = None
                self._pending_attack_target = None
            elif blocked_hit and self.pmode == PlayerMode.PM_STAND:
                self.pmode = PlayerMode.PM_BLOCK
                self._action_ticks_left = 3
        elif hits_taken >= 2 and self.hp > 0:
            self.pmode = PlayerMode.PM_GOTHIT

        # Move non-adjacent aggroed monsters toward player
        occupied = {(self.px, self.py)} | {(m.x, m.y) for m in fmap.monsters if m.mode != MonsterMode.DEATH}
        for m in fmap.monsters:
            if self.realistic and m.attack_cd > 0:
                m.attack_cd -= 1
            if m.mode == MonsterMode.DEATH:
                continue
            if self.realistic and m.is_shaman and m.attack_cd <= 0:
                dead_fallen = next(
                    (
                        d for d in fmap.monsters
                        if d.mode == MonsterMode.DEATH and "fallen" in d.name.lower() and not d.is_shaman
                        and max(abs(d.x - m.x), abs(d.y - m.y)) <= 5 and (d.x, d.y) not in occupied
                    ),
                    None,
                )
                if dead_fallen is not None:
                    dead_fallen.mode = MonsterMode.STAND
                    dead_fallen.hp = dead_fallen.max_hp
                    occupied.add((dead_fallen.x, dead_fallen.y))
                    m.attack_cd = 35
                    continue
            if m in adjacent_attackers:
                continue
            dist = max(abs(m.x - self.px), abs(m.y - self.py))
            if self.realistic:
                if m.flee_ticks > 0:
                    m.flee_ticks -= 1
                    if self.tick % 6 != 0:
                        continue
                    best_flee = None
                    best_fd = dist
                    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                        nx, ny = m.x + dx, m.y + dy
                        if (nx, ny) not in occupied and self._is_walkable(fmap, nx, ny):
                            nd = max(abs(nx - self.px), abs(ny - self.py))
                            if nd > best_fd:
                                best_fd = nd
                                best_flee = (nx, ny)
                    if best_flee is not None:
                        occupied.discard((m.x, m.y))
                        m.x, m.y = best_flee
                        occupied.add(best_flee)
                        m.mode = MonsterMode.MOVE_SIDEWAYS
                    continue
                if m.is_ranged and dist <= 2:
                    if self.tick % 6 == 0:
                        best_kite = None
                        best_kd = dist
                        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                            nx, ny = m.x + dx, m.y + dy
                            if (nx, ny) not in occupied and self._is_walkable(fmap, nx, ny):
                                nd = max(abs(nx - self.px), abs(ny - self.py))
                                if nd > best_kd:
                                    best_kd = nd
                                    best_kite = (nx, ny)
                        if best_kite is not None:
                            occupied.discard((m.x, m.y))
                            m.x, m.y = best_kite
                            occupied.add(best_kite)
                            m.mode = MonsterMode.MOVE_SIDEWAYS
                    continue
                if m.is_ranged and 3 <= dist <= 6:
                    continue
                if self.tick % 7 != 0:
                    continue
            if dist <= 7:
                step = self._next_step_toward(fmap, m.x, m.y, self.px, self.py)
                if step is not None and step not in occupied:
                    occupied.discard((m.x, m.y))
                    m.x, m.y = step
                    occupied.add(step)
                    m.mode = MonsterMode.MOVE_SIDEWAYS
                else:
                    m.mode = MonsterMode.STAND

    def build_frame(self) -> game_pb2.FrameUpdate:
        fmap = self._current_floor()
        f = game_pb2.FrameUpdate()
        f.player = 0
        f.gameMode = 1
        f.gnDifficulty = self.difficulty
        f.currlevel = self.currlevel
        f.fps = 20
        f.cursor = self.cursor if self.realistic else 1
        f.chrflag = self.chrflag
        f.invflag = self.invflag
        f.qtextflag = self.qtextflag
        f.qtext = self.qtext

        p = f.playerData.add()
        p.pnum = 0
        p._pName = "DAIT-Hero"
        p._pClass = self.hero_class
        p._pLevel = self.plevel
        p._pExperience = self.xp
        p._pmode = self.pmode
        p.plrlevel = self.currlevel
        p._px = self.px
        p._py = self.py
        p._pfutx = self.futx if self.realistic else self.px
        p._pfuty = self.futy if self.realistic else self.py
        p._pRSpell = self.rspell
        p._pRsplType = self.rspl_type
        p._pMemSpells = self.mem_spells
        p._pAblSpells = self.abl_spells
        p._pStrength = self.base_str
        p._pBaseStr = self.base_str
        p._pMagic = self.base_mag
        p._pBaseMag = self.base_mag
        p._pDexterity = self.base_dex
        p._pBaseDex = self.base_dex
        p._pVitality = self.base_vit
        p._pBaseVit = self.base_vit
        p._pStatPts = self.stat_pts
        p._pHitPoints = display_to_raw_hp(self.hp)
        p._pMaxHP = display_to_raw_hp(self.max_hp)
        p._pMana = display_to_raw_hp(self.mana)
        p._pMaxMana = display_to_raw_hp(self.max_mana)
        p._pGold = self.gold
        p.HoldItem = self.hold_item
        min_d, max_d, ac = self._player_stats()
        p._pArmorClass = ac
        p._pIMinDam = min_d
        p._pIMaxDam = max_d
        p.InvBody.extend(self.inv_body)
        p.InvList.extend(self.inv_list)
        p.InvGrid.extend(self._compute_inv_grid())
        p.SpdList.extend(self.spd_list)

        # Visible tiles (`is_tile_on_screen`), cached per (px, py, chrflag)
        cache_key = (self.px, self.py, self.chrflag)
        cached_tiles = fmap.dpiece_cache.get(cache_key)
        if cached_tiles is None:
            offsets = _CHAR_PANEL_SCREEN_OFFSETS if self.chrflag else _NORMAL_SCREEN_OFFSETS
            solid = fmap.solid
            px = self.px
            py = self.py
            cached_tiles = []
            for ox, oy in offsets:
                x = px + ox
                y = py + oy
                if 0 <= x < self._map_size and 0 <= y < self._map_size:
                    is_sol = (x, y) in solid
                    cached_tiles.append(
                        data_pb2.TileData(
                            x=x,
                            y=y,
                            type=10 if is_sol else 1,
                            solid=is_sol,
                            stopMissile=is_sol,
                        )
                    )
            fmap.dpiece_cache[cache_key] = cached_tiles
        f.dPiece.extend(cached_tiles)

        # Triggers
        for trig in fmap.triggers:
            if is_tile_on_screen(self.px, self.py, trig.x, trig.y, char_panel_open=self.chrflag):
                f.triggerData.append(trig.to_proto())

        if self.inject_leaks and self.currlevel > 0:
            leak_trig = f.triggerData.add()
            leak_trig.lvl = 1
            leak_trig.x = 46
            leak_trig.y = 46
            leak_trig.type = TriggerType.WM_DIABSETLVL

        # Monsters & Objects
        for m in fmap.monsters:
            if is_tile_on_screen(self.px, self.py, m.x, m.y, char_panel_open=self.chrflag):
                f.monsterData.append(m.to_proto())
        for o in fmap.objects:
            if is_tile_on_screen(self.px, self.py, o.x, o.y, char_panel_open=self.chrflag):
                f.objectData.append(o.to_proto())

        # Items (owned + visible ground + store)
        emitted_items: set[int] = set()
        for iid in list(self.inv_body) + list(self.inv_list) + list(self.spd_list) + ([self.hold_item] if self.hold_item >= 0 else []):
            if iid >= 0 and iid in self.items and iid not in emitted_items:
                f.itemData.append(self.items[iid].to_proto(partial=False))
                emitted_items.add(iid)

        for gid in fmap.ground_items:
            it = self.items[gid]
            if is_tile_on_screen(self.px, self.py, it.x, it.y, char_panel_open=self.chrflag):
                f.groundItemID.append(gid)
                if gid not in emitted_items:
                    f.itemData.append(it.to_proto(partial=True))
                    emitted_items.add(gid)

        # Towners & Store UI
        if self.currlevel == 0:
            towners = (
                [
                    (0, 1, 62, 63, "Griswold"),
                    (1, 4, 55, 79, "Pepin"),
                    (2, 3, 55, 42, "Cain"),
                ]
                if self.realistic
                else [
                    (0, 1, 22, 22, "Griswold"),
                    (1, 4, 28, 22, "Pepin"),
                    (2, 3, 25, 28, "Cain"),
                ]
            )
            for tid, ttype, tx, ty, tname in towners:
                tw = f.townerData.add()
                tw.ID = tid
                if is_tile_on_screen(self.px, self.py, tx, ty, char_panel_open=self.chrflag):
                    tw._ttype = ttype
                    tw._tx = tx
                    tw._ty = ty
                    tw._tName = tname
                else:
                    tw._ttype = 0
                    tw._tx = -1
                    tw._ty = -1
                    tw._tName = ""

            gris_opts = (
                [StoreOption.REPAIR, StoreOption.BUYBASIC, StoreOption.SELL, StoreOption.EXIT]
                if self.realistic
                else [StoreOption.REPAIR, StoreOption.SELL, StoreOption.EXIT]
            )
            store_map = {
                "griswold_root": (1, gris_opts, []),
                "pepin_root": (3, [StoreOption.HEAL, StoreOption.BUYITEMS, StoreOption.EXIT], []),
                "cain_root": (5, [StoreOption.IDENTIFYANITEM, StoreOption.EXIT], []),
            }
            if self.active_store in store_map:
                stflag, opts, _ = store_map[self.active_store]
                f.stextflag = stflag
                f.storeOption.extend(opts)
            elif self.active_store == "griswold_repair":
                f.stextflag = 2
                f.storeOption.append(StoreOption.BACK)
                for iid in list(self.inv_body) + list(self.inv_list):
                    if iid >= 0 and self.items[iid].durability < self.items[iid].max_dur:
                        f.storeItems.append(iid)
            elif self.active_store in {"pepin_buy", "griswold_buy"}:
                f.stextflag = 4 if self.active_store == "pepin_buy" else 7
                f.storeOption.append(StoreOption.BACK)
                for sid in self.store_stock:
                    f.storeItems.append(sid)
                    if sid not in emitted_items:
                        f.itemData.append(self.items[sid].to_proto(partial=False))
                        emitted_items.add(sid)
            elif self.active_store == "cain_id":
                f.stextflag = 6
                f.storeOption.append(StoreOption.BACK)
                for iid in list(self.inv_body) + list(self.inv_list):
                    if iid >= 0 and not self.items[iid].identified:
                        f.storeItems.append(iid)

        return f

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

    async def __aenter__(self) -> InteractiveDAPIServer:
        await self.start()
        return self

    async def __aexit__(self, *args) -> None:
        await self.stop()

    async def _handle_conn(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        self._reset_world()
        try:
            while self.tick < self.max_ticks:
                frame = self.build_frame()
                msg = message_pb2.Message()
                msg.frameUpdate.CopyFrom(frame)
                await write_message_batch(writer, [msg])

                if self.pmode == PlayerMode.PM_DEATH:
                    break
                if (
                    self.difficulty == Difficulty.HELL
                    and self.currlevel == 16
                    and any(m.name.lower() == "diablo" and m.mode == MonsterMode.DEATH for m in self._current_floor().monsters)
                ):
                    break

                batch = await read_message_batch(reader)
                if batch is None:
                    break

                if self._gate_blocked_stop:
                    break

                if self._nightmare_remake_pending:
                    self._apply_nightmare_remake()
                    self.tick += 1
                    continue

                if self._diablo_death_pending_advance:
                    self._diablo_death_pending_advance = False
                    self.difficulty += 1
                    self.currlevel = 0
                    fmap = self._current_floor()
                    self.px = fmap.spawn_x
                    self.py = fmap.spawn_y
                    self.active_store = ""
                    self.tick += 1
                    continue

                if self.realistic:
                    self._advance_realistic_tick()
                else:
                    self.pmode = PlayerMode.PM_STAND
                issued_command = False
                for m in batch:
                    if m.WhichOneof("msg") != "command":
                        continue
                    cname = m.command.WhichOneof("command")
                    if cname == "setFPS":
                        self.received_commands.append("setFPS")
                        continue
                    if not issued_command:
                        self._apply_command(m.command)
                        issued_command = True

                self._step_monsters()
                self.tick += 1
        except (EOFError, OSError, ConnectionError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    def start_sync(self) -> game_pb2.FrameUpdate:
        """Reset world and return the initial FrameUpdate for fast in-process evaluation."""
        self._reset_world()
        return self.build_frame()

    def step_sync(self, commands: list[command_pb2.Command]) -> game_pb2.FrameUpdate | None:
        """Advance one simulation tick in-process without TCP/protobuf framing overhead."""
        if self.tick >= self.max_ticks or self.pmode == PlayerMode.PM_DEATH:
            return None
        if (
            self.difficulty == Difficulty.HELL
            and self.currlevel == 16
            and any(m.name.lower() == "diablo" and m.mode == MonsterMode.DEATH for m in self._current_floor().monsters)
        ):
            return None
        if self._gate_blocked_stop:
            return None

        if self._nightmare_remake_pending:
            self._apply_nightmare_remake()
            self.tick += 1
            return self.build_frame()

        if self._diablo_death_pending_advance:
            self._diablo_death_pending_advance = False
            self.difficulty += 1
            self.currlevel = 0
            fmap = self._current_floor()
            self.px = fmap.spawn_x
            self.py = fmap.spawn_y
            self.active_store = ""
            self.tick += 1
            return self.build_frame()

        if self.realistic:
            self._advance_realistic_tick()
        else:
            self.pmode = PlayerMode.PM_STAND

        issued_command = False
        for cmd in commands:
            cname = cmd.WhichOneof("command")
            if cname == "setFPS":
                self.received_commands.append("setFPS")
                continue
            if not issued_command:
                self._apply_command(cmd)
                issued_command = True

        self._step_monsters()
        self.tick += 1
        if self.tick >= self.max_ticks:
            return None
        return self.build_frame()
