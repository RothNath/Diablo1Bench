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
    pl_light: int = 0
    dmg_red: int = 0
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
            p._iPLLight = self.pl_light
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
    stone_ticks: int = 0
    hit_recovery_ticks: int = 0
    awake: bool = False
    pack_id: int = 0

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
    disarmed: bool = False
    unlock_tiles: tuple[tuple[int, int], ...] = ()

    def to_proto(self) -> data_pb2.ObjectData:
        o = data_pb2.ObjectData()
        o.index = self.index
        o.x = self.x
        o.y = self.y
        o.type = self.otype
        o.shrineType = self.shrine_type
        # Authentic DevilutionX wire format: doors report solid=False on ObjectData
        # (doorState==0 marks closed; tile dPiece.solid blocks movement).
        is_door = self.otype in {ObjectId.OBJ_L1LDOOR, ObjectId.OBJ_L1RDOOR}
        o.solid = False if is_door else self.solid
        o.doorState = self.door_state
        o.selectable = True if is_door else (self.selectable and not self.used)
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
class _SimMissile:
    x: float
    y: float
    dx: float
    dy: float
    step_mod: int
    ttl: int
    raw_dmg: int
    mlvl: int
    mname: str
    is_spell: bool
    r_hit_chance: float
    is_splash: bool


