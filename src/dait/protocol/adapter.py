"""Read-only typed view wrappers and geometry helpers for `dapi.game.FrameUpdate`."""

from __future__ import annotations

from dataclasses import dataclass

from dait.constants import (
    DUR_INDESTRUCTIBLE,
    canonical_depth,
    raw_to_display_hp,
)
from dait.proto import data_pb2, game_pb2

# Exact panel-open visibility diamond from Server.cpp (`panelScreenCheck`)
_CHAR_PANEL_VISIBLE_OFFSETS: frozenset[tuple[int, int]] = frozenset(
    [(8, 3)]
    + [(7, y) for y in range(2, 5)]
    + [(6, y) for y in range(1, 6)]
    + [(5, y) for y in range(0, 7)]
    + [(4, y) for y in range(-1, 8)]
    + [(3, y) for y in range(-2, 9)]
    + [(2, y) for y in range(-3, 8)]
    + [(1, y) for y in range(-4, 7)]
    + [(0, y) for y in range(-5, 6)]
    + [(-1, y) for y in range(-6, 5)]
    + [(-2, y) for y in range(-7, 4)]
    + [(-3, y) for y in range(-8, 3)]
    + [(-4, y) for y in range(-7, 2)]
    + [(-5, y) for y in range(-6, 1)]
    + [(-6, y) for y in range(-5, 0)]
    + [(-7, y) for y in range(-4, -1)]
    + [(-8, -3)]
)


def is_tile_on_screen(
    player_x: int,
    player_y: int,
    target_x: int,
    target_y: int,
    *,
    char_panel_open: bool = False,
) -> bool:
    """Match DevilutionX `DAPI::Server::isOnScreen(x, y)` visibility diamond."""
    dx = player_x - target_x
    dy = player_y - target_y
    if char_panel_open:
        return (dx, dy) in _CHAR_PANEL_VISIBLE_OFFSETS
    if dy > 0:
        if dx < 1 and abs(dx) + abs(dy) < 11:
            return True
        if dx > 0 and abs(dx) + abs(dy) < 12:
            return True
        return False
    if (dx > -1 or dy == 0) and abs(dx) + abs(dy) < 11:
        return True
    if dx < 0 and dy != 0 and abs(dx) + abs(dy) < 12:
        return True
    return False


@dataclass(frozen=True)
class ItemView:
    id: int
    itype: int
    x: int
    y: int
    identified: bool
    magical: int
    name: str
    iname: str
    iclass: int
    value: int
    min_dam: int
    max_dam: int
    ac: int
    flags: int
    misc_id: int
    spell: int
    charges: int
    max_charges: int
    durability: int
    max_dur: int
    pl_dam: int
    pl_to_hit: int
    pl_ac: int
    pl_str: int
    pl_mag: int
    pl_dex: int
    pl_vit: int
    pl_fr: int
    pl_lr: int
    pl_mr: int
    pl_mana: int
    pl_hp: int
    pl_dam_mod: int
    pl_get_hit: int
    pl_light: int
    spl_lvl_add: int
    min_str: int
    min_mag: int
    min_dex: int
    stat_flag: bool
    id_idx: int

    @property
    def is_indestructible(self) -> bool:
        return self.max_dur == DUR_INDESTRUCTIBLE or self.durability == DUR_INDESTRUCTIBLE

    @property
    def has_cursed_affix(self) -> bool:
        return (
            self.pl_to_hit < 0
            or self.pl_ac < 0
            or self.pl_dam < 0
            or self.pl_str < 0
            or self.pl_mag < 0
            or self.pl_dex < 0
            or self.pl_vit < 0
            or self.pl_mana < 0
            or self.pl_hp < 0
            or self.pl_light < 0
        )

    @classmethod
    def from_proto(cls, p: data_pb2.ItemData) -> ItemView:
        return cls(
            id=p.ID,
            itype=p._itype,
            x=p._ix,
            y=p._iy,
            identified=p._iIdentified,
            magical=p._iMagical,
            name=p._iName,
            iname=p._iIName,
            iclass=p._iClass,
            value=p._iValue,
            min_dam=p._iMinDam,
            max_dam=p._iMaxDam,
            ac=p._iAC,
            flags=p._iFlags,
            misc_id=p._iMiscId,
            spell=p._iSpell,
            charges=p._iCharges,
            max_charges=p._iMaxCharges,
            durability=p._iDurability,
            max_dur=p._iMaxDur,
            pl_dam=p._iPLDam,
            pl_to_hit=p._iPLToHit,
            pl_ac=p._iPLAC,
            pl_str=p._iPLStr,
            pl_mag=p._iPLMag,
            pl_dex=p._iPLDex,
            pl_vit=p._iPLVit,
            pl_fr=p._iPLFR,
            pl_lr=p._iPLLR,
            pl_mr=p._iPLMR,
            pl_mana=p._iPLMana,
            pl_hp=p._iPLHP,
            pl_dam_mod=p._iPLDamMod,
            pl_get_hit=p._iPLGetHit,
            pl_light=p._iPLLight,
            spl_lvl_add=p._iSplLvlAdd,
            min_str=p._iMinStr,
            min_mag=p._iMinMag,
            min_dex=p._iMinDex,
            stat_flag=p._iStatFlag,
            id_idx=p.IDidx,
        )


