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
    LEVELS_PER_DIFFICULTY,
    MAX_EXPERIENCE,
    MAX_PLAYER_LEVEL,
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
    min_dam: int = 0
    max_dam: int = 0
    ac: int = 0
    magical: int = ItemQuality.NORMAL
    identified: bool = True
    value: int = 50
    x: int = 0
    y: int = 0
    pl_to_hit: int = 0
    pl_ac: int = 0
    pl_mana: int = 0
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
        p._iMinDam = self.min_dam
        p._iMaxDam = self.max_dam
        p._iAC = self.ac
        p._iMinStr = self.min_str
        p._iMinDex = self.min_dex
        p._iMinMag = self.min_mag
        if not partial and self.identified:
            p._iPLToHit = self.pl_to_hit
            p._iPLAC = self.pl_ac
            p._iPLMana = self.pl_mana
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
    ) -> None:
        self.seed = seed
        self.hero_class = hero_class
        self.host = host
        self.port = port
        self.max_ticks = max_ticks
        self.max_depth_cap = max_depth_cap
        self.inject_leaks = inject_leaks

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
        self.px = 25
        self.py = 25
        self.pmode = PlayerMode.PM_STAND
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
        self.abl_spells = (1 << (SpellID.ITEM_REPAIR - 1)) if hero_class == HeroClass.WARRIOR else 0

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
                durability=28, max_dur=28, min_dam=3, max_dam=6, value=120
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
        grid = [0] * 40
        for idx, iid in enumerate(self.inv_list):
            if iid >= 0 and idx < 40:
                grid[idx] = idx + 1
        return grid

    def _ensure_floor(self, diff: int, lvl: int) -> _FloorMap:
        key = (diff, lvl)
        if key in self.floors:
            return self.floors[key]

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

    def _is_walkable(self, fmap: _FloorMap, x: int, y: int) -> bool:
        if x < 0 or y < 0 or x >= MAP_SIZE or y >= MAP_SIZE:
            return False
        if (x, y) in fmap.solid:
            return False
        for o in fmap.objects:
            if o.solid and o.x == x and o.y == y:
                return False
        return True

    def _next_step_toward(self, fmap: _FloorMap, sx: int, sy: int, tx: int, ty: int) -> tuple[int, int] | None:
        if (sx, sy) == (tx, ty):
            return None
        occupied = {(m.x, m.y) for m in fmap.monsters if m.mode != MonsterMode.DEATH}
        heap: list[tuple[int, int, int, tuple[int, int] | None]] = [(abs(tx - sx) + abs(ty - sy), 0, sx, sy, None)]  # type: ignore[list-item]
        # Clean typed A*
        pq: list[tuple[int, int, int, int, tuple[int, int] | None]] = [(abs(tx - sx) + abs(ty - sy), 0, sx, sy, None)]
        best_g: dict[tuple[int, int], int] = {(sx, sy): 0}
        while pq:
            _, g, x, y, first = heapq.heappop(pq)
            if (x, y) == (tx, ty):
                return first
            if g > best_g.get((x, y), 10**9):
                continue
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                nx, ny = x + dx, y + dy
                if not self._is_walkable(fmap, nx, ny):
                    continue
                if (nx, ny) != (tx, ty) and (nx, ny) in occupied:
                    continue
                ng = g + 1
                if ng < best_g.get((nx, ny), 10**9):
                    best_g[(nx, ny)] = ng
                    step = (nx, ny) if first is None else first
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

        if cname == "identifyItem":
            iid = cmd.identifyItem.ID
            # Find an identify scroll in inv/belt
            scroll_pos = self._find_identify_scroll()
            if scroll_pos is not None and iid in self.items:
                self._remove_slot(*scroll_pos)
                self.items[iid].identified = True
            return

        if cname == "skillRepair":
            iid = cmd.skillRepair.ID
            it = self.items.get(iid)
            if self.hero_class == HeroClass.WARRIOR and it is not None and it.max_dur > 2 and it.max_dur != DUR_INDESTRUCTIBLE:
                it.max_dur -= 1
                it.durability = it.max_dur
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
                if abs(tx - 22) <= 1 and abs(ty - 22) <= 1 and max(abs(self.px - 22), abs(self.py - 22)) <= 3:
                    self.active_store = "griswold_root"
                elif abs(tx - 28) <= 1 and abs(ty - 22) <= 1 and max(abs(self.px - 28), abs(self.py - 22)) <= 3:
                    self.active_store = "pepin_root"
                elif abs(tx - 25) <= 1 and abs(ty - 28) <= 1 and max(abs(self.px - 25), abs(self.py - 28)) <= 3:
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
            if cname == "buyItem" and self.active_store == "pepin_buy":
                it = self.items.get(cmd.buyItem.ID)
                if it is not None and self.gold >= it.value:
                    self.gold -= it.value
                    bought = self._alloc_item(
                        name=it.name,
                        itype=it.itype,
                        misc_id=it.misc_id,
                        spell=it.spell,
                        value=it.value,
                    )
                    self._add_to_inv_or_belt(bought)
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
                if obj.index == idx and max(abs(obj.x - self.px), abs(obj.y - self.py)) <= 2:
                    if obj.otype in {ObjectId.OBJ_L1LDOOR, ObjectId.OBJ_L1RDOOR}:
                        obj.door_state = 1
                        obj.solid = False
                        obj.selectable = False
                    elif obj.otype in {ObjectId.OBJ_SHRINEL, ObjectId.OBJ_SHRINER, ObjectId.OBJ_GOATSHRINE, ObjectId.OBJ_CAULDRON} and not obj.used:
                        obj.used = True
                        if obj.shrine_type == ShrineType.DIVINE:
                            self.hp = self.max_hp
                            self.mana = self.max_mana
                        elif obj.shrine_type == ShrineType.SACRED:
                            self.max_mana = max(0, self.max_mana - 6)
                            self.mana = min(self.mana, self.max_mana)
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
            dist = max(abs(target.x - self.px), abs(target.y - self.py))
            is_bow = (
                self.inv_body[EquipSlot.LEFTHAND] >= 0
                and self.items[self.inv_body[EquipSlot.LEFTHAND]].itype == ItemType.BOW
            )
            use_spell = cname == "castMonster" and self.rspell == SpellID.FIREBOLT and self.mana >= 6
            attack_range = 7 if (is_bow or use_spell) else 1
            if dist <= attack_range:
                min_d, max_d, _ = self._player_stats()
                if use_spell:
                    self.mana -= 6
                    dmg = 10 + self.base_mag // 4 + self.rng.randint(0, 5)
                    self.pmode = PlayerMode.PM_SPELL
                else:
                    dmg = self.rng.randint(min_d, max_d)
                    self.pmode = PlayerMode.PM_RATTACK if is_bow else PlayerMode.PM_ATTACK
                    self._swing_counter += 1
                    if not is_bow and self._swing_counter % 2 == 0:
                        self._wear_slot(EquipSlot.LEFTHAND)
                target.hp -= dmg
                if target.hp <= 0:
                    target.hp = 0
                    target.mode = MonsterMode.DEATH
                    self._grant_xp(target.xp, mlvl=target.mlvl)
                    if target.name.lower() == "diablo":
                        self._on_diablo_slain()
                else:
                    target.mode = MonsterMode.HIT_RECOVERY
            else:
                step = self._next_step_toward(fmap, self.px, self.py, target.x, target.y)
                if step is not None:
                    self.px, self.py = step
                    self.pmode = PlayerMode.PM_WALK_SIDEWAYS
            return

    def _refresh_pepin_stock(self) -> None:
        self.store_stock.clear()
        for name, misc_id, spell, val in (
            ("Potion of Healing", ItemMiscId.IMISC_HEAL, SpellID.NULL, 60),
            ("Potion of Full Rejuvenation", ItemMiscId.IMISC_FULLREJUV, SpellID.NULL, 160),
            ("Scroll of Identify", ItemMiscId.IMISC_SCROLL, SpellID.IDENTIFY, 90),
        ):
            it = self._alloc_item(name=name, itype=ItemType.MISC, misc_id=misc_id, spell=spell, value=val)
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

    def _descend_to(self, next_lvl: int) -> None:
        depth = self.difficulty * LEVELS_PER_DIFFICULTY + next_lvl
        if depth > self.max_depth_cap:
            return
        self.currlevel = next_lvl
        fmap = self._current_floor()
        self.px = fmap.spawn_x
        self.py = fmap.spawn_y
        self.active_store = ""

    def _on_diablo_slain(self) -> None:
        if self.difficulty < Difficulty.HELL:
            next_diff = self.difficulty + 1
            min_lvl = DIFFICULTY_MIN_LEVEL[next_diff]
            min_xp = DIFFICULTY_MIN_XP[next_diff]
            if self.plevel >= min_lvl and self.xp >= min_xp:
                self._diablo_death_pending_advance = True
            else:
                self._gate_blocked_stop = True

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
        for m in strikers:
            m.mode = MonsterMode.MELEE_ATTACK
            hit_chance = max(0.30, min(0.85, 0.70 + (m.mlvl * 2 - ac) * 0.012))
            if self.rng.random() > hit_chance:
                continue
            if has_shield:
                block_chance = 0.35 if self.hero_class == HeroClass.WARRIOR else 0.20
                if self.rng.random() < block_chance:
                    if self.rng.random() < 0.35:
                        self._wear_slot(EquipSlot.RIGHTHAND)
                    continue
            raw_dmg = self.rng.randint(m.min_dam, m.max_dam)
            mitigated = max(1, raw_dmg - (ac // 4))
            self.hp -= mitigated
            hits_taken += 1
            if self.rng.random() < 0.35:
                self._wear_slot(EquipSlot.RIGHTHAND if self.inv_body[EquipSlot.RIGHTHAND] >= 0 else EquipSlot.BODY)
            if m.is_black_death:
                self.max_hp = max(1, self.max_hp - 1)
                self.hp = min(self.hp, self.max_hp)

        if hits_taken >= 2 and self.hp > 0:
            self.pmode = PlayerMode.PM_GOTHIT
        elif self.hp <= 0:
            self.pmode = PlayerMode.PM_DEATH
            return

        # Move non-adjacent aggroed monsters toward player
        occupied = {(self.px, self.py)} | {(m.x, m.y) for m in fmap.monsters if m.mode != MonsterMode.DEATH}
        for m in fmap.monsters:
            if m.mode == MonsterMode.DEATH or m in adjacent_attackers:
                continue
            dist = max(abs(m.x - self.px), abs(m.y - self.py))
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
        f.cursor = 1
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
        p._pfutx = self.px
        p._pfuty = self.py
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
                if 0 <= x < MAP_SIZE and 0 <= y < MAP_SIZE:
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
            towners = [
                (0, 1, 22, 22, "Griswold"),
                (1, 4, 28, 22, "Pepin"),
                (2, 3, 25, 28, "Cain"),
            ]
            for tid, ttype, tx, ty, tname in towners:
                tw = f.townerData.add()
                tw.ID = tid
                if is_tile_on_screen(self.px, self.py, tx, ty, char_panel_open=self.chrflag):
                    tw._ttype = ttype
                    tw._tx = tx
                    tw._ty = ty
                    tw._tName = tname
                else:
                    tw._ttype = -1
                    tw._tx = -1
                    tw._ty = -1
                    tw._tName = ""

            store_map = {
                "griswold_root": (1, [StoreOption.REPAIR, StoreOption.SELL, StoreOption.EXIT], []),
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
            elif self.active_store == "pepin_buy":
                f.stextflag = 4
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