@dataclass
class _FloorMap:
    solid: set[tuple[int, int]]
    monsters: list[_SimMonster] = field(default_factory=list)
    objects: list[_SimObject] = field(default_factory=list)
    triggers: list[_SimTrigger] = field(default_factory=list)
    ground_items: list[int] = field(default_factory=list)
    grated: set[tuple[int, int]] = field(default_factory=set)
    acid_puddles: dict[tuple[int, int], int] = field(default_factory=dict)
    missiles: list[_SimMissile] = field(default_factory=list)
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
        realistic: bool = True,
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
        self._pending_attack_xy: tuple[int, int] | None = None
        self._attack_hit_tick: int = 0
        self._pending_operate_idx: int | None = None
        self._pending_get_item_id: int | None = None
        self._pending_talk_target: tuple[int, int] | None = None
        self._queued_action_cmd: tuple[int, command_pb2.Command] | None = None
        self._pending_scroll_cast: tuple[int, int] | None = None
        self.plevel = 1
        self.xp = 0
        self.gold = 200
        self.base_str = 30 if hero_class == HeroClass.WARRIOR else (20 if hero_class == HeroClass.ROGUE else 15)
        self.base_mag = 10 if hero_class == HeroClass.WARRIOR else (15 if hero_class == HeroClass.ROGUE else 35)
        self.base_dex = 20 if hero_class == HeroClass.WARRIOR else (30 if hero_class == HeroClass.ROGUE else 15)
        self.base_vit = 25 if hero_class == HeroClass.WARRIOR else 20
        self.stat_pts = 0
        self.max_hp = (70 if self.realistic else 64) if hero_class == HeroClass.WARRIOR else (54 if hero_class == HeroClass.ROGUE else 48)
        self.hp = self.max_hp
        self.max_mana = 20 if hero_class == HeroClass.WARRIOR else (28 if hero_class == HeroClass.ROGUE else 60)
        self.mana = self.max_mana
        self.mana_shield: bool = False
        self.rspell = SpellID.FIREBOLT if hero_class == HeroClass.SORCERER else SpellID.NULL
        self.rspl_type = 1 if hero_class == HeroClass.SORCERER else 0
        self.mem_spells = (1 << (SpellID.FIREBOLT - 1)) if hero_class == HeroClass.SORCERER else 0
        self.spell_levels: dict[int, int] = {int(SpellID.FIREBOLT): 1} if hero_class == HeroClass.SORCERER else {}
        self.abl_spells = (
            (1 << (SpellID.ITEM_REPAIR - 1))
            if hero_class == HeroClass.WARRIOR
            else ((1 << (SpellID.STAFF_RECHARGE - 1)) if hero_class == HeroClass.SORCERER else 0)
        )

        self.inv_body: list[int] = [-1] * 7
        self.inv_list: list[int] = [-1] * 40
        self._inv_anchors: dict[int, tuple[int, int, int, int]] = {}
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
                    name="Short Staff", iname="Short Staff of Charged Bolt", itype=ItemType.STAFF, misc_id=ItemMiscId.IMISC_STAFF,
                    spell=SpellID.CHARGED_BOLT, magical=ItemQuality.MAGIC, identified=True,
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
            if self.realistic:
                weapon = self._alloc_item(
                    name="Short Bow", itype=ItemType.BOW, durability=30, max_dur=30, min_dam=1, max_dam=4, value=100
                )
                armor = None
            else:
                weapon = self._alloc_item(
                    name="Short Bow", itype=ItemType.BOW, durability=30, max_dur=30, min_dam=5, max_dam=8, value=100
                )
                armor = self._alloc_item(
                    name="Quilted Armor", itype=ItemType.LIGHT_ARMOR, durability=22, max_dur=22, ac=6, value=80
                )
        elif self.hero_class == HeroClass.SORCERER:
            if self.realistic:
                weapon = self._alloc_item(
                    name="Short Staff", iname="Short Staff of Charged Bolt", itype=ItemType.STAFF, misc_id=ItemMiscId.IMISC_STAFF,
                    spell=SpellID.CHARGED_BOLT, magical=ItemQuality.MAGIC, identified=True,
                    durability=25, max_dur=25, charges=40, max_charges=40, min_dam=2, max_dam=4, value=120
                )
                armor = None
            else:
                weapon = self._alloc_item(
                    name="Gnarled Staff", itype=ItemType.STAFF, misc_id=ItemMiscId.IMISC_STAFF, spell=SpellID.FIREBOLT,
                    durability=28, max_dur=28, charges=40, max_charges=40, min_dam=3, max_dam=6, value=120
                )
                armor = self._alloc_item(
                    name="Rags", itype=ItemType.LIGHT_ARMOR, durability=20, max_dur=20, ac=4, value=50
                )
        else:
            if self.realistic:
                weapon = self._alloc_item(
                    name="Short Sword", itype=ItemType.SWORD, durability=28, max_dur=28, min_dam=2, max_dam=6, value=100
                )
                armor = self._alloc_item(
                    name="Buckler", itype=ItemType.SHIELD, durability=16, max_dur=16, ac=3, value=70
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
        if self.hero_class != HeroClass.WARRIOR and armor is not None:
            self.inv_body[EquipSlot.BODY] = armor.id

        starter_heals = 2 if self.realistic else 4
        for slot in range(starter_heals):
            pot = self._alloc_item(
                name="Potion of Healing", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_HEAL, value=50
            )
            self.spd_list[slot] = pot.id

        if self.hero_class == HeroClass.SORCERER:
            starter_manas = 2 if self.realistic else 1
            for m_off in range(starter_manas):
                mpot = self._alloc_item(
                    name="Potion of Mana", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_MANA, value=50
                )
                self.spd_list[starter_heals + m_off] = mpot.id

        scroll = self._alloc_item(
            name="Scroll of Identify", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_SCROLL, spell=SpellID.IDENTIFY, value=100
        )
        self.inv_list[0] = scroll.id
        self._inv_anchors[0] = (0, 0, 1, 1)

    @classmethod
    def _item_grid_size(cls, item: _SimItem | None) -> tuple[int, int]:
        if item is None:
            return (1, 1)
        if item.itype in {
            ItemType.LIGHT_ARMOR,
            ItemType.MEDIUM_ARMOR,
            ItemType.HEAVY_ARMOR,
            ItemType.AXE,
            ItemType.BOW,
            ItemType.STAFF,
        }:
            return (2, 3)
        if item.itype in {ItemType.SWORD, ItemType.MACE}:
            return (2, 3) if cls._is_two_handed(item) else (1, 3)
        if item.itype in {ItemType.HELM, ItemType.SHIELD}:
            return (2, 2)
        if item.misc_id == ItemMiscId.IMISC_BOOK:
            return (2, 2)
        return (1, 1)

    def _find_free_2d_rect(self, w: int, h: int, *, prefer_cell: int | None = None) -> tuple[int, int] | None:
        grid = self._compute_inv_grid()
        if prefer_cell is not None and 0 <= prefer_cell < 40:
            pr, pc = prefer_cell // 10, prefer_cell % 10
            if pr + h <= 4 and pc + w <= 10:
                if all(grid[(pr + dr) * 10 + (pc + dc)] < 0 for dr in range(h) for dc in range(w)):
                    return (pr, pc)
        for row in range(4 - h + 1):
            for col in range(10 - w + 1):
                if all(grid[(row + dr) * 10 + (col + dc)] < 0 for dr in range(h) for dc in range(w)):
                    return (row, col)
        return None

    def _place_in_inv(self, item: _SimItem, *, prefer_cell: int | None = None) -> bool:
        if not self.realistic:
            for idx, v in enumerate(self.inv_list):
                if v == -1:
                    self.inv_list[idx] = item.id
                    return True
            return False
        w, h = self._item_grid_size(item)
        rect = self._find_free_2d_rect(w, h, prefer_cell=prefer_cell)
        if rect is None:
            return False
        slot = next((i for i, v in enumerate(self.inv_list) if v == -1), None)
        if slot is None:
            return False
        self.inv_list[slot] = item.id
        self._inv_anchors[slot] = (rect[0], rect[1], w, h)
        return True

    def _remove_inv_slot(self, slot: int) -> None:
        self.inv_list[slot] = -1
        self._inv_anchors.pop(slot, None)

    def _add_to_inv_or_belt(self, item: _SimItem) -> bool:
        if item.itype == ItemType.GOLD:
            self.gold += max(0, int(item.value))
            # Authentic DevilutionX: picking up gold merges into an existing pack gold
            # stack (removing the ground ID without adding a new InvList entry).
            for iid_g in self.inv_list:
                if iid_g >= 0 and iid_g in self.items and self.items[iid_g].itype == ItemType.GOLD:
                    self.items[iid_g].value += max(0, int(item.value))
                    return True
            return self._place_in_inv(item)
        if item.misc_id in {ItemMiscId.IMISC_HEAL, ItemMiscId.IMISC_FULLHEAL, ItemMiscId.IMISC_MANA, ItemMiscId.IMISC_FULLMANA, ItemMiscId.IMISC_REJUV, ItemMiscId.IMISC_FULLREJUV}:
            for idx, v in enumerate(self.spd_list):
                if v == -1:
                    self.spd_list[idx] = item.id
                    return True
        return self._place_in_inv(item)

    def _compute_inv_grid(self) -> list[int]:
        if self.realistic:
            grid = [-1] * 40
            for slot, iid in enumerate(self.inv_list):
                if iid < 0 or slot >= 40:
                    continue
                anc = self._inv_anchors.get(slot)
                if anc is None:
                    # Fallback for any direct inv_list mutation
                    w, h = self._item_grid_size(self.items.get(iid))
                    r, c = slot // 10, slot % 10
                    if r + h <= 4 and c + w <= 10:
                        anc = (r, c, w, h)
                    else:
                        anc = (r, c, 1, 1)
                row, col, w, h = anc
                for dr in range(h):
                    for dc in range(w):
                        ci = (row + dr) * 10 + (col + dc)
                        if 0 <= ci < 40:
                            grid[ci] = slot + 1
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
        if self.realistic and ((lvl - 1) % 16) + 1 == 2:
            # Optional dead-end Butcher chamber in Room 3: route main path Room 2 -> Room 5 -> Room 4
            add_corridor_v(29, 16, 26, with_door=True)
        else:
            add_corridor_v(45, 16, 27, with_door=True)
        add_corridor_h(33, 43, 29, with_door=True)
        add_corridor_h(17, 26, 29, with_door=True)
        add_corridor_v(13, 33, 43, with_door=True)
        add_corridor_h(17, 26, 45, with_door=True)
        add_corridor_h(33, 43, 45, with_door=True)

        # Act-specific layout variation & pillars (realistic mode)
        base_lvl_geo = ((lvl - 1) % 16) + 1
        if self.realistic and base_lvl_geo != 16:
            if 9 <= base_lvl_geo <= 12:
                # Authentic Caves (L9-L12): NO doors, wide open 3-tile cavern passages between rooms
                objects = [o for o in objects if o.otype not in {ObjectId.OBJ_L1LDOOR, ObjectId.OBJ_L1RDOOR}]
                carve_rect(17, 11, 25, 13)
                carve_rect(34, 12, 42, 14)
                carve_rect(44, 17, 46, 26)
                carve_rect(34, 28, 42, 30)
                carve_rect(18, 28, 25, 30)
                carve_rect(12, 34, 14, 42)
                carve_rect(18, 44, 25, 46)
                carve_rect(34, 44, 42, 46)
                if floor_rng.random() < 0.6:
                    carve_rect(28, 17, 30, 25)
            elif 13 <= base_lvl_geo <= 15:
                # Authentic Hell (L13-L15): wide open chambers & long sightlines (minimal doors)
                objects = [o for o in objects if o.otype not in {ObjectId.OBJ_L1LDOOR, ObjectId.OBJ_L1RDOOR}]
                carve_rect(17, 11, 25, 13)
                carve_rect(34, 27, 41, 31)
                carve_rect(34, 44, 41, 46)
                carve_rect(44, 17, 46, 26)
                if floor_rng.random() < 0.5:
                    carve_rect(28, 17, 30, 25)
            else:
                # Cathedral (L1-L4) & Catacombs (L5-L8): open double-room hall (Room 4 <-> Room 5)
                carve_rect(34, 27, 41, 31)
                objects = [o for o in objects if (o.x, o.y) != (38, 29)]
                if base_lvl_geo in {2, 3, 4}:
                    # Second open connector (Room 7 <-> Room 8) on Cathedral L2-L4
                    carve_rect(34, 44, 41, 46)
                    objects = [o for o in objects if (o.x, o.y) != (38, 45)]
                elif base_lvl_geo >= 5 and floor_rng.random() < 0.6:
                    # Extra seeded Catacombs loop corridor
                    add_corridor_v(29, 17, 25, with_door=True)

        # Pillars in rooms (authentic Cathedral 2x2 spaced pillar clusters + jittered center pillars)
        pillar_bases = ((28, 12), (45, 13), (45, 29), (28, 29), (28, 45), (45, 45))
        keep_clear = {(11, 12), (10, 12), (49, 48), (49, 12)}
        for px_p, py_p in pillar_bases:
            if self.realistic:
                px_p += floor_rng.randint(-1, 1)
                py_p += floor_rng.randint(-1, 1)
            if (px_p, py_p) not in keep_clear:
                solid.add((px_p, py_p))
        if self.realistic and 1 <= base_lvl_geo <= 8:
            # Add spaced 2x2 pillar quads inside larger Cathedral/Catacombs chambers
            # for authentic sightline breaks and kiting geometry.
            for r_idx in (1, 3, 4, 7):
                rx1, ry1, rx2, ry2 = room_specs[r_idx]
                if (rx2 - rx1) >= 9 and (ry2 - ry1) >= 9:
                    for qx, qy in (
                        (rx1 + 3, ry1 + 3),
                        (rx2 - 3, ry1 + 3),
                        (rx1 + 3, ry2 - 3),
                        (rx2 - 3, ry2 - 3),
                    ):
                        if (qx, qy) not in keep_clear and not any(o.x == qx and o.y == qy for o in objects):
                            solid.add((qx, qy))

        # Barrels, chests & weapon racks
        grated: set[tuple[int, int]] = set()
        if self.realistic:
            for gx, gy in ((21, 10), (38, 28), (21, 27), (38, 11)):
                if (gx, gy) in solid:
                    grated.add((gx, gy))
        for bx, by, otype in (
            (10, 14, ObjectId.OBJ_BARREL),
            (25, 9, ObjectId.OBJ_BARREL),
            (32, 15, ObjectId.OBJ_CHEST1),
            (42, 26, ObjectId.OBJ_BARREL),
            (26, 32, ObjectId.OBJ_WEAPONRACK),
            (12, 26, ObjectId.OBJ_TCHEST2 if (self.realistic and lvl >= 2) else ObjectId.OBJ_CHEST2),
            (11, 43, ObjectId.OBJ_BARREL),
            (31, 47, ObjectId.OBJ_TCHEST1 if (self.realistic and lvl >= 3) else ObjectId.OBJ_CHEST1),
            (48, 43, ObjectId.OBJ_WEAPONRACK),
        ):
            if (bx, by) not in solid:
                objects.append(_SimObject(index=oidx, x=bx, y=by, otype=otype, solid=True))
                oidx += 1

        # Shrines & fountains
        if self.realistic:
            shrine_pool = (
                (ObjectId.OBJ_SHRINEL, ShrineType.DIVINE),
                (ObjectId.OBJ_SHRINEL, ShrineType.HIDDEN),
                (ObjectId.OBJ_SHRINER, ShrineType.MYSTERIOUS),
                (ObjectId.OBJ_SHRINEL, ShrineType.QUIET),
                (ObjectId.OBJ_SHRINER, ShrineType.CREEPY),
                (ObjectId.OBJ_SHRINER, ShrineType.FASCINATING),
                (ObjectId.OBJ_GOATSHRINE, ShrineType.SACRED),
            )
            shrine_spots = [(46, 11), (14, 31), (31, 43)]
            floor_rng.shuffle(shrine_spots)
            for sx_s, sy_s in shrine_spots[: floor_rng.randint(1, 2)]:
                if (sx_s, sy_s) not in solid:
                    s_oid, s_type = floor_rng.choice(shrine_pool)
                    objects.append(_SimObject(index=oidx, x=sx_s, y=sy_s, otype=s_oid, shrine_type=s_type, solid=False))
                    oidx += 1
            # Authentic Diablo 1 Bookshelves (1-2 per floor on L1-L15 -> drop floor-appropriate Spell Books)
            if base_lvl_geo <= 15:
                book_spots = [(12, 10), (31, 26), (12, 42)]
                floor_rng.shuffle(book_spots)
                for bx_s, by_s in book_spots[: floor_rng.randint(1, 2)]:
                    if (bx_s, by_s) not in solid and not any(o.x == bx_s and o.y == by_s for o in objects):
                        objects.append(_SimObject(index=oidx, x=bx_s, y=by_s, otype=ObjectId.OBJ_BOOKSHELF, solid=True))
                        oidx += 1
            if floor_rng.random() < 0.12:
                ftn_oid = floor_rng.choice((ObjectId.OBJ_BLOODFTN, ObjectId.OBJ_PURIFYINGFTN))
                fx_f, fy_f = floor_rng.choice(((26, 26), (43, 47), (15, 46)))
                if (fx_f, fy_f) not in solid:
                    objects.append(_SimObject(index=oidx, x=fx_f, y=fy_f, otype=ftn_oid, solid=False))
                    oidx += 1
        else:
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
                    mlvl=min(50, floor_mlvl + (2 if (self.realistic and unique) else 0)),
                    unique=unique,
                    is_black_death=bd,
                    is_ranged=ranged,
                    is_shaman=shaman,
                    pack_id=next(
                        (
                            r_i + 1
                            for r_i, (rx1, ry1, rx2, ry2) in enumerate(room_specs)
                            if rx1 <= x <= rx2 and ry1 <= y <= ry2
                        ),
                        (x // 16) * 10 + (y // 16),
                    ),
                )
            )
            midx += 1

        # Room 1..8 packs (~24-30 monsters per floor matching real Diablo 1 progression)
        if base_lvl == 1:
            for mx, my in ((25, 11), (26, 14), (30, 11), (31, 15)):
                add_mob("Fallen One", mx, my, 5 if self.realistic else 10, 2, 4, 52)
            for mx, my in ((42, 11), (44, 15), (48, 12), (49, 15)):
                add_mob("Skeleton", mx, my, 6 if self.realistic else 14, 2, 5, 68)
            for mx, my in ((42, 27), (46, 31), (48, 27)):
                add_mob("Zombie", mx, my, 11 if self.realistic else 20, 2, 6, 75)
            for mx, my in ((25, 27), (30, 31), (13, 28), (15, 32)):
                add_mob("Skeleton", mx, my, 6 if self.realistic else 14, 2, 5, 68)
            for mx, my in ((11, 44), (15, 47), (26, 43), (31, 46)):
                add_mob("Scavenger", mx, my, 8 if self.realistic else 15, 2, 5, 72)
            for mx, my in ((43, 43), (47, 46), (48, 48)):
                add_mob("Fallen One", mx, my, 5 if self.realistic else 10, 2, 4, 52)
        elif base_lvl == 2:
            add_mob("Fallen Shaman", 31, 12, 10 if self.realistic else 16, 4, 7, 110, ranged=True, shaman=True)
            for mx, my in ((25, 11), (26, 14), (29, 15)):
                add_mob("Fallen One", mx, my, 8 if self.realistic else 12, 2, 5, 65)
            if self.realistic:
                # Open-hall 6-archer Skeleton Archer cluster (authentic MP L2 stats: 4 HP, 1-3 dmg)
                for mx, my in ((44, 28), (46, 28), (47, 30), (45, 31), (43, 30), (48, 29)):
                    add_mob("Skeleton Archer", mx, my, 4, 1, 3, 65, ranged=True)
            for mx, my in ((42, 28), (47, 32), (43, 32), (49, 27)):
                add_mob("Scavenger", mx, my, 11 if self.realistic else 18, 3, 6, 88)
            for mx, my in ((25, 27), (30, 30), (14, 29), (11, 31)):
                add_mob("Skeleton", mx, my, 10 if self.realistic else 18, 3, 6, 82)
            add_mob("Fallen Shaman", 14, 46, 10 if self.realistic else 16, 4, 7, 110, ranged=True, shaman=True)
            for mx, my in ((11, 44), (26, 43), (31, 46), (43, 43), (47, 47)):
                add_mob("Corpse Axe", mx, my, 13 if self.realistic else 22, 3, 7, 105)
            # Optional Level 2 boss: The Butcher inside closed dead-end Room 3 (MP: 220 HP, 6-12 dmg, fast 6 ticks/tile)
            add_mob("The Butcher", 45, 12, 220 if self.realistic else 110, 6, 12, 650, unique=True)
        elif base_lvl == 3:
            for mx, my in ((25, 11), (30, 14), (26, 14), (32, 12)):
                add_mob("Skeleton Captain", mx, my, 15 if self.realistic else 26, 3 if self.realistic else 4, 7 if self.realistic else 8, 130)
            add_mob("Black Death", 43, 11, 16 if self.realistic else 24, 4, 7 if self.realistic else 8, 165, bd=True)
            if self.realistic:
                # Authentic Cathedral L3 archers: Corpse Bow (4-8 HP, 1-4 dmg, MAI_SkelBow)
                for mx, my in ((47, 13), (43, 14), (49, 15), (44, 28), (46, 29), (47, 31), (43, 31)):
                    add_mob("Corpse Bow", mx, my, 8, 1, 4, 95, ranged=True)
            else:
                for mx, my in ((47, 13), (43, 14), (49, 15)):
                    add_mob("Goat Archer", mx, my, 20, 4, 8, 130, ranged=True)
            for mx, my in ((42, 28), (46, 31), (26, 27), (30, 31)):
                add_mob("Flesh Clan", mx, my, 18 if self.realistic else 24, 3 if self.realistic else 4, 7 if self.realistic else 8, 135)
            for mx, my in ((12, 28), (15, 30), (12, 44), (16, 47)):
                add_mob("Skeleton Captain", mx, my, 16 if self.realistic else 28, 4 if self.realistic else 5, 8 if self.realistic else 9, 145)
            for mx, my in ((26, 43), (31, 47), (43, 43), (48, 46)):
                add_mob("Plague Eater", mx, my, 15 if self.realistic else 24, 3 if self.realistic else 4, 7 if self.realistic else 8, 135)
            # King Leoric (Skeleton King) + authentic MP royal skeleton pack (8 guards) in Level 3
            add_mob("King Leoric", 29, 45, 240 if self.realistic else 110, 6 if self.realistic else 7, 16 if self.realistic else 13, 1200, unique=True)
            leoric_guards = (
                ((27, 45), (30, 45), (28, 46), (30, 46), (27, 44), (31, 44), (28, 43), (30, 43))
                if self.realistic
                else ((27, 45), (30, 45), (28, 46), (30, 46), (27, 44), (31, 44))
            )
            for mx, my in leoric_guards:
                add_mob("Skeleton Captain", mx, my, 16 if self.realistic else 30, 4 if self.realistic else 5, 8 if self.realistic else 9, 165)
        elif base_lvl == 4:
            if self.realistic:
                # Authentic Cathedral L4: Flesh Clan + first fast Flesh Clan Archers + Hidden + Black Death
                for mx, my in ((25, 11), (30, 13), (26, 14), (32, 11)):
                    add_mob("Flesh Clan", mx, my, 20, 4, 8, 185)
                add_mob("Black Death", 43, 11, 18, 4, 8, 200, bd=True)
                for mx, my in ((47, 13), (44, 28), (46, 29), (47, 31), (43, 31), (49, 27)):
                    add_mob("Flesh Clan Archer", mx, my, 18, 1, 7, 180, ranged=True)
                for mx, my in ((26, 27), (30, 31), (13, 28), (15, 32)):
                    add_mob("Hidden", mx, my, 22, 4, 9, 205)
                for mx, my in ((11, 44), (16, 47), (27, 43), (32, 46), (43, 43), (48, 47)):
                    add_mob("Skeleton Captain", mx, my, 20, 4, 8, 190)
            else:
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
            if self.realistic:
                clan_melee = "Stone Clan" if base_lvl <= 6 else ("Fire Clan" if base_lvl == 7 else "Night Clan")
                clan_arch, arch_hp, arch_min, arch_max = (
                    ("Stone Clan Archer", 26, 2, 9)
                    if base_lvl <= 6
                    else (("Fire Clan Archer", 36, 3, 11) if base_lvl == 7 else ("Night Clan Archer", 46, 4, 13))
                )
                for mx, my in ((25, 11), (30, 13), (26, 14), (32, 11)):
                    add_mob(clan_melee, mx, my, 28 + scale * 7, 5 + scale, 11 + scale * 2, 340 + scale * 55)
                for mx, my in ((43, 11), (47, 13), (42, 28), (46, 31)):
                    add_mob(clan_arch, mx, my, arch_hp, arch_min, arch_max, 320 + scale * 50, ranged=True)
                for mx, my in ((26, 27), (30, 31)):
                    add_mob("Acid Beast", mx, my, 26 + scale * 5, 4 + scale, 9 + scale, 350 + scale * 50, ranged=True)
                for mx, my in ((13, 28), (15, 32)):
                    add_mob("Gargoyle", mx, my, 34 + scale * 7, 6 + scale, 13 + scale * 2, 400 + scale * 60)
                for mx, my in ((11, 44), (16, 47), (27, 43), (32, 46), (43, 43), (48, 47)):
                    m_heavy = "Horned Demon" if (base_lvl >= 6 and (mx + my) % 2 == 0) else "Overlord"
                    add_mob(m_heavy, mx, my, 40 + scale * 8, 7 + scale, 14 + scale * 2, 440 + scale * 65)
            else:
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
                add_mob("Archbishop Lazarus", 29, 44, 420 if self.realistic else 260, 20, 38, 4200, ranged=True, unique=True)
                add_mob("Blackjade", 28, 46, 240 if self.realistic else 165, 16, 30, 2200, ranged=True, unique=True)
                add_mob("Red Vex", 31, 45, 240 if self.realistic else 165, 16, 30, 2200, ranged=True, unique=True)
                if self.realistic:
                    # Authentic L15 Lazarus chamber escort: Hell Spawn + Advocates
                    for mx, my in ((27, 44), (31, 43), (29, 47)):
                        add_mob("Hell Spawn", mx, my, 155, 18, 32, 1650, ranged=True)
                    for mx, my in ((27, 47), (31, 47)):
                        add_mob("Advocate", mx, my, 165, 18, 32, 1800, ranged=True)
            if base_lvl == 16:
                if self.realistic:
                    # Diablo (authentic MP Normal 1666 HP, Immune Fire/Magic/Stone Curse, 75% Light res, vulnerable to Holy Bolt)
                    add_mob("Diablo", 45, 45, 1666, 26, 46, 10000, ranged=True, unique=True)
                    add_mob("Blood Knight", 48, 43, 210, 22, 38, 2200)
                    add_mob("Blood Knight", 49, 46, 210, 22, 38, 2200)
                    add_mob("Blood Knight", 45, 48, 210, 22, 38, 2200)
                    add_mob("Advocate", 48, 48, 175, 20, 34, 1950, ranged=True)
                    add_mob("Advocate", 46, 49, 175, 20, 34, 1950, ranged=True)
                else:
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
        if self.realistic and base_lvl <= 8:
            base_pack_hp, base_pack_min, base_pack_max, base_pack_xp = {
                1: (6, 2, 4, 60),
                2: (10, 3, 6, 85),
                3: (16, 4, 8, 135),
                4: (20, 5, 10, 185),
                5: (30, 6, 12, 340),
                6: (38, 7, 14, 410),
                7: (46, 8, 16, 490),
                8: (54, 9, 18, 570),
            }[base_lvl]
        else:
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
        if self.realistic or base_lvl >= 5 or nm_tier >= 1:
            for idx, (ex, ey) in enumerate(extra_spots_deep):
                add_mob(pack_names[(idx + 1) % len(pack_names)], ex, ey, base_pack_hp, base_pack_min, base_pack_max, base_pack_xp)

        unique_rooms = [
            (29, 13, ((28, 14), (30, 14), (27, 13), (31, 13), (29, 15), (28, 12))),
            (46, 12, ((45, 11), (47, 11), (44, 12), (48, 12), (46, 14), (45, 13))),
            (45, 28, ((44, 29), (46, 29), (43, 28), (47, 28), (45, 30), (44, 27))),
            (29, 28, ((27, 28), (30, 28), (28, 29), (30, 29), (28, 27), (31, 27))),
            (14, 29, ((13, 30), (15, 30), (12, 29), (16, 29), (14, 31), (13, 28))),
            (14, 45, ((13, 46), (15, 46), (12, 45), (16, 45), (14, 47), (13, 44))),
            (29, 44, ((28, 46), (30, 46), (27, 44), (31, 44), (29, 46), (28, 43))),
            (46, 45, ((44, 46), (47, 46), (45, 44), (48, 45), (46, 47), (44, 44))),
        ]
        if self.realistic:
            # Don't stack random Uniques inside named-boss chambers (Butcher L2, Leoric L3, Lazarus L15, Diablo L16)
            if base_lvl == 2:
                unique_rooms = [r for r in unique_rooms if (r[0], r[1]) != (46, 12)]
            elif base_lvl in {3, 15}:
                unique_rooms = [r for r in unique_rooms if (r[0], r[1]) != (29, 44)]
            elif base_lvl == 16:
                unique_rooms = [r for r in unique_rooms if (r[0], r[1]) != (46, 45)]
        unique_names = ["Blighthorn", "Rotskull", "Goretooth", "Soulburn", "Ashwing", "Dreadclaw"]
        num_uniques = self.rng.randint(1, 3)
        chosen_rooms = self.rng.sample(unique_rooms, min(num_uniques, len(unique_rooms)))
        if self.realistic:
            unique_base_pools = {
                1: (("Fallen One", False), ("Skeleton", False), ("Scavenger", False)),
                2: (("Fallen One", False), ("Skeleton", False), ("Corpse Axe", False)),
                3: (("Skeleton Captain", False), ("Flesh Clan", False), ("Plague Eater", False)),
                4: (("Flesh Clan", False), ("Flesh Clan Archer", True), ("Hidden", False), ("Skeleton Captain", False)),
            }
            if base_lvl <= 4:
                u_pool = unique_base_pools[base_lvl]
            elif base_lvl <= 8:
                u_pool = (("Stone Clan" if base_lvl <= 6 else "Night Clan", False), ("Stone Clan Archer" if base_lvl <= 6 else "Night Clan Archer", True), ("Gargoyle", False), ("Overlord", False))
            elif base_lvl <= 12:
                u_pool = (("Lava Maw", False), ("Viper", True), ("Storm Rider", False), ("Balrog", False))
            else:
                u_pool = (("Black Knight", False), ("Snow Witch", True), ("Advocate", True), ("Steel Lord", False))
        for u_idx, (ux, uy, minions) in enumerate(chosen_rooms):
            uname = f"{unique_names[(lvl + u_idx) % len(unique_names)]} the Unclean"
            if self.realistic:
                u_type, u_ranged = u_pool[(lvl + u_idx) % len(u_pool)]
                # Authentic D1: ~30% of Uniques spawn solo (0 minions); ~70% spawn with a pack of 4-6 same-type minions
                has_pack = self.rng.random() < 0.70
                pack_count = self.rng.randint(4, 6) if has_pack else 0
                add_mob(
                    f"{uname} ({u_type})",
                    ux,
                    uy,
                    int(base_pack_hp * 2.0),
                    base_pack_min + 1,
                    base_pack_max + 2,
                    base_pack_xp * 3,
                    ranged=u_ranged,
                    unique=True,
                )
                for mx, my in minions[:pack_count]:
                    add_mob(u_type, mx, my, base_pack_hp, base_pack_min, base_pack_max, base_pack_xp, ranged=u_ranged)
            else:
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
                for mx, my in minions[:2]:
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
            grated=grated,
            spawn_x=11,
            spawn_y=12,
        )
        self.floors[key] = fmap
        return fmap

    def _attack_action_ticks(self, *, is_bow: bool, use_spell: bool) -> int:
        """Authentic Diablo 1 class attack/cast frame counts (20 FPS) + weapon speed affixes."""
        if use_spell:
            return 8 if self.hero_class == HeroClass.SORCERER else (12 if self.hero_class == HeroClass.ROGUE else 14)
        base = (
            (7 if self.hero_class == HeroClass.ROGUE else (11 if self.hero_class == HeroClass.WARRIOR else 16))
            if is_bow
            else (9 if self.hero_class == HeroClass.WARRIOR else (10 if self.hero_class == HeroClass.ROGUE else 12))
        )
        w_iid = self.inv_body[EquipSlot.LEFTHAND]
        if w_iid >= 0 and w_iid in self.items:
            w = self.items[w_iid]
            wname = ((w.iname or "") + " " + (w.name or "")).lower()
            if any(k in wname for k in ("haste", "speed", "windforce")):
                base -= 2
            elif any(k in wname for k in ("swift", "quick", "fast", "readiness", "alacrity")):
                base -= 1
        return max(5 if is_bow else 6, base)

    def _current_floor(self) -> _FloorMap:
        return self._ensure_floor(self.difficulty, self.currlevel)

    @staticmethod
    def _is_two_handed(it: _SimItem | None) -> bool:
        if it is None:
            return False
        if it.itype in {ItemType.AXE, ItemType.BOW, ItemType.STAFF}:
            return True
        if it.itype == ItemType.SWORD:
            n = ((it.iname or "") + " " + (it.name or "")).lower()
            if any(k in n for k in ("two-handed", "claymore", "great sword", "bastard")):
                return True
        return False

    def _player_stats(self) -> tuple[int, int, int]:
        """Return `(min_dam, max_dam, ac)` accounting for durability, curses, and authentic D1 formulas."""
        if not self.realistic:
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

        total_str = self.base_str
        total_dex = self.base_dex
        total_pl_dam = 0
        ac = 0
        to_hit_penalty = 0
        weapon_it: _SimItem | None = None
        for slot, iid in enumerate(self.inv_body):
            if iid < 0:
                continue
            it = self.items.get(iid)
            if it is None:
                continue
            broken = it.max_dur != DUR_INDESTRUCTIBLE and it.max_dur > 0 and it.durability <= 0
            if broken:
                continue
            total_str += it.pl_str
            total_dex += it.pl_dex
            total_pl_dam += it.pl_dam
            ac += it.ac + it.pl_ac
            if it.pl_to_hit < 0:
                to_hit_penalty += abs(it.pl_to_hit)
            if slot == EquipSlot.LEFTHAND and it.itype in WEAPON_ITEM_TYPES:
                weapon_it = it
        ac += max(0, total_dex) // 5
        is_bow = weapon_it is not None and weapon_it.itype == ItemType.BOW
        # Authentic Diablo 1 character damage (Jarulf's Guide):
        # Rogue (melee & bow): (STR + DEX) * clvl / 200
        # Warrior / Sorcerer:  STR * clvl / 100 (melee), STR * clvl / 200 (bow)
        if self.hero_class == HeroClass.ROGUE:
            char_dam = (max(0, total_str + total_dex) * self.plevel) // 200
        elif is_bow:
            char_dam = (max(0, total_str) * self.plevel) // 200
        else:
            char_dam = (max(0, total_str) * self.plevel) // 100
        if weapon_it is not None:
            w_min = max(1, weapon_it.min_dam + (weapon_it.min_dam * total_pl_dam) // 100)
            w_max = max(w_min, weapon_it.max_dam + (weapon_it.max_dam * total_pl_dam) // 100)
            min_d = max(1, w_min + char_dam)
            max_d = max(min_d, w_max + char_dam)
        else:
            min_d = max(1, 1 + char_dam)
            max_d = max(min_d, 2 + char_dam)
        if to_hit_penalty > 0:
            min_d = max(1, min_d // 2)
            max_d = max(2, max_d // 2)
        return min_d, max_d, max(0, ac)

    def _apply_damage(self, raw_dmg: int) -> int:
        """Apply `raw_dmg` to player, routing through Mana Shield if active in realistic mode."""
        dmg = max(0, int(raw_dmg))
        if dmg <= 0:
            return 0
        if self.realistic and self.mana_shield and self.mana > 0:
            ms_dmg = max(1, int(dmg * 0.67))
            if self.mana >= ms_dmg:
                self.mana -= ms_dmg
                return 0
            rem = ms_dmg - self.mana
            self.mana = 0
            self.mana_shield = False
            self.hp -= rem
            return rem
        self.hp -= dmg
        return dmg

    def _has_los(self, fmap: _FloorMap, x1: int, y1: int, x2: int, y2: int, *, missile: bool = False) -> bool:
        steps = max(abs(x2 - x1), abs(y2 - y1))
        if steps <= 1:
            return True
        for s in range(1, steps):
            t = s / float(steps)
            cx = int(round(x1 + (x2 - x1) * t))
            cy = int(round(y1 + (y2 - y1) * t))
            if (cx, cy) in fmap.solid:
                if missile and (cx, cy) in fmap.grated:
                    continue
                return False
            if any(o.solid and o.x == cx and o.y == cy for o in fmap.objects):
                return False
        return True

    @staticmethod
    def _ray_tiles(x1: int, y1: int, x2: int, y2: int) -> list[tuple[int, int]]:
        steps = max(abs(x2 - x1), abs(y2 - y1))
        if steps <= 1:
            return []
        dx = x2 - x1
        dy = y2 - y1
        inv = 1.0 / float(steps)
        return [(int(round(x1 + dx * (s * inv))), int(round(y1 + dy * (s * inv)))) for s in range(1, steps)]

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
                iid_b = self.spd_list[slot]
                it_b = self.items.get(iid_b)
                # Authentic DevilutionX: useBeltItem only consumes potions/elixirs;
                # scrolls in the belt must be cast via setSpell(..., SCROLL) + castXY.
                if (
                    self.realistic
                    and it_b is not None
                    and it_b.misc_id in {ItemMiscId.IMISC_SCROLL, ItemMiscId.IMISC_SCROLLT}
                ):
                    return
                self._consume_item(iid_b, belt_slot=slot)
            return

        if cname == "useItem":
            if self.realistic and self.pmode in {PlayerMode.PM_GOTHIT, PlayerMode.PM_BLOCK}:
                return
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
            if self.hero_class == HeroClass.SORCERER and it is not None and it.max_charges > 2:
                it.max_charges = max(1, it.max_charges - max(1, it.max_charges // 10))
                it.charges = it.max_charges
            self.cursor = CursorId.CURSOR_HAND
            return

        if cname == "castXY":
            if self.rspl_type == SpellType.SCROLL and self.rspell > 0:
                scroll_id = None
                for cand_id in list(self.spd_list) + list(self.inv_list):
                    if cand_id < 0 or cand_id not in self.items:
                        continue
                    sc_it = self.items[cand_id]
                    if sc_it.misc_id in {ItemMiscId.IMISC_SCROLL, ItemMiscId.IMISC_SCROLLT} and int(sc_it.spell) == int(self.rspell):
                        scroll_id = cand_id
                        break
                if scroll_id is not None:
                    if int(self.rspell) == int(SpellID.IDENTIFY):
                        self.cursor = CursorId.CURSOR_IDENTIFY
                        return
                    if self.realistic:
                        if self.pmode in {PlayerMode.PM_GOTHIT, PlayerMode.PM_BLOCK, PlayerMode.PM_SPELL}:
                            return
                        self._pending_walk_target = None
                        self._pending_operate_idx = None
                        self._pending_get_item_id = None
                        self._queued_action_cmd = None
                        self.pmode = PlayerMode.PM_SPELL
                        self._action_ticks_left = 12
                        self._pending_scroll_cast = (scroll_id, int(self.rspell))
                        return
                    self._resolve_scroll_cast(scroll_id, int(self.rspell))
                    return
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
            elif self.rspell == SpellID.MANA_SHIELD and self.rspl_type == SpellType.SPELL and self.mana >= 20:
                self.mana -= 20
                self.mana_shield = True
                if self.realistic:
                    self.pmode = PlayerMode.PM_SPELL
                    self._action_ticks_left = 6
            elif self.realistic:
                if self.rspell == SpellID.ITEM_REPAIR and self.rspl_type == SpellType.SKILL:
                    self.cursor = CursorId.CURSOR_REPAIR
                    return
                if self.rspell == SpellID.STAFF_RECHARGE and self.rspl_type == SpellType.SKILL:
                    self.cursor = CursorId.CURSOR_RECHARGE
                    return
                if self.rspell == SpellID.TRAP_DISARM and self.rspl_type == SpellType.SKILL:
                    self.cursor = CursorId.CURSOR_DISARM
                    return
            # Offensive castXY pre-fire toward (tx, ty)
            tx, ty = int(cmd.castXY.x), int(cmd.castXY.y)
            _xy_spell_costs = {
                SpellID.FIREBOLT: 6,
                SpellID.CHARGED_BOLT: 6,
                SpellID.HOLY_BOLT: 7,
                SpellID.LIGHTNING: 10,
                SpellID.FIREBALL: 16,
                SpellID.BONE_SPIRIT: 24,
                SpellID.BLOOD_STAR: 25,
                SpellID.CHAIN_LIGHTNING: 30,
            }
            sp_cost = _xy_spell_costs.get(int(self.rspell), 0)
            use_chg = (
                self.rspl_type == SpellType.CHARGES
                and self.inv_body[EquipSlot.LEFTHAND] >= 0
                and self.items[self.inv_body[EquipSlot.LEFTHAND]].charges > 0
                and self.items[self.inv_body[EquipSlot.LEFTHAND]].spell > 0
            )
            has_sp = sp_cost > 0 and bool(self.mem_spells & (1 << (int(self.rspell) - 1))) and self.mana >= sp_cost
            if (has_sp or use_chg) and max(abs(tx - self.px), abs(ty - self.py)) <= 8:
                if self._has_los(fmap, self.px, self.py, tx, ty, missile=True):
                    hit_m = next(
                        (
                            m for m in fmap.monsters
                            if m.mode != MonsterMode.DEATH and max(abs(m.x - tx), abs(m.y - ty)) <= 1
                        ),
                        None,
                    )
                    if hit_m is not None:
                        if self.realistic:
                            self._pending_attack_target = hit_m.index
                            self.pmode = PlayerMode.PM_SPELL
                            self._action_ticks_left = self._attack_action_ticks(is_bow=False, use_spell=True)
                        else:
                            self._resolve_player_attack(fmap, hit_m, is_bow=False, use_spell=True)
            return

        if cname == "attackXY":
            if self.realistic and self.pmode in {PlayerMode.PM_GOTHIT, PlayerMode.PM_BLOCK, PlayerMode.PM_ATTACK, PlayerMode.PM_RATTACK, PlayerMode.PM_SPELL}:
                return
            tx, ty = int(cmd.attackXY.x), int(cmd.attackXY.y)
            is_bow = (
                self.inv_body[EquipSlot.LEFTHAND] >= 0
                and self.items[self.inv_body[EquipSlot.LEFTHAND]].itype == ItemType.BOW
            )
            if is_bow and max(abs(tx - self.px), abs(ty - self.py)) <= 8:
                if self._has_los(fmap, self.px, self.py, tx, ty, missile=True):
                    hit_m = next(
                        (
                            m for m in fmap.monsters
                            if m.mode != MonsterMode.DEATH and max(abs(m.x - tx), abs(m.y - ty)) <= 1
                        ),
                        None,
                    )
                    if hit_m is not None:
                        if self.realistic:
                            self._pending_attack_target = hit_m.index
                            self._pending_attack_xy = None
                            self.pmode = PlayerMode.PM_RATTACK
                            total_t = self._attack_action_ticks(is_bow=True, use_spell=False)
                            self._action_ticks_left = total_t
                            self._attack_hit_tick = max(1, total_t // 2)
                        else:
                            self._resolve_player_attack(fmap, hit_m, is_bow=True, use_spell=False)
            elif (not is_bow) and max(abs(tx - self.px), abs(ty - self.py)) <= 1:
                if self.realistic:
                    self._pending_attack_target = None
                    self._pending_attack_xy = (tx, ty)
                    self.pmode = PlayerMode.PM_ATTACK
                    total_t = self._attack_action_ticks(is_bow=False, use_spell=False)
                    self._action_ticks_left = total_t
                    self._attack_hit_tick = max(1, total_t // 2)
                else:
                    hit_m = next(
                        (m for m in fmap.monsters if m.mode != MonsterMode.DEATH and m.x == tx and m.y == ty),
                        None,
                    )
                    if hit_m is not None:
                        self._resolve_player_attack(fmap, hit_m, is_bow=False, use_spell=False)
            return

        if cname == "disarmTrap":
            idx = cmd.disarmTrap.index
            if self.realistic and self.cursor != CursorId.CURSOR_DISARM:
                return
            for obj in fmap.objects:
                if obj.index == idx and max(abs(obj.x - self.px), abs(obj.y - self.py)) <= 2:
                    obj.disarmed = True
                    break
            self.cursor = CursorId.CURSOR_HAND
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
            if self.hero_class == HeroClass.SORCERER and it is not None and it.max_charges > 2:
                it.max_charges = max(1, it.max_charges - max(1, it.max_charges // 10))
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
                    self._remove_inv_slot(i)
                    self.hold_item = iid
                    return
            return

        if cname == "putCursorItem" and self.invflag and self.hold_item >= 0:
            target = cmd.putCursorItem.target
            if 0 <= target < 7:
                held_it = self.items.get(self.hold_item)
                if self.realistic and target == EquipSlot.LEFTHAND and self._is_two_handed(held_it):
                    # Authentic D1: equipping a 2-handed weapon unequips any RIGHTHAND shield
                    rh_id = self.inv_body[EquipSlot.RIGHTHAND]
                    if rh_id >= 0:
                        rh_it = self.items.get(rh_id)
                        if rh_it is not None and self._place_in_inv(rh_it):
                            self.inv_body[EquipSlot.RIGHTHAND] = -1
                        elif self.inv_body[EquipSlot.LEFTHAND] == -1:
                            self.inv_body[EquipSlot.LEFTHAND] = self.hold_item
                            self.inv_body[EquipSlot.RIGHTHAND] = -1
                            self.hold_item = rh_id
                            return
                        else:
                            return
                elif self.realistic and target == EquipSlot.RIGHTHAND:
                    # Authentic D1: equipping a shield unequips any 2-handed weapon in LEFTHAND
                    lh_id = self.inv_body[EquipSlot.LEFTHAND]
                    if lh_id >= 0 and self._is_two_handed(self.items.get(lh_id)):
                        lh_it = self.items.get(lh_id)
                        if lh_it is not None and self._place_in_inv(lh_it):
                            self.inv_body[EquipSlot.LEFTHAND] = -1
                        elif self.inv_body[EquipSlot.RIGHTHAND] == -1:
                            self.inv_body[EquipSlot.RIGHTHAND] = self.hold_item
                            self.inv_body[EquipSlot.LEFTHAND] = -1
                            self.hold_item = lh_id
                            return
                        else:
                            return
                old = self.inv_body[target]
                self.inv_body[target] = self.hold_item
                self.hold_item = old
            elif EquipSlot.INV1 <= target <= EquipSlot.INV40:
                slot = target - EquipSlot.INV1
                if self.realistic:
                    held_it = self.items.get(self.hold_item)
                    if held_it is not None and self._place_in_inv(held_it, prefer_cell=slot):
                        self.hold_item = -1
                else:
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

        # Authentic DevilutionX 2-tick engine dispatch latency for world actions
        # (a newer move/operate/get arriving before dispatch overwrites the queued one).
        if (
            self.realistic
            and not getattr(self, "_executing_queued_cmd", False)
            and cname in {"move", "operateObject", "getItem"}
        ):
            if self.pmode in {
                PlayerMode.PM_GOTHIT,
                PlayerMode.PM_BLOCK,
                PlayerMode.PM_ATTACK,
                PlayerMode.PM_RATTACK,
                PlayerMode.PM_SPELL,
            }:
                return
            if (
                cname == "move"
                and self.pmode in {PlayerMode.PM_WALK_NORTHWARDS, PlayerMode.PM_WALK_SOUTHWARDS, PlayerMode.PM_WALK_SIDEWAYS}
                and self._pending_walk_target == (int(cmd.move.targetX), int(cmd.move.targetY))
            ):
                return
            if (
                self._queued_action_cmd is not None
                and self._queued_action_cmd[1].SerializeToString() == cmd.SerializeToString()
            ):
                return
            self._queued_action_cmd = (2, cmd)
            return

        if cname == "move":
            tx, ty = int(cmd.move.targetX), int(cmd.move.targetY)
            if self.realistic:
                if self.pmode in {PlayerMode.PM_GOTHIT, PlayerMode.PM_BLOCK, PlayerMode.PM_ATTACK, PlayerMode.PM_RATTACK, PlayerMode.PM_SPELL}:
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
                    self._action_ticks_left = 8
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
            op_range = 1 if self.realistic else 2
            for obj in fmap.objects:
                if obj.index == idx:
                    if max(abs(obj.x - self.px), abs(obj.y - self.py)) <= op_range:
                        if obj.otype in {ObjectId.OBJ_L1LDOOR, ObjectId.OBJ_L1RDOOR}:
                            obj.door_state = 1
                            obj.solid = False
                            obj.selectable = False
                            fmap.dpiece_cache.clear()
                        elif obj.otype in {
                            ObjectId.OBJ_BARREL,
                            ObjectId.OBJ_CHEST1,
                            ObjectId.OBJ_CHEST2,
                            ObjectId.OBJ_CHEST3,
                            ObjectId.OBJ_TCHEST1,
                            ObjectId.OBJ_TCHEST2,
                            ObjectId.OBJ_TCHEST3,
                            ObjectId.OBJ_WEAPONRACK,
                            ObjectId.OBJ_ARMORSTAND,
                        } and not obj.used:
                            obj.used = True
                            obj.solid = False
                            obj.selectable = False
                            if (
                                self.realistic
                                and not obj.disarmed
                                and obj.otype in {ObjectId.OBJ_TCHEST1, ObjectId.OBJ_TCHEST2, ObjectId.OBJ_TCHEST3}
                            ):
                                self._apply_damage(10 + self.currlevel * 2)
                                if self.hp <= 0:
                                    self.pmode = PlayerMode.PM_DEATH
                                    return
                            self._spawn_container_loot(fmap, obj)
                        elif obj.otype in LEVER_OBJECT_IDS and not obj.used:
                            obj.used = True
                            obj.selectable = False
                            for ux, uy in obj.unlock_tiles:
                                fmap.solid.discard((ux, uy))
                            fmap.dpiece_cache.clear()
                        elif obj.otype in {ObjectId.OBJ_BOOKSHELF, ObjectId.OBJ_BOOKCASEL, ObjectId.OBJ_BOOKCASER, ObjectId.OBJ_BOOKSTAND} and not obj.used:
                            obj.used = True
                            obj.selectable = False
                            if self.realistic:
                                base_lvl_b = ((max(1, self.currlevel) - 1) % 16) + 1
                                b_pool = [SpellID.FIREBOLT, SpellID.CHARGED_BOLT, SpellID.HOLY_BOLT, SpellID.HEALING]
                                if base_lvl_b >= 3:
                                    b_pool.append(SpellID.LIGHTNING)
                                if base_lvl_b >= 5:
                                    b_pool.extend([SpellID.FIREBALL, SpellID.MANA_SHIELD, SpellID.STONE_CURSE])
                                if base_lvl_b >= 9:
                                    b_pool.extend([SpellID.CHAIN_LIGHTNING, SpellID.BONE_SPIRIT])
                                sp_b = self.rng.choice(b_pool)
                                sp_b_names = {
                                    SpellID.FIREBOLT: "Book of Firebolt", SpellID.CHARGED_BOLT: "Book of Charged Bolt",
                                    SpellID.HOLY_BOLT: "Book of Holy Bolt", SpellID.HEALING: "Book of Healing",
                                    SpellID.LIGHTNING: "Book of Lightning", SpellID.FIREBALL: "Book of Fireball",
                                    SpellID.MANA_SHIELD: "Book of Mana Shield", SpellID.STONE_CURSE: "Book of Stone Curse",
                                    SpellID.CHAIN_LIGHTNING: "Book of Chain Lightning", SpellID.BONE_SPIRIT: "Book of Bone Spirit",
                                }
                                sp_b_mag = {
                                    SpellID.FIREBOLT: 15, SpellID.CHARGED_BOLT: 15, SpellID.HOLY_BOLT: 15,
                                    SpellID.HEALING: 17, SpellID.LIGHTNING: 20, SpellID.FIREBALL: 28,
                                    SpellID.MANA_SHIELD: 33, SpellID.STONE_CURSE: 35,
                                    SpellID.CHAIN_LIGHTNING: 34, SpellID.BONE_SPIRIT: 32,
                                }
                                bk = self._alloc_item(
                                    name=sp_b_names[sp_b], itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_BOOK,
                                    spell=sp_b, min_mag=sp_b_mag[sp_b], value=400 + base_lvl_b * 50, x=self.px, y=self.py,
                                )
                                fmap.ground_items.append(bk.id)
                        elif obj.otype in {ObjectId.OBJ_SHRINEL, ObjectId.OBJ_SHRINER, ObjectId.OBJ_GOATSHRINE, ObjectId.OBJ_CAULDRON} and not obj.used:
                            obj.used = True
                            if obj.shrine_type == ShrineType.DIVINE:
                                self.hp = self.max_hp
                                self.mana = self.max_mana
                                if self.realistic:
                                    for _ in range(self.rng.randint(1, 2)):
                                        pot_s = self._alloc_item(
                                            name="Potion of Full Rejuvenation" if self.currlevel >= 5 else "Potion of Healing",
                                            itype=ItemType.MISC,
                                            misc_id=ItemMiscId.IMISC_FULLREJUV if self.currlevel >= 5 else ItemMiscId.IMISC_HEAL,
                                            value=150, x=obj.x, y=obj.y,
                                        )
                                        fmap.ground_items.append(pot_s.id)
                            elif obj.shrine_type == ShrineType.QUIET and self.realistic:
                                self.base_mag += 2
                                self.max_mana += 4 if self.hero_class == HeroClass.SORCERER else 2
                                self.mana = min(self.max_mana, self.mana + 4)
                            elif obj.shrine_type == ShrineType.CREEPY and self.realistic:
                                self.base_str += 2
                            elif obj.shrine_type == ShrineType.HIDDEN and self.realistic:
                                eq_dur = [self.items[iid] for iid in self.inv_body if iid >= 0 and iid in self.items and self.items[iid].max_dur != DUR_INDESTRUCTIBLE and self.items[iid].max_dur > 0]
                                if eq_dur:
                                    victim = self.rng.choice(eq_dur)
                                    for it_d in eq_dur:
                                        if it_d.id == victim.id:
                                            it_d.durability = max(1, it_d.durability - 10)
                                        else:
                                            it_d.max_dur += 10
                                            it_d.durability = min(it_d.max_dur, it_d.durability + 10)
                            elif obj.shrine_type == ShrineType.MYSTERIOUS and self.realistic:
                                boost_idx = self.rng.randint(0, 3)
                                self.base_str = max(1, self.base_str + (5 if boost_idx == 0 else -1))
                                self.base_mag = max(1, self.base_mag + (5 if boost_idx == 1 else -1))
                                self.base_dex = max(1, self.base_dex + (5 if boost_idx == 2 else -1))
                                self.base_vit = max(1, self.base_vit + (5 if boost_idx == 3 else -1))
                            elif obj.shrine_type == ShrineType.FASCINATING and self.realistic:
                                self.max_mana = max(0, int(self.max_mana * 0.9))
                                self.mana = min(self.mana, self.max_mana)
                                self.mem_spells |= 1 << (int(SpellID.FIREBOLT) - 1)
                                self.spell_levels[int(SpellID.FIREBOLT)] = min(15, self.spell_levels.get(int(SpellID.FIREBOLT), 0) + 2)
                            elif obj.shrine_type == ShrineType.SACRED:
                                self.max_mana = max(0, self.max_mana - 6)
                                self.mana = min(self.mana, self.max_mana)
                        return
                    elif self.realistic:
                        adj_targets = [
                            (obj.x + dx, obj.y + dy)
                            for dx in (-1, 0, 1)
                            for dy in (-1, 0, 1)
                            if (dx or dy) and self._is_walkable(fmap, obj.x + dx, obj.y + dy)
                        ]
                        adj_targets.sort(key=lambda pt: abs(pt[0] - self.px) + abs(pt[1] - self.py))
                        step = None
                        for ax, ay in adj_targets:
                            step = self._next_step_toward(fmap, self.px, self.py, ax, ay)
                            if step is not None:
                                break
                        if step is not None:
                            self._pending_walk_target = (obj.x, obj.y)
                            self._pending_operate_idx = idx
                            self.futx, self.futy = step
                            self.pmode = PlayerMode.PM_WALK_SIDEWAYS
                            self._action_ticks_left = 8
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
            if self.realistic and self.pmode in {PlayerMode.PM_GOTHIT, PlayerMode.PM_BLOCK, PlayerMode.PM_ATTACK, PlayerMode.PM_RATTACK, PlayerMode.PM_SPELL}:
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
                SpellID.STONE_CURSE: 60,
            }
            spell_cost = _spell_costs.get(int(self.rspell), 0)
            has_mem_spell = spell_cost > 0 and bool(self.mem_spells & (1 << (int(self.rspell) - 1)))
            use_spell = (cname == "castMonster" and has_mem_spell and self.mana >= spell_cost) or use_charges
            attack_range = 7 if (is_bow or use_spell) else 1
            if dist <= attack_range:
                if self.realistic:
                    self._pending_attack_target = midx
                    self._pending_attack_xy = None
                    self.pmode = PlayerMode.PM_SPELL if use_spell else (PlayerMode.PM_RATTACK if is_bow else PlayerMode.PM_ATTACK)
                    total_t = self._attack_action_ticks(is_bow=is_bow, use_spell=use_spell)
                    self._action_ticks_left = total_t
                    self._attack_hit_tick = max(1, total_t // 2)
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
                        self._action_ticks_left = 8
                    else:
                        self.px, self.py = step
                        self.pmode = PlayerMode.PM_WALK_SIDEWAYS
            return

    def _total_mag(self) -> int:
        mag = self.base_mag
        for iid in self.inv_body:
            if iid >= 0 and iid in self.items:
                it = self.items[iid]
                if it.max_dur == DUR_INDESTRUCTIBLE or it.max_dur <= 0 or it.durability > 0:
                    mag += it.pl_mag
        return max(0, mag)

    def _spell_mana_cost(self, sp_id: int) -> int:
        base_costs = {
            int(SpellID.FIREBOLT): (6, 3),
            int(SpellID.CHARGED_BOLT): (6, 3),
            int(SpellID.HOLY_BOLT): (7, 3),
            int(SpellID.HEALING): (12, 6),
            int(SpellID.LIGHTNING): (10, 6),
            int(SpellID.FIREBALL): (16, 10),
            int(SpellID.BONE_SPIRIT): (24, 12),
            int(SpellID.BLOOD_STAR): (25, 14),
            int(SpellID.CHAIN_LIGHTNING): (30, 18),
            int(SpellID.MANA_SHIELD): (33, 20),
            int(SpellID.STONE_CURSE): (60, 40),
        }
        base_c, min_c = base_costs.get(int(sp_id), (6, 3))
        if not self.realistic:
            return base_c
        slvl = max(1, self.spell_levels.get(int(sp_id), 1))
        return max(min_c, base_c - (slvl - 1))

    def _monster_ac_and_tohit(self, m: _SimMonster) -> tuple[int, int]:
        """Authentic Diablo 1 (Jarulf's Guide) monster AC and base To-Hit by monster tier."""
        n = m.name.lower()
        if "diablo" in n:
            ac_m, th_m = 75, 120
        elif "butcher" in n:
            ac_m, th_m = 20, 50
        elif "leoric" in n:
            ac_m, th_m = 25, 45
        elif any(k in n for k in ("lazarus", "blackjade", "red vex", "blood knight", "steel lord")):
            ac_m, th_m = 80, 115
        elif any(k in n for k in ("black knight", "advocate", "snow witch", "hell spawn")):
            ac_m, th_m = 68, 100
        elif any(k in n for k in ("balrog", "storm rider")):
            ac_m, th_m = 56, 85
        elif any(k in n for k in ("lava maw", "viper")):
            ac_m, th_m = 46, 75
        elif any(k in n for k in ("horned", "overlord", "gargoyle", "night clan")):
            ac_m, th_m = 34, 60
        elif any(k in n for k in ("stone clan", "fire clan", "acid")):
            ac_m, th_m = 25, 50
        elif any(k in n for k in ("flesh clan", "hidden", "skeleton captain", "black death", "plague eater")):
            ac_m, th_m = 16, 35
        elif any(k in n for k in ("scavenger", "corpse", "shaman")):
            ac_m, th_m = 6, 25
        elif any(k in n for k in ("fallen", "skeleton", "zombie")):
            ac_m, th_m = 2, 20
        else:
            ac_m, th_m = m.mlvl * 2, 25 + m.mlvl * 2
        if m.unique and not any(k in n for k in ("diablo", "butcher", "leoric", "lazarus", "blackjade", "red vex")):
            ac_m += 8
            th_m += 10
        if self.difficulty == 1:
            ac_m += 50
            th_m += 85
        elif self.difficulty >= 2:
            ac_m += 80
            th_m += 120
        return ac_m, th_m

    def _resolve_player_attack(self, fmap: _FloorMap, target: _SimMonster, *, is_bow: bool, use_spell: bool) -> None:
        min_d, max_d, _ = self._player_stats()
        if use_spell:
            sp_id = int(self.rspell)
            if self.rspl_type == SpellType.CHARGES and self.inv_body[EquipSlot.LEFTHAND] >= 0:
                staff_it = self.items[self.inv_body[EquipSlot.LEFTHAND]]
                staff_it.charges = max(0, staff_it.charges - 1)
            else:
                self.mana = max(0, self.mana - self._spell_mana_cost(sp_id))
            if self.realistic and sp_id == SpellID.STONE_CURSE:
                # Authentic Diablo 1: Diablo and Archbishop Lazarus are immune to Stone Curse
                if not any(s in target.name.lower() for s in ("diablo", "lazarus")):
                    target.stone_ticks = 30
                self.pmode = PlayerMode.PM_SPELL
                return
            if self.realistic:
                total_mag = self._total_mag()
                slvl = max(1, self.spell_levels.get(sp_id, 1))
                # Authentic Diablo 1 (Jarulf's Guide) Spell To-Hit for projectile spells:
                # FTH = clamp(50 + MAG + cls_bonus (+20 Sorcerer) - 2 * mlvl, 5, 95)
                if sp_id in {
                    int(SpellID.FIREBOLT),
                    int(SpellID.FIREBALL),
                    int(SpellID.HOLY_BOLT),
                    int(SpellID.BONE_SPIRIT),
                    int(SpellID.BLOOD_STAR),
                }:
                    cls_sp_hit = 20 if self.hero_class == HeroClass.SORCERER else 0
                    fth_sp = max(5, min(95, 50 + total_mag + cls_sp_hit - 2 * target.mlvl))
                    if self.rng.random() > (fth_sp / 100.0):
                        self.pmode = PlayerMode.PM_SPELL
                        return
                # Authentic Diablo 1 (Jarulf's Guide) spell damage formulas
                if sp_id == int(SpellID.FIREBOLT):
                    dmg = self.rng.randint(1, 10) + slvl + (total_mag // 8)
                elif sp_id == int(SpellID.CHARGED_BOLT):
                    bolts_hit = 2 if max(abs(target.x - self.px), abs(target.y - self.py)) <= 3 else 1
                    dmg = sum(self.rng.randint(1, max(1, 1 + total_mag // 4)) for _ in range(bolts_hit))
                elif sp_id == int(SpellID.HOLY_BOLT):
                    dmg = self.rng.randint(9 + self.plevel, 18 + self.plevel) + slvl
                elif sp_id == int(SpellID.FIREBALL):
                    fb_mult = (9.0 / 8.0) ** min(15, slvl)
                    fb_min = max(4, int((4 + 2 * self.plevel) * fb_mult * 0.5))
                    fb_max = max(fb_min, int((40 + 2 * self.plevel) * fb_mult))
                    dmg = self.rng.randint(fb_min, fb_max)
                elif sp_id == int(SpellID.LIGHTNING):
                    # Beam hits ~2-3 frames as it passes through a tile
                    dmg = sum(self.rng.randint(2, 2 + self.plevel) for _ in range(2))
                elif sp_id == int(SpellID.CHAIN_LIGHTNING):
                    dmg = sum(self.rng.randint(4, 4 + 2 * self.plevel) for _ in range(2))
                elif sp_id == int(SpellID.BONE_SPIRIT):
                    # Authentic D1: 1/3 of target's current HP as Magic damage + 6 HP self-cost
                    self.hp = max(1, self.hp - 6)
                    dmg = max(1, target.hp // 3)
                elif sp_id == int(SpellID.BLOOD_STAR):
                    self.hp = max(1, self.hp - 6)
                    dmg = self.rng.randint(6 + self.plevel, 14 + 2 * self.plevel) + slvl * 2
                else:
                    dmg = 10 + total_mag // 4 + self.rng.randint(0, 5)
                mname_sp = target.name.lower()
                # Authentic D1: Leoric is Undead; Diablo is uniquely vulnerable to Holy Bolt in D1
                is_undead_sp = any(s in mname_sp for s in ("skeleton", "leoric", "zombie", "ghoul", "black death", "corpse", "burning dead", "horror", "lich", "knight", "lord", "diablo"))
                if sp_id == SpellID.HOLY_BOLT and not is_undead_sp:
                    dmg = 0
                elif sp_id in {SpellID.FIREBOLT, SpellID.FIREBALL} and any(
                    s in mname_sp for s in ("burning dead", "magma demon", "lava lord", "balrog", "hell spawn", "obsidian lord", "soul burner", "advocate", "lazarus", "diablo")
                ):
                    dmg = 0
                elif sp_id in {SpellID.CHARGED_BOLT, SpellID.LIGHTNING, SpellID.CHAIN_LIGHTNING} and any(
                    s in mname_sp for s in ("storm rider", "vortex lord", "lightning demon", "steel lord", "blood knight", "snow witch", "azure drake")
                ):
                    dmg = 0
                elif sp_id in {SpellID.BONE_SPIRIT, SpellID.BLOOD_STAR} and any(
                    s in mname_sp for s in ("advocate", "cabalist", "magistrate", "counsellor", "leoric", "lazarus", "diablo")
                ):
                    dmg = 0
                elif sp_id in {SpellID.FIREBOLT, SpellID.FIREBALL} and any(
                    s in mname_sp for s in ("fire clan", "leoric", "blackjade", "red vex")
                ):
                    dmg = 0 if (self.difficulty >= 1 and "fire clan" in mname_sp) else max(1, dmg // 4)
                elif sp_id in {SpellID.CHARGED_BOLT, SpellID.LIGHTNING, SpellID.CHAIN_LIGHTNING} and any(
                    s in mname_sp for s in ("stone clan", "night clan", "leoric", "lazarus", "diablo")
                ):
                    dmg = 0 if (self.difficulty >= 2 and any(s in mname_sp for s in ("stone clan", "night clan", "diablo"))) else max(1, dmg // 4)
                elif sp_id in {SpellID.BONE_SPIRIT, SpellID.BLOOD_STAR} and any(
                    s in mname_sp for s in ("blackjade", "red vex")
                ):
                    dmg = max(1, dmg // 4)
            else:
                dmg = 10 + self.base_mag // 4 + self.rng.randint(0, 5)
            self.pmode = PlayerMode.PM_SPELL
        else:
            if self.realistic and is_bow and max(abs(target.x - self.px), abs(target.y - self.py)) > 1:
                ray = self._ray_tiles(self.px, self.py, target.x, target.y)
                if ray:
                    ray_index = {pt: i for i, pt in enumerate(ray)}
                    blocker: _SimMonster | None = None
                    best_i = len(ray)
                    for m in fmap.monsters:
                        if m.mode == MonsterMode.DEATH or m.index == target.index:
                            continue
                        ri = ray_index.get((m.x, m.y))
                        if ri is not None and ri < best_i:
                            best_i = ri
                            blocker = m
                    if blocker is not None:
                        target = blocker
            if self.realistic:
                pl_hit = 0
                total_dex_hit = self.base_dex
                for iid_h in self.inv_body:
                    if iid_h >= 0 and iid_h in self.items:
                        hit_it = self.items[iid_h]
                        if hit_it.max_dur == DUR_INDESTRUCTIBLE or hit_it.max_dur <= 0 or hit_it.durability > 0:
                            pl_hit += hit_it.pl_to_hit
                            total_dex_hit += hit_it.pl_dex
                monster_ac, _ = self._monster_ac_and_tohit(target)
                if is_bow:
                    # Authentic Diablo 1 (Jarulf's Guide) Bow To-Hit:
                    # 50 + total_dex + pl_hit + clvl + cls_bonus - (dist^2 // 2) - monster_ac
                    cls_hit = 20 if self.hero_class == HeroClass.ROGUE else (10 if self.hero_class == HeroClass.WARRIOR else 0)
                    shot_dist = max(abs(target.x - self.px), abs(target.y - self.py))
                    dist_pen = (shot_dist * shot_dist) // 2
                    fth = 50 + total_dex_hit + pl_hit + self.plevel + cls_hit - dist_pen - monster_ac
                else:
                    # Authentic Diablo 1 (Jarulf's Guide) Melee To-Hit:
                    # 50 + total_dex // 2 + pl_hit + clvl + cls_bonus - monster_ac
                    cls_hit = 20 if self.hero_class == HeroClass.WARRIOR else 0
                    fth = 50 + total_dex_hit // 2 + pl_hit + self.plevel + cls_hit - monster_ac
                to_hit = max(0.05, min(0.95, fth / 100.0))
                if self.rng.random() > to_hit:
                    self.pmode = PlayerMode.PM_RATTACK if is_bow else PlayerMode.PM_ATTACK
                    return
            dmg = self.rng.randint(min_d, max_d)
            if self.realistic and self.hero_class == HeroClass.WARRIOR and not is_bow:
                if self.rng.random() < (self.plevel / 100.0):
                    dmg *= 2
            if self.realistic and self.inv_body[EquipSlot.LEFTHAND] >= 0:
                eq_w = self.items[self.inv_body[EquipSlot.LEFTHAND]]
                mname = target.name.lower()
                is_undead = any(s in mname for s in ("skeleton", "leoric", "zombie", "ghoul", "black death", "corpse", "burning dead"))
                is_animal = any(s in mname for s in ("scavenger", "acid", "spitter", "plague eater", "shadow beast", "clan"))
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
            # Authentic Life/Mana Leech on physical hits (e.g. Helm of Spirits, Undead Crown, Blood/Leech/Vampire)
            if self.realistic and dmg > 0:
                life_leech_pct = 0.0
                mana_leech_pct = 0.0
                for iid_l in self.inv_body:
                    if iid_l < 0 or iid_l not in self.items:
                        continue
                    lit = self.items[iid_l]
                    if lit.max_dur != DUR_INDESTRUCTIBLE and lit.max_dur > 0 and lit.durability <= 0:
                        continue
                    lname_l = ((lit.iname or "") + " " + (lit.name or "")).lower()
                    if any(k in lname_l for k in ("blood", "leech", "helm of sprits", "helm of spirits", "undead crown")):
                        life_leech_pct += 0.05 if "blood" in lname_l or "spirits" in lname_l or "sprits" in lname_l else 0.03
                    if any(k in lname_l for k in ("vampire", "bat", "stealing")):
                        mana_leech_pct += 0.05 if "vampire" in lname_l else 0.03
                if life_leech_pct > 0.0:
                    self.hp = min(self.max_hp, self.hp + max(1, int(dmg * min(0.15, life_leech_pct))))
                if mana_leech_pct > 0.0 and self.max_mana > 0:
                    self.mana = min(self.max_mana, self.mana + max(1, int(dmg * min(0.15, mana_leech_pct))))
            self.pmode = PlayerMode.PM_RATTACK if is_bow else PlayerMode.PM_ATTACK
            self._swing_counter += 1
            if not is_bow and self._swing_counter % 2 == 0:
                self._wear_slot(EquipSlot.LEFTHAND)
        target.hp -= dmg
        if use_spell and self.realistic and int(self.rspell) in {SpellID.FIREBALL, SpellID.CHAIN_LIGHTNING} and dmg > 0:
            splash_dmg = max(1, dmg // 2)
            splash_hits = 0
            for ally in fmap.monsters:
                if ally.index == target.index or ally.mode == MonsterMode.DEATH:
                    continue
                if max(abs(ally.x - target.x), abs(ally.y - target.y)) <= 2:
                    aname = ally.name.lower()
                    if int(self.rspell) == SpellID.FIREBALL and any(
                        s in aname for s in ("burning dead", "magma demon", "lava lord", "balrog", "hell spawn", "obsidian lord", "soul burner", "advocate", "lazarus", "diablo")
                    ):
                        continue
                    if int(self.rspell) == SpellID.CHAIN_LIGHTNING and any(
                        s in aname for s in ("storm rider", "vortex lord", "lightning demon", "steel lord", "blood knight", "snow witch", "azure drake")
                    ):
                        continue
                    ally.hp -= splash_dmg
                    splash_hits += 1
                    if ally.hp <= 0:
                        ally.hp = 0
                        ally.mode = MonsterMode.DEATH
                        self._grant_xp(ally.xp, mlvl=ally.mlvl)
                        if ally.unique:
                            self._spawn_boss_loot(fmap, ally)
                        else:
                            self._spawn_mob_loot(fmap, ally)
                    if splash_hits >= 2:
                        break
        if target.hp <= 0:
            target.hp = 0
            target.mode = MonsterMode.DEATH
            self._grant_xp(target.xp, mlvl=target.mlvl)
            if self.realistic and "fallen" in target.name.lower():
                for ally in fmap.monsters:
                    if ally.mode != MonsterMode.DEATH and "fallen" in ally.name.lower() and not ally.is_shaman:
                        if max(abs(ally.x - target.x), abs(ally.y - target.y)) <= 5:
                            ally.flee_ticks = 25
            if self.realistic and ("acid" in target.name.lower() or "spitter" in target.name.lower()):
                fmap.acid_puddles[(target.x, target.y)] = 3
            if self.realistic and target.unique:
                self._spawn_boss_loot(fmap, target)
            elif self.realistic:
                self._spawn_mob_loot(fmap, target)
            if target.name.lower() == "diablo":
                self._on_diablo_slain()
        else:
            if self.realistic and is_bow and max(abs(target.x - self.px), abs(target.y - self.py)) > 1:
                ray = self._ray_tiles(self.px, self.py, target.x, target.y)
                if ray:
                    ray_index = {pt: i for i, pt in enumerate(ray)}
                    blocker: _SimMonster | None = None
                    best_i = len(ray)
                    for m in fmap.monsters:
                        if m.mode == MonsterMode.DEATH or m.index == target.index:
                            continue
                        ri = ray_index.get((m.x, m.y))
                        if ri is not None and ri < best_i:
                            best_i = ri
                            blocker = m
                    if blocker is not None:
                        target = blocker
            if self.realistic:
                target.awake = True
                for ally in fmap.monsters:
                    if ally.mode == MonsterMode.DEATH or ally.awake or "butcher" in ally.name.lower():
                        continue
                    if (ally.pack_id == target.pack_id and max(abs(ally.x - target.x), abs(ally.y - target.y)) <= 8) or (
                        max(abs(ally.x - target.x), abs(ally.y - target.y)) <= 5
                    ):
                        ally.awake = True
            if self.realistic and dmg > 0:
                stun_thresh = max(12, target.max_hp // 8) if target.unique else (target.mlvl + 3)
                if dmg >= stun_thresh:
                    rec_ticks = 3 if target.unique else 6
                    target.hit_recovery_ticks = max(target.hit_recovery_ticks, rec_ticks)
                    target.attack_cd = max(target.attack_cd, rec_ticks)
                    target.mode = MonsterMode.HIT_RECOVERY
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
        unique_chance: float = 0.15,
    ) -> _SimItem:
        """Spawn a DevilutionX-style class-agnostic gear drop (Weapon/Armor/Shield/Helm/Ring/Amulet)."""
        eff_lvl = min(30, base_lvl + self.difficulty * 8)
        is_unique = allow_unique and self.rng.random() < unique_chance
        if self.realistic:
            magic_prob = 0.12 if eff_lvl <= 2 else (0.20 if eff_lvl <= 4 else (0.26 + min(0.28, (eff_lvl - 4) * 0.015)))
        else:
            magic_prob = 0.30 + min(0.30, eff_lvl * 0.015)
        is_magic = is_unique or force_magic or (self.rng.random() < magic_prob)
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
                if self.realistic and eff_lvl <= 2:
                    bname, min_d, max_d, dur, r_str, r_dex = (
                        ("Short Sword", 2, 6, self.rng.randint(20, 24), 18, 0)
                        if self.rng.random() < 0.6
                        else ("Dagger", 1, 4, self.rng.randint(14, 18), 0, 0)
                    )
                else:
                    bname, min_d, max_d, dur, r_str, r_dex = (
                        ("Bastard Sword", 6, 15, 60, 50, 0) if eff_lvl >= 10 else (("Broad Sword", 4, 12, 48, 40, 0) if eff_lvl >= 4 else ("Sabre", 2, 8, 36, 17, 0))
                    )
                itype = ItemType.SWORD
            elif cat == "mace":
                if self.realistic and eff_lvl <= 2:
                    bname, min_d, max_d, dur, r_str, r_dex = ("Club", 1, 6, self.rng.randint(16, 20), 0, 0)
                else:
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
                if self.realistic and eff_lvl <= 2:
                    bname, min_d, max_d, dur, r_str, r_dex = ("Short Bow", 1, 4, self.rng.randint(24, 30), 0, 0)
                else:
                    bname, min_d, max_d, dur, r_str, r_dex = (
                        ("Long War Bow", 4, 14, 60, 0, 80) if eff_lvl >= 10 else (("Long Bow", 3, 10, 40, 0, 50) if eff_lvl >= 5 else ("Hunter's Bow", 2, 6, 36, 0, 30))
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
            elif eff_lvl >= (4 if self.realistic else 3):
                bname, itype, ac, dur, r_str = "Ring Mail", ItemType.MEDIUM_ARMOR, 16 + eff_lvl, 40, 25
            elif self.realistic and eff_lvl <= 2:
                bname, itype, ac, dur, r_str = self.rng.choice((
                    ("Rags", ItemType.LIGHT_ARMOR, self.rng.randint(2, 6), self.rng.randint(6, 12), 0),
                    ("Cape", ItemType.LIGHT_ARMOR, self.rng.randint(1, 5), self.rng.randint(10, 14), 0),
                    ("Cloak", ItemType.LIGHT_ARMOR, self.rng.randint(3, 7), self.rng.randint(12, 18), 0),
                    ("Robe", ItemType.LIGHT_ARMOR, self.rng.randint(4, 7), self.rng.randint(16, 22), 0),
                ))
            else:
                bname, itype, ac, dur, r_str = "Leather Armor", ItemType.LIGHT_ARMOR, 10 + eff_lvl, 28, 0
            pl_light = 0
            dmg_red = 0
            if is_magic:
                roll = self.rng.random()
                if roll < 0.35:
                    pl_ac = 25 + eff_lvl * 2
                    dmg_red = 1 + (eff_lvl // 5)
                    iname = f"Awesome {bname} of Stability" if eff_lvl >= 6 else f"Awesome {bname} of Balance"
                elif roll < 0.65:
                    res = 20 + eff_lvl
                    pl_fr, pl_lr, pl_mr = res, res, res
                    iname = f"{bname} of Resistance"
                elif roll < 0.85:
                    pl_hp = 20 + eff_lvl * 2
                    pl_ac = 15
                    iname = f"Saintly {bname} of Life"
                else:
                    pl_ac = 18 + eff_lvl
                    pl_light = self.rng.choice((-20, -40, 20))
                    iname = f"Fine {bname} of the Dark" if pl_light < 0 else f"Fine {bname} of Light"
                val += 450 + eff_lvl * 90
            return self._alloc_item(
                name=bname, iname=iname, itype=itype, durability=dur, max_dur=dur,
                ac=ac, pl_ac=pl_ac, pl_hp=pl_hp, pl_fr=pl_fr, pl_lr=pl_lr, pl_mr=pl_mr,
                pl_light=pl_light, dmg_red=dmg_red,
                min_str=r_str, magical=quality, identified=not is_magic, value=val, x=x, y=y,
            )

        if cat == "shield":
            if self.realistic and eff_lvl <= 2:
                bname, ac, dur, r_str = ("Buckler", self.rng.randint(1, 5), self.rng.randint(14, 18), 0)
            else:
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
            if self.realistic and eff_lvl <= 2:
                bname, ac, dur, r_str = ("Cap", self.rng.randint(1, 3), self.rng.randint(10, 15), 0)
            else:
                bname, ac, dur, r_str = (
                    ("Full Helm", 10 + eff_lvl // 2, 45, 35) if eff_lvl >= 7 else (("Helm", 6 + eff_lvl // 2, 30, 20) if eff_lvl >= 3 else ("Cap", 3 + eff_lvl // 2, 20, 0))
                )
            pl_light_h = 0
            dmg_red_h = 0
            if is_magic:
                h_roll = self.rng.random()
                if h_roll < 0.40:
                    pl_ac = 15 + eff_lvl
                    pl_vit = 5 + eff_lvl // 2
                    iname = f"Fine {bname} of Vitality"
                elif h_roll < 0.75:
                    pl_mag = 8 + eff_lvl // 2
                    pl_mana = 15 + eff_lvl
                    iname = f"{bname} of the Mind"
                else:
                    pl_ac = 12 + eff_lvl
                    pl_light_h = self.rng.choice((-20, -40, 20, 40))
                    dmg_red_h = 1 if pl_light_h < 0 else 0
                    iname = (
                        f"{bname} of the Night" if pl_light_h == -40
                        else (f"{bname} of the Dark" if pl_light_h < 0 else f"{bname} of Radiance")
                    )
                val += 300 + eff_lvl * 55
            return self._alloc_item(
                name=bname, iname=iname, itype=ItemType.HELM, durability=dur, max_dur=dur,
                ac=ac, pl_ac=pl_ac, pl_vit=pl_vit, pl_mag=pl_mag, pl_mana=pl_mana,
                pl_light=pl_light_h, dmg_red=dmg_red_h,
                min_str=r_str, magical=quality, identified=not is_magic, value=val, x=x, y=y,
            )

        # Ring or Amulet (always magic)
        itype = ItemType.RING if cat == "ring" else ItemType.AMULET
        bname = "Ring" if cat == "ring" else "Amulet"
        pl_light_j = 0
        j_roll = self.rng.random()
        if j_roll < 0.35:
            res = 18 + eff_lvl
            pl_fr, pl_lr, pl_mr = res, res, res
            iname = f"{bname} of Resist All"
        elif j_roll < 0.62:
            pl_str = 6 + eff_lvl // 2
            pl_dex = 6 + eff_lvl // 2
            pl_vit = 5 + eff_lvl // 2
            iname = f"{bname} of the Zodiac"
        elif j_roll < 0.85:
            pl_hp = 18 + eff_lvl * 2
            pl_mana = 18 + eff_lvl * 2
            iname = f"Dragon's {bname} of Life"
        else:
            pl_light_j = self.rng.choice((-20, -40, 20))
            pl_dex = 4 + eff_lvl // 3
            iname = f"{bname} of the Dark" if pl_light_j < 0 else f"{bname} of Light"
        return self._alloc_item(
            name=bname, iname=iname, itype=itype, durability=0, max_dur=0,
            pl_fr=pl_fr, pl_lr=pl_lr, pl_mr=pl_mr, pl_str=pl_str, pl_dex=pl_dex,
            pl_vit=pl_vit, pl_hp=pl_hp, pl_mana=pl_mana, pl_light=pl_light_j,
            magical=quality, identified=False, value=500 + eff_lvl * 90, x=x, y=y,
        )

    def _spawn_consumable(self, fmap: _FloorMap, x: int, y: int, *, base_lvl: int) -> None:
        roll = self.rng.random()
        if self.realistic and base_lvl <= 4 and self.difficulty == 0:
            if roll < 0.26:
                it = self._alloc_item(name="Potion of Healing", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_HEAL, value=50, x=x, y=y)
            elif roll < 0.46:
                it = self._alloc_item(name="Potion of Mana", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_MANA, value=50, x=x, y=y)
            elif roll < 0.58:
                it = self._alloc_item(name="Potion of Rejuvenation", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_REJUV, value=100, x=x, y=y)
            elif roll < 0.76:
                it = self._alloc_item(name="Scroll of Identify", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_SCROLL, spell=SpellID.IDENTIFY, value=100, x=x, y=y)
            elif roll < 0.86:
                pool = [SpellID.FIREBOLT, SpellID.CHARGED_BOLT, SpellID.HOLY_BOLT, SpellID.HEALING]
                if base_lvl >= 4:
                    pool.extend([SpellID.LIGHTNING, SpellID.FIREBALL, SpellID.MANA_SHIELD, SpellID.STONE_CURSE])
                sp = self.rng.choice(pool)
                sp_names = {
                    SpellID.FIREBOLT: "Book of Firebolt", SpellID.CHARGED_BOLT: "Book of Charged Bolt",
                    SpellID.HOLY_BOLT: "Book of Holy Bolt", SpellID.HEALING: "Book of Healing",
                    SpellID.LIGHTNING: "Book of Lightning", SpellID.FIREBALL: "Book of Fireball",
                    SpellID.MANA_SHIELD: "Book of Mana Shield", SpellID.STONE_CURSE: "Book of Stone Curse",
                }
                min_mag = {
                    SpellID.FIREBOLT: 15, SpellID.CHARGED_BOLT: 15, SpellID.HOLY_BOLT: 17, SpellID.HEALING: 17,
                    SpellID.LIGHTNING: 20, SpellID.FIREBALL: 28, SpellID.MANA_SHIELD: 25, SpellID.STONE_CURSE: 24,
                }[sp]
                it = self._alloc_item(
                    name=sp_names[sp], itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_BOOK,
                    spell=sp, min_mag=min_mag, value=450, x=x, y=y,
                )
            else:
                self.gold += self.rng.randint(10, 30)
                return
            fmap.ground_items.append(it.id)
            return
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
        """DevilutionX-like regular monster drop table (~22% drop rate in realistic mode)."""
        drop_rate = 0.22 if self.realistic else 0.30
        if self.rng.random() >= drop_rate:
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
        elif "leoric" in tname:
            pot = self._alloc_item(
                name="Potion of Full Rejuvenation", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_FULLREJUV, value=160, x=target.x, y=target.y
            )
            fmap.ground_items.append(pot.id)
        elif "lazarus" in tname or "diablo" in tname:
            pot = self._alloc_item(
                name="Potion of Full Rejuvenation", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_FULLREJUV, value=160, x=target.x, y=target.y
            )
            fmap.ground_items.append(pot.id)
        elif self.rng.random() < 0.45:
            self._spawn_consumable(fmap, target.x, target.y, base_lvl=base_lvl)

        # Multiplayer drop table: Butcher/Leoric drop boosted-ilvl Magic/Unique gear rather than SP quest rewards
        is_mp_boss = "leoric" in tname or "butcher" in tname
        drops = 2 if (is_mp_boss or "lazarus" in tname or "diablo" in tname) else 1
        drop_lvl = base_lvl + (5 if "leoric" in tname else (4 if "butcher" in tname else 0))
        u_chance = 0.40 if is_mp_boss else 0.15
        for _ in range(drops):
            it = self._spawn_random_equipment(
                fmap, target.x, target.y, base_lvl=drop_lvl, force_magic=True, allow_unique=True, unique_chance=u_chance
            )
            fmap.ground_items.append(it.id)

    def _spawn_container_loot(self, fmap: _FloorMap, obj: _SimObject) -> None:
        roll = self.rng.random()
        base_lvl = ((self.currlevel - 1) % 16) + 1
        if obj.otype == ObjectId.OBJ_WEAPONRACK:
            if self.realistic and base_lvl <= 2 and self.difficulty == 0:
                wname, wtype, wmin, wmax, wdur = self.rng.choice((
                    ("Short Sword", ItemType.SWORD, 2, 6, 22),
                    ("Club", ItemType.MACE, 1, 6, 18),
                    ("Short Bow", ItemType.BOW, 1, 4, 28),
                ))
                it = self._alloc_item(
                    name=wname, itype=wtype, durability=wdur, max_dur=wdur,
                    min_dam=wmin, max_dam=wmax, value=75, x=obj.x, y=obj.y,
                )
            else:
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
        elif self.realistic:
            if roll < 0.28:
                pot = self._alloc_item(
                    name="Potion of Healing", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_HEAL, value=50, x=obj.x, y=obj.y
                )
                fmap.ground_items.append(pot.id)
            elif roll < 0.45:
                sc = self._alloc_item(
                    name="Scroll of Identify", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_SCROLL, spell=SpellID.IDENTIFY, value=100, x=obj.x, y=obj.y
                )
                fmap.ground_items.append(sc.id)
            elif roll < 0.62:
                if base_lvl <= 2 and self.difficulty == 0:
                    aname, atype, aac, adur = self.rng.choice((
                        ("Rags", ItemType.LIGHT_ARMOR, self.rng.randint(2, 6), self.rng.randint(6, 12)),
                        ("Cape", ItemType.LIGHT_ARMOR, self.rng.randint(1, 5), self.rng.randint(10, 14)),
                        ("Cloak", ItemType.LIGHT_ARMOR, self.rng.randint(3, 6), self.rng.randint(12, 16)),
                        ("Cap", ItemType.HELM, self.rng.randint(1, 3), self.rng.randint(10, 15)),
                    ))
                    arm = self._alloc_item(
                        name=aname, itype=atype, durability=adur, max_dur=adur, ac=aac, value=45, x=obj.x, y=obj.y
                    )
                else:
                    arm = self._alloc_item(
                        name="Leather Armor", itype=ItemType.LIGHT_ARMOR, durability=24, max_dur=24, ac=11, value=180, x=obj.x, y=obj.y
                    )
                fmap.ground_items.append(arm.id)
            else:
                self.gold += self.rng.randint(8, 25)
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
            if self.realistic:
                if self.hero_class == HeroClass.WARRIOR:
                    heal_amt = max(10, int(self.max_hp * self.rng.uniform(0.375, 0.625)))
                elif self.hero_class == HeroClass.ROGUE:
                    heal_amt = max(8, int(self.max_hp * self.rng.uniform(0.25, 0.50)))
                else:
                    heal_amt = max(6, int(self.max_hp * self.rng.uniform(0.125, 0.375)))
                self.hp = min(self.max_hp, self.hp + heal_amt)
            else:
                self.hp = min(self.max_hp, self.hp + max(18, int(self.max_hp * 0.42)))
        elif it.misc_id == ItemMiscId.IMISC_FULLHEAL:
            self.hp = self.max_hp
        elif it.misc_id == ItemMiscId.IMISC_MANA:
            self.mana = min(self.max_mana, self.mana + max(15, int(self.max_mana * 0.45)))
        elif it.misc_id == ItemMiscId.IMISC_REJUV:
            if self.realistic:
                self.hp = min(self.max_hp, self.hp + max(8, int(self.max_hp * self.rng.uniform(0.35, 0.55))))
                self.mana = min(self.max_mana, self.mana + max(8, int(self.max_mana * self.rng.uniform(0.35, 0.55))))
            else:
                self.hp = self.max_hp
                self.mana = self.max_mana
        elif it.misc_id == ItemMiscId.IMISC_FULLREJUV:
            self.hp = self.max_hp
            self.mana = self.max_mana
        elif it.misc_id == ItemMiscId.IMISC_BOOK and it.spell > 0:
            # Authentic Diablo 1: reading a Spell Book learns the spell and raises its slvl (up to 15) if MAG >= min_mag
            if self.realistic and self._total_mag() < it.min_mag:
                return
            sp = int(it.spell)
            self.mem_spells |= 1 << (sp - 1)
            self.spell_levels[sp] = min(15, self.spell_levels.get(sp, 0) + 1)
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
                    self._remove_inv_slot(i)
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
        self._pending_attack_xy = None
        self._attack_hit_tick = 0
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

    def _fire_pending_attack(self, fmap: _FloorMap) -> None:
        """Resolve the queued melee/bow/spell attack at its authentic midpoint hit-frame (`_pAFNum`)."""
        if self._pending_attack_xy is not None:
            tx, ty = self._pending_attack_xy
            self._pending_attack_xy = None
            target = next(
                (m for m in fmap.monsters if m.mode != MonsterMode.DEATH and m.x == tx and m.y == ty),
                None,
            )
            if target is not None and max(abs(target.x - self.px), abs(target.y - self.py)) <= 1:
                self._resolve_player_attack(fmap, target, is_bow=False, use_spell=False)
            return
        if self._pending_attack_target is None:
            return
        midx = self._pending_attack_target
        self._pending_attack_target = None
        target = next((m for m in fmap.monsters if m.index == midx and m.mode != MonsterMode.DEATH), None)
        if target is None:
            return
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

    def _resolve_scroll_cast(self, scroll_id: int, spell_id: int) -> None:
        if spell_id == int(SpellID.HEALING):
            heal_amt = max(15, int(self.max_hp * 0.45))
            self.hp = min(self.max_hp, self.hp + heal_amt)
        elif spell_id == int(SpellID.TOWN_PORTAL) and self.currlevel > 0:
            self.currlevel = 0
            fmap0 = self._ensure_floor(self.difficulty, 0)
            self.px, self.py = fmap0.spawn_x, fmap0.spawn_y
            self.futx, self.futy = self.px, self.py
            self._pending_walk_target = None
        for i, v in enumerate(self.spd_list):
            if v == scroll_id:
                self.spd_list[i] = -1
                return
        for i, v in enumerate(self.inv_list):
            if v == scroll_id:
                self._remove_inv_slot(i)
                return

    def _advance_realistic_tick(self) -> None:
        if self.pmode == PlayerMode.PM_DEATH:
            return
        if self._queued_action_cmd is not None:
            delay, qcmd = self._queued_action_cmd
            if delay <= 1:
                self._queued_action_cmd = None
                self._executing_queued_cmd = True
                try:
                    self._apply_command(qcmd)
                finally:
                    self._executing_queued_cmd = False
            else:
                self._queued_action_cmd = (delay - 1, qcmd)
        fmap = self._current_floor()
        if (
            self.pmode in {PlayerMode.PM_ATTACK, PlayerMode.PM_RATTACK, PlayerMode.PM_SPELL}
            and self._action_ticks_left == self._attack_hit_tick
            and (self._pending_attack_target is not None or self._pending_attack_xy is not None)
        ):
            self._fire_pending_attack(fmap)
        if self._action_ticks_left > 1:
            self._action_ticks_left -= 1
            return
        self._action_ticks_left = 0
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
                op_range = 1 if self.realistic else 2
                for obj in fmap.objects:
                    if obj.index == oidx and max(abs(obj.x - self.px), abs(obj.y - self.py)) <= op_range:
                        if obj.otype in {ObjectId.OBJ_L1LDOOR, ObjectId.OBJ_L1RDOOR}:
                            obj.door_state = 1
                            obj.solid = False
                            obj.selectable = False
                            fmap.dpiece_cache.clear()
                        elif obj.otype in {
                            ObjectId.OBJ_BARREL,
                            ObjectId.OBJ_CHEST1,
                            ObjectId.OBJ_CHEST2,
                            ObjectId.OBJ_CHEST3,
                            ObjectId.OBJ_TCHEST1,
                            ObjectId.OBJ_TCHEST2,
                            ObjectId.OBJ_TCHEST3,
                            ObjectId.OBJ_WEAPONRACK,
                            ObjectId.OBJ_ARMORSTAND,
                        } and not obj.used:
                            obj.used = True
                            obj.solid = False
                            obj.selectable = False
                            if (
                                self.realistic
                                and not obj.disarmed
                                and obj.otype in {ObjectId.OBJ_TCHEST1, ObjectId.OBJ_TCHEST2, ObjectId.OBJ_TCHEST3}
                            ):
                                self._apply_damage(10 + self.currlevel * 2)
                                if self.hp <= 0:
                                    self.pmode = PlayerMode.PM_DEATH
                                    return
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
                    self._pending_attack_xy = None
                    self.pmode = PlayerMode.PM_ATTACK
                    total_t = self._attack_action_ticks(is_bow=False, use_spell=False)
                    self._action_ticks_left = total_t
                    self._attack_hit_tick = max(1, total_t // 2)
                    return
            if self._pending_walk_target is not None and (self.px, self.py) != self._pending_walk_target:
                tx, ty = self._pending_walk_target
                step = self._next_step_toward(fmap, self.px, self.py, tx, ty)
                if step is not None:
                    self.futx, self.futy = step
                    self.pmode = PlayerMode.PM_WALK_SIDEWAYS
                    self._action_ticks_left = 8
                    return
            self._pending_walk_target = None
            self.pmode = PlayerMode.PM_STAND
            return

        if self.pmode in {PlayerMode.PM_ATTACK, PlayerMode.PM_RATTACK, PlayerMode.PM_SPELL}:
            if self._pending_scroll_cast is not None:
                sc_id, sc_spell = self._pending_scroll_cast
                self._pending_scroll_cast = None
                self._resolve_scroll_cast(sc_id, sc_spell)
            elif self._pending_attack_target is not None or self._pending_attack_xy is not None:
                self._fire_pending_attack(fmap)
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
        res_fr = res_lr = res_mr = 0
        pl_light_total = 0
        dmg_red_total = 0
        fhr_bonus = 0
        total_dex = self.base_dex
        if self.realistic:
            for iid_r in self.inv_body:
                if iid_r >= 0 and iid_r in self.items:
                    rit = self.items[iid_r]
                    if rit.max_dur != DUR_INDESTRUCTIBLE and rit.max_dur > 0 and rit.durability <= 0:
                        continue
                    total_dex += rit.pl_dex
                    res_fr += rit.pl_fr
                    res_lr += rit.pl_lr
                    res_mr += rit.pl_mr
                    pl_light_total += rit.pl_light
                    dmg_red_total += rit.dmg_red
                    rname_l = ((rit.iname or "") + " " + (rit.name or "")).lower()
                    if "harmony" in rname_l:
                        fhr_bonus = max(fhr_bonus, 3)
                    elif "stability" in rname_l:
                        fhr_bonus = max(fhr_bonus, 2)
                    elif "balance" in rname_l:
                        fhr_bonus = max(fhr_bonus, 1)
            res_fr = max(0, min(75, res_fr))
            res_lr = max(0, min(75, res_lr))
            res_mr = max(0, min(75, res_mr))
        wake_radius = max(4, min(11, 7 + (pl_light_total // 10)))

        # Light-radius vision wake-up & pack chain-aggro for sleeping monsters
        if self.realistic:
            newly_woken: list[tuple[int, int, int]] = []
            for m in fmap.monsters:
                if m.mode == MonsterMode.DEATH or m.awake:
                    continue
                if "butcher" in m.name.lower():
                    butcher_door_closed = any(
                        o.otype in {ObjectId.OBJ_L1LDOOR, ObjectId.OBJ_L1RDOOR} and o.door_state == 0
                        and max(abs(o.x - m.x), abs(o.y - m.y)) <= 12
                        for o in fmap.objects
                    )
                    if butcher_door_closed:
                        continue
                mdist_w = max(abs(m.x - self.px), abs(m.y - self.py))
                if mdist_w <= wake_radius and self._has_los(fmap, m.x, m.y, self.px, self.py, missile=True):
                    m.awake = True
                    newly_woken.append((m.x, m.y, m.pack_id))
            if newly_woken:
                for m in fmap.monsters:
                    if m.mode == MonsterMode.DEATH or m.awake:
                        continue
                    if "butcher" in m.name.lower():
                        continue
                    if any(
                        max(abs(m.x - wx), abs(m.y - wy)) <= 5
                        or (m.pack_id == wp and max(abs(m.x - wx), abs(m.y - wy)) <= 8)
                        for wx, wy, wp in newly_woken
                    ):
                        m.awake = True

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
        # Authentic Diablo 1 (Jarulf's Guide): shields can ONLY block while standing still or doing a melee attack
        can_block = (not self.realistic) or self.pmode in {
            PlayerMode.PM_STAND,
            PlayerMode.PM_ATTACK,
        }
        for m in strikers:
            if self.realistic:
                if m.stone_ticks > 0 or m.hit_recovery_ticks > 0 or m.attack_cd > 0:
                    continue
                m.attack_cd = 7 if "butcher" in m.name.lower() else 15
            m.mode = MonsterMode.MELEE_ATTACK
            if self.realistic:
                min_hit = 0.15 if self.difficulty == 0 else (0.25 if self.difficulty == 1 else 0.30)
                _, mob_th = self._monster_ac_and_tohit(m)
                hit_chance = max(min_hit, min(0.95, (30 + mob_th + (m.mlvl - self.plevel) * 2 - ac) / 100.0))
            else:
                hit_chance = max(0.30, min(0.85, 0.70 + (m.mlvl * 2 - ac) * 0.012))
            if self.rng.random() > hit_chance:
                continue
            if has_shield and can_block:
                if self.realistic:
                    cls_blk = 30 if self.hero_class == HeroClass.WARRIOR else (20 if self.hero_class == HeroClass.ROGUE else 10)
                    block_chance = max(0.0, min(1.0, (total_dex + cls_blk + (self.plevel - m.mlvl) * 2) / 100.0))
                else:
                    block_chance = 0.35 if self.hero_class == HeroClass.WARRIOR else 0.20
                if self.rng.random() < block_chance:
                    blocked_hit = True
                    if self.rng.random() < (0.50 if self.realistic else 0.35):
                        self._wear_slot(EquipSlot.RIGHTHAND)
                    continue
            raw_dmg = self.rng.randint(m.min_dam, m.max_dam)
            if self.realistic:
                mitigated = max(1, raw_dmg - dmg_red_total)
            else:
                mitigated = max(1, raw_dmg - (ac // 4))
            hp_lost = self._apply_damage(mitigated)
            hits_taken += 1
            if hp_lost > max_single_hit:
                max_single_hit = hp_lost
            if self.realistic and "leoric" in m.name.lower() and mitigated > 0:
                m.hp = min(m.max_hp, m.hp + mitigated)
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
                if m.mode == MonsterMode.DEATH or not m.is_ranged or not m.awake or m.stone_ticks > 0 or m.hit_recovery_ticks > 0:
                    continue
                dist = max(abs(m.x - self.px), abs(m.y - self.py))
                if 2 <= dist <= 10 and m.attack_cd <= 0 and self._has_los(fmap, m.x, m.y, self.px, self.py, missile=True):
                    m.attack_cd = 20 if m.unique else 32
                    m.mode = MonsterMode.RANGED_ATTACK
                    mname = m.name.lower()
                    is_spell_ranged = any(
                        kw in mname for kw in ("shaman", "acid", "witch", "hell spawn", "advocate", "lazarus", "blackjade", "red vex", "diablo", "viper", "lightning demon")
                    )
                    if is_spell_ranged:
                        r_hit_chance = 0.72
                    else:
                        min_hit_r = 0.05 if self.difficulty == 0 else (0.10 if self.difficulty == 1 else 0.15)
                        _, mob_th_r = self._monster_ac_and_tohit(m)
                        r_hit_chance = max(min_hit_r, min(0.95, (30 + mob_th_r + (m.mlvl - self.plevel) * 2 - ac) / 100.0))
                    # Spawn lightweight travelling projectile (enables perpendicular dodging & realistic flight time)
                    vx = float(self.px - m.x)
                    vy = float(self.py - m.y)
                    vlen = max(1.0, (vx * vx + vy * vy) ** 0.5)
                    raw_dmg = self.rng.randint(m.min_dam, m.max_dam)
                    is_splash_spell = any(kw in mname for kw in ("advocate", "lazarus", "diablo"))
                    step_mod = 1 if (not is_spell_ranged or "lightning" in mname) else 2
                    fmap.missiles.append(
                        _SimMissile(
                            x=float(m.x) + vx / vlen,
                            y=float(m.y) + vy / vlen,
                            dx=vx / vlen,
                            dy=vy / vlen,
                            step_mod=step_mod,
                            ttl=14,
                            raw_dmg=raw_dmg,
                            mlvl=m.mlvl,
                            mname=mname,
                            is_spell=is_spell_ranged,
                            r_hit_chance=r_hit_chance,
                            is_splash=is_splash_spell,
                        )
                    )

            # Advance active enemy projectiles (O(M), typically 0-8 active)
            if fmap.missiles:
                closed_doors_m = {
                    (o.x, o.y)
                    for o in fmap.objects
                    if o.otype in {ObjectId.OBJ_L1LDOOR, ObjectId.OBJ_L1RDOOR} and o.door_state == 0
                }
                next_missiles: list[_SimMissile] = []
                for ms in fmap.missiles:
                    ms.ttl -= 1
                    if ms.ttl <= 0:
                        continue
                    if self.tick % ms.step_mod == 0:
                        ms.x += ms.dx
                        ms.y += ms.dy
                    ix, iy = int(round(ms.x)), int(round(ms.y))
                    if ((ix, iy) in fmap.solid and (ix, iy) not in fmap.grated) or (ix, iy) in closed_doors_m:
                        continue
                    if ix == self.px and iy == self.py:
                        if self.rng.random() < ms.r_hit_chance:
                            if (not ms.is_spell) and has_shield and can_block:
                                cls_blk_r = 30 if self.hero_class == HeroClass.WARRIOR else (20 if self.hero_class == HeroClass.ROGUE else 10)
                                blk_r = max(0.0, min(1.0, (total_dex + cls_blk_r + (self.plevel - ms.mlvl) * 2) / 100.0))
                                if self.rng.random() < blk_r:
                                    blocked_hit = True
                                    if self.rng.random() < 0.35:
                                        self._wear_slot(EquipSlot.RIGHTHAND)
                                    continue
                            if ms.is_spell:
                                if "lightning" in ms.mname:
                                    r_pct = res_lr
                                elif any(kw in ms.mname for kw in ("witch", "hell spawn", "viper", "blackjade", "red vex")):
                                    r_pct = res_mr
                                else:
                                    r_pct = res_fr
                                # Authentic Diablo 1: shields can block projectile spells ONLY at 0% resist for that element;
                                # Fireball splash cannot be blocked alongside the direct projectile.
                                if r_pct == 0 and has_shield and can_block:
                                    cls_blk_s = 30 if self.hero_class == HeroClass.WARRIOR else (20 if self.hero_class == HeroClass.ROGUE else 10)
                                    blk_s = max(0.0, min(1.0, (total_dex + cls_blk_s + (self.plevel - ms.mlvl) * 2) / 100.0))
                                    if self.rng.random() < blk_s:
                                        blocked_hit = True
                                        if self.rng.random() < 0.35:
                                            self._wear_slot(EquipSlot.RIGHTHAND)
                                        if not ms.is_splash:
                                            continue
                                        r_mit = max(1, ms.raw_dmg // 2)
                                    else:
                                        r_mit = max(1, ms.raw_dmg)
                                else:
                                    r_mit = max(1, int(ms.raw_dmg * (100 - r_pct) / 100.0))
                            else:
                                r_mit = max(1, ms.raw_dmg - dmg_red_total)
                            hp_lost_r = self._apply_damage(r_mit)
                            if "acid" in ms.mname or "spitter" in ms.mname:
                                fmap.acid_puddles[(self.px, self.py)] = 3
                            hits_taken += 1
                            if hp_lost_r > max_single_hit:
                                max_single_hit = hp_lost_r
                        continue
                    next_missiles.append(ms)
                fmap.missiles = next_missiles

            # Tick active Acid Beast / Spitter puddles
            if fmap.acid_puddles:
                if (self.px, self.py) in fmap.acid_puddles and self.tick % 4 == 0:
                    base_lvl_p = ((max(1, self.currlevel) - 1) % 16) + 1
                    puddle_dmg = max(1, int((2 + base_lvl_p // 2) * (100 - res_fr) / 100.0))
                    self._apply_damage(puddle_dmg)
                expired_p = [pos_p for pos_p, rem_p in fmap.acid_puddles.items() if rem_p <= 1]
                for pos_p in expired_p:
                    fmap.acid_puddles.pop(pos_p, None)
                for pos_p in list(fmap.acid_puddles):
                    fmap.acid_puddles[pos_p] -= 1

        if self.hp <= 0:
            self.pmode = PlayerMode.PM_DEATH
            return
        if self.realistic:
            if max_single_hit >= self.plevel:
                self.pmode = PlayerMode.PM_GOTHIT
                # Authentic Diablo 1 (Jarulf's Guide) hit recovery frames at 20 FPS: Warrior 6, Rogue 7, Sorcerer 8
                base_rec = 6 if self.hero_class == HeroClass.WARRIOR else (7 if self.hero_class == HeroClass.ROGUE else 8)
                self._action_ticks_left = max(3, base_rec - fhr_bonus)
                self._pending_walk_target = None
                self._pending_attack_target = None
                self._pending_attack_xy = None
                self._pending_operate_idx = None
                self._pending_get_item_id = None
                self._queued_action_cmd = None
                self._pending_scroll_cast = None
            elif blocked_hit:
                # Authentic DevilutionX StartPlrBlock: always interrupts into PM_BLOCK (cancels un-landed attacks)
                self.pmode = PlayerMode.PM_BLOCK
                self._pending_walk_target = None
                self._pending_attack_target = None
                self._pending_attack_xy = None
                self._pending_operate_idx = None
                self._pending_get_item_id = None
                self._queued_action_cmd = None
                self._pending_scroll_cast = None
                sh_name = ((shield_it.iname or "") + " " + (shield_it.name or "")).lower() if shield_it is not None else ""
                has_fb = shield_it is not None and (bool(shield_it.flags & 0x00008000) or "blocking" in sh_name or "stormshield" in sh_name)
                if has_fb or self.hero_class == HeroClass.WARRIOR:
                    self._action_ticks_left = 2
                elif self.hero_class == HeroClass.ROGUE:
                    self._action_ticks_left = 4
                else:
                    self._action_ticks_left = 6
        elif hits_taken >= 2 and self.hp > 0:
            self.pmode = PlayerMode.PM_GOTHIT

        # Move non-adjacent aggroed monsters toward player
        occupied = {(self.px, self.py)} | {(m.x, m.y) for m in fmap.monsters if m.mode != MonsterMode.DEATH}
        for m in fmap.monsters:
            if self.realistic and m.attack_cd > 0:
                m.attack_cd -= 1
            if m.mode == MonsterMode.DEATH:
                continue
            if self.realistic and not m.awake:
                continue
            if self.realistic and m.stone_ticks > 0:
                m.stone_ticks -= 1
                m.mode = MonsterMode.STAND
                continue
            if self.realistic and m.hit_recovery_ticks > 0:
                m.hit_recovery_ticks -= 1
                m.mode = MonsterMode.HIT_RECOVERY
                continue
            if self.realistic and "butcher" in m.name.lower():
                butcher_door_closed = any(
                    o.otype in {ObjectId.OBJ_L1LDOOR, ObjectId.OBJ_L1RDOOR} and o.door_state == 0
                    and max(abs(o.x - m.x), abs(o.y - m.y)) <= 12
                    for o in fmap.objects
                )
                if butcher_door_closed:
                    m.mode = MonsterMode.STAND
                    continue
            if self.realistic and "leoric" in m.name.lower() and m.attack_cd <= 0:
                dead_skel = next(
                    (
                        d for d in fmap.monsters
                        if d.mode == MonsterMode.DEATH and "skeleton" in d.name.lower()
                        and max(abs(d.x - m.x), abs(d.y - m.y)) <= 6 and (d.x, d.y) not in occupied
                    ),
                    None,
                )
                if dead_skel is not None:
                    dead_skel.mode = MonsterMode.STAND
                    dead_skel.hp = dead_skel.max_hp
                    occupied.add((dead_skel.x, dead_skel.y))
                    m.attack_cd = 40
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
                mname_sp = m.name.lower()
                is_skel_bow = "skeleton archer" in mname_sp or "corpse bow" in mname_sp or "burning dead archer" in mname_sp or "horror archer" in mname_sp
                if m.is_ranged and dist <= 3 and "diablo" not in mname_sp:
                    # Authentic MAI_SkelBow: Skeleton Archers barely move/kite compared to Goat Archers & Hell casters
                    if is_skel_bow:
                        if self.tick % 28 == 0 and self.rng.random() < 0.35:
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
                    kite_mod = (
                        9 if any(s in mname_sp for s in ("clan archer", "goat archer"))
                        else (10 if any(s in mname_sp for s in ("witch", "succub", "hell spawn", "advocate", "lazarus", "blackjade", "red vex", "viper")) else 14)
                    )
                    if self.tick % kite_mod == 0:
                        best_kite = None
                        best_kd = dist
                        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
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
                if m.is_ranged and "diablo" not in mname_sp and 3 <= dist <= 6 and self._has_los(fmap, m.x, m.y, self.px, self.py, missile=True):
                    continue
                if is_skel_bow:
                    move_mod = 24  # MAI_SkelBow barely walks even when out of LoS
                elif "butcher" in mname_sp:
                    move_mod = 6  # Famously faster than player (8 ticks/tile)
                elif any(s in mname_sp for s in ("zombie", "ghoul", "rotting", "black death")):
                    move_mod = 16  # Slow undead (~half player speed)
                elif any(s in mname_sp for s in ("scavenger", "hidden", "horned", "blood knight", "steel lord", "storm rider", "diablo")):
                    move_mod = 8  # Matches player walk speed (8 ticks/tile)
                elif any(s in mname_sp for s in ("clan archer", "goat archer")):
                    move_mod = 9  # Fast cowardly Goat Archers
                else:
                    move_mod = 10  # Standard monsters (slightly slower than player's 8)
                if self.tick % move_mod != 0:
                    continue
            chase_range = 13 if self.realistic else 7
            if dist <= chase_range:
                step = self._next_step_toward(fmap, m.x, m.y, self.px, self.py)
                if step is None or step in occupied:
                    # O(8) melee flanking around blocking allies/pillars so open rooms surround the hero
                    best_flank: tuple[int, int] | None = None
                    best_score = (dist, abs(m.x - self.px) + abs(m.y - self.py))
                    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                        nx, ny = m.x + dx, m.y + dy
                        if (nx, ny) in occupied or not self._is_step_passable(fmap, m.x, m.y, nx, ny):
                            continue
                        sc = (max(abs(nx - self.px), abs(ny - self.py)), abs(nx - self.px) + abs(ny - self.py))
                        if sc <= best_score:
                            best_score = sc
                            best_flank = (nx, ny)
                    step = best_flank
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
        p.pManaShield = self.mana_shield
        p._pGold = self.gold
        p.HoldItem = self.hold_item
        min_d, max_d, ac = self._player_stats()
        p._pArmorClass = ac
        p._pIMinDam = min_d
        p._pIMaxDam = max_d
        res_fr_p = res_lr_p = res_mr_p = 0
        for iid_rp in self.inv_body:
            if iid_rp >= 0 and iid_rp in self.items:
                rit_p = self.items[iid_rp]
                if rit_p.max_dur != DUR_INDESTRUCTIBLE and rit_p.max_dur > 0 and rit_p.durability <= 0:
                    continue
                res_fr_p += rit_p.pl_fr
                res_lr_p += rit_p.pl_lr
                res_mr_p += rit_p.pl_mr
        p._pFireResist = max(0, min(75, res_fr_p))
        p._pLightResist = max(0, min(75, res_lr_p))
        p._pMagResist = max(0, min(75, res_mr_p))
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
            closed_doors_dp = {
                (o.x, o.y)
                for o in fmap.objects
                if o.otype in {ObjectId.OBJ_L1LDOOR, ObjectId.OBJ_L1RDOOR} and o.door_state == 0
            }
            px = self.px
            py = self.py
            cached_tiles = []
            for ox, oy in offsets:
                x = px + ox
                y = py + oy
                if 0 <= x < self._map_size and 0 <= y < self._map_size:
                    is_sol = (x, y) in solid or (x, y) in closed_doors_dp
                    cached_tiles.append(
                        data_pb2.TileData(
                            x=x,
                            y=y,
                            type=10 if is_sol else 1,
                            solid=is_sol,
                            stopMissile=(is_sol and (x, y) not in fmap.grated),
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