@dataclass(frozen=True)
class PlayerView:
    pmode: int
    pnum: int
    plrlevel: int
    x: int
    y: int
    fut_x: int
    fut_y: int
    pdir: int
    rspell: int
    rspl_type: int
    name: str
    hero_class: int
    strength: int
    base_str: int
    magic: int
    base_mag: int
    dexterity: int
    base_dex: int
    vitality: int
    base_vit: int
    stat_pts: int
    raw_hp: int
    raw_max_hp: int
    raw_mana: int
    raw_max_mana: int
    level: int
    experience: int
    armor_class: int
    mag_resist: int
    fire_resist: int
    light_resist: int
    gold: int
    inv_body: tuple[int, ...]
    inv_list: tuple[int, ...]
    inv_grid: tuple[int, ...]
    spd_list: tuple[int, ...]
    hold_item: int
    mana_shield: bool

    @property
    def hp(self) -> int:
        return raw_to_display_hp(self.raw_hp)

    @property
    def max_hp(self) -> int:
        return raw_to_display_hp(self.raw_max_hp)

    @property
    def mana(self) -> int:
        return raw_to_display_hp(self.raw_mana)

    @property
    def max_mana(self) -> int:
        return raw_to_display_hp(self.raw_max_mana)

    @classmethod
    def from_proto(cls, p: data_pb2.PlayerData) -> PlayerView:
        return cls(
            pmode=p._pmode,
            pnum=p.pnum,
            plrlevel=p.plrlevel,
            x=p._px,
            y=p._py,
            fut_x=p._pfutx,
            fut_y=p._pfuty,
            pdir=p._pdir,
            rspell=p._pRSpell,
            rspl_type=p._pRsplType,
            name=p._pName,
            hero_class=p._pClass,
            strength=p._pStrength,
            base_str=p._pBaseStr,
            magic=p._pMagic,
            base_mag=p._pBaseMag,
            dexterity=p._pDexterity,
            base_dex=p._pBaseDex,
            vitality=p._pVitality,
            base_vit=p._pBaseVit,
            stat_pts=p._pStatPts,
            raw_hp=p._pHitPoints,
            raw_max_hp=p._pMaxHP,
            raw_mana=p._pMana,
            raw_max_mana=p._pMaxMana,
            level=p._pLevel,
            experience=p._pExperience,
            armor_class=p._pArmorClass,
            mag_resist=p._pMagResist,
            fire_resist=p._pFireResist,
            light_resist=p._pLightResist,
            gold=p._pGold,
            inv_body=tuple(p.InvBody),
            inv_list=tuple(p.InvList),
            inv_grid=tuple(p.InvGrid),
            spd_list=tuple(p.SpdList),
            hold_item=p.HoldItem,
            mana_shield=p.pManaShield,
        )


