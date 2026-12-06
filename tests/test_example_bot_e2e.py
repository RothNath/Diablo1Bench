"""Unit and live TCP end-to-end tests for the standalone Example Ironman Bot."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from dait.constants import (
    CursorId,
    Difficulty,
    EquipSlot,
    HeroClass,
    ItemMiscId,
    ItemQuality,
    ItemType,
    ObjectId,
    ShrineType,
    SpellID,
    SpellType,
    StoreOption,
    TriggerType,
    display_to_raw_hp,
    min_xp_for_level,
)
from dait.dashboard import render_autopsy_html, render_leaderboard_html
from dait.ledger import LedgerStore
from dait.proto import data_pb2, game_pb2
from dait.proxy import IronmanEvaluatorProxy
from dait.rules import EnforcementMode
from dait.simulator import InteractiveDAPIServer
from dait.telemetry import (
    AutopsyReport,
    CausalAutopsyEngine,
    DecayEventType,
    DecayTelemetryTracker,
    TimeseriesPoint,
)
from examples.ironman_bot.bot import IronmanExampleBot
from examples.ironman_bot.combat import TacticalCombatController
from examples.ironman_bot.config import BotConfig
from examples.ironman_bot.mapper import FogOfWarMapper
from examples.ironman_bot.resources import EpsilonResourceManager
from examples.ironman_bot.run_bot import run_bot_async
from examples.ironman_bot.town import TownWindowController


def _make_bot_frame(
    *,
    currlevel: int = 3,
    px: int = 22,
    py: int = 10,
    hp: int = 50,
    max_hp: int = 60,
    hero_class: int = HeroClass.WARRIOR,
) -> game_pb2.FrameUpdate:
    f = game_pb2.FrameUpdate(
        player=0,
        gameMode=1,
        gnDifficulty=Difficulty.NORMAL,
        currlevel=currlevel,
        cursor=1,
    )
    p = f.playerData.add(
        pnum=0,
        _pClass=hero_class,
        _pLevel=3,
        _px=px,
        _py=py,
        _pHitPoints=display_to_raw_hp(hp),
        _pMaxHP=display_to_raw_hp(max_hp),
        _pMana=display_to_raw_hp(20),
        _pMaxMana=display_to_raw_hp(20),
        _pStrength=35,
        _pBaseStr=35,
        _pDexterity=25,
        _pBaseDex=25,
        _pMagic=15,
        _pBaseMag=15,
        _pRSpell=-1,
        HoldItem=-1,
    )
    p.InvBody.extend([-1] * 7)
    p.InvList.extend([-1] * 40)
    p.InvGrid.extend([0] * 40)
    p.SpdList.extend([-1] * 8)
    return f


def test_mapper_avoids_forbidden_triggers_and_finds_doorway_choke() -> None:
    mapper = FogOfWarMapper()
    f = _make_bot_frame(currlevel=2, px=10, py=10)
    # Build room 8..12, corridor at y=10 with walls at y=9 and y=11 for x=13..15
    for x in range(7, 17):
        for y in range(7, 14):
            solid = False
            if x >= 13 and y != 10:
                solid = True
            f.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)

    # Put forbidden ascending trigger at (11, 10) right in direct path!
    f.triggerData.add(lvl=1, x=11, y=10, type=TriggerType.WM_DIABPREVLVL)
    mem = mapper.update(f)

    path = mapper.astar_path(mem, (10, 10), (14, 10))
    assert path is not None
    # Must route around forbidden trigger (11, 10) and its 1-tile boundary
    assert (11, 10) not in path

    choke = mapper.find_nearest_doorway_choke(mem, 10, 10, {(11, 9), (10, 11)})
    assert choke is not None
    assert choke[0] >= 13 and choke[1] == 10


def test_resource_manager_safety_and_budget_policies() -> None:
    rm = EpsilonResourceManager()
    cfg = BotConfig()

    # 1. Potion overheal check: at 82% HP refuses to drink; at 23% emergency HP drinks!
    f = _make_bot_frame(hp=49, max_hp=60)
    f.itemData.append(data_pb2.ItemData(ID=10, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_HEAL))
    f.playerData[0].SpdList[0] = 10
    assert rm.maybe_drink_potion(f, cfg) is None
    f_crit = _make_bot_frame(hp=14, max_hp=60)
    f_crit.itemData.append(data_pb2.ItemData(ID=10, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_HEAL))
    f_crit.playerData[0].SpdList[0] = 10
    assert rm.maybe_drink_potion(f_crit, cfg) is not None

    # 2. Cursed blind-equip refusal & durability swap to identified backup sword ID=2
    f2 = _make_bot_frame(hp=50, max_hp=60)
    f2.itemData.append(data_pb2.ItemData(ID=1, _itype=ItemType.SWORD, _iDurability=4, _iMaxDur=28, _iIdentified=True, _iMinDam=5, _iMaxDam=8))
    f2.itemData.append(data_pb2.ItemData(ID=2, _itype=ItemType.SWORD, _iDurability=24, _iMaxDur=24, _iIdentified=True, _iMinDam=7, _iMaxDam=11))
    f2.itemData.append(data_pb2.ItemData(ID=3, _itype=ItemType.RING, _iMagical=ItemQuality.MAGIC, _iIdentified=False))
    f2.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f2.playerData[0].InvList[0] = 2
    f2.playerData[0].InvList[1] = 3

    eq_cmd = rm.maybe_maintain_equipment(f2, cfg)
    assert eq_cmd is not None  # triggers swap to backup sword ID=2, never blind-equips ID=3
    queued = [eq_cmd, *rm.pending_actions]
    assert any(c.WhichOneof("command") == "putInCursor" and c.putInCursor.ID == 2 for c in queued)
    assert not any(c.WhichOneof("command") == "putInCursor" and c.putInCursor.ID == 3 for c in queued)

    # 3. Shrine risk check: uses safe Divine shrine, refuses blind Goat Shrine
    assert rm.should_use_shrine(ObjectId.OBJ_SHRINEL, ShrineType.DIVINE, f2, cfg) is True
    assert rm.should_use_shrine(ObjectId.OBJ_GOATSHRINE, ShrineType.SACRED, f2, cfg) is False


def test_combat_controller_kites_to_doorway_and_avoids_black_death_melee() -> None:
    mapper = FogOfWarMapper()
    combat = TacticalCombatController()
    cfg = BotConfig()

    f = _make_bot_frame(currlevel=4, px=21, py=10, hero_class=HeroClass.ROGUE)
    # Open room around x=20..24, y=8..12 + doorway choke at (18, 10) with walls at (18,9) & (18,11)
    for x in range(17, 25):
        for y in range(8, 13):
            solid = (x in {17, 18, 19} and y != 10)
            f.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)

    # Surrounded by 2 monsters in open room -> must retreat toward doorway choke at (19,10)/(18,10)
    f.monsterData.add(index=1, name="Skeleton", x=22, y=10)
    f.monsterData.add(index=2, name="Skeleton", x=21, y=11)
    mem = mapper.update(f)
    cmd = combat.decide_combat(f, mapper, mem, cfg)
    assert cmd is not None and cmd.WhichOneof("command") == "move"
    assert cmd.move.targetX < 21  # moving west toward the doorway choke!

    # Now test Rogue with Bow kiting away from adjacent Black Death
    f_bd = _make_bot_frame(currlevel=4, px=22, py=10, hero_class=HeroClass.ROGUE)
    for x in range(19, 26):
        for y in range(8, 13):
            f_bd.dPiece.add(x=x, y=y, solid=False, type=1)
    f_bd.itemData.append(data_pb2.ItemData(ID=5, _itype=ItemType.BOW, _iDurability=20, _iMaxDur=20))
    f_bd.playerData[0].InvBody[EquipSlot.LEFTHAND] = 5
    f_bd.monsterData.add(index=9, name="Black Death", x=23, y=10)
    mem_bd = mapper.update(f_bd)
    cmd_bd = combat.decide_combat(f_bd, mapper, mem_bd, cfg)
    assert cmd_bd is not None and cmd_bd.WhichOneof("command") == "move"
    assert cmd_bd.move.targetX < 22  # stepping away from Black Death melee range!


async def _run_interactive_match(
    *,
    seed: int,
    ledger_path: Path,
    runs_dir: Path,
    hero_class: int = HeroClass.WARRIOR,
    max_ticks: int = 12000,
    inject_leaks: bool = False,
):
    async with InteractiveDAPIServer(
        seed=seed,
        hero_class=hero_class,
        host="127.0.0.1",
        port=0,
        max_ticks=max_ticks,
        inject_leaks=inject_leaks,
    ) as sim:
        proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=sim.bound_port,
            listen_host="127.0.0.1",
            listen_port=0,
            ledger_path=ledger_path,
            artifacts_root=runs_dir,
            agent_id="example-bot",
            agent_version="0.2",
            is_simulator=True,
        )
        proxy_task = asyncio.create_task(proxy.serve_one_run(timeout=60.0))
        while proxy.bound_port == 0:
            await asyncio.sleep(0.01)

        await run_bot_async(
            host="127.0.0.1",
            port=proxy.bound_port,
            max_ticks=max_ticks,
        )
        return await proxy_task


@pytest.mark.asyncio
async def test_e2e_example_bot_multi_seed_warrior_passes_harness(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.sqlite"
    runs_dir = tmp_path / "runs"

    depths: list[int] = []
    for seed in (101, 202):
        res = await _run_interactive_match(
            seed=seed,
            ledger_path=ledger_path,
            runs_dir=runs_dir,
            max_ticks=12000,
            inject_leaks=(seed == 101),
        )
        assert res.status in {"DEATH", "GATE_BLOCKED", "VICTORY"}
        assert res.is_simulator is True
        assert res.engine_name == "DAIT-Simulator"
        assert 1 <= res.final_level <= 50
        assert res.final_xp >= min_xp_for_level(res.final_level)
        if res.status == "GATE_BLOCKED":
            assert res.difficulty_gate_flags
        assert res.violations_count == 0
        assert res.blocked_commands_count == 0
        assert res.max_depth >= 12
        if seed == 101:
            assert res.sanitization_totals["stripped_triggers"] >= 1
        depths.append(res.max_depth)

    store = LedgerStore(ledger_path)
    ok, errs = store.verify_chain()
    assert ok and errs == []
    assert store.get_leaderboard(mode="official") == []
    lb = store.get_leaderboard(mode="simulator")
    assert lb[0].agent_id == "example-bot"
    assert lb[0].hero_class == "Warrior"
    assert lb[0].best_depth == max(depths)


@pytest.mark.asyncio
async def test_e2e_rogue_and_sorcerer_no_oscillation_and_class_leaderboard(tmp_path: Path) -> None:
    ledger_path = tmp_path / "class_ledger.sqlite"
    runs_dir = tmp_path / "runs"

    res_rogue = await _run_interactive_match(
        seed=101,
        hero_class=HeroClass.ROGUE,
        ledger_path=ledger_path,
        runs_dir=runs_dir,
        max_ticks=12000,
    )
    assert res_rogue.status in {"DEATH", "GATE_BLOCKED", "VICTORY"}
    assert res_rogue.is_simulator is True
    assert 1 <= res_rogue.final_level <= 50
    assert res_rogue.final_xp >= min_xp_for_level(res_rogue.final_level)
    assert res_rogue.max_depth >= 16
    assert res_rogue.difficulties_beaten >= 1
    assert res_rogue.violations_count == 0
    assert res_rogue.blocked_commands_count == 0
    if res_rogue.status == "GATE_BLOCKED":
        assert res_rogue.difficulty_gate_flags

    res_sorc = await _run_interactive_match(
        seed=101,
        hero_class=HeroClass.SORCERER,
        ledger_path=ledger_path,
        runs_dir=runs_dir,
        max_ticks=12000,
    )
    assert res_sorc.status in {"DEATH", "GATE_BLOCKED", "VICTORY"}
    assert res_sorc.is_simulator is True
    assert 1 <= res_sorc.final_level <= 50
    assert res_sorc.max_depth >= 3
    assert res_sorc.violations_count == 0
    assert res_sorc.blocked_commands_count == 0

    store = LedgerStore(ledger_path)
    ok, errs = store.verify_chain()
    assert ok and errs == []
    assert store.get_leaderboard(mode="official") == []

    lb_all = store.get_leaderboard(mode="simulator")
    assert {e.hero_class for e in lb_all} == {"Rogue", "Sorcerer"}

    lb_rogue = store.get_leaderboard(mode="simulator", hero_class="Rogue")
    assert len(lb_rogue) == 1
    assert lb_rogue[0].hero_class == "Rogue"
    assert lb_rogue[0].best_depth == res_rogue.max_depth
    assert lb_rogue[0].crowns >= 1

    html = render_leaderboard_html(lb_all, chain_valid=ok, recent_runs=store.list_runs(mode="simulator"))
    assert "Warrior" in html and "Rogue" in html and "Sorcerer" in html
    assert "Best Depth" in html and "Crowns" in html
    assert "👑" in html
    assert "[SIMULATOR]" in html


def test_warrior_improvements_shield_repair_combat_first_and_identify_gating() -> None:
    rm = EpsilonResourceManager()
    cfg = BotConfig()

    # 1. Multi-slot Warrior SkillRepair saves low-durability Shield before shattering
    f_shield = _make_bot_frame(currlevel=4, px=15, py=10, hero_class=HeroClass.WARRIOR)
    f_shield.playerData[0]._pAblSpells = 1 << (SpellID.ITEM_REPAIR - 1)
    f_shield.itemData.append(data_pb2.ItemData(ID=100, _itype=ItemType.SWORD, _iDurability=24, _iMaxDur=28, _iIdentified=True))
    f_shield.itemData.append(data_pb2.ItemData(ID=101, _itype=ItemType.SHIELD, _iDurability=2, _iMaxDur=22, _iIdentified=True, _iAC=5))
    f_shield.playerData[0].InvBody[EquipSlot.LEFTHAND] = 100
    f_shield.playerData[0].InvBody[EquipSlot.RIGHTHAND] = 101
    cmd_rep = rm.maybe_maintain_equipment(f_shield, cfg, in_combat=True)
    assert cmd_rep is not None and cmd_rep.WhichOneof("command") == "skillRepair"
    assert cmd_rep.skillRepair.ID == 101

    # 2. Combat-first priority: with unspent stat points & an adjacent monster, bot swings instead of spending stat pts
    bot = IronmanExampleBot(cfg)
    f_fight = _make_bot_frame(currlevel=2, px=20, py=10, hero_class=HeroClass.WARRIOR)
    for x in range(18, 23):
        for y in range(8, 13):
            f_fight.dPiece.add(x=x, y=y, solid=False, type=1)
    f_fight.playerData[0]._pStatPts = 5
    f_fight.itemData.append(data_pb2.ItemData(ID=100, _itype=ItemType.SWORD, _iDurability=25, _iMaxDur=28, _iIdentified=True))
    f_fight.playerData[0].InvBody[EquipSlot.LEFTHAND] = 100
    f_fight.monsterData.add(index=3, name="Skeleton", x=21, y=10)
    cmds = bot.decide(f_fight)
    assert len(cmds) == 1 and cmds[0].WhichOneof("command") == "attackMonster"

    # 3. Strict Identify gating: preserves >=1 Identify scroll in reserve, skips <1500 items, spends surplus on >=1500 item
    f_id = _make_bot_frame(currlevel=2, px=20, py=10, hero_class=HeroClass.WARRIOR)
    f_id.itemData.append(data_pb2.ItemData(ID=100, _itype=ItemType.SWORD, _iDurability=24, _iMaxDur=28, _iIdentified=True))
    f_id.itemData.append(data_pb2.ItemData(ID=105, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_SCROLL, _iSpell=SpellID.IDENTIFY, _iName="Scroll of Identify"))
    f_id.itemData.append(data_pb2.ItemData(ID=106, _itype=ItemType.SWORD, _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iValue=360))
    f_id.itemData.append(data_pb2.ItemData(ID=107, _itype=ItemType.SWORD, _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iValue=1600))
    f_id.playerData[0].InvBody[EquipSlot.LEFTHAND] = 100
    f_id.playerData[0].InvList[0] = 105
    f_id.playerData[0].InvList[1] = 106
    f_id.playerData[0].InvList[2] = 107
    assert rm.maybe_use_identify_scroll(f_id, cfg) is None  # Only 1 scroll -> keep reserve
    f_id.itemData.append(data_pb2.ItemData(ID=108, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_SCROLL, _iSpell=SpellID.IDENTIFY, _iName="Scroll of Identify"))
    f_id.playerData[0].InvList[3] = 108
    cmd_id = rm.maybe_use_identify_scroll(f_id, cfg)
    assert cmd_id is not None and cmd_id.WhichOneof("command") == "identifyItem"
    assert cmd_id.identifyItem.ID == 107


def test_bot_10_iter_regressions_anti_oscillation_lazy_repair_town_and_shrine() -> None:
    cfg = BotConfig()
    rm = EpsilonResourceManager()

    # 1. Anti-oscillation guard: refuses sub-threshold sidegrade swap when durability gain <= 2
    f_osc = _make_bot_frame(currlevel=21, hero_class=HeroClass.SORCERER)
    f_osc.itemData.append(data_pb2.ItemData(ID=140, _itype=ItemType.SWORD, _iDurability=6, _iMaxDur=25, _iMinDam=5, _iMaxDam=9, _iIdentified=True))
    f_osc.itemData.append(data_pb2.ItemData(ID=136, _itype=ItemType.SWORD, _iDurability=5, _iMaxDur=39, _iMinDam=7, _iMaxDam=11, _iIdentified=True))
    f_osc.playerData[0].InvBody[EquipSlot.LEFTHAND] = 140
    f_osc.playerData[0].InvList[0] = 136
    assert rm.maybe_maintain_equipment(f_osc, cfg, in_combat=False) is None

    # 2. Sorcerer Divine Shrine activation on low mana even at 100% HP
    bot = IronmanExampleBot(cfg)
    f_shrine = _make_bot_frame(currlevel=3, px=21, py=8, hp=60, max_hp=60, hero_class=HeroClass.SORCERER)
    f_shrine.playerData[0]._pMana = display_to_raw_hp(10)
    f_shrine.playerData[0]._pMaxMana = display_to_raw_hp(100)
    for x in range(19, 25):
        for y in range(6, 11):
            f_shrine.dPiece.add(x=x, y=y, solid=False, type=1)
    f_shrine.objectData.add(
        index=3, type=ObjectId.OBJ_SHRINEL, x=22, y=8, selectable=True, shrineType=ShrineType.DIVINE
    )
    cmds_shrine = bot.decide(f_shrine)
    assert len(cmds_shrine) == 1 and cmds_shrine[0].WhichOneof("command") == "operateObject"

    # 3. Finite-gold Town budgeting & Cain-first deeper weapon identification
    town = TownWindowController()
    mapper = FogOfWarMapper()
    f_norm = _make_bot_frame(currlevel=0, px=28, py=22, hp=64, max_hp=64, hero_class=HeroClass.WARRIOR)
    f_norm.gnDifficulty = Difficulty.NORMAL
    f_norm.playerData[0]._pGold = 200
    for pid in range(4):
        f_norm.itemData.append(data_pb2.ItemData(ID=10 + pid, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_HEAL))
        f_norm.playerData[0].SpdList[pid] = 10 + pid
    f_norm.triggerData.add(lvl=1, x=25, y=19, type=TriggerType.WM_DIABNEXTLVL)
    f_norm.townerData.add(ID=1, _ttype=4, _tx=28, _ty=22, _tName="Pepin")
    mem_town = mapper.update(f_norm)
    cmd_norm = town.decide_town(f_norm, mapper, mem_town, cfg)
    assert cmd_norm is not None and cmd_norm.WhichOneof("command") == "move"
    assert (cmd_norm.move.targetX, cmd_norm.move.targetY) == (25, 19)

    town_nm = TownWindowController()
    f_cain = _make_bot_frame(currlevel=0, px=25, py=28, hero_class=HeroClass.ROGUE)
    f_cain.gnDifficulty = Difficulty.NIGHTMARE
    f_cain.playerData[0]._pGold = 200
    f_cain.stextflag = 6
    f_cain.storeOption.append(StoreOption.BACK)
    f_cain.itemData.append(data_pb2.ItemData(ID=201, _itype=ItemType.BOW, _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iValue=400))
    f_cain.itemData.append(data_pb2.ItemData(ID=202, _itype=ItemType.BOW, _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iValue=920))
    f_cain.playerData[0].InvList[0] = 201
    f_cain.playerData[0].InvList[1] = 202
    f_cain.storeItems.extend([201, 202])
    cmd_cain = town_nm.decide_town(f_cain, mapper, mem_town, cfg)
    assert cmd_cain is not None and cmd_cain.WhichOneof("command") == "identifyStoreItem"
    assert cmd_cain.identifyStoreItem.ID == 202

    # 4. Warrior lazy SkillRepair: preserves max_dur at 6/28, repairs at 4/28
    rm_rep = EpsilonResourceManager()
    f_rep = _make_bot_frame(currlevel=5, hero_class=HeroClass.WARRIOR)
    f_rep.playerData[0]._pAblSpells = 1 << (SpellID.ITEM_REPAIR - 1)
    f_rep.itemData.append(data_pb2.ItemData(ID=300, _itype=ItemType.SWORD, _iDurability=6, _iMaxDur=28, _iIdentified=True))
    f_rep.playerData[0].InvBody[EquipSlot.LEFTHAND] = 300
    assert rm_rep.maybe_maintain_equipment(f_rep, cfg, in_combat=False) is None
    f_rep.itemData[0]._iDurability = 4
    cmd_lazy = rm_rep.maybe_maintain_equipment(f_rep, cfg, in_combat=False)
    assert cmd_lazy is not None and cmd_lazy.WhichOneof("command") == "skillRepair"


def test_real_devilutionx_frame0_conventions_navigation_and_cursor_repair() -> None:
    cfg = BotConfig.for_devilutionx()
    bot = IronmanExampleBot(cfg)

    # 1. DevilutionX Frame 0: -1 padded InvGrid, normal white gear (_iMagical=0, _iIdentified=False, _iPLDam=-1),
    #    starting in Tristram at (75, 68) with full-name Towners and off-screen Cathedral entrance at (25, 29).
    f0 = _make_bot_frame(currlevel=0, px=75, py=68, hp=70, max_hp=70, hero_class=HeroClass.WARRIOR)
    f0.playerData[0]._pLevel = 1
    f0.playerData[0]._pGold = 100
    f0.playerData[0].InvGrid[:] = [-1] * 40
    f0.itemData.append(
        data_pb2.ItemData(
            ID=0,
            _itype=ItemType.SWORD,
            _iMagical=ItemQuality.NORMAL,
            _iIdentified=False,
            _iDurability=24,
            _iMaxDur=24,
            _iMinDam=2,
            _iMaxDam=6,
            _iPLDam=-1,
            _iPLToHit=-1,
            _iPLAC=-1,
            _iName="Short Sword",
        )
    )
    f0.itemData.append(
        data_pb2.ItemData(
            ID=1,
            _itype=ItemType.SWORD,
            _iMagical=ItemQuality.NORMAL,
            _iIdentified=False,
            _iDurability=32,
            _iMaxDur=32,
            _iMinDam=6,
            _iMaxDam=12,
            _iPLDam=-1,
            _iPLToHit=-1,
            _iPLAC=-1,
            _iName="Broad Sword",
        )
    )
    f0.playerData[0].InvBody[EquipSlot.LEFTHAND] = 0
    f0.townerData.add(ID=3, _ttype=3, _tx=68, _ty=68, _tName="Cain the Elder")
    for x in range(66, 78):
        for y in range(60, 72):
            f0.dPiece.add(x=x, y=y, solid=False, type=1)

    cmds0 = bot.decide(f0)
    assert len(cmds0) == 1 and cmds0[0].WhichOneof("command") == "move"
    assert cmds0[0].move.targetX < 75 and cmds0[0].move.targetY < 68

    # 2. Telemetry tracker: -1 padded InvGrid shows 0% fill and does NOT false-flag white item _iPL*=-1
    tracker = DecayTelemetryTracker("run-d1x", "agent-d1x")
    tracker.record_frame(f0, 0)
    f1 = game_pb2.FrameUpdate()
    f1.CopyFrom(f0)
    f1.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f1.playerData[0].InvGrid[0] = 0
    tracker.record_frame(f1, 1)
    assert tracker.floor_summaries[0].knapsack_fill_ratio == pytest.approx(1.0 / 40.0)
    assert not any(e.event_type == DecayEventType.CURSED_EQUIP for e in tracker.events)

    # Normal white Broad Sword upgrade is accepted in DevilutionX (whereas blind magic item stays skipped)
    rm = EpsilonResourceManager()
    f_upg = _make_bot_frame(currlevel=2, px=20, py=10, hero_class=HeroClass.WARRIOR)
    f_upg.playerData[0].InvGrid[:] = [0] + [-1] * 39
    f_upg.itemData.extend([f0.itemData[0], f0.itemData[1]])
    f_upg.playerData[0].InvBody[EquipSlot.LEFTHAND] = 0
    f_upg.playerData[0].InvList[0] = 1
    eq_upg = rm.maybe_maintain_equipment(f_upg, cfg, in_combat=False)
    assert eq_upg is not None
    queued_upg = [eq_upg, *rm.pending_actions]
    assert any(c.WhichOneof("command") == "putInCursor" and c.putInCursor.ID == 1 for c in queued_upg)

    # 3. Mapper live dPiece solid flip when closed door opens while stationary, and up-stairs spawn escape
    mapper = FogOfWarMapper()
    f_door = _make_bot_frame(currlevel=1, px=10, py=10)
    for x in range(8, 16):
        for y in range(8, 13):
            solid = x == 12
            f_door.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_door.triggerData.add(lvl=0, x=11, y=10, type=TriggerType.WM_DIABPREVLVL)
    f_door.objectData.add(index=7, type=ObjectId.OBJ_L1LDOOR, x=12, y=10, solid=True, doorState=0)
    mem_door = mapper.update(f_door)
    assert (12, 10) in mem_door.solid
    path_door = mapper.astar_path(mem_door, (10, 10), (14, 10), allow_closed_doors=True)
    assert path_door is not None and (12, 10) in path_door

    f_door_open = game_pb2.FrameUpdate()
    f_door_open.CopyFrom(f_door)
    for td in f_door_open.dPiece:
        if td.x == 12 and td.y == 10:
            td.solid = False
    f_door_open.objectData[0].doorState = 1
    f_door_open.objectData[0].solid = False
    mem_door = mapper.update(f_door_open)
    assert (12, 10) in mem_door.walkable and (12, 10) not in mem_door.solid
    escape_wp = mapper.pick_move_target(mem_door, path_door, max_stride=4)
    assert escape_wp is not None and escape_wp not in mem_door.forbidden_adjacent

    # DevilutionX sets doorState=2 (DOOR_BLOCKED) when player/corpse occupies an open doorway; must stay passable
    f_door_blocked = game_pb2.FrameUpdate()
    f_door_blocked.CopyFrom(f_door_open)
    del f_door_blocked.triggerData[:]
    f_door_blocked.objectData[0].doorState = 2
    mapper_blocked = FogOfWarMapper()
    mem_door_blocked = mapper_blocked.update(f_door_blocked)
    assert mapper_blocked.is_safe_walkable(mem_door_blocked, (12, 10)) is True
    assert mapper_blocked.astar_path(mem_door_blocked, (10, 10), (14, 10), allow_closed_doors=False) is not None
    frontier_through_blocked, _ = mapper_blocked.find_exploration_frontier(mem_door_blocked, 10, 10, set())
    assert frontier_through_blocked is not None

    # 4. Cursor-staged Warrior SkillRepair protocol (for_devilutionx)
    rep_bot = IronmanExampleBot(BotConfig.for_devilutionx())
    f_rep = _make_bot_frame(currlevel=2, px=20, py=10, hero_class=HeroClass.WARRIOR)
    for x in range(18, 23):
        for y in range(8, 13):
            f_rep.dPiece.add(x=x, y=y, solid=False, type=1)
    f_rep.playerData[0].InvGrid[:] = [-1] * 40
    f_rep.playerData[0]._pAblSpells = 1 << (SpellID.ITEM_REPAIR - 1)
    f_rep.itemData.append(
        data_pb2.ItemData(ID=0, _itype=ItemType.SWORD, _iDurability=3, _iMaxDur=24, _iMinDam=2, _iMaxDam=6)
    )
    f_rep.playerData[0].InvBody[EquipSlot.LEFTHAND] = 0

    c1 = rep_bot.decide(f_rep)
    assert c1 and c1[0].WhichOneof("command") == "setSpell"
    assert c1[0].setSpell.spellID == SpellID.ITEM_REPAIR
    assert c1[0].setSpell.spellType == SpellType.SKILL

    f_rep.playerData[0]._pRSpell = SpellID.ITEM_REPAIR
    f_rep.playerData[0]._pRsplType = SpellType.SKILL
    c2 = rep_bot.decide(f_rep)
    assert c2 and c2[0].WhichOneof("command") == "castXY"

    f_rep.cursor = CursorId.CURSOR_REPAIR
    c3 = rep_bot.decide(f_rep)
    assert c3 and c3[0].WhichOneof("command") == "toggleInventory"

    f_rep.invflag = True
    c4 = rep_bot.decide(f_rep)
    assert c4 and c4[0].WhichOneof("command") == "skillRepair" and c4[0].skillRepair.ID == 0

    f_rep.itemData[0]._iDurability = 23
    f_rep.itemData[0]._iMaxDur = 23
    c5 = rep_bot.decide(f_rep)
    assert c5 and c5[0].WhichOneof("command") == "clearCursor"

    f_rep.cursor = CursorId.CURSOR_HAND
    c6 = rep_bot.decide(f_rep)
    assert c6 and c6[0].WhichOneof("command") == "toggleInventory"


def test_bot_14_improvements_wall_occlusion_pillar_choke_containers_and_upgrades() -> None:
    cfg = BotConfig.for_devilutionx()
    mapper = FogOfWarMapper()
    combat = TacticalCombatController()

    # 1. Wall-occluded monsters do NOT trigger combat/choke retreat oscillation
    f_wall = _make_bot_frame(currlevel=2, px=10, py=10)
    for x in range(7, 15):
        for y in range(7, 14):
            solid = x == 12
            f_wall.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_wall.monsterData.add(index=10, name="Skeleton", x=14, y=10)
    f_wall.monsterData.add(index=11, name="Skeleton", x=14, y=11)
    mem_wall = mapper.update(f_wall)
    assert combat.decide_combat(f_wall, mapper, mem_wall, cfg) is None

    # 2. Pillar tile with open_8 == 6 returns False for is_true_doorway/choke; recessed doorway (open_8 == 2) returns True
    f_pillar = _make_bot_frame(currlevel=2, px=20, py=10)
    for x in range(17, 26):
        for y in range(8, 13):
            # Pillars above/below (20, 10) at (20, 9) and (20, 11), plus recessed doorway at x=22..24, y=10
            solid = (x == 20 and y in {9, 11}) or (x in {22, 23, 24} and y != 10)
            f_pillar.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    mem_pillar = mapper.update(f_pillar)
    assert mapper.open_neighbor_count(mem_pillar, 20, 10) == 6
    assert mapper.is_true_doorway(mem_pillar, 20, 10) is False
    assert mapper.is_doorway_choke(mem_pillar, 20, 10) is False
    assert mapper.open_neighbor_count(mem_pillar, 23, 10) == 2
    assert mapper.is_true_doorway(mem_pillar, 23, 10) is True
    assert mapper.is_doorway_choke(mem_pillar, 23, 10) is True

    # 3. Falchion (4-8) upgrades Short Sword (2-6), low-AC Cap skips out-of-combat repair, SkillRepair has cooldown
    rm = EpsilonResourceManager()
    f_upg = _make_bot_frame(currlevel=2, px=20, py=10, hero_class=HeroClass.WARRIOR)
    f_upg.playerData[0].InvGrid[:] = [0] + [-1] * 39
    f_upg.playerData[0]._pAblSpells = 1 << (SpellID.ITEM_REPAIR - 1)
    f_upg.itemData.append(
        data_pb2.ItemData(ID=0, _itype=ItemType.SWORD, _iDurability=20, _iMaxDur=24, _iMinDam=2, _iMaxDam=6)
    )
    f_upg.itemData.append(
        data_pb2.ItemData(ID=1, _itype=ItemType.SWORD, _iDurability=18, _iMaxDur=20, _iMinDam=4, _iMaxDam=8)
    )
    f_upg.itemData.append(
        data_pb2.ItemData(ID=2, _itype=ItemType.HELM, _iAC=1, _iDurability=4, _iMaxDur=9)
    )
    f_upg.playerData[0].InvBody[EquipSlot.LEFTHAND] = 0
    f_upg.playerData[0].InvBody[EquipSlot.HEAD] = 2
    f_upg.playerData[0].InvList[0] = 1
    cmd_sw = rm.maybe_maintain_equipment(f_upg, cfg, in_combat=False)
    assert cmd_sw is not None and cmd_sw.WhichOneof("command") == "toggleInventory"
    assert any(c.WhichOneof("command") == "putInCursor" and c.putInCursor.ID == 1 for c in rm.pending_actions)
    rm.pending_actions.clear()

    # After equipping Falchion, 1-AC Cap at dur 4/9 is NOT proactively repaired
    f_upg.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f_upg.playerData[0].InvList[0] = -1
    assert rm.maybe_maintain_equipment(f_upg, cfg, in_combat=False) is None

    # SkillRepair cast cooldown blocks consecutive double castXY
    f_upg.itemData[1]._iDurability = 3
    f_upg.playerData[0]._pRSpell = SpellID.ITEM_REPAIR
    f_upg.playerData[0]._pRsplType = SpellType.SKILL
    cast1 = rm.maybe_maintain_equipment(f_upg, cfg, in_combat=False)
    assert cast1 is not None and cast1.WhichOneof("command") == "castXY"
    assert rm.maybe_maintain_equipment(f_upg, cfg, in_combat=False) is None

    # 4. Elixir drinking, belt restocking, and higher-AC white armor pickup
    rm2 = EpsilonResourceManager()
    f_elix = _make_bot_frame(currlevel=2, px=20, py=10, hero_class=HeroClass.WARRIOR)
    f_elix.playerData[0].InvGrid[:] = [0] + [-1] * 39
    f_elix.itemData.append(data_pb2.ItemData(ID=10, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_ELIXSTR))
    f_elix.playerData[0].InvList[0] = 10
    elix_cmd = rm2.maybe_maintain_equipment(f_elix, cfg, in_combat=False)
    assert elix_cmd is not None and elix_cmd.WhichOneof("command") == "useItem" and elix_cmd.useItem.ID == 10

    f_belt = _make_bot_frame(currlevel=2, px=20, py=10, hero_class=HeroClass.WARRIOR)
    f_belt.playerData[0].InvGrid[:] = [0] + [-1] * 39
    f_belt.itemData.append(data_pb2.ItemData(ID=11, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_HEAL))
    f_belt.playerData[0].InvList[0] = 11
    belt_cmd = rm2.maybe_maintain_equipment(f_belt, cfg, in_combat=False)
    assert belt_cmd is not None and belt_cmd.WhichOneof("command") == "toggleInventory"
    assert any(
        c.WhichOneof("command") == "putCursorItem" and c.putCursorItem.target == EquipSlot.BELT1
        for c in rm2.pending_actions
    )

    from examples.ironman_bot.inventory import KnapsackManager

    km = KnapsackManager()
    f_arm = _make_bot_frame(currlevel=2, px=20, py=10, hero_class=HeroClass.WARRIOR)
    for x in range(18, 23):
        for y in range(8, 13):
            f_arm.dPiece.add(x=x, y=y, solid=False, type=1)
    f_arm.playerData[0].InvGrid[:] = [-1] * 40
    f_arm.itemData.append(data_pb2.ItemData(ID=20, _itype=ItemType.LIGHT_ARMOR, _iAC=4))
    f_arm.itemData.append(data_pb2.ItemData(ID=21, _itype=ItemType.LIGHT_ARMOR, _iAC=9, _ix=21, _iy=10))
    f_arm.playerData[0].InvBody[EquipSlot.BODY] = 20
    f_arm.groundItemID.append(21)
    mem_arm = mapper.update(f_arm)
    loot_arm = km.maybe_pickup_loot(f_arm, mapper, mem_arm, cfg)
    assert loot_arm is not None and loot_arm.WhichOneof("command") == "getItem" and loot_arm.getItem.ID == 21

    # 5. find_nearest_container picks safe chest/barrel/sarcophagus and skips explosive/trapped containers
    m_cont = FogOfWarMapper()
    f_cont = _make_bot_frame(currlevel=2, px=10, py=10)
    for x in range(8, 16):
        for y in range(8, 13):
            f_cont.dPiece.add(x=x, y=y, solid=False, type=1)
    f_cont.objectData.add(index=1, type=ObjectId.OBJ_BARRELEX, x=11, y=10, solid=True, selectable=True)
    f_cont.objectData.add(index=2, type=ObjectId.OBJ_TCHEST1, x=12, y=10, solid=True, selectable=True)
    f_cont.objectData.add(index=3, type=ObjectId.OBJ_CHEST1, x=13, y=10, solid=True, selectable=True)
    mem_cont = m_cont.update(f_cont)
    picked_cont = m_cont.find_nearest_container(mem_cont, 10, 10, set(), max_dist=8)
    assert picked_cont == ((13, 10), 3)

    # 6. min_clear_level_buffer=1 prevents premature L1 descent at clvl 1 while frontier remains
    bot_early = IronmanExampleBot(cfg)
    f_l1 = _make_bot_frame(currlevel=1, px=10, py=10, hero_class=HeroClass.WARRIOR)
    f_l1.playerData[0]._pLevel = 1
    f_l1.playerData[0].InvGrid[:] = [-1] * 40
    for x in range(8, 13):
        for y in range(8, 13):
            f_l1.dPiece.add(x=x, y=y, solid=False, type=1)
    f_l1.triggerData.add(lvl=2, x=10, y=11, type=TriggerType.WM_DIABNEXTLVL)
    c_early = bot_early.decide(f_l1)
    assert c_early and c_early[0].WhichOneof("command") == "move"
    assert (c_early[0].move.targetX, c_early[0].move.targetY) != (10, 11)

    # 7. SVG downsampling keeps 7,000-tick render_autopsy_html fast & compact (< 60 KB)
    ts = [
        TimeseriesPoint(
            tick=i,
            depth=1 if i < 3500 else 2,
            hp_pct=0.8,
            max_hp=70,
            max_mana=15,
            durability_pct=0.9,
            potions_remaining=4,
            identify_scrolls=1,
            knapsack_fill_ratio=0.2,
        )
        for i in range(7000)
    ]
    report = AutopsyReport(
        run_id="run-compact",
        agent_id="example-bot",
        hero_class="Warrior",
        terminal_status="DEATH",
        dait_depth=2,
        final_xp=1000,
        final_level=1,
        ironman_clear=False,
        proximate_cause="TEST",
    )
    html_compact = render_autopsy_html(report, ts)
    assert len(html_compact) < 60_000


