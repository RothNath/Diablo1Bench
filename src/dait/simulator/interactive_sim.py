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
from dait.simulator.item_drops import (
    BASE_ITEMS,
    compute_ilvl,
    generate_consumable_kwargs,
    generate_container_drops,
    generate_equipment_kwargs,
)
from dait.simulator.monsters import (
    AIKind,
    Race,
    UniqueMod,
    classify_monster,
    roll_unique_mods,
)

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

    def __post_init__(self) -> None:
        if self.itype in {ItemType.MISC, ItemType.GOLD, ItemType.RING, ItemType.AMULET}:
            self.durability = 0
            self.max_dur = 0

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
        elif partial:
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
    unique_mods: int = UniqueMod.NONE
    # Precomputed once in __post_init__ (zero per-tick string scanning)
    race: int = Race.DEMON
    ai_kind: int = AIKind.MELEE
    fire_res: int = 0
    light_res: int = 0
    magic_res: int = 0
    ac_bonus: int = 0
    to_hit_bonus: int = 0
    is_spell_caster: bool = False
    is_splash_spell: bool = False
    is_acid: bool = False
    immune_stone_curse: bool = False
    stone_form: bool = False
    charge_cd: int = 0
    blink_cd: int = 0
    scav_healed: bool = False

    def __post_init__(self) -> None:
        prof = classify_monster(
            self.name,
            is_ranged=self.is_ranged,
            is_shaman=self.is_shaman,
            unique=self.unique,
        )
        self.race = prof.race
        self.ai_kind = prof.ai_kind
        self.fire_res = prof.fire_res
        self.light_res = prof.light_res
        self.magic_res = prof.magic_res
        self.ac_bonus = prof.ac_bonus
        self.to_hit_bonus = prof.to_hit_bonus
        self.is_spell_caster = prof.is_spell_caster
        self.is_splash_spell = prof.is_splash_spell
        self.is_acid = prof.is_acid
        self.immune_stone_curse = prof.immune_stone_curse
        self.stone_form = prof.starts_stone
        if self.unique_mods:
            if self.unique_mods & UniqueMod.EXTRA_STRONG:
                self.min_dam = max(self.min_dam + 1, int(self.min_dam * 1.35))
                self.max_dam = max(self.max_dam + 2, int(self.max_dam * 1.35))
            if self.unique_mods & UniqueMod.FIRE_ENCHANTED:
                self.fire_res = max(self.fire_res, 75)
            if self.unique_mods & UniqueMod.LIGHT_ENCHANTED:
                self.light_res = max(self.light_res, 75)
            if self.unique_mods & UniqueMod.MAGIC_RESISTANT:
                self.fire_res = max(self.fire_res, 50)
                self.light_res = max(self.light_res, 50)
                self.magic_res = max(self.magic_res, 50)
            if self.unique_mods & UniqueMod.STONE_SKIN:
                self.ac_bonus += 15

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
    trap_type: int = 0  # 0=none, 1=arrow, 2=firebolt, 3=nova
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
    element: int = 0  # 0=physical, 1=fire, 2=lightning, 3=magic, 4=acid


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
    obj_by_chunk: dict[tuple[int, int], list[_SimObject]] = field(default_factory=dict)
    mob_by_chunk: dict[tuple[int, int], list[_SimMonster]] = field(default_factory=dict)
    closed_doors: set[tuple[int, int]] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.rebuild_spatial_index()

    def rebuild_spatial_index(self) -> None:
        self.obj_by_chunk.clear()
        self.mob_by_chunk.clear()
        self.closed_doors.clear()
        for o in self.objects:
            ck = (o.x >> 4, o.y >> 4)
            self.obj_by_chunk.setdefault(ck, []).append(o)
            if o.otype in {ObjectId.OBJ_L1LDOOR, ObjectId.OBJ_L1RDOOR} and o.door_state == 0:
                self.closed_doors.add((o.x, o.y))
        for m in self.monsters:
            ck = (m.x >> 4, m.y >> 4)
            self.mob_by_chunk.setdefault(ck, []).append(m)

    def move_monster(self, m: _SimMonster, nx: int, ny: int) -> None:
        old_ck = (m.x >> 4, m.y >> 4)
        new_ck = (nx >> 4, ny >> 4)
        m.x = nx
        m.y = ny
        if old_ck != new_ck:
            old_list = self.mob_by_chunk.get(old_ck)
            if old_list is not None:
                try:
                    old_list.remove(m)
                except ValueError:
                    pass
            self.mob_by_chunk.setdefault(new_ck, []).append(m)

    def find_monster_at(self, x: int, y: int) -> _SimMonster | None:
        cm = self.mob_by_chunk.get((x >> 4, y >> 4))
        if not cm:
            return None
        for m in cm:
            if m.hp > 0 and m.mode != MonsterMode.DEATH and m.x == x and m.y == y:
                return m
        return None

    def open_door(self, obj: _SimObject) -> None:
        obj.door_state = 1
        obj.solid = False
        obj.selectable = False
        self.closed_doors.discard((obj.x, obj.y))
        self.dpiece_cache.clear()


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
        self._map_size = 96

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
        self.px = 75
        self.py = 68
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
        self._pending_self_cast: tuple[str, int] | None = None
        self.plevel = 1
        self.xp = 0
        self.gold = 200
        self.base_str = 30 if hero_class == HeroClass.WARRIOR else (20 if hero_class == HeroClass.ROGUE else 15)
        self.base_mag = 10 if hero_class == HeroClass.WARRIOR else (15 if hero_class == HeroClass.ROGUE else 35)
        self.base_dex = 20 if hero_class == HeroClass.WARRIOR else (30 if hero_class == HeroClass.ROGUE else 15)
        self.base_vit = 25 if hero_class == HeroClass.WARRIOR else 20
        self.stat_pts = 0
        self.max_hp = 70 if hero_class == HeroClass.WARRIOR else (45 if hero_class == HeroClass.ROGUE else 30)
        self.max_mana = 10 if hero_class == HeroClass.WARRIOR else (22 if hero_class == HeroClass.ROGUE else 70)
        self.hp = self.max_hp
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
        self._dropped_uniques: set[str] = set()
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
        self.gold = 0
        self._add_gold_to_inv(100)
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

    _GOLD_MAX_LIMIT = 5000

    def _sync_gold_from_inv(self) -> None:
        total = 0
        for iid_g in self.inv_list:
            if iid_g >= 0 and iid_g in self.items and self.items[iid_g].itype == ItemType.GOLD:
                total += max(0, int(self.items[iid_g].value))
        self.gold = total

    def _add_gold_to_inv(self, amount: int) -> int:
        """Add gold respecting DevilutionX's 5000g-per-1x1-slot pile cap. Returns amount added."""
        rem = max(0, int(amount))
        if rem <= 0:
            return 0
        added = 0
        # 1. Fill existing non-full gold piles first
        for iid_g in self.inv_list:
            if rem <= 0:
                break
            if iid_g >= 0 and iid_g in self.items and self.items[iid_g].itype == ItemType.GOLD:
                pile = self.items[iid_g]
                space = self._GOLD_MAX_LIMIT - max(0, int(pile.value))
                if space > 0:
                    take = min(rem, space)
                    pile.value += take
                    rem -= take
                    added += take
        # 2. Allocate new 1x1 gold pile(s) for remaining gold
        while rem > 0:
            chunk = min(rem, self._GOLD_MAX_LIMIT)
            pile = self._alloc_item(name="Gold", itype=ItemType.GOLD, value=chunk)
            if not self._place_in_inv(pile):
                self.items.pop(pile.id, None)
                break
            rem -= chunk
            added += chunk
        self._sync_gold_from_inv()
        return added

    def _spend_gold(self, amount: int) -> bool:
        """Deduct gold from inventory gold piles (smallest pile first). Returns True if paid."""
        cost = max(0, int(amount))
        if cost == 0:
            return True
        self._sync_gold_from_inv()
        if self.gold < cost:
            return False
        gold_slots = [
            (slot, self.items[iid_g])
            for slot, iid_g in enumerate(self.inv_list)
            if iid_g >= 0 and iid_g in self.items and self.items[iid_g].itype == ItemType.GOLD
        ]
        gold_slots.sort(key=lambda pair: int(pair[1].value))
        rem = cost
        for slot, pile in gold_slots:
            if rem <= 0:
                break
            val = max(0, int(pile.value))
            if val <= rem:
                rem -= val
                self._remove_inv_slot(slot)
                self.items.pop(pile.id, None)
            else:
                pile.value = val - rem
                rem = 0
        self._sync_gold_from_inv()
        return True

    def _spawn_gold_pile(self, fmap: _FloorMap, x: int, y: int, amount: int) -> None:
        rem = max(0, int(amount))
        while rem > 0:
            chunk = min(rem, self._GOLD_MAX_LIMIT)
            it = self._alloc_item(name="Gold", itype=ItemType.GOLD, value=chunk, x=x, y=y)
            fmap.ground_items.append(it.id)
            rem -= chunk

    def _add_to_inv_or_belt(self, item: _SimItem) -> bool:
        if item.itype == ItemType.GOLD:
            added = self._add_gold_to_inv(item.value)
            if added <= 0:
                return False
            if added < item.value:
                # Keep unpicked remainder on the ground item
                item.value -= added
                return False
            return True
        if item.misc_id in {ItemMiscId.IMISC_HEAL, ItemMiscId.IMISC_FULLHEAL, ItemMiscId.IMISC_MANA, ItemMiscId.IMISC_FULLMANA, ItemMiscId.IMISC_REJUV, ItemMiscId.IMISC_FULLREJUV}:
            for idx, v in enumerate(self.spd_list):
                if v == -1:
                    self.spd_list[idx] = item.id
                    return True
        return self._place_in_inv(item)

    def _compute_inv_grid(self) -> list[int]:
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

    def _ensure_floor(self, diff: int, lvl: int) -> _FloorMap:
        key = (diff, lvl)
        if key in self.floors:
            return self.floors[key]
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
        base_lvl_geo = ((lvl - 1) % 16) + 1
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
        if base_lvl_geo != 16:
            # Outer East & South wings (4x4 = 16 rooms, ~68x68 real Diablo 1 dungeon footprint)
            room_specs.extend([
                (57, 8 + floor_rng.randint(-1, 2), 68, 18 + floor_rng.randint(-1, 2)),   # 9: NE
                (57, 24 + floor_rng.randint(-1, 2), 68, 35 + floor_rng.randint(-1, 2)),  # 10: E-Mid
                (57, 40 + floor_rng.randint(-1, 2), 68, 50 + floor_rng.randint(-1, 2)),  # 11: E-South
                (8, 56 + floor_rng.randint(-1, 2), 18, 67 + floor_rng.randint(-1, 2)),   # 12: SW
                (23, 56 + floor_rng.randint(-1, 2), 34, 67 + floor_rng.randint(-1, 2)),  # 13: S-Mid-W
                (40, 56 + floor_rng.randint(-1, 2), 51, 67 + floor_rng.randint(-1, 2)),  # 14: S-Mid-E
                (57, 56 + floor_rng.randint(-1, 2), 68, 67 + floor_rng.randint(-1, 2)),  # 15: SE (downstairs)
            ])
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
        if base_lvl_geo == 2:
            # Optional dead-end Butcher chamber in Room 3: route main path Room 2 -> Room 5 -> Room 4
            add_corridor_v(29, 16, 26, with_door=True)
        else:
            add_corridor_v(45, 16, 27, with_door=True)
        add_corridor_h(33, 43, 29, with_door=True)
        add_corridor_h(17, 26, 29, with_door=True)
        add_corridor_v(13, 33, 43, with_door=True)
        add_corridor_h(17, 26, 45, with_door=True)
        add_corridor_h(33, 43, 45, with_door=True)

        if base_lvl_geo != 16:
            # Connect outer East & South wings with seeded loops
            add_corridor_h(50, 59, 29, with_door=True)
            add_corridor_v(62, 16, 26, with_door=True)
            add_corridor_v(62, 33, 42, with_door=True)
            add_corridor_h(50, 59, 45, with_door=True)
            add_corridor_v(13, 49, 58, with_door=True)
            add_corridor_h(17, 26, 61, with_door=True)
            add_corridor_h(33, 43, 61, with_door=True)
            add_corridor_v(45, 49, 58, with_door=True)
            add_corridor_h(50, 59, 61, with_door=True)
            if floor_rng.random() < 0.65:
                add_corridor_v(62, 49, 58, with_door=True)
            if floor_rng.random() < 0.55 and base_lvl_geo != 3:
                # Avoid extra south exit out of Leoric's chamber on L3
                add_corridor_v(29, 49, 58, with_door=True)

        # Act-specific layout variation & pillars
        if base_lvl_geo != 16:
            if 9 <= base_lvl_geo <= 12:
                # Authentic Caves (L9-L12): NO doors, wide open 3-tile cavern passages between rooms
                objects = [o for o in objects if o.otype not in {ObjectId.OBJ_L1LDOOR, ObjectId.OBJ_L1RDOOR}]
                for cx1, cy1, cx2, cy2 in (
                    (17, 11, 25, 13), (34, 12, 42, 14), (44, 17, 46, 26),
                    (34, 28, 42, 30), (18, 28, 25, 30), (12, 34, 14, 42),
                    (18, 44, 25, 46), (34, 44, 42, 46),
                    (50, 28, 58, 30), (61, 17, 63, 25), (61, 34, 63, 42),
                    (50, 44, 58, 46), (12, 49, 14, 57), (18, 60, 25, 62),
                    (34, 60, 42, 62), (44, 49, 46, 57), (50, 60, 58, 62),
                ):
                    carve_rect(cx1, cy1, cx2, cy2)
                if floor_rng.random() < 0.6:
                    carve_rect(28, 17, 30, 25)
            elif 13 <= base_lvl_geo <= 15:
                # Authentic Hell (L13-L15): wide open chambers & long sightlines (minimal doors)
                objects = [o for o in objects if o.otype not in {ObjectId.OBJ_L1LDOOR, ObjectId.OBJ_L1RDOOR}]
                for cx1, cy1, cx2, cy2 in (
                    (17, 11, 25, 13), (34, 27, 41, 31), (34, 44, 41, 46), (44, 17, 46, 26),
                    (50, 28, 58, 30), (50, 60, 58, 62), (34, 60, 42, 62),
                ):
                    carve_rect(cx1, cy1, cx2, cy2)
                if floor_rng.random() < 0.5:
                    carve_rect(28, 17, 30, 25)
            else:
                # Cathedral (L1-L4) & Catacombs (L5-L8): open double-room halls + seeded loops
                carve_rect(34, 27, 41, 31)
                objects = [o for o in objects if (o.x, o.y) != (38, 29)]
                if base_lvl_geo in {2, 3, 4}:
                    carve_rect(34, 44, 41, 46)
                    objects = [o for o in objects if (o.x, o.y) != (38, 45)]
                elif base_lvl_geo >= 5 and floor_rng.random() < 0.6:
                    add_corridor_v(29, 17, 25, with_door=True)
                # Second open hall in outer wing (Room 13 <-> Room 14)
                carve_rect(34, 60, 41, 62)
                objects = [o for o in objects if (o.x, o.y) != (38, 61)]

        # Randomized downstairs location across the 4 far outer-wing rooms (L1-L15)
        if base_lvl_geo == 16:
            down_x, down_y = 49, 48
        else:
            down_x, down_y = floor_rng.choice(((65, 12), (65, 46), (12, 64), (65, 64)))

        # Pillars in rooms (authentic Cathedral 2x2 spaced pillar clusters + jittered center pillars)
        pillar_bases = (
            (28, 12), (45, 13), (45, 29), (28, 29), (28, 45), (45, 45),
            *(((62, 13), (62, 29), (62, 45), (28, 61), (45, 61)) if base_lvl_geo != 16 else ()),
        )
        keep_clear = {
            (11, 12), (10, 12), (49, 48), (49, 12),
            (down_x, down_y), (down_x - 1, down_y), (down_x + 1, down_y),
            (down_x, down_y - 1), (down_x, down_y + 1),
        }
        for px_p, py_p in pillar_bases:
            px_p += floor_rng.randint(-1, 1)
            py_p += floor_rng.randint(-1, 1)
            if (px_p, py_p) not in keep_clear:
                solid.add((px_p, py_p))
        if 1 <= base_lvl_geo <= 8:
            # Spaced 2x2 pillar quads inside larger Cathedral/Catacombs chambers
            quad_rooms = (1, 3, 4, 7, 10, 11, 13, 14) if base_lvl_geo != 16 else (1, 3, 4, 7)
            for r_idx in quad_rooms:
                if r_idx >= len(room_specs):
                    continue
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

        # Grated sightline walls & act-specific shoot-over terrain (jail bars / lava rivers / hell chasms)
        grated: set[tuple[int, int]] = set()
        for gx, gy in ((21, 10), (38, 28), (21, 27), (38, 11), (54, 28), (54, 44), (38, 59)):
            if (gx, gy) in solid:
                grated.add((gx, gy))
        if 1 <= base_lvl_geo <= 4:
            # Cathedral grated jail cell wall segments (shootable over, non-walkable)
            for gx_j in (21, 38, 54):
                for gy_j in (15, 16, 31, 32, 47, 48):
                    if (gx_j, gy_j) in solid:
                        grated.add((gx_j, gy_j))
        elif 9 <= base_lvl_geo <= 15:
            # Caves (L9-L12) lava rivers & Hell (L13-L15) blood/lava chasms (shoot-over obstacles with wide walkways)
            chasm_rooms = (4, 10, 13) if base_lvl_geo <= 12 else (3, 11, 14)
            for r_idx in chasm_rooms:
                if r_idx >= len(room_specs):
                    continue
                rx1, ry1, rx2, ry2 = room_specs[r_idx]
                mid_y = (ry1 + ry2) // 2
                for cx_l in range(rx1 + 3, rx2 - 2):
                    if (cx_l, mid_y) not in keep_clear and not any(o.x == cx_l and o.y == mid_y for o in objects):
                        solid.add((cx_l, mid_y))
                        grated.add((cx_l, mid_y))

        occupied_objs: set[tuple[int, int]] = {(o.x, o.y) for o in objects} | keep_clear

        def add_obj_safe(
            ox: int,
            oy: int,
            otype: int,
            *,
            solid_flag: bool = True,
            shrine_t: int = -1,
            trap_t: int = 0,
        ) -> bool:
            nonlocal oidx
            if (ox, oy) in solid or (ox, oy) in occupied_objs:
                return False
            objects.append(
                _SimObject(
                    index=oidx,
                    x=ox,
                    y=oy,
                    otype=otype,
                    shrine_type=shrine_t,
                    solid=solid_flag,
                    trap_type=trap_t,
                )
            )
            occupied_objs.add((ox, oy))
            oidx += 1
            return True

        # Weapon Racks & Armor Stands (2 Weapon Racks + 2 Armor Stands on L1-L15)
        add_obj_safe(26, 32, ObjectId.OBJ_WEAPONRACK)
        add_obj_safe(48, 43, ObjectId.OBJ_ARMORSTAND)
        if base_lvl_geo != 16:
            add_obj_safe(61, 27, ObjectId.OBJ_WEAPONRACK)
            add_obj_safe(28, 61, ObjectId.OBJ_ARMORSTAND)

        # Real-game Chest density (~8-12 chests across 16 rooms: Small/Medium/Large & Trapped on L2+)
        chest_candidates = [
            (32, 15, ObjectId.OBJ_CHEST1),
            (12, 26, ObjectId.OBJ_TCHEST2 if lvl >= 2 else ObjectId.OBJ_CHEST2),
            (31, 47, ObjectId.OBJ_TCHEST1 if lvl >= 3 else ObjectId.OBJ_CHEST1),
            (48, 26, ObjectId.OBJ_CHEST2),
            (16, 47, ObjectId.OBJ_CHEST1),
        ]
        if base_lvl_geo != 16:
            chest_candidates.extend([
                (66, 11, ObjectId.OBJ_CHEST2),
                (65, 32, ObjectId.OBJ_TCHEST3 if lvl >= 4 else ObjectId.OBJ_CHEST3),
                (65, 47, ObjectId.OBJ_CHEST1),
                (11, 64, ObjectId.OBJ_TCHEST2 if lvl >= 2 else ObjectId.OBJ_CHEST2),
                (31, 64, ObjectId.OBJ_CHEST2),
                (48, 64, ObjectId.OBJ_TCHEST1 if lvl >= 3 else ObjectId.OBJ_CHEST1),
                (60, 64, ObjectId.OBJ_CHEST3),
            ])
        floor_rng.shuffle(chest_candidates)
        target_chests = floor_rng.randint(8, 11) if base_lvl_geo != 16 else 4
        placed_chests = 0
        for cx, cy, ctype in chest_candidates:
            if placed_chests >= target_chests:
                break
            is_trapped = ctype in {ObjectId.OBJ_TCHEST1, ObjectId.OBJ_TCHEST2, ObjectId.OBJ_TCHEST3}
            t_type = floor_rng.choice((1, 2, 3) if base_lvl_geo >= 5 else (1, 2)) if is_trapped else 0
            if add_obj_safe(cx, cy, ctype, trap_t=t_type):
                placed_chests += 1

        # Real-game Barrel clusters (~28-40 barrels along room corners/walls; ~12% explosive OBJ_BARRELEX)
        for r_idx, (rx1, ry1, rx2, ry2) in enumerate(room_specs):
            corner_spots = [
                (rx1 + 1, ry1 + 1), (rx1 + 2, ry1 + 1),
                (rx2 - 1, ry1 + 1), (rx1 + 1, ry2 - 1),
                (rx2 - 1, ry2 - 1), (rx2 - 2, ry2 - 1),
            ]
            floor_rng.shuffle(corner_spots)
            want_b = floor_rng.randint(2, 3) if base_lvl_geo != 16 else 1
            placed_b = 0
            for bx, by in corner_spots:
                if placed_b >= want_b:
                    break
                is_ex = base_lvl_geo >= 2 and floor_rng.random() < 0.12
                b_oid = ObjectId.OBJ_BARRELEX if is_ex else ObjectId.OBJ_BARREL
                if add_obj_safe(bx, by, b_oid, trap_t=(3 if is_ex else 0)):
                    placed_b += 1

        # Shrines, Bookshelves & Fountains (expanded authentic Shrine pool)
        shrine_pool = (
            (ObjectId.OBJ_SHRINEL, ShrineType.DIVINE),
            (ObjectId.OBJ_SHRINEL, ShrineType.HIDDEN),
            (ObjectId.OBJ_SHRINER, ShrineType.MYSTERIOUS),
            (ObjectId.OBJ_SHRINEL, ShrineType.QUIET),
            (ObjectId.OBJ_SHRINER, ShrineType.CREEPY),
            (ObjectId.OBJ_SHRINER, ShrineType.FASCINATING),
            (ObjectId.OBJ_GOATSHRINE, ShrineType.SACRED),
            (ObjectId.OBJ_SHRINEL, ShrineType.ELDRITCH),
            (ObjectId.OBJ_SHRINER, ShrineType.CRYPTIC),
            (ObjectId.OBJ_SHRINEL, ShrineType.THAUMATURGIC),
            (ObjectId.OBJ_SHRINER, ShrineType.RELIGIOUS),
            (ObjectId.OBJ_SHRINEL, ShrineType.GLIMMERING),
            (ObjectId.OBJ_SHRINER, ShrineType.EERIE),
            (ObjectId.OBJ_SHRINEL, ShrineType.ABANDONED),
            (ObjectId.OBJ_SHRINER, ShrineType.MAGICAL),
        )
        shrine_spots = [(46, 11), (14, 31), (31, 43)]
        if base_lvl_geo != 16:
            shrine_spots.extend([(60, 15), (60, 47), (15, 60), (47, 60)])
        floor_rng.shuffle(shrine_spots)
        for sx_s, sy_s in shrine_spots[: floor_rng.randint(2, 3) if base_lvl_geo != 16 else 2]:
            s_oid, s_type = floor_rng.choice(shrine_pool)
            add_obj_safe(sx_s, sy_s, s_oid, solid_flag=False, shrine_t=s_type)

        if base_lvl_geo <= 15:
            book_spots = [(12, 10), (31, 26), (12, 42), (65, 16), (25, 59), (43, 59)]
            floor_rng.shuffle(book_spots)
            for bx_s, by_s in book_spots[: floor_rng.randint(2, 3)]:
                add_obj_safe(bx_s, by_s, ObjectId.OBJ_BOOKSHELF)
        if floor_rng.random() < 0.25:
            ftn_oid = floor_rng.choice((ObjectId.OBJ_BLOODFTN, ObjectId.OBJ_PURIFYINGFTN))
            fx_f, fy_f = floor_rng.choice(((26, 26), (43, 47), (15, 46), (62, 32), (32, 62)))
            add_obj_safe(fx_f, fy_f, ftn_oid, solid_flag=False)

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
                    mlvl=min(50, floor_mlvl + (2 if unique else 0)),
                    unique=unique,
                    unique_mods=roll_unique_mods(floor_rng, name) if unique else UniqueMod.NONE,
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
                add_mob("Fallen One", mx, my, 5, 2, 4, 52)
            for mx, my in ((42, 11), (44, 15), (48, 12), (49, 15)):
                add_mob("Skeleton", mx, my, 6, 2, 5, 68)
            for mx, my in ((42, 27), (46, 31), (48, 27)):
                add_mob("Zombie", mx, my, 11, 2, 6, 75)
            for mx, my in ((25, 27), (30, 31), (13, 28), (15, 32)):
                add_mob("Skeleton", mx, my, 6, 2, 5, 68)
            for mx, my in ((11, 44), (15, 47), (26, 43), (31, 46)):
                add_mob("Scavenger", mx, my, 8, 2, 5, 72)
            for mx, my in ((43, 43), (47, 46), (48, 48)):
                add_mob("Fallen One", mx, my, 5, 2, 4, 52)
        elif base_lvl == 2:
            add_mob("Fallen Shaman", 31, 12, 10, 4, 7, 110, ranged=True, shaman=True)
            for mx, my in ((25, 11), (26, 14), (29, 15)):
                add_mob("Fallen One", mx, my, 8, 2, 5, 65)
            # Open-hall 6-archer Skeleton Archer cluster (authentic MP L2 stats: 4 HP, 1-3 dmg)
            for mx, my in ((44, 28), (46, 28), (47, 30), (45, 31), (43, 30), (48, 29)):
                add_mob("Skeleton Archer", mx, my, 4, 1, 3, 65, ranged=True)
            for mx, my in ((42, 28), (47, 32), (43, 32), (49, 27)):
                add_mob("Scavenger", mx, my, 11, 3, 6, 88)
            for mx, my in ((25, 27), (30, 30), (14, 29), (11, 31)):
                add_mob("Skeleton", mx, my, 10, 3, 6, 82)
            add_mob("Fallen Shaman", 14, 46, 10, 4, 7, 110, ranged=True, shaman=True)
            for mx, my in ((11, 44), (26, 43), (31, 46), (43, 43), (47, 47)):
                add_mob("Corpse Axe", mx, my, 13, 3, 7, 105)
            # Optional Level 2 boss: The Butcher inside closed dead-end Room 3 (MP: 220 HP, 6-12 dmg, fast 6 ticks/tile)
            add_mob("The Butcher", 45, 12, 220, 6, 12, 650, unique=True)
        elif base_lvl == 3:
            for mx, my in ((25, 11), (30, 14), (26, 14), (32, 12)):
                add_mob("Skeleton Captain", mx, my, 15, 3, 7, 130)
            add_mob("Black Death", 43, 11, 16, 4, 7, 165, bd=True)
            # Authentic Cathedral L3 archers: Corpse Bow (4-8 HP, 1-4 dmg, MAI_SkelBow)
            for mx, my in ((47, 13), (43, 14), (49, 15), (44, 28), (46, 29), (47, 31), (43, 31)):
                add_mob("Corpse Bow", mx, my, 8, 1, 4, 95, ranged=True)
            for mx, my in ((42, 28), (46, 31), (26, 27), (30, 31)):
                add_mob("Flesh Clan", mx, my, 18, 3, 7, 135)
            for mx, my in ((12, 28), (15, 30), (12, 44), (16, 47)):
                add_mob("Skeleton Captain", mx, my, 16, 4, 8, 145)
            for mx, my in ((26, 43), (31, 47), (43, 43), (48, 46)):
                add_mob("Plague Eater", mx, my, 15, 3, 7, 135)
            # King Leoric (Skeleton King) + authentic MP royal skeleton pack (8 guards) in Level 3
            add_mob("King Leoric", 29, 45, 240, 6, 16, 1200, unique=True)
            leoric_guards = ((27, 45), (30, 45), (28, 46), (30, 46), (27, 44), (31, 44), (28, 43), (30, 43))
            for mx, my in leoric_guards:
                add_mob("Skeleton Captain", mx, my, 16, 4, 8, 165)
        elif base_lvl == 4:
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
        elif base_lvl <= 8:
            scale = base_lvl - 4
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
                add_mob("Archbishop Lazarus", 29, 44, 420, 20, 38, 4200, ranged=True, unique=True)
                add_mob("Blackjade", 28, 46, 240, 16, 30, 2200, ranged=True, unique=True)
                add_mob("Red Vex", 31, 45, 240, 16, 30, 2200, ranged=True, unique=True)
                # Authentic L15 Lazarus chamber escort: Hell Spawn + Advocates
                for mx, my in ((27, 44), (31, 43), (29, 47)):
                    add_mob("Hell Spawn", mx, my, 155, 18, 32, 1650, ranged=True)
                for mx, my in ((27, 47), (31, 47)):
                    add_mob("Advocate", mx, my, 165, 18, 32, 1800, ranged=True)
            if base_lvl == 16:
                # Diablo (authentic MP Normal 1666 HP, Immune Fire/Magic/Stone Curse, 75% Light res, vulnerable to Holy Bolt)
                add_mob("Diablo", 45, 45, 1666, 26, 46, 10000, ranged=True, unique=True)
                add_mob("Blood Knight", 48, 43, 210, 22, 38, 2200)
                add_mob("Blood Knight", 49, 46, 210, 22, 38, 2200)
                add_mob("Blood Knight", 45, 48, 210, 22, 38, 2200)
                add_mob("Advocate", 48, 48, 175, 20, 34, 1950, ranged=True)
                add_mob("Advocate", 46, 49, 175, 20, 34, 1950, ranged=True)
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
        if base_lvl <= 8:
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
        for idx, (ex, ey) in enumerate(extra_spots_deep):
            add_mob(pack_names[(idx + 1) % len(pack_names)], ex, ey, base_pack_hp, base_pack_min, base_pack_max, base_pack_xp)

        if base_lvl != 16:
            # Populate the 7 outer East & South wing rooms (real-game ~110-130 total monsters/floor)
            outer_spots = (
                (60, 11), (64, 12), (66, 15), (61, 15), (65, 10),
                (60, 27), (64, 28), (66, 31), (61, 32), (65, 26),
                (60, 43), (64, 44), (66, 47), (61, 48), (65, 42),
                (11, 59), (15, 60), (16, 64), (12, 65), (14, 61),
                (26, 59), (30, 60), (32, 64), (27, 65), (29, 62),
                (43, 59), (47, 60), (49, 64), (44, 65), (46, 62),
                (60, 59), (64, 60), (62, 63), (66, 61), (61, 65),
            )
            ranged_outer_name = (
                "Skeleton Archer" if base_lvl <= 3
                else ("Flesh Clan Archer" if base_lvl == 4 else ("Stone Clan Archer" if base_lvl <= 6 else ("Night Clan Archer" if base_lvl <= 8 else ("Viper" if base_lvl <= 12 else "Snow Witch"))))
            )
            for idx, (ox_m, oy_m) in enumerate(outer_spots):
                if idx % 6 == 2 and base_lvl >= 2:
                    add_mob(ranged_outer_name, ox_m, oy_m, max(4, int(base_pack_hp * 0.85)), base_pack_min, base_pack_max, base_pack_xp, ranged=True)
                else:
                    add_mob(pack_names[idx % len(pack_names)], ox_m, oy_m, base_pack_hp, base_pack_min, base_pack_max, base_pack_xp)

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
        if base_lvl != 16:
            unique_rooms.extend([
                (63, 13, ((62, 14), (64, 14), (61, 13), (65, 13), (63, 15), (62, 12))),
                (63, 29, ((62, 30), (64, 30), (61, 29), (65, 29), (63, 31), (62, 28))),
                (63, 45, ((62, 46), (64, 46), (61, 45), (65, 45), (63, 47), (62, 44))),
                (14, 62, ((13, 63), (15, 63), (12, 62), (16, 62), (14, 64), (13, 61))),
                (29, 62, ((28, 63), (30, 63), (27, 62), (31, 62), (29, 64), (28, 61))),
                (46, 62, ((45, 63), (47, 63), (44, 62), (48, 62), (46, 64), (45, 61))),
            ])
        # Don't stack random Uniques inside named-boss chambers (Butcher L2, Leoric L3, Lazarus L15, Diablo L16)
        if base_lvl == 2:
            unique_rooms = [r for r in unique_rooms if (r[0], r[1]) != (46, 12)]
        elif base_lvl in {3, 15}:
            unique_rooms = [r for r in unique_rooms if (r[0], r[1]) != (29, 44)]
        elif base_lvl == 16:
            unique_rooms = [r for r in unique_rooms if (r[0], r[1]) != (46, 45)]
        unique_names = ["Blighthorn", "Rotskull", "Goretooth", "Soulburn", "Ashwing", "Dreadclaw"]
        if base_lvl == 1:
            num_uniques = 0 if self.rng.random() < 0.55 else 1
        elif base_lvl == 2:
            num_uniques = self.rng.randint(1, 2)
        elif base_lvl <= 4:
            num_uniques = self.rng.randint(1, 3)
        elif base_lvl != 16:
            num_uniques = self.rng.randint(2, 4)
        else:
            num_uniques = self.rng.randint(1, 2)
        chosen_rooms = self.rng.sample(unique_rooms, min(num_uniques, len(unique_rooms)))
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
            u_type, u_ranged = u_pool[(lvl + u_idx) % len(u_pool)]
            # Authentic D1: ~30% of Uniques spawn solo (0 minions); L1 packs are smaller (1-3)
            has_pack = self.rng.random() < (0.50 if base_lvl == 1 else 0.70)
            pack_count = (self.rng.randint(1, 3) if base_lvl == 1 else self.rng.randint(4, 6)) if has_pack else 0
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

        triggers = [
            _SimTrigger(lvl=lvl - 1, x=10, y=12, ttype=TriggerType.WM_DIABPREVLVL),
            _SimTrigger(lvl=lvl + 1, x=down_x, y=down_y, ttype=TriggerType.WM_DIABNEXTLVL),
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
            if self._affixes_active(w):
                wname = ((w.iname or "") + " " + (w.name or "")).lower()
                if any(k in wname for k in ("haste", "speed")):
                    base -= 2
                elif any(k in wname for k in ("swift", "quick", "fast", "readiness", "alacrity")):
                    base -= 1
        return max(5 if is_bow else 6, base)

    @staticmethod
    def _affixes_active(it: _SimItem) -> bool:
        """DevilutionX CalcPlrItemVals: affixes/curses only apply to normal or identified items."""
        return it.magical == ItemQuality.NORMAL or it.identified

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
            ac += max(0, it.ac)
            if self._affixes_active(it):
                total_str += it.pl_str
                total_dex += it.pl_dex
                total_pl_dam += it.pl_dam
                ac = max(0, ac + (it.ac * it.pl_ac) // 100)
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
        return min_d, max_d, max(0, ac)

    def _apply_damage(self, raw_dmg: int) -> int:
        """Apply `raw_dmg` to player, routing through Mana Shield if active in realistic mode."""
        dmg = max(0, int(raw_dmg))
        if dmg <= 0:
            return 0
        if self.mana_shield and self.mana > 0:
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
        if nx != x and ny != y:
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
                if dx != 0 and dy != 0:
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
                if self.hero_class == HeroClass.SORCERER:
                    mana_gain = 2
                elif self.hero_class == HeroClass.ROGUE:
                    mana_gain = 2 if (self.base_mag % 2 == 0) else 1
                else:
                    mana_gain = 1
                self.max_mana += mana_gain
                self.mana = min(self._effective_max_mana(), self.mana + mana_gain)
                spent = True
            elif st == StatCommand.ADDDEX and self.base_dex < caps["dex"]:
                self.base_dex += 1
                spent = True
            elif st == StatCommand.ADDVIT and self.base_vit < caps["vit"]:
                self.base_vit += 1
                if self.hero_class == HeroClass.WARRIOR:
                    hp_gain = 2
                elif self.hero_class == HeroClass.ROGUE:
                    hp_gain = 2 if (self.base_vit % 2 == 0) else 1
                else:
                    hp_gain = 1
                self.max_hp += hp_gain
                self.hp = min(self._effective_max_hp(), self.hp + hp_gain)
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
                    it_b is not None
                    and it_b.misc_id in {ItemMiscId.IMISC_SCROLL, ItemMiscId.IMISC_SCROLLT}
                ):
                    return
                self._consume_item(iid_b, belt_slot=slot)
            return

        if cname == "useItem":
            if self.pmode in {PlayerMode.PM_GOTHIT, PlayerMode.PM_BLOCK}:
                return
            self._consume_item(cmd.useItem.ID)
            return

        if cname == "clearCursor":
            self.cursor = CursorId.CURSOR_HAND
            return

        if cname == "skillRecharge":
            iid = cmd.skillRecharge.ID
            if self.cursor != CursorId.CURSOR_RECHARGE:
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
                    if self.pmode in {PlayerMode.PM_GOTHIT, PlayerMode.PM_BLOCK, PlayerMode.PM_SPELL}:
                        return
                    self._pending_walk_target = None
                    self._pending_operate_idx = None
                    self._pending_get_item_id = None
                    self._queued_action_cmd = None
                    self.pmode = PlayerMode.PM_SPELL
                    self._action_ticks_left = self._attack_action_ticks(is_bow=False, use_spell=True)
                    self._pending_scroll_cast = (scroll_id, int(self.rspell))
                    return
                    self._resolve_scroll_cast(scroll_id, int(self.rspell))
                    return
            if self.rspell == SpellID.IDENTIFY and self.rspl_type == SpellType.CHARGES and self.inv_body[EquipSlot.LEFTHAND] >= 0:
                st = self.items.get(self.inv_body[EquipSlot.LEFTHAND])
                if st is not None and st.itype == ItemType.STAFF and st.spell == SpellID.IDENTIFY and st.charges > 0:
                    st.charges -= 1
                    self.cursor = CursorId.CURSOR_IDENTIFY
                    return
            if self.rspell == SpellID.HEALING:
                if self.rspl_type == SpellType.CHARGES and self.inv_body[EquipSlot.LEFTHAND] >= 0:
                    st = self.items[self.inv_body[EquipSlot.LEFTHAND]]
                    if st.itype == ItemType.STAFF and st.spell == SpellID.HEALING and st.charges > 0:
                        if self.pmode in {PlayerMode.PM_GOTHIT, PlayerMode.PM_BLOCK, PlayerMode.PM_SPELL}:
                            return
                        self.pmode = PlayerMode.PM_SPELL
                        self._action_ticks_left = self._attack_action_ticks(is_bow=False, use_spell=True)
                        self._pending_self_cast = ("heal_charge", st.id)
                        return
                elif self.mana >= 12:
                    if self.pmode in {PlayerMode.PM_GOTHIT, PlayerMode.PM_BLOCK, PlayerMode.PM_SPELL}:
                        return
                    self.pmode = PlayerMode.PM_SPELL
                    self._action_ticks_left = self._attack_action_ticks(is_bow=False, use_spell=True)
                    self._pending_self_cast = ("heal_spell", 12)
                    return
            elif self.rspell == SpellID.MANA_SHIELD and self.rspl_type == SpellType.SPELL and self.mana >= 20:
                if self.pmode in {PlayerMode.PM_GOTHIT, PlayerMode.PM_BLOCK, PlayerMode.PM_SPELL}:
                    return
                self.pmode = PlayerMode.PM_SPELL
                self._action_ticks_left = self._attack_action_ticks(is_bow=False, use_spell=True)
                self._pending_self_cast = ("mana_shield", 20)
                return
            else:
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
                        self._pending_attack_target = hit_m.index
                        self.pmode = PlayerMode.PM_SPELL
                        self._action_ticks_left = self._attack_action_ticks(is_bow=False, use_spell=True)
            return

        if cname == "attackXY":
            if self.pmode in {PlayerMode.PM_GOTHIT, PlayerMode.PM_BLOCK, PlayerMode.PM_ATTACK, PlayerMode.PM_RATTACK, PlayerMode.PM_SPELL}:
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
                        self._pending_attack_target = hit_m.index
                        self._pending_attack_xy = None
                        self.pmode = PlayerMode.PM_RATTACK
                        total_t = self._attack_action_ticks(is_bow=True, use_spell=False)
                        self._action_ticks_left = total_t
                        self._attack_hit_tick = max(1, total_t // 2)
                    else:
                        if self.rng.random() < (1.0 / 40.0):
                            self._wear_slot(EquipSlot.LEFTHAND)
            elif (not is_bow) and max(abs(tx - self.px), abs(ty - self.py)) <= 1:
                self._pending_attack_target = None
                self._pending_attack_xy = (tx, ty)
                self.pmode = PlayerMode.PM_ATTACK
                total_t = self._attack_action_ticks(is_bow=False, use_spell=False)
                self._action_ticks_left = total_t
                self._attack_hit_tick = max(1, total_t // 2)
            return

        if cname == "disarmTrap":
            idx = cmd.disarmTrap.index
            if self.cursor != CursorId.CURSOR_DISARM:
                return
            for obj in fmap.objects:
                if obj.index == idx and max(abs(obj.x - self.px), abs(obj.y - self.py)) <= 2:
                    obj.disarmed = True
                    break
            self.cursor = CursorId.CURSOR_HAND
            return

        if cname == "identifyItem":
            iid = cmd.identifyItem.ID
            if self.cursor == CursorId.CURSOR_IDENTIFY:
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
            if self.cursor != CursorId.CURSOR_REPAIR:
                return
            it = self.items.get(iid)
            if self.hero_class == HeroClass.WARRIOR and it is not None and it.max_dur > 2 and it.max_dur != DUR_INDESTRUCTIBLE:
                it.max_dur -= 1
                it.durability = it.max_dur
            self.cursor = CursorId.CURSOR_HAND
            return

        if cname == "skillRecharge":
            iid = cmd.skillRecharge.ID
            if self.cursor != CursorId.CURSOR_RECHARGE:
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
                if held_it is not None:
                    if (
                        self._total_str() < held_it.min_str
                        or self._total_dex() < held_it.min_dex
                        or self._total_mag() < held_it.min_mag
                    ):
                        return
                if target == EquipSlot.LEFTHAND and self._is_two_handed(held_it):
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
                elif target == EquipSlot.RIGHTHAND:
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
                held_it = self.items.get(self.hold_item)
                if held_it is not None and self._place_in_inv(held_it, prefer_cell=slot):
                    self.hold_item = -1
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
                gx, gy = (62, 63)
                px_npc, py_npc = (55, 79)
                cx, cy = (55, 42)
                ax, ay = (74, 48)
                if abs(tx - gx) <= 1 and abs(ty - gy) <= 1 and max(abs(self.px - gx), abs(self.py - gy)) <= 3:
                    self.active_store = "griswold_root"
                elif abs(tx - px_npc) <= 1 and abs(ty - py_npc) <= 1 and max(abs(self.px - px_npc), abs(self.py - py_npc)) <= 3:
                    self.active_store = "pepin_root"
                elif abs(tx - cx) <= 1 and abs(ty - cy) <= 1 and max(abs(self.px - cx), abs(self.py - cy)) <= 3:
                    self.active_store = "cain_root"
                elif abs(tx - ax) <= 1 and abs(ty - ay) <= 1 and max(abs(self.px - ax), abs(self.py - ay)) <= 3:
                    self.active_store = "adria_root"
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
                elif opt == StoreOption.BUYBASIC and self.active_store == "griswold_root":
                    self.active_store = "griswold_buy"
                    self._refresh_griswold_stock()
                elif opt == StoreOption.SELL and self.active_store == "griswold_root":
                    self.active_store = "griswold_sell"
                elif opt == StoreOption.HEAL and self.active_store == "pepin_root":
                    self.hp = self._effective_max_hp()
                    self.mana = self._effective_max_mana()
                elif opt == StoreOption.BUYITEMS and self.active_store == "pepin_root":
                    self.active_store = "pepin_buy"
                    self._refresh_pepin_stock()
                elif opt == StoreOption.BUYITEMS and self.active_store == "adria_root":
                    self.active_store = "adria_buy"
                    self._refresh_adria_stock()
                elif opt == StoreOption.SELL and self.active_store == "adria_root":
                    self.active_store = "adria_sell"
                elif opt == StoreOption.IDENTIFYANITEM and self.active_store == "cain_root":
                    self.active_store = "cain_id"
                return
            if cname == "sellItem" and self.active_store in {"griswold_sell", "adria_sell"}:
                sid = cmd.sellItem.ID
                it = self.items.get(sid)
                if it is not None and sid in self.inv_list and it.itype != ItemType.GOLD:
                    is_adria_type = (
                        it.itype in {ItemType.STAFF, ItemType.MISC}
                        or it.misc_id in {
                            ItemMiscId.IMISC_BOOK,
                            ItemMiscId.IMISC_SCROLL,
                            ItemMiscId.IMISC_STAFF,
                            ItemMiscId.IMISC_HEAL,
                            ItemMiscId.IMISC_FULLHEAL,
                            ItemMiscId.IMISC_MANA,
                            ItemMiscId.IMISC_FULLMANA,
                            ItemMiscId.IMISC_REJUV,
                            ItemMiscId.IMISC_FULLREJUV,
                            ItemMiscId.IMISC_ELIXSTR,
                            ItemMiscId.IMISC_ELIXDEX,
                            ItemMiscId.IMISC_ELIXMAG,
                            ItemMiscId.IMISC_ELIXVIT,
                        }
                    )
                    allowed = is_adria_type if self.active_store == "adria_sell" else (not is_adria_type)
                    if allowed:
                        slot = self.inv_list.index(sid)
                        self._remove_inv_slot(slot)
                        self.items.pop(sid, None)
                        sell_val = max(1, int(it.value) // 4)
                        self._add_gold_to_inv(sell_val)
                return
            if cname == "repairItem" and self.active_store == "griswold_repair":
                it = self.items.get(cmd.repairItem.ID)
                if it is not None and it.durability < it.max_dur and self._spend_gold(30):
                    it.durability = it.max_dur
                return
            if cname == "buyItem" and self.active_store in {"pepin_buy", "griswold_buy", "adria_buy"}:
                it = self.items.get(cmd.buyItem.ID)
                if it is not None and self.gold >= it.value:
                    bought = self._alloc_item(
                        name=it.name,
                        iname=it.iname,
                        itype=it.itype,
                        misc_id=it.misc_id,
                        spell=it.spell,
                        magical=it.magical,
                        identified=it.identified,
                        durability=it.durability,
                        max_dur=it.max_dur,
                        charges=it.charges,
                        max_charges=it.max_charges,
                        min_dam=it.min_dam,
                        max_dam=it.max_dam,
                        ac=it.ac,
                        min_str=it.min_str,
                        min_dex=it.min_dex,
                        min_mag=it.min_mag,
                        pl_dam=it.pl_dam,
                        pl_to_hit=it.pl_to_hit,
                        pl_ac=it.pl_ac,
                        pl_hp=it.pl_hp,
                        pl_mana=it.pl_mana,
                        pl_fr=it.pl_fr,
                        pl_lr=it.pl_lr,
                        pl_mr=it.pl_mr,
                        pl_str=it.pl_str,
                        pl_dex=it.pl_dex,
                        pl_mag=it.pl_mag,
                        pl_vit=it.pl_vit,
                        pl_light=it.pl_light,
                        dmg_red=it.dmg_red,
                        flags=it.flags,
                        value=it.value,
                    )
                    if not self._add_to_inv_or_belt(bought):
                        self.items.pop(bought.id, None)
                        return
                    self._spend_gold(it.value)
                    is_unlimited = (
                        (
                            self.active_store == "pepin_buy"
                            and it.misc_id in {ItemMiscId.IMISC_HEAL, ItemMiscId.IMISC_FULLHEAL}
                        )
                        or (
                            self.active_store == "adria_buy"
                            and (
                                it.misc_id in {ItemMiscId.IMISC_MANA, ItemMiscId.IMISC_FULLMANA}
                                or (it.misc_id == ItemMiscId.IMISC_SCROLL and it.spell == SpellID.TOWN_PORTAL)
                            )
                        )
                    )
                    if not is_unlimited and it.id in self.store_stock:
                        self.store_stock.remove(it.id)
                return
            if cname == "identifyStoreItem" and self.active_store == "cain_id":
                it = self.items.get(cmd.identifyStoreItem.ID)
                if it is not None and not it.identified and self._spend_gold(100):
                    it.identified = True
                return

        if self.active_store:
            return

        # Authentic DevilutionX 2-tick engine dispatch latency for world actions
        # (a newer move/operate/get arriving before dispatch overwrites the queued one).
        if (
            not getattr(self, "_executing_queued_cmd", False)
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
            op_range = 1
            for obj in fmap.objects:
                if obj.index == idx:
                    if max(abs(obj.x - self.px), abs(obj.y - self.py)) <= op_range:
                        if obj.otype in {ObjectId.OBJ_L1LDOOR, ObjectId.OBJ_L1RDOOR}:
                            fmap.open_door(obj)
                        elif obj.otype in {
                            ObjectId.OBJ_BARREL,
                            ObjectId.OBJ_BARRELEX,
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
                            is_trapped_obj = obj.trap_type > 0 or obj.otype in {
                                ObjectId.OBJ_BARRELEX,
                                ObjectId.OBJ_TCHEST1,
                                ObjectId.OBJ_TCHEST2,
                                ObjectId.OBJ_TCHEST3,
                            }
                            if not obj.disarmed and is_trapped_obj:
                                t_kind = obj.trap_type or (3 if obj.otype == ObjectId.OBJ_BARRELEX else 1)
                                base_trap = 6 + self.currlevel * 2 if t_kind == 1 else (10 + self.currlevel * 2 if t_kind == 2 else 12 + self.currlevel * 3)
                                res_trap = 0
                                if t_kind in {2, 3}:
                                    for iid_t in self.inv_body:
                                        if iid_t >= 0 and iid_t in self.items:
                                            tit = self.items[iid_t]
                                            if (
                                                self._affixes_active(tit)
                                                and (tit.max_dur == DUR_INDESTRUCTIBLE or tit.max_dur <= 0 or tit.durability > 0)
                                            ):
                                                res_trap += tit.pl_fr if t_kind == 2 else tit.pl_lr
                                    res_trap = max(0, min(75, res_trap))
                                self._apply_damage(max(1, int(base_trap * (100 - res_trap) / 100.0)))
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
                                self.hp = self._effective_max_hp()
                                self.mana = self._effective_max_mana()
                                for _ in range(self.rng.randint(1, 2)):
                                    pot_s = self._alloc_item(
                                        name="Potion of Full Rejuvenation" if self.currlevel >= 5 else "Potion of Healing",
                                        itype=ItemType.MISC,
                                        misc_id=ItemMiscId.IMISC_FULLREJUV if self.currlevel >= 5 else ItemMiscId.IMISC_HEAL,
                                        value=150, x=obj.x, y=obj.y,
                                    )
                                    fmap.ground_items.append(pot_s.id)
                            elif obj.shrine_type in {ShrineType.QUIET, ShrineType.EERIE}:
                                self.base_mag += 2
                                self.max_mana += 4 if self.hero_class == HeroClass.SORCERER else 2
                                self.mana = min(self._effective_max_mana(), self.mana + 4)
                            elif obj.shrine_type == ShrineType.CREEPY:
                                self.base_str += 2
                            elif obj.shrine_type == ShrineType.ABANDONED:
                                self.base_dex += 2
                            elif obj.shrine_type == ShrineType.RELIGIOUS:
                                for iid_eq in self.inv_body:
                                    if iid_eq >= 0 and iid_eq in self.items:
                                        it_eq = self.items[iid_eq]
                                        if it_eq.max_dur != DUR_INDESTRUCTIBLE and it_eq.max_dur > 0:
                                            it_eq.durability = it_eq.max_dur
                            elif obj.shrine_type == ShrineType.GLIMMERING:
                                for iid_g in (*self.inv_body, *self.inv_list):
                                    if iid_g >= 0 and iid_g in self.items:
                                        self.items[iid_g].identified = True
                            elif obj.shrine_type == ShrineType.ELDRITCH:
                                for iid_e in (*self.spd_list, *self.inv_list):
                                    if iid_e >= 0 and iid_e in self.items:
                                        it_e = self.items[iid_e]
                                        if it_e.misc_id in {ItemMiscId.IMISC_HEAL, ItemMiscId.IMISC_MANA, ItemMiscId.IMISC_FULLHEAL, ItemMiscId.IMISC_FULLMANA}:
                                            is_full = it_e.misc_id in {ItemMiscId.IMISC_FULLHEAL, ItemMiscId.IMISC_FULLMANA}
                                            it_e.misc_id = ItemMiscId.IMISC_FULLREJUV if is_full else ItemMiscId.IMISC_REJUV
                                            it_e.name = "Potion of Full Rejuvenation" if is_full else "Potion of Rejuvenation"
                            elif obj.shrine_type == ShrineType.CRYPTIC:
                                self.mana = self._effective_max_mana()
                            elif obj.shrine_type == ShrineType.MAGICAL:
                                self.mana_shield = True
                            elif obj.shrine_type == ShrineType.THAUMATURGIC:
                                for co in fmap.objects:
                                    if co.otype in {ObjectId.OBJ_CHEST1, ObjectId.OBJ_CHEST2, ObjectId.OBJ_CHEST3} and co.used:
                                        co.used = False
                                        co.selectable = True
                            elif obj.shrine_type == ShrineType.HIDDEN:
                                eq_dur = [self.items[iid] for iid in self.inv_body if iid >= 0 and iid in self.items and self.items[iid].max_dur != DUR_INDESTRUCTIBLE and self.items[iid].max_dur > 0]
                                if eq_dur:
                                    victim = self.rng.choice(eq_dur)
                                    for it_d in eq_dur:
                                        if it_d.id == victim.id:
                                            it_d.durability = max(1, it_d.durability - 10)
                                        else:
                                            it_d.max_dur += 10
                                            it_d.durability = min(it_d.max_dur, it_d.durability + 10)
                            elif obj.shrine_type == ShrineType.MYSTERIOUS:
                                boost_idx = self.rng.randint(0, 3)
                                self.base_str = max(1, self.base_str + (5 if boost_idx == 0 else -1))
                                self.base_mag = max(1, self.base_mag + (5 if boost_idx == 1 else -1))
                                self.base_dex = max(1, self.base_dex + (5 if boost_idx == 2 else -1))
                                self.base_vit = max(1, self.base_vit + (5 if boost_idx == 3 else -1))
                            elif obj.shrine_type == ShrineType.FASCINATING:
                                self.max_mana = max(0, int(self.max_mana * 0.9))
                                self.mana = min(self.mana, self.max_mana)
                                self.mem_spells |= 1 << (int(SpellID.FIREBOLT) - 1)
                                self.spell_levels[int(SpellID.FIREBOLT)] = min(15, self.spell_levels.get(int(SpellID.FIREBOLT), 0) + 2)
                            elif obj.shrine_type == ShrineType.SACRED:
                                self.max_mana = max(0, self.max_mana - 6)
                                self.mana = min(self.mana, self.max_mana)
                        return
                    else:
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
                        self._pending_walk_target = (it.x, it.y)
                        self._pending_get_item_id = iid
                        self.futx, self.futy = step
                        self.pmode = PlayerMode.PM_WALK_SIDEWAYS
                        self._action_ticks_left = 7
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
            if self.pmode in {PlayerMode.PM_GOTHIT, PlayerMode.PM_BLOCK, PlayerMode.PM_ATTACK, PlayerMode.PM_RATTACK, PlayerMode.PM_SPELL}:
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
                self._pending_attack_target = midx
                self._pending_attack_xy = None
                self.pmode = PlayerMode.PM_SPELL if use_spell else (PlayerMode.PM_RATTACK if is_bow else PlayerMode.PM_ATTACK)
                total_t = self._attack_action_ticks(is_bow=is_bow, use_spell=use_spell)
                self._action_ticks_left = total_t
                self._attack_hit_tick = max(1, total_t // 2)
                return
            else:
                step = self._next_step_toward(fmap, self.px, self.py, target.x, target.y)
                if step is not None:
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
            return

    def _iter_active_equipped(self):
        for iid in self.inv_body:
            if iid >= 0 and iid in self.items:
                it = self.items[iid]
                if (
                    self._affixes_active(it)
                    and (it.max_dur == DUR_INDESTRUCTIBLE or it.max_dur <= 0 or it.durability > 0)
                ):
                    yield it

    def _total_str(self) -> int:
        return max(0, self.base_str + sum(it.pl_str for it in self._iter_active_equipped()))

    def _total_dex(self) -> int:
        return max(0, self.base_dex + sum(it.pl_dex for it in self._iter_active_equipped()))

    def _total_mag(self) -> int:
        return max(0, self.base_mag + sum(it.pl_mag for it in self._iter_active_equipped()))

    def _total_vit(self) -> int:
        return max(0, self.base_vit + sum(it.pl_vit for it in self._iter_active_equipped()))

    def _item_hp_bonus(self) -> int:
        pl_hp = 0
        pl_vit = 0
        for it in self._iter_active_equipped():
            pl_hp += it.pl_hp
            pl_vit += it.pl_vit
        if self.hero_class == HeroClass.WARRIOR:
            vit_hp = pl_vit * 2
        elif self.hero_class == HeroClass.ROGUE:
            vit_hp = (pl_vit * 3) // 2
        else:
            vit_hp = pl_vit
        return pl_hp + vit_hp

    def _item_mana_bonus(self) -> int:
        pl_mana = 0
        pl_mag = 0
        for it in self._iter_active_equipped():
            pl_mana += it.pl_mana
            pl_mag += it.pl_mag
        if self.hero_class == HeroClass.SORCERER:
            mag_mana = pl_mag * 2
        elif self.hero_class == HeroClass.ROGUE:
            mag_mana = (pl_mag * 3) // 2
        else:
            mag_mana = pl_mag
        return pl_mana + mag_mana

    def _effective_max_hp(self) -> int:
        return max(1, self.max_hp + self._item_hp_bonus())

    def _effective_max_mana(self) -> int:
        return max(0, self.max_mana + self._item_mana_bonus())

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
        slvl = max(1, self.spell_levels.get(int(sp_id), 1))
        return max(min_c, base_c - (slvl - 1))

    def _monster_ac_and_tohit(self, m: _SimMonster) -> tuple[int, int]:
        """O(1) Jarulf's Guide monster AC and base To-Hit from precomputed tier flags."""
        ac_m = max(2, m.mlvl * 2 + m.ac_bonus)
        th_m = max(18, 20 + m.mlvl * 2 + m.to_hit_bonus)
        if m.unique and m.ai_kind not in {AIKind.DIABLO, AIKind.BUTCHER, AIKind.LEORIC}:
            ac_m += 8
            th_m += 10
        if self.difficulty == 1:
            ac_m += 50
            th_m += 85
        elif self.difficulty >= 2:
            ac_m += 80
            th_m += 120
        return ac_m, th_m

    def _find_ray_blocker(self, fmap: _FloorMap, target: _SimMonster) -> _SimMonster:
        """O(ray_len) line-of-fire collision via spatial chunk map."""
        if max(abs(target.x - self.px), abs(target.y - self.py)) <= 1:
            return target
        for cx, cy in self._ray_tiles(self.px, self.py, target.x, target.y):
            if cx == target.x and cy == target.y:
                break
            blocker = fmap.find_monster_at(cx, cy)
            if blocker is not None and blocker.index != target.index:
                return blocker
        return target

    def _resolve_player_attack(self, fmap: _FloorMap, target: _SimMonster, *, is_bow: bool, use_spell: bool) -> None:
        min_d, max_d, _ = self._player_stats()
        if use_spell:
            sp_id = int(self.rspell)
            if self.rspl_type == SpellType.CHARGES and self.inv_body[EquipSlot.LEFTHAND] >= 0:
                staff_it = self.items[self.inv_body[EquipSlot.LEFTHAND]]
                staff_it.charges = max(0, staff_it.charges - 1)
            else:
                self.mana = max(0, self.mana - self._spell_mana_cost(sp_id))
            if sp_id == SpellID.STONE_CURSE:
                if not target.immune_stone_curse:
                    target.stone_ticks = 30
                self.pmode = PlayerMode.PM_SPELL
                return
            # Single-target projectile spells collide with the first monster in line of fire
            if sp_id in {
                int(SpellID.FIREBOLT),
                int(SpellID.HOLY_BOLT),
                int(SpellID.CHARGED_BOLT),
                int(SpellID.BONE_SPIRIT),
                int(SpellID.BLOOD_STAR),
            }:
                target = self._find_ray_blocker(fmap, target)
            total_mag = self._total_mag()
            slvl = max(1, self.spell_levels.get(sp_id, 1))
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
                dmg = sum(self.rng.randint(2, 2 + self.plevel) for _ in range(2))
            elif sp_id == int(SpellID.CHAIN_LIGHTNING):
                dmg = sum(self.rng.randint(4, 4 + 2 * self.plevel) for _ in range(2))
            elif sp_id == int(SpellID.BONE_SPIRIT):
                self.hp = max(1, self.hp - 6)
                dmg = max(1, target.hp // 3)
            elif sp_id == int(SpellID.BLOOD_STAR):
                self.hp = max(1, self.hp - 6)
                dmg = self.rng.randint(6 + self.plevel, 14 + 2 * self.plevel) + slvl * 2
            else:
                dmg = 10 + total_mag // 4 + self.rng.randint(0, 5)
            # O(1) Jarulf elemental resistances & immunities
            if sp_id == SpellID.HOLY_BOLT and target.race != Race.UNDEAD and target.ai_kind != AIKind.DIABLO:
                dmg = 0
            elif sp_id in {SpellID.FIREBOLT, SpellID.FIREBALL}:
                res = target.fire_res
                if res >= 100 or (res >= 50 and self.difficulty >= 2):
                    dmg = 0
                elif res >= 50:
                    dmg = max(1, dmg // 4)
            elif sp_id in {SpellID.CHARGED_BOLT, SpellID.LIGHTNING, SpellID.CHAIN_LIGHTNING}:
                res = target.light_res
                if res >= 100 or (res >= 50 and self.difficulty >= 2):
                    dmg = 0
                elif res >= 50:
                    dmg = max(1, dmg // 4)
            elif sp_id in {SpellID.BONE_SPIRIT, SpellID.BLOOD_STAR}:
                res = target.magic_res
                if res >= 100:
                    dmg = 0
                elif res >= 50:
                    dmg = max(1, dmg // 4)
            self.pmode = PlayerMode.PM_SPELL
        else:
            if is_bow:
                target = self._find_ray_blocker(fmap, target)
                # DevilutionX / Jarulf 3.7.1: bows lose 1 durability at 1/40 chance on fire (hit or miss)
                if self.rng.random() < (1.0 / 40.0):
                    self._wear_slot(EquipSlot.LEFTHAND)
            pl_hit = 0
            total_dex_hit = self.base_dex
            for iid_h in self.inv_body:
                if iid_h >= 0 and iid_h in self.items:
                    hit_it = self.items[iid_h]
                    if (
                        self._affixes_active(hit_it)
                        and (hit_it.max_dur == DUR_INDESTRUCTIBLE or hit_it.max_dur <= 0 or hit_it.durability > 0)
                    ):
                        pl_hit += hit_it.pl_to_hit
                        total_dex_hit += hit_it.pl_dex
            monster_ac, _ = self._monster_ac_and_tohit(target)
            if is_bow:
                cls_hit = 20 if self.hero_class == HeroClass.ROGUE else (10 if self.hero_class == HeroClass.WARRIOR else 0)
                shot_dist = max(abs(target.x - self.px), abs(target.y - self.py))
                dist_pen = (shot_dist * shot_dist) // 2
                fth = 50 + total_dex_hit + pl_hit + self.plevel + cls_hit - dist_pen - monster_ac
            else:
                cls_hit = 20 if self.hero_class == HeroClass.WARRIOR else 0
                fth = 50 + total_dex_hit // 2 + pl_hit + self.plevel + cls_hit - monster_ac
            to_hit = max(0.05, min(0.95, fth / 100.0))
            if self.rng.random() > to_hit:
                self.pmode = PlayerMode.PM_RATTACK if is_bow else PlayerMode.PM_ATTACK
                return
            dmg = self.rng.randint(min_d, max_d)
            if self.hero_class == HeroClass.WARRIOR and not is_bow:
                if self.rng.random() < (self.plevel / 100.0):
                    dmg *= 2
            if self.inv_body[EquipSlot.LEFTHAND] >= 0:
                eq_w = self.items[self.inv_body[EquipSlot.LEFTHAND]]
                if eq_w.itype == ItemType.MACE:
                    if target.race == Race.UNDEAD:
                        dmg = max(1, (dmg * 3) // 2)
                    elif target.race == Race.ANIMAL:
                        dmg = max(1, dmg // 2)
                elif eq_w.itype in {ItemType.SWORD, ItemType.AXE}:
                    if target.race == Race.ANIMAL:
                        dmg = max(1, (dmg * 3) // 2)
                    elif target.race == Race.UNDEAD:
                        dmg = max(1, dmg // 2)
            # Gargoyle stone-form halves physical damage on first hit and breaks stone form
            if target.stone_form and dmg > 0:
                dmg = max(1, dmg // 2)
                target.stone_form = False
            # Authentic Life/Mana Leech on physical hits
            if dmg > 0:
                life_leech_pct = 0.0
                mana_leech_pct = 0.0
                for iid_l in self.inv_body:
                    if iid_l < 0 or iid_l not in self.items:
                        continue
                    lit = self.items[iid_l]
                    if not self._affixes_active(lit):
                        continue
                    if lit.max_dur != DUR_INDESTRUCTIBLE and lit.max_dur > 0 and lit.durability <= 0:
                        continue
                    lname_l = ((lit.iname or "") + " " + (lit.name or "")).lower()
                    if any(k in lname_l for k in ("blood", "leech", "helm of sprits", "helm of spirits", "undead crown")):
                        life_leech_pct += 0.05 if "blood" in lname_l or "spirits" in lname_l or "sprits" in lname_l else 0.03
                    if any(k in lname_l for k in ("vampire", "bat", "stealing")):
                        mana_leech_pct += 0.05 if "vampire" in lname_l else 0.03
                if life_leech_pct > 0.0:
                    self.hp = min(self._effective_max_hp(), self.hp + max(1, int(dmg * min(0.15, life_leech_pct))))
                if mana_leech_pct > 0.0 and self.max_mana > 0:
                    self.mana = min(self._effective_max_mana(), self.mana + max(1, int(dmg * min(0.15, mana_leech_pct))))
            self.pmode = PlayerMode.PM_RATTACK if is_bow else PlayerMode.PM_ATTACK
            self._swing_counter += 1
            if not is_bow and self.rng.random() < 0.10:
                self._wear_slot(EquipSlot.LEFTHAND)

        target.stone_form = False
        target.hp -= dmg
        tcx, tcy = target.x >> 4, target.y >> 4
        if use_spell and int(self.rspell) in {SpellID.FIREBALL, SpellID.CHAIN_LIGHTNING} and dmg > 0:
            splash_dmg = max(1, dmg // 2)
            splash_hits = 0
            is_fb = int(self.rspell) == SpellID.FIREBALL
            for dcx in (-1, 0, 1):
                for dcy in (-1, 0, 1):
                    for ally in fmap.mob_by_chunk.get((tcx + dcx, tcy + dcy), ()):
                        if ally.index == target.index or ally.mode == MonsterMode.DEATH:
                            continue
                        if max(abs(ally.x - target.x), abs(ally.y - target.y)) <= 2:
                            if is_fb and ally.fire_res >= 100:
                                continue
                            if (not is_fb) and ally.light_res >= 100:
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
                    if splash_hits >= 2:
                        break
        if target.hp <= 0:
            target.hp = 0
            target.mode = MonsterMode.DEATH
            self._grant_xp(target.xp, mlvl=target.mlvl)
            if target.ai_kind == AIKind.FALLEN:
                for dcx in (-1, 0, 1):
                    for dcy in (-1, 0, 1):
                        for ally in fmap.mob_by_chunk.get((tcx + dcx, tcy + dcy), ()):
                            if ally.mode != MonsterMode.DEATH and ally.ai_kind == AIKind.FALLEN:
                                if max(abs(ally.x - target.x), abs(ally.y - target.y)) <= 5:
                                    ally.flee_ticks = max(ally.flee_ticks, 25)
            if target.is_acid:
                fmap.acid_puddles[(target.x, target.y)] = 3
            if target.unique:
                self._spawn_boss_loot(fmap, target)
            else:
                self._spawn_mob_loot(fmap, target)
            if target.ai_kind == AIKind.DIABLO:
                self._on_diablo_slain()
        else:
            target.awake = True
            for dcx in (-1, 0, 1):
                for dcy in (-1, 0, 1):
                    for ally in fmap.mob_by_chunk.get((tcx + dcx, tcy + dcy), ()):
                        if ally.mode == MonsterMode.DEATH or ally.awake or ally.ai_kind == AIKind.BUTCHER:
                            continue
                        if (ally.pack_id == target.pack_id and max(abs(ally.x - target.x), abs(ally.y - target.y)) <= 8) or (
                            max(abs(ally.x - target.x), abs(ally.y - target.y)) <= 5
                        ):
                            ally.awake = True
            if dmg > 0:
                stun_thresh = max(12, target.max_hp // 8) if target.unique else (target.mlvl + 3)
                if dmg >= stun_thresh:
                    rec_ticks = 3 if target.unique else 6
                    target.hit_recovery_ticks = max(target.hit_recovery_ticks, rec_ticks)
                    target.attack_cd = max(target.attack_cd, rec_ticks)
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
        """Spawn a Jarulf/DevilutionX-style class-agnostic gear drop (Weapon/Armor/Shield/Helm/Ring/Amulet)."""
        ilvl = compute_ilvl(base_lvl, self.difficulty)
        kw = generate_equipment_kwargs(
            self.rng,
            ilvl=ilvl,
            x=x,
            y=y,
            onlygood=force_magic,
            allow_unique=allow_unique,
            dropped_uniques=self._dropped_uniques,
        )
        return self._alloc_item(**kw)

    def _spawn_consumable(self, fmap: _FloorMap, x: int, y: int, *, base_lvl: int) -> None:
        ilvl = compute_ilvl(base_lvl, self.difficulty)
        kw = generate_consumable_kwargs(self.rng, ilvl=ilvl, x=x, y=y)
        it = self._alloc_item(**kw)
        fmap.ground_items.append(it.id)

    def _spawn_mob_loot(self, fmap: _FloorMap, target: _SimMonster) -> None:
        """Jarulf 3.8.1 regular monster drop table (59.0% nothing, 30.3% gold, 10.7% item at ilvl=mlvl)."""
        roll = self.rng.random()
        if roll < 0.590:
            return
        ilvl_m = compute_ilvl(max(1, int(target.mlvl)), self.difficulty)
        if roll < 0.893:
            # DevilutionX gold drop formula: 5 * ilvl + Rnd[10 * ilvl] (spawned as real ground pile in realistic mode)
            g_amt = self.rng.randint(5 * ilvl_m, max(5 * ilvl_m, 15 * ilvl_m - 1))
            self._spawn_gold_pile(fmap, target.x, target.y, g_amt)
            return
        # Item drop (10.7%): consumables dominate early Cathedral qlvl pool, equipment grows deeper
        cons_prob = 0.55 if ilvl_m <= 4 else (0.45 if ilvl_m <= 10 else 0.35)
        if self.rng.random() < cons_prob:
            self._spawn_consumable(fmap, target.x, target.y, base_lvl=max(1, int(target.mlvl)))
        else:
            it = self._spawn_random_equipment(fmap, target.x, target.y, base_lvl=max(1, int(target.mlvl)))
            fmap.ground_items.append(it.id)

    def _spawn_boss_loot(self, fmap: _FloorMap, target: _SimMonster) -> None:
        """Drop Jarulf 3.8.1 Unique/Magic gear (ilvl=mlvl+4, onlygood=True) when a Unique or Quest boss is slain."""
        tname = target.name.lower()
        if "butcher" in tname:
            pot = self._alloc_item(
                name="Potion of Full Healing", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_FULLHEAL, value=150, x=target.x, y=target.y
            )
            fmap.ground_items.append(pot.id)
        elif "leoric" in tname:
            pot = self._alloc_item(
                name="Potion of Full Rejuvenation", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_FULLREJUV, value=600, x=target.x, y=target.y
            )
            fmap.ground_items.append(pot.id)
        elif "lazarus" in tname or "diablo" in tname:
            pot = self._alloc_item(
                name="Potion of Full Rejuvenation", itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_FULLREJUV, value=600, x=target.x, y=target.y
            )
            fmap.ground_items.append(pot.id)
        elif self.rng.random() < 0.45:
            self._spawn_consumable(fmap, target.x, target.y, base_lvl=max(1, int(target.mlvl)))

        # Jarulf 3.8.1: Unique/Boss monsters guarantee Magic/Unique item(s) at ilvl = mlvl + 4 (onlygood=True)
        is_mp_boss = "leoric" in tname or "butcher" in tname
        drops = 2 if (is_mp_boss or "lazarus" in tname or "diablo" in tname) else 1
        drop_lvl = max(1, int(target.mlvl)) + 4
        u_chance = 0.40 if is_mp_boss else 0.15
        for _ in range(drops):
            it = self._spawn_random_equipment(
                fmap, target.x, target.y, base_lvl=drop_lvl, force_magic=True, allow_unique=True, unique_chance=u_chance
            )
            fmap.ground_items.append(it.id)

    def _spawn_container_loot(self, fmap: _FloorMap, obj: _SimObject) -> None:
        base_lvl = ((self.currlevel - 1) % 16) + 1
        item_kws, gold_bonus = generate_container_drops(
            self.rng,
            otype=obj.otype,
            dlvl=base_lvl,
            difficulty=self.difficulty,
            x=obj.x,
            y=obj.y,
            dropped_uniques=self._dropped_uniques,
        )
        if gold_bonus > 0:
            self._spawn_gold_pile(fmap, obj.x, obj.y, gold_bonus)
        for kw in item_kws:
            it = self._alloc_item(**kw)
            fmap.ground_items.append(it.id)

    def _store_level(self) -> int:
        # DevilutionX: Multi = clamp(clvl // 2 + 2, 6, 16); Solo = clamp(max_dlvl + 2, 6, 16).
        # Using clvl // 2 + 2 clamped to [6, 16] (with diff >= 1 floor 12 to reflect cleared Normal).
        lvl = max(6, min(16, int(self.plevel) // 2 + 2))
        if int(self.difficulty) >= 1:
            lvl = max(lvl, 12)
        return lvl

    def _refresh_pepin_stock(self) -> None:
        # DevilutionX SpawnHealer: unlimited Healing (50g) & Full Healing (150g),
        # plus 7-14 random items (Scroll of Healing, Rejuvenation 120g, Full Rejuv 600g,
        # and Str/Dex/Mag Elixirs 5000g at high level/difficulty). No Scroll of Identify.
        stock_key = (int(self.difficulty), int(self.plevel))
        if getattr(self, "_pepin_stock_key", None) == stock_key and self.store_stock:
            return
        self._pepin_stock_key = stock_key
        self.store_stock.clear()
        unlimited: list[tuple[str, int, int, int]] = [
            ("Potion of Healing", ItemMiscId.IMISC_HEAL, SpellID.NULL, 50),
            ("Potion of Full Healing", ItemMiscId.IMISC_FULLHEAL, SpellID.NULL, 150),
        ]
        for name, misc_id, spell, val in unlimited:
            it = self._alloc_item(name=name, itype=ItemType.MISC, misc_id=misc_id, spell=spell, value=val)
            self.store_stock.append(it.id)
        extra_pool: list[tuple[str, int, int, int]] = [
            ("Scroll of Healing", ItemMiscId.IMISC_SCROLL, SpellID.HEALING, 50),
            ("Potion of Rejuvenation", ItemMiscId.IMISC_REJUV, SpellID.NULL, 120),
            ("Potion of Full Rejuvenation", ItemMiscId.IMISC_FULLREJUV, SpellID.NULL, 600),
        ]
        if int(self.difficulty) >= 1 and int(self.plevel) >= 15 or int(self.plevel) >= 26:
            extra_pool.extend([
                ("Elixir of Strength", ItemMiscId.IMISC_ELIXSTR, SpellID.NULL, 5000),
                ("Elixir of Dexterity", ItemMiscId.IMISC_ELIXDEX, SpellID.NULL, 5000),
                ("Elixir of Magic", ItemMiscId.IMISC_ELIXMAG, SpellID.NULL, 5000),
            ])
        extra_count = self.rng.randint(7, 14)
        for name, misc_id, spell, val in self.rng.choices(extra_pool, k=extra_count):
            it = self._alloc_item(name=name, itype=ItemType.MISC, misc_id=misc_id, spell=spell, value=val)
            self.store_stock.append(it.id)

    def _refresh_adria_stock(self) -> None:
        # DevilutionX SpawnWitch: unlimited Mana (50g), Full Mana (150g), Town Portal scroll (200g),
        # plus 7-14 random items drawn from scrolls (incl. Identify 100g), books, charged staves,
        # potions (Mana/Full Mana/Rejuv/Full Rejuv), and Str/Dex/Mag elixirs (at high level/diff).
        stock_key = (int(self.difficulty), int(self.plevel))
        if getattr(self, "_adria_stock_key", None) == stock_key and self.store_stock:
            return
        self._adria_stock_key = stock_key
        self.store_stock.clear()
        s_lvl = self._store_level()
        unlimited: list[tuple[str, int, int, int]] = [
            ("Potion of Mana", ItemMiscId.IMISC_MANA, SpellID.NULL, 50),
            ("Potion of Full Mana", ItemMiscId.IMISC_FULLMANA, SpellID.NULL, 150),
            ("Scroll of Town Portal", ItemMiscId.IMISC_SCROLL, SpellID.TOWN_PORTAL, 200),
        ]
        for name, misc_id, spell, val in unlimited:
            it = self._alloc_item(name=name, itype=ItemType.MISC, misc_id=misc_id, spell=spell, value=val)
            self.store_stock.append(it.id)

        scroll_pool: list[tuple[str, int, int]] = [
            ("Scroll of Identify", SpellID.IDENTIFY, 100),
            ("Scroll of Healing", SpellID.HEALING, 50),
            ("Scroll of Town Portal", SpellID.TOWN_PORTAL, 200),
            ("Scroll of Infravision", SpellID.INFRAVISION, 150),
            ("Scroll of Firebolt", SpellID.FIREBOLT, 50),
            ("Scroll of Lightning", SpellID.LIGHTNING, 150),
        ]
        book_pool: list[tuple[str, int, int, int]] = [
            ("Book of Firebolt", SpellID.FIREBOLT, 500, 1),
            ("Book of Healing", SpellID.HEALING, 500, 1),
            ("Book of Holy Bolt", SpellID.HOLY_BOLT, 500, 1),
            ("Book of Charged Bolt", SpellID.CHARGED_BOLT, 1000, 1),
            ("Book of Town Portal", SpellID.TOWN_PORTAL, 500, 4),
            ("Book of Firewall", SpellID.FIREWALL, 1500, 4),
            ("Book of Lightning", SpellID.LIGHTNING, 2000, 6),
            ("Book of Fireball", SpellID.FIREBALL, 2000, 8),
            ("Book of Stone Curse", SpellID.STONE_CURSE, 2000, 6),
            ("Book of Teleport", SpellID.TELEPORT, 4000, 12),
            ("Book of Mana Shield", SpellID.MANA_SHIELD, 4000, 8),
            ("Book of Chain Lightning", SpellID.CHAIN_LIGHTNING, 3000, 10),
        ]
        eligible_books = [(n, sp, v) for n, sp, v, ql in book_pool if ql <= s_lvl]
        staff_pool: list[tuple[str, int, int, int, int, int]] = [
            ("Staff of Firebolt", SpellID.FIREBOLT, 24, 40, 400, 1),
            ("Staff of Charged Bolt", SpellID.CHARGED_BOLT, 28, 40, 500, 1),
            ("Staff of Holy Bolt", SpellID.HOLY_BOLT, 24, 40, 600, 1),
            ("Staff of Healing", SpellID.HEALING, 20, 40, 800, 1),
            ("Staff of Identify", SpellID.IDENTIFY, 10, 20, 1000, 6),
            ("Staff of Town Portal", SpellID.TOWN_PORTAL, 12, 24, 900, 4),
            ("Staff of Fireball", SpellID.FIREBALL, 20, 36, 1200, 8),
            ("Staff of Lightning", SpellID.LIGHTNING, 20, 36, 1200, 6),
        ]
        eligible_staves = [(n, sp, mn, mx, v) for n, sp, mn, mx, v, ql in staff_pool if ql <= s_lvl]
        pot_pool: list[tuple[str, int, int]] = [
            ("Potion of Mana", ItemMiscId.IMISC_MANA, 50),
            ("Potion of Full Mana", ItemMiscId.IMISC_FULLMANA, 150),
            ("Potion of Rejuvenation", ItemMiscId.IMISC_REJUV, 120),
            ("Potion of Full Rejuvenation", ItemMiscId.IMISC_FULLREJUV, 600),
        ]
        elix_pool: list[tuple[str, int, int]] = [
            ("Elixir of Strength", ItemMiscId.IMISC_ELIXSTR, 5000),
            ("Elixir of Dexterity", ItemMiscId.IMISC_ELIXDEX, 5000),
            ("Elixir of Magic", ItemMiscId.IMISC_ELIXMAG, 5000),
        ]
        allow_elix = (int(self.difficulty) >= 1 and int(self.plevel) >= 15) or int(self.plevel) >= 26
        extra_count = self.rng.randint(7, 14)
        for _ in range(extra_count):
            roll = self.rng.random()
            if roll < 0.25:
                sname, sspell, sval = self.rng.choice(scroll_pool)
                it = self._alloc_item(name=sname, itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_SCROLL, spell=sspell, value=sval)
            elif roll < 0.50 and eligible_books:
                bname, bspell, bval = self.rng.choice(eligible_books)
                it = self._alloc_item(name=bname, itype=ItemType.MISC, misc_id=ItemMiscId.IMISC_BOOK, spell=bspell, value=bval)
            elif roll < 0.78 and eligible_staves:
                sname, sspell, min_chg, max_chg, sval = self.rng.choice(eligible_staves)
                chg = self.rng.randint(min_chg, max_chg)
                it = self._alloc_item(
                    name="Short Staff",
                    iname=sname,
                    itype=ItemType.STAFF,
                    misc_id=ItemMiscId.IMISC_STAFF,
                    spell=sspell,
                    magical=ItemQuality.MAGIC,
                    identified=True,
                    durability=25,
                    max_dur=25,
                    charges=chg,
                    max_charges=chg,
                    min_dam=2,
                    max_dam=4,
                    value=sval,
                )
            elif roll < 0.94 or not allow_elix:
                pname, pmisc, pval = self.rng.choice(pot_pool)
                it = self._alloc_item(name=pname, itype=ItemType.MISC, misc_id=pmisc, value=pval)
            else:
                ename, emisc, eval_ = self.rng.choice(elix_pool)
                it = self._alloc_item(name=ename, itype=ItemType.MISC, misc_id=emisc, value=eval_)
            self.store_stock.append(it.id)

    def _refresh_griswold_stock(self) -> None:
        # DevilutionX SpawnSmith: 10-19 random non-magical base items (no staves in Diablo 1)
        # + 6 magical/premium items. Scale basic qlvl from 6 (clvl 1) up to 30 so high-level
        # heroes can see Splint/Plate/Gothic/Full Plate Mail (qlvl 17-25 in item_drops.py).
        stock_key = (int(self.difficulty), int(self.plevel))
        if getattr(self, "_griswold_stock_key", None) == stock_key and self.store_stock:
            return
        self._griswold_stock_key = stock_key
        self.store_stock.clear()
        shop_cats = {"armor", "helm", "shield", "sword", "mace", "axe", "bow"}
        max_qlvl = max(6, min(30, int(self.plevel) + 4))
        eligible = [spec for spec in BASE_ITEMS if spec.category in shop_cats and spec.qlvl <= max_qlvl]
        if not eligible:
            return
        weights = [spec.weight for spec in eligible]
        stock_count = self.rng.randint(10, 19)
        chosen = self.rng.choices(eligible, weights=weights, k=stock_count)
        for spec in chosen:
            ac = self.rng.randint(spec.min_ac, spec.max_ac) if spec.max_ac > 0 else 0
            it = self._alloc_item(
                name=spec.name,
                itype=spec.itype,
                ac=ac,
                durability=spec.dur,
                max_dur=spec.dur,
                min_dam=spec.min_dam,
                max_dam=spec.max_dam,
                min_str=spec.min_str,
                min_dex=spec.min_dex,
                min_mag=spec.min_mag,
                value=spec.value,
            )
            self.store_stock.append(it.id)

        # DevilutionX SpawnPremium: 6 magical items scaling with character level (clvl - 2 to clvl + 3, cap 30)
        for slot_idx in range(6):
            prem_ilvl = max(1, min(30, int(self.plevel) - 2 + slot_idx))
            pool_kind = "weapon" if slot_idx % 2 == 0 else "armor"
            kw = generate_equipment_kwargs(
                self.rng,
                ilvl=prem_ilvl,
                x=0,
                y=0,
                onlygood=True,
                allow_unique=False,
                pool_kind=pool_kind,
            )
            # Griswold doesn't sell staves in Diablo 1
            if kw.get("itype") == ItemType.STAFF:
                continue
            kw["identified"] = True
            prem_it = self._alloc_item(**kw)
            self.store_stock.append(prem_it.id)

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
            if self.hero_class == HeroClass.WARRIOR:
                heal_amt = max(10, int(self._effective_max_hp() * self.rng.uniform(0.375, 0.625)))
            elif self.hero_class == HeroClass.ROGUE:
                heal_amt = max(8, int(self._effective_max_hp() * self.rng.uniform(0.25, 0.50)))
            else:
                heal_amt = max(6, int(self._effective_max_hp() * self.rng.uniform(0.125, 0.375)))
            self.hp = min(self._effective_max_hp(), self.hp + heal_amt)
        elif it.misc_id == ItemMiscId.IMISC_FULLHEAL:
            self.hp = self._effective_max_hp()
        elif it.misc_id == ItemMiscId.IMISC_MANA:
            self.mana = min(self._effective_max_mana(), self.mana + max(15, int(self._effective_max_mana() * 0.45)))
        elif it.misc_id == ItemMiscId.IMISC_REJUV:
            self.hp = min(self._effective_max_hp(), self.hp + max(8, int(self._effective_max_hp() * self.rng.uniform(0.35, 0.55))))
            self.mana = min(self._effective_max_mana(), self.mana + max(8, int(self._effective_max_mana() * self.rng.uniform(0.35, 0.55))))
        elif it.misc_id == ItemMiscId.IMISC_FULLREJUV:
            self.hp = self._effective_max_hp()
            self.mana = self._effective_max_mana()
        elif it.misc_id == ItemMiscId.IMISC_BOOK and it.spell > 0:
            # Authentic Diablo 1: reading a Spell Book learns the spell and raises its slvl (up to 15) if MAG >= min_mag
            if self._total_mag() < it.min_mag:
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
            self.hp = self._effective_max_hp()
            self.max_mana += mana_gain
            self.mana = self._effective_max_mana()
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
        self._griswold_stock_key = None
        self._pepin_stock_key = None
        self._adria_stock_key = None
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
            self.hp = min(self._effective_max_hp(), self.hp + heal_amt)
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
                op_range = 1
                for obj in fmap.objects:
                    if obj.index == oidx and max(abs(obj.x - self.px), abs(obj.y - self.py)) <= op_range:
                        if obj.otype in {ObjectId.OBJ_L1LDOOR, ObjectId.OBJ_L1RDOOR}:
                            fmap.open_door(obj)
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
                                not obj.disarmed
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
            elif self._pending_self_cast is not None:
                sc_kind, sc_val = self._pending_self_cast
                self._pending_self_cast = None
                if sc_kind == "heal_charge":
                    st_c = self.items.get(sc_val)
                    if st_c is not None and st_c.charges > 0:
                        st_c.charges -= 1
                        self.hp = min(self._effective_max_hp(), self.hp + 12 + self.plevel * 2)
                elif sc_kind == "heal_spell":
                    if self.mana >= sc_val:
                        self.mana -= sc_val
                        self.hp = min(self._effective_max_hp(), self.hp + 12 + self.plevel * 2)
                elif sc_kind == "mana_shield":
                    if self.mana >= sc_val:
                        self.mana -= sc_val
                        self.mana_shield = True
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

        pcx = self.px >> 4
        pcy = self.py >> 4
        local_mobs: list[_SimMonster] = []
        mob_chunks = fmap.mob_by_chunk
        for dcx in (-1, 0, 1):
            for dcy in (-1, 0, 1):
                cm = mob_chunks.get((pcx + dcx, pcy + dcy))
                if cm:
                    local_mobs.extend(cm)

        adjacent_attackers = [
            m
            for m in local_mobs
            if m.mode != MonsterMode.DEATH and abs(m.x - self.px) <= 1 and abs(m.y - self.py) <= 1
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
        for iid_r in self.inv_body:
            if iid_r >= 0 and iid_r in self.items:
                rit = self.items[iid_r]
                if not self._affixes_active(rit):
                    continue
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

        # Light-radius vision wake-up & pack chain-aggro for sleeping monsters (O(local_chunks))
        newly_woken: list[tuple[int, int, int]] = []
        for m in local_mobs:
            if m.mode == MonsterMode.DEATH or m.awake:
                continue
            if m.ai_kind == AIKind.BUTCHER:
                butcher_door_closed = any(
                    max(abs(dx - m.x), abs(dy - m.y)) <= 12
                    for dx, dy in fmap.closed_doors
                )
                if butcher_door_closed:
                    continue
            if abs(m.x - self.px) <= wake_radius and abs(m.y - self.py) <= wake_radius:
                if self._has_los(fmap, m.x, m.y, self.px, self.py, missile=True):
                    m.awake = True
                    newly_woken.append((m.x, m.y, m.pack_id))
        if newly_woken:
            for m in local_mobs:
                if m.mode == MonsterMode.DEATH or m.awake or m.ai_kind == AIKind.BUTCHER:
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
        can_block = self.pmode in {
            PlayerMode.PM_STAND,
            PlayerMode.PM_ATTACK,
        }
        for m in strikers:
            if m.stone_ticks > 0 or m.hit_recovery_ticks > 0 or m.attack_cd > 0:
                continue
            m.stone_form = False
            base_cd = 7 if m.ai_kind == AIKind.BUTCHER else 15
            if m.unique_mods & UniqueMod.EXTRA_FAST:
                base_cd = max(6, int(base_cd * 0.7))
            m.attack_cd = base_cd
            m.mode = MonsterMode.MELEE_ATTACK
            min_hit = 0.15 if self.difficulty == 0 else (0.25 if self.difficulty == 1 else 0.30)
            _, mob_th = self._monster_ac_and_tohit(m)
            hit_chance = max(min_hit, min(0.95, (30 + mob_th + (m.mlvl - self.plevel) * 2 - ac) / 100.0))
            if self.rng.random() > hit_chance:
                continue
            if has_shield and can_block:
                cls_blk = 30 if self.hero_class == HeroClass.WARRIOR else (20 if self.hero_class == HeroClass.ROGUE else 10)
                block_chance = max(0.0, min(1.0, (total_dex + cls_blk + (self.plevel - m.mlvl) * 2) / 100.0))
                if self.rng.random() < block_chance:
                    blocked_hit = True
                    if self.rng.random() < 0.05:
                        self._wear_slot(EquipSlot.RIGHTHAND)
                    continue
            raw_dmg = self.rng.randint(m.min_dam, m.max_dam)
            mitigated = max(1, raw_dmg - dmg_red_total)
            if m.unique_mods & UniqueMod.FIRE_ENCHANTED:
                mitigated += max(1, int((2 + m.mlvl // 3) * (100 - res_fr) / 100.0))
            if m.unique_mods & UniqueMod.LIGHT_ENCHANTED:
                mitigated += max(1, int((2 + m.mlvl // 3) * (100 - res_lr) / 100.0))
            hp_lost = self._apply_damage(mitigated)
            hits_taken += 1
            if hp_lost > max_single_hit:
                max_single_hit = hp_lost
            if m.ai_kind == AIKind.LEORIC and mitigated > 0:
                m.hp = min(m.max_hp, m.hp + mitigated)
            if self.rng.random() < 0.15:
                wear_candidates = [s for s in (EquipSlot.BODY, EquipSlot.HEAD) if self.inv_body[s] >= 0]
                if wear_candidates:
                    self._wear_slot(self.rng.choice(wear_candidates))
            if m.is_black_death:
                self.max_hp = max(1, self.max_hp - 1)
                self.hp = min(self.hp, self.max_hp)

        # Ranged attacks (O(local_chunks) instead of scanning all floor monsters)
        for m in local_mobs:
            if m.mode == MonsterMode.DEATH or not m.is_ranged or not m.awake or m.stone_ticks > 0 or m.hit_recovery_ticks > 0:
                continue
            dist = max(abs(m.x - self.px), abs(m.y - self.py))
            if 2 <= dist <= 10 and m.attack_cd <= 0 and self._has_los(fmap, m.x, m.y, self.px, self.py, missile=True):
                r_cd = 20 if m.unique else 32
                if m.unique_mods & UniqueMod.EXTRA_FAST:
                    r_cd = max(12, int(r_cd * 0.7))
                m.attack_cd = r_cd
                m.mode = MonsterMode.RANGED_ATTACK
                is_spell_ranged = m.is_spell_caster
                if is_spell_ranged:
                    r_hit_chance = 0.72
                else:
                    min_hit_r = 0.05 if self.difficulty == 0 else (0.10 if self.difficulty == 1 else 0.15)
                    _, mob_th_r = self._monster_ac_and_tohit(m)
                    r_hit_chance = max(min_hit_r, min(0.95, (30 + mob_th_r + (m.mlvl - self.plevel) * 2 - ac) / 100.0))
                vx = float(self.px - m.x)
                vy = float(self.py - m.y)
                vlen = max(1.0, (vx * vx + vy * vy) ** 0.5)
                raw_dmg = self.rng.randint(m.min_dam, m.max_dam)
                if m.is_acid:
                    elem = 4
                elif m.ai_kind == AIKind.SUCCUBUS:
                    elem = 3
                elif m.light_res >= 100 and is_spell_ranged:
                    elem = 2
                elif is_spell_ranged:
                    elem = 1
                else:
                    elem = 0
                step_mod = 1 if (not is_spell_ranged or elem == 2) else 2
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
                        mname=m.name,
                        is_spell=is_spell_ranged,
                        r_hit_chance=r_hit_chance,
                        is_splash=m.is_splash_spell,
                        element=elem,
                    )
                )

        # Advance active enemy projectiles (O(M), typically 0-8 active)
        if fmap.missiles:
            closed_doors_m = fmap.closed_doors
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
                                if self.rng.random() < 0.05:
                                    self._wear_slot(EquipSlot.RIGHTHAND)
                                continue
                        if ms.is_spell:
                            if ms.element == 2:
                                r_pct = res_lr
                            elif ms.element == 3:
                                r_pct = res_mr
                            else:
                                r_pct = res_fr
                            if r_pct == 0 and has_shield and can_block:
                                cls_blk_s = 30 if self.hero_class == HeroClass.WARRIOR else (20 if self.hero_class == HeroClass.ROGUE else 10)
                                blk_s = max(0.0, min(1.0, (total_dex + cls_blk_s + (self.plevel - ms.mlvl) * 2) / 100.0))
                                if self.rng.random() < blk_s:
                                    blocked_hit = True
                                    if self.rng.random() < 0.05:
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
                        if ms.element == 4:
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
        if max_single_hit >= self.plevel:
            self.pmode = PlayerMode.PM_GOTHIT
            base_rec = 6 if self.hero_class == HeroClass.WARRIOR else (7 if self.hero_class == HeroClass.ROGUE else 8)
            self._action_ticks_left = max(3, base_rec - fhr_bonus)
            self._pending_walk_target = None
            self._pending_attack_target = None
            self._pending_attack_xy = None
            self._pending_operate_idx = None
            self._pending_get_item_id = None
            self._queued_action_cmd = None
            self._pending_scroll_cast = None
            self._pending_self_cast = None
        elif blocked_hit:
            self.pmode = PlayerMode.PM_BLOCK
            self._pending_walk_target = None
            self._pending_attack_target = None
            self._pending_attack_xy = None
            self._pending_operate_idx = None
            self._pending_get_item_id = None
            self._queued_action_cmd = None
            self._pending_scroll_cast = None
            self._pending_self_cast = None
            sh_active = shield_it is not None and self._affixes_active(shield_it)
            sh_name = ((shield_it.iname or "") + " " + (shield_it.name or "")).lower() if sh_active else ""
            has_fb = sh_active and (bool(shield_it.flags & 0x00008000) or "blocking" in sh_name or "stormshield" in sh_name)
            if has_fb or self.hero_class == HeroClass.WARRIOR:
                self._action_ticks_left = 2
            elif self.hero_class == HeroClass.ROGUE:
                self._action_ticks_left = 4
            else:
                self._action_ticks_left = 6

        # Move non-adjacent aggroed monsters toward player (O(local_chunks) occupied set)
        occupied = {(self.px, self.py)} | {(m.x, m.y) for m in local_mobs if m.mode != MonsterMode.DEATH}
        adj_set = set(id(m) for m in adjacent_attackers)
        for m in local_mobs:
            if m.attack_cd > 0:
                m.attack_cd -= 1
            if m.charge_cd > 0:
                m.charge_cd -= 1
            if m.blink_cd > 0:
                m.blink_cd -= 1
            if m.mode == MonsterMode.DEATH or not m.awake:
                continue
            if m.stone_ticks > 0:
                m.stone_ticks -= 1
                m.mode = MonsterMode.STAND
                continue
            if m.hit_recovery_ticks > 0:
                m.hit_recovery_ticks -= 1
                m.mode = MonsterMode.HIT_RECOVERY
                continue
            if m.ai_kind == AIKind.BUTCHER:
                butcher_door_closed = any(
                    max(abs(dx - m.x), abs(dy - m.y)) <= 12
                    for dx, dy in fmap.closed_doors
                )
                if butcher_door_closed:
                    m.mode = MonsterMode.STAND
                    continue
            if m.ai_kind == AIKind.LEORIC and m.attack_cd <= 0:
                dead_skel = next(
                    (
                        d for d in local_mobs
                        if d.mode == MonsterMode.DEATH and d.race == Race.UNDEAD and d.ai_kind == AIKind.MELEE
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
            if m.ai_kind == AIKind.SHAMAN and m.attack_cd <= 0:
                dead_fallen = next(
                    (
                        d for d in local_mobs
                        if d.mode == MonsterMode.DEATH and d.ai_kind == AIKind.FALLEN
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
            dist = max(abs(m.x - self.px), abs(m.y - self.py))
            # MAI_Garg: Gargoyles stay in stone form (regenerating 1 HP / 8 ticks) until player closes within 4 tiles
            if m.ai_kind == AIKind.GARGOYLE and m.stone_form:
                if dist <= 4:
                    m.stone_form = False
                else:
                    if self.tick % 8 == 0 and m.hp < m.max_hp:
                        m.hp += 1
                    m.mode = MonsterMode.STAND
                    continue
            # MAI_Scav: Scavengers flee at <=40% HP to eat a nearby corpse and heal 40% once
            if m.ai_kind == AIKind.SCAVENGER and (not m.scav_healed) and m.hp * 5 <= m.max_hp * 2:
                m.scav_healed = True
                m.flee_ticks = max(m.flee_ticks, 18)
                m.hp = min(m.max_hp, m.hp + max(2, int(m.max_hp * 0.4)))
            # MAI_Mage: Advocates / Cabalists / Lazarus blink away when player closes to dist <= 2
            if m.ai_kind == AIKind.MAGE and dist <= 2 and m.blink_cd <= 0:
                blink_dest = None
                for bdx, bdy in ((4, 0), (-4, 0), (0, 4), (0, -4), (3, 3), (-3, 3), (3, -3), (-3, -3)):
                    bx, by = m.x + bdx, m.y + bdy
                    if (bx, by) not in occupied and self._is_walkable(fmap, bx, by) and max(abs(bx - self.px), abs(by - self.py)) >= 4:
                        blink_dest = (bx, by)
                        break
                if blink_dest is not None:
                    occupied.discard((m.x, m.y))
                    fmap.move_monster(m, blink_dest[0], blink_dest[1])
                    occupied.add(blink_dest)
                    m.blink_cd = 35
                    m.mode = MonsterMode.STAND
                    continue
            if id(m) in adj_set:
                continue
            # MAI_Horned: Horned Demons perform a 2-tile linear charge when 3-6 tiles away in straight/diagonal line
            if m.ai_kind == AIKind.HORNED and m.charge_cd <= 0 and 3 <= dist <= 6:
                dx_h = self.px - m.x
                dy_h = self.py - m.y
                if dx_h == 0 or dy_h == 0 or abs(dx_h) == abs(dy_h):
                    sx_h = (1 if dx_h > 0 else (-1 if dx_h < 0 else 0))
                    sy_h = (1 if dy_h > 0 else (-1 if dy_h < 0 else 0))
                    n1 = (m.x + sx_h, m.y + sy_h)
                    n2 = (m.x + sx_h * 2, m.y + sy_h * 2)
                    if n1 not in occupied and self._is_walkable(fmap, n1[0], n1[1]):
                        dest_h = n2 if (n2 not in occupied and self._is_walkable(fmap, n2[0], n2[1])) else n1
                        occupied.discard((m.x, m.y))
                        fmap.move_monster(m, dest_h[0], dest_h[1])
                        occupied.add(dest_h)
                        m.charge_cd = 28
                        m.mode = MonsterMode.MOVE_SIDEWAYS
                        continue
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
                    fmap.move_monster(m, best_flee[0], best_flee[1])
                    occupied.add(best_flee)
                    m.mode = MonsterMode.MOVE_SIDEWAYS
                continue
            is_skel_bow = m.ai_kind == AIKind.SKEL_BOW
            if m.is_ranged and dist <= 3 and m.ai_kind != AIKind.DIABLO:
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
                            fmap.move_monster(m, best_kite[0], best_kite[1])
                            occupied.add(best_kite)
                            m.mode = MonsterMode.MOVE_SIDEWAYS
                    continue
                kite_mod = 9 if m.ai_kind == AIKind.GOAT_BOW else (10 if m.ai_kind in {AIKind.SUCCUBUS, AIKind.MAGE} else 14)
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
                        fmap.move_monster(m, best_kite[0], best_kite[1])
                        occupied.add(best_kite)
                        m.mode = MonsterMode.MOVE_SIDEWAYS
                continue
            if m.is_ranged and m.ai_kind != AIKind.DIABLO and 3 <= dist <= 6 and self._has_los(fmap, m.x, m.y, self.px, self.py, missile=True):
                continue
            if is_skel_bow:
                move_mod = 24
            elif m.ai_kind == AIKind.BUTCHER:
                move_mod = 6
            elif m.is_black_death or (m.race == Race.UNDEAD and m.mlvl <= 4 and m.ai_kind == AIKind.MELEE and m.max_hp >= 11):
                move_mod = 16
            elif m.ai_kind in {AIKind.SCAVENGER, AIKind.HORNED, AIKind.DIABLO}:
                move_mod = 8
            elif m.ai_kind == AIKind.GOAT_BOW:
                move_mod = 9
            else:
                move_mod = 10
            if m.unique_mods & UniqueMod.EXTRA_FAST:
                move_mod = max(5, int(move_mod * 0.7))
            if self.tick % move_mod != 0:
                continue
            chase_range = 13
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
                    fmap.move_monster(m, step[0], step[1])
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
        f.cursor = self.cursor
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
        p._pfutx = self.futx
        p._pfuty = self.futy
        p._pRSpell = self.rspell
        p._pRsplType = self.rspl_type
        p._pMemSpells = self.mem_spells
        p._pAblSpells = self.abl_spells
        p._pStrength = self._total_str()
        p._pBaseStr = self.base_str
        p._pMagic = self._total_mag()
        p._pBaseMag = self.base_mag
        p._pDexterity = self._total_dex()
        p._pBaseDex = self.base_dex
        p._pVitality = self._total_vit()
        p._pBaseVit = self.base_vit
        p._pStatPts = self.stat_pts
        eff_max_hp = self._effective_max_hp()
        eff_max_mana = self._effective_max_mana()
        p._pHitPoints = display_to_raw_hp(min(self.hp, eff_max_hp))
        p._pMaxHP = display_to_raw_hp(eff_max_hp)
        p._pMana = display_to_raw_hp(min(self.mana, eff_max_mana))
        p._pMaxMana = display_to_raw_hp(eff_max_mana)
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
                if not self._affixes_active(rit_p):
                    continue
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
        px = self.px
        py = self.py
        cache_key = (px, py, self.chrflag)
        cached_tiles = fmap.dpiece_cache.get(cache_key)
        if cached_tiles is None:
            offsets = _CHAR_PANEL_SCREEN_OFFSETS if self.chrflag else _NORMAL_SCREEN_OFFSETS
            solid = fmap.solid
            closed_doors_dp = fmap.closed_doors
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
            if abs(trig.x - px) <= 13 and abs(trig.y - py) <= 13 and is_tile_on_screen(px, py, trig.x, trig.y, char_panel_open=self.chrflag):
                f.triggerData.append(trig.to_proto())

        if self.inject_leaks and self.currlevel > 0:
            leak_trig = f.triggerData.add()
            leak_trig.lvl = 1
            leak_trig.x = 46
            leak_trig.y = 46
            leak_trig.type = TriggerType.WM_DIABSETLVL

        # Monsters & Objects (O(visible) via 16x16 spatial chunks + fast bbox pre-check)
        pcx = px >> 4
        pcy = py >> 4
        mob_chunks = fmap.mob_by_chunk
        obj_chunks = fmap.obj_by_chunk
        chr_open = self.chrflag
        for dcx in (-1, 0, 1):
            for dcy in (-1, 0, 1):
                ck = (pcx + dcx, pcy + dcy)
                cm = mob_chunks.get(ck)
                if cm:
                    for m in cm:
                        if abs(m.x - px) <= 13 and abs(m.y - py) <= 13 and is_tile_on_screen(px, py, m.x, m.y, char_panel_open=chr_open):
                            f.monsterData.append(m.to_proto())
                co = obj_chunks.get(ck)
                if co:
                    for o in co:
                        if abs(o.x - px) <= 13 and abs(o.y - py) <= 13 and is_tile_on_screen(px, py, o.x, o.y, char_panel_open=chr_open):
                            f.objectData.append(o.to_proto())

        # Items (owned + visible ground + store)
        emitted_items: set[int] = set()
        for iid in list(self.inv_body) + list(self.inv_list) + list(self.spd_list) + ([self.hold_item] if self.hold_item >= 0 else []):
            if iid >= 0 and iid in self.items and iid not in emitted_items:
                f.itemData.append(self.items[iid].to_proto(partial=False))
                emitted_items.add(iid)

        for gid in fmap.ground_items:
            it = self.items[gid]
            if abs(it.x - px) <= 13 and abs(it.y - py) <= 13 and is_tile_on_screen(px, py, it.x, it.y, char_panel_open=chr_open):
                f.groundItemID.append(gid)
                if gid not in emitted_items:
                    f.itemData.append(it.to_proto(partial=True))
                    emitted_items.add(gid)

        # Towners & Store UI
        if self.currlevel == 0:
            towners = [
                (0, 1, 62, 63, "Griswold"),
                (1, 4, 55, 79, "Pepin"),
                (2, 3, 55, 42, "Cain"),
                (3, 5, 74, 48, "Adria"),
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
                    tw._ttype = 0
                    tw._tx = -1
                    tw._ty = -1
                    tw._tName = ""

            gris_opts = [StoreOption.REPAIR, StoreOption.BUYBASIC, StoreOption.SELL, StoreOption.EXIT]
            store_map = {
                "griswold_root": (1, gris_opts, []),
                "pepin_root": (3, [StoreOption.HEAL, StoreOption.BUYITEMS, StoreOption.EXIT], []),
                "cain_root": (5, [StoreOption.IDENTIFYANITEM, StoreOption.EXIT], []),
                "adria_root": (10, [StoreOption.BUYITEMS, StoreOption.SELL, StoreOption.EXIT], []),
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
            elif self.active_store in {"griswold_sell", "adria_sell"}:
                f.stextflag = 8 if self.active_store == "griswold_sell" else 12
                f.storeOption.append(StoreOption.BACK)
                for iid in self.inv_list:
                    if iid < 0 or iid not in self.items:
                        continue
                    it = self.items[iid]
                    if it.itype == ItemType.GOLD:
                        continue
                    is_adria_type = (
                        it.itype in {ItemType.STAFF, ItemType.MISC}
                        or it.misc_id in {
                            ItemMiscId.IMISC_BOOK,
                            ItemMiscId.IMISC_SCROLL,
                            ItemMiscId.IMISC_STAFF,
                            ItemMiscId.IMISC_HEAL,
                            ItemMiscId.IMISC_FULLHEAL,
                            ItemMiscId.IMISC_MANA,
                            ItemMiscId.IMISC_FULLMANA,
                            ItemMiscId.IMISC_REJUV,
                            ItemMiscId.IMISC_FULLREJUV,
                            ItemMiscId.IMISC_ELIXSTR,
                            ItemMiscId.IMISC_ELIXDEX,
                            ItemMiscId.IMISC_ELIXMAG,
                            ItemMiscId.IMISC_ELIXVIT,
                        }
                    )
                    if (self.active_store == "adria_sell" and is_adria_type) or (
                        self.active_store == "griswold_sell" and not is_adria_type
                    ):
                        f.storeItems.append(iid)
            elif self.active_store in {"pepin_buy", "griswold_buy", "adria_buy"}:
                f.stextflag = 4 if self.active_store == "pepin_buy" else (7 if self.active_store == "griswold_buy" else 11)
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

                self._advance_realistic_tick()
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

        self._advance_realistic_tick()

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