@dataclass(frozen=True)
class MonsterView:
    index: int
    x: int
    y: int
    fut_x: int
    fut_y: int
    name: str
    mtype: int
    kills: int
    mode: int
    unique: bool

    @classmethod
    def from_proto(cls, m: data_pb2.MonsterData) -> MonsterView:
        return cls(
            index=m.index,
            x=m.x,
            y=m.y,
            fut_x=m.futx,
            fut_y=m.futy,
            name=m.name,
            mtype=m.type,
            kills=m.kills,
            mode=m.mode,
            unique=m.unique,
        )


@dataclass(frozen=True)
class ObjectView:
    index: int
    x: int
    y: int
    otype: int
    shrine_type: int
    solid: bool
    door_state: int
    selectable: bool
    trapped: bool

    @classmethod
    def from_proto(cls, o: data_pb2.ObjectData) -> ObjectView:
        return cls(
            index=o.index,
            x=o.x,
            y=o.y,
            otype=o.type,
            shrine_type=o.shrineType,
            solid=o.solid,
            door_state=o.doorState,
            selectable=o.selectable,
            trapped=o.trapped,
        )


@dataclass(frozen=True)
class TriggerView:
    lvl: int
    x: int
    y: int
    ttype: int

    @classmethod
    def from_proto(cls, t: data_pb2.TriggerData) -> TriggerView:
        return cls(lvl=t.lvl, x=t.x, y=t.y, ttype=t.type)


@dataclass(frozen=True)
class FrameView:
    player_index: int
    stextflag: int
    pause_mode: int
    menu_open: bool
    cursor: int
    chrflag: bool
    invflag: bool
    qtextflag: bool
    qtext: str
    currlevel: int
    setlevel: bool
    fps: int
    game_mode: int
    difficulty: int
    stash_gold: int
    players: dict[int, PlayerView]
    items: dict[int, ItemView]
    ground_item_ids: tuple[int, ...]
    stash_items: tuple[int, ...]
    store_options: tuple[int, ...]
    store_items: tuple[int, ...]
    triggers: tuple[TriggerView, ...]
    monsters: tuple[MonsterView, ...]
    objects: tuple[ObjectView, ...]
    portals: tuple[tuple[int, int, int], ...]
    solid_tiles: frozenset[tuple[int, int]]

    @property
    def local_player(self) -> PlayerView | None:
        return self.players.get(self.player_index)

    @property
    def depth(self) -> int:
        return canonical_depth(self.difficulty, self.currlevel)

    @classmethod
    def from_proto(cls, frame: game_pb2.FrameUpdate) -> FrameView:
        players = {p.pnum: PlayerView.from_proto(p) for p in frame.playerData}
        items = {it.ID: ItemView.from_proto(it) for it in frame.itemData}
        solid_tiles = frozenset((t.x, t.y) for t in frame.dPiece if t.solid)
        return cls(
            player_index=frame.player,
            stextflag=frame.stextflag,
            pause_mode=frame.pauseMode,
            menu_open=frame.menuOpen,
            cursor=frame.cursor,
            chrflag=frame.chrflag,
            invflag=frame.invflag,
            qtextflag=frame.qtextflag,
            qtext=frame.qtext,
            currlevel=frame.currlevel,
            setlevel=frame.setlevel,
            fps=frame.fps,
            game_mode=frame.gameMode,
            difficulty=frame.gnDifficulty,
            stash_gold=frame.stashGold,
            players=players,
            items=items,
            ground_item_ids=tuple(frame.groundItemID),
            stash_items=tuple(frame.stashItems),
            store_options=tuple(frame.storeOption),
            store_items=tuple(frame.storeItems),
            triggers=tuple(TriggerView.from_proto(t) for t in frame.triggerData),
            monsters=tuple(MonsterView.from_proto(m) for m in frame.monsterData),
            objects=tuple(ObjectView.from_proto(o) for o in frame.objectData),
            portals=tuple((p.x, p.y, p.player) for p in frame.portalData),
            solid_tiles=solid_tiles,
        )
