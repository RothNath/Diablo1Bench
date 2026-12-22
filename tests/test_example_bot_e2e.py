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
            devilutionx=True,
        )
        return await proxy_task


@pytest.mark.asyncio
async def test_e2e_example_bot_all_classes_pass_harness_and_leaderboard(tmp_path: Path) -> None:
    ledger_path = tmp_path / "class_ledger.sqlite"
    runs_dir = tmp_path / "runs"

    results = {}
    for cls, label in (
        (HeroClass.WARRIOR, "Warrior"),
        (HeroClass.ROGUE, "Rogue"),
        (HeroClass.SORCERER, "Sorcerer"),
    ):
        res = await _run_interactive_match(
            seed=101,
            hero_class=cls,
            ledger_path=ledger_path,
            runs_dir=runs_dir,
            max_ticks=1500,
            inject_leaks=(cls == HeroClass.WARRIOR),
        )
        assert res.status in {"ABORTED", "DEATH", "GATE_BLOCKED", "VICTORY"}
        assert res.is_simulator is True
        assert res.engine_name == "DAIT-Simulator"
        assert 1 <= res.final_level <= 50
        assert res.final_xp >= min_xp_for_level(res.final_level)
        assert res.final_xp > 0
        assert res.max_depth >= 1
        assert res.violations_count == 0
        assert res.blocked_commands_count == 0
        if cls == HeroClass.WARRIOR:
            assert res.sanitization_totals["stripped_triggers"] >= 1
        results[label] = res

    store = LedgerStore(ledger_path)
    ok, errs = store.verify_chain()
    assert ok and errs == []
    assert store.get_leaderboard(mode="official") == []

    lb_all = store.get_leaderboard(mode="simulator")
    assert {e.hero_class for e in lb_all} == {"Warrior", "Rogue", "Sorcerer"}

    lb_rogue = store.get_leaderboard(mode="simulator", hero_class="Rogue")
    assert len(lb_rogue) == 1
    assert lb_rogue[0].hero_class == "Rogue"
    assert lb_rogue[0].best_depth == results["Rogue"].max_depth
    assert lb_rogue[0].best_xp == results["Rogue"].final_xp

    html = render_leaderboard_html(lb_all, chain_valid=ok, recent_runs=store.list_runs(mode="simulator"))
    assert "Warrior" in html and "Rogue" in html and "Sorcerer" in html
    assert "Best Depth" in html and "Crowns" in html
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
    f_shield.cursor = CursorId.CURSOR_REPAIR
    f_shield.invflag = True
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
    assert cmd_id is not None and cmd_id.WhichOneof("command") == "useItem"
    f_id.cursor = CursorId.CURSOR_IDENTIFY
    f_id.invflag = True
    cmd_id2 = rm.maybe_use_identify_scroll(f_id, cfg)
    assert cmd_id2 is not None and cmd_id2.WhichOneof("command") == "identifyItem"
    assert cmd_id2.identifyItem.ID == 107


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

    # 4. Warrior lazy SkillRepair: preserves max_dur at 8/28, repairs at 4/28
    rm_rep = EpsilonResourceManager()
    f_rep = _make_bot_frame(currlevel=5, hero_class=HeroClass.WARRIOR)
    f_rep.playerData[0]._pAblSpells = 1 << (SpellID.ITEM_REPAIR - 1)
    f_rep.itemData.append(data_pb2.ItemData(ID=300, _itype=ItemType.SWORD, _iDurability=8, _iMaxDur=28, _iIdentified=True))
    f_rep.playerData[0].InvBody[EquipSlot.LEFTHAND] = 300
    assert rm_rep.maybe_maintain_equipment(f_rep, cfg, in_combat=False) is None
    f_rep.itemData[0]._iDurability = 4
    cmd_lazy = rm_rep.maybe_maintain_equipment(f_rep, cfg, in_combat=False)
    assert cmd_lazy is not None and cmd_lazy.WhichOneof("command") == "setSpell"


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


def test_bot_v05_12_improvements_walk_guard_undead_mace_ground_tiers_2d_grid_and_spells() -> None:
    from dait.constants import PlayerMode
    from examples.ironman_bot.inventory import KnapsackManager
    from examples.ironman_bot.resources import find_free_grid_rect, item_grid_size

    cfg = BotConfig.for_devilutionx()

    # 1. Walk-retreat animation guard preserves retreat walk & operateObject door throttling + blacklist
    bot = IronmanExampleBot(cfg)
    f_walk = _make_bot_frame(currlevel=1, px=20, py=10, hp=55, max_hp=70)
    for x in range(15, 25):
        for y in range(7, 14):
            solid = x == 18 and y != 10
            f_walk.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_walk.playerData[0]._pmode = PlayerMode.PM_WALK_SIDEWAYS
    f_walk.playerData[0]._pfutx = 19
    f_walk.playerData[0]._pfuty = 10
    f_walk.monsterData.add(index=1, name="Skeleton", x=22, y=10)
    f_walk.monsterData.add(index=2, name="Skeleton", x=21, y=11)
    bot.combat._active_choke_goal = (18, 10)
    assert bot.decide(f_walk) == []  # must NOT cancel mid-walk retreat!

    bot_door = IronmanExampleBot(cfg)
    f_dr = _make_bot_frame(currlevel=1, px=10, py=10)
    for x in range(8, 14):
        for y in range(8, 13):
            solid = x in {8, 12} or y in {8, 12}
            f_dr.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_dr.objectData.add(index=50, type=ObjectId.OBJ_L1LDOOR, x=12, y=10, solid=True, doorState=0)
    # First call emits operateObject; immediate next tick is throttled by operate_throttle_ticks
    c_d1 = bot_door.decide(f_dr)
    assert c_d1 and c_d1[0].WhichOneof("command") == "operateObject"
    assert bot_door.decide(f_dr) == []

    # 2. Cathedral Undead weapon multiplier: Club (1-6) preferred over Short Sword (2-6), Mace+Sword diversity kept
    rm = EpsilonResourceManager()
    f_wep = _make_bot_frame(currlevel=1, px=20, py=10, hero_class=HeroClass.WARRIOR)
    f_wep.playerData[0].InvGrid[:] = [2] + [-1] * 39
    f_wep.itemData.append(
        data_pb2.ItemData(ID=0, _itype=ItemType.SWORD, _iName="Short Sword", _iMinDam=2, _iMaxDam=6, _iDurability=24, _iMaxDur=24)
    )
    f_wep.itemData.append(
        data_pb2.ItemData(ID=2, _itype=ItemType.MACE, _iName="Club", _iMinDam=1, _iMaxDam=6, _iDurability=20, _iMaxDur=20)
    )
    f_wep.playerData[0].InvBody[EquipSlot.LEFTHAND] = 0
    f_wep.playerData[0].InvList[0] = 2
    cmd_wep = rm.maybe_maintain_equipment(f_wep, cfg, in_combat=False)
    assert cmd_wep is not None and cmd_wep.WhichOneof("command") == "toggleInventory"
    assert any(c.WhichOneof("command") == "putInCursor" and c.putInCursor.ID == 2 for c in rm.pending_actions)
    rm.pending_actions.clear()

    # Keep Mace + Sword diversity when > 2 weapons carried (drop inferior 3rd Mace ID=12, retain Sabre ID=13)
    rm_div = EpsilonResourceManager()
    f_div = _make_bot_frame(currlevel=2, px=20, py=10, hero_class=HeroClass.WARRIOR)
    f_div.playerData[0].InvGrid[:] = [0] * 30 + [-1] * 10
    f_div.itemData.extend([
        data_pb2.ItemData(ID=10, _itype=ItemType.MACE, _iName="War Hammer", _iMinDam=6, _iMaxDam=12, _iDurability=40, _iMaxDur=40),
        data_pb2.ItemData(ID=14, _itype=ItemType.MACE, _iName="Morning Star", _iMinDam=4, _iMaxDam=7, _iDurability=30, _iMaxDur=30),
        data_pb2.ItemData(ID=11, _itype=ItemType.MACE, _iName="Mace", _iMinDam=1, _iMaxDam=8, _iDurability=28, _iMaxDur=28),
        data_pb2.ItemData(ID=12, _itype=ItemType.MACE, _iName="Club", _iMinDam=1, _iMaxDam=6, _iDurability=20, _iMaxDur=20),
        data_pb2.ItemData(ID=13, _itype=ItemType.SWORD, _iName="Sabre", _iMinDam=1, _iMaxDam=8, _iDurability=26, _iMaxDur=26),
    ])
    f_div.playerData[0].InvBody[EquipSlot.LEFTHAND] = 10
    f_div.playerData[0].InvList[0] = 14
    f_div.playerData[0].InvList[1] = 11
    f_div.playerData[0].InvList[2] = 12
    f_div.playerData[0].InvList[3] = 13
    cmd_div = rm_div.maybe_maintain_equipment(f_div, cfg, in_combat=False)
    assert cmd_div is not None and any(
        c.WhichOneof("command") == "putInCursor" and c.putInCursor.ID == 12 for c in rm_div.pending_actions
    )
    assert not any(
        c.WhichOneof("command") == "putInCursor" and c.putInCursor.ID == 13 for c in rm_div.pending_actions
    )

    # 3. Ground item tier lookup: DevilutionX _iAC=-1 Ring Mail / Large Shield / Helm picked up as upgrades
    km = KnapsackManager()
    mapper = FogOfWarMapper()
    f_ground = _make_bot_frame(currlevel=2, px=20, py=10, hero_class=HeroClass.WARRIOR)
    for x in range(18, 24):
        for y in range(8, 13):
            f_ground.dPiece.add(x=x, y=y, solid=False, type=1)
    f_ground.playerData[0].InvGrid[:] = [-1] * 40
    f_ground.itemData.extend([
        data_pb2.ItemData(ID=20, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=3),
        data_pb2.ItemData(ID=21, _itype=ItemType.LIGHT_ARMOR, _iName="Cape", _iAC=1),
        data_pb2.ItemData(ID=22, _itype=ItemType.MEDIUM_ARMOR, _iName="Ring Mail", _iAC=-1, _ix=21, _iy=10),
    ])
    f_ground.playerData[0].InvBody[EquipSlot.RIGHTHAND] = 20
    f_ground.playerData[0].InvBody[EquipSlot.BODY] = 21
    f_ground.groundItemID.append(22)
    mem_g = mapper.update(f_ground)
    loot_cmd = km.maybe_pickup_loot(f_ground, mapper, mem_g, cfg)
    assert loot_cmd is not None and loot_cmd.WhichOneof("command") == "getItem" and loot_cmd.getItem.ID == 22

    # 4. Warrior early stat curve boosts DEX -> 28 before VIT, ignoring huge unreachable gear reqs
    from dait.constants import StatCommand
    f_st = _make_bot_frame(currlevel=1, hero_class=HeroClass.WARRIOR)
    f_st.playerData[0]._pBaseStr = 30
    f_st.playerData[0]._pStrength = 30
    f_st.playerData[0]._pBaseDex = 20
    f_st.playerData[0]._pDexterity = 20
    f_st.playerData[0]._pBaseVit = 25
    f_st.playerData[0]._pVitality = 25
    f_st.playerData[0]._pStatPts = 5
    f_st.itemData.append(data_pb2.ItemData(ID=30, _itype=ItemType.HEAVY_ARMOR, _iMinStr=90))
    f_st.playerData[0].InvList[0] = 30
    stat_cmd = km.maybe_allocate_stat(f_st)
    assert stat_cmd is not None and stat_cmd.WhichOneof("command") == "increaseStat"
    assert stat_cmd.increaseStat.stat == StatCommand.ADDDEX

    # 5. Choke scoring prefers visited true 1-tile doorway (20, 10) over unexplored fog corner near x=25
    m_choke = FogOfWarMapper()
    f_choke = _make_bot_frame(currlevel=2, px=20, py=10)
    for x in range(18, 26):
        for y in range(7, 14):
            solid = (x in {19, 20, 21} and y != 10) or (x == 24 and y in {8, 9})
            f_choke.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    m_choke.update(f_choke)
    f_choke2 = _make_bot_frame(currlevel=2, px=23, py=10)
    mem_choke = m_choke.update(f_choke2)
    assert (20, 10) in mem_choke.visited_tiles
    picked_choke = m_choke.find_nearest_doorway_choke(mem_choke, 23, 10, {(24, 10), (24, 11)})
    assert picked_choke == (20, 10)

    # 6. Adjacent target priority picks squishy Fallen One over tanky Rotting Carcass; stalemate switches targets
    combat = TacticalCombatController()
    m_p = FogOfWarMapper()
    f_prio = _make_bot_frame(currlevel=2, px=20, py=10, hp=60, max_hp=70)
    for x in range(18, 23):
        for y in range(8, 13):
            solid = (x <= 19) or (y <= 9)
            f_prio.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_prio.monsterData.add(index=10, name="Rotting Carcass", x=20, y=11)
    f_prio.monsterData.add(index=11, name="Fallen One", x=21, y=10)
    mem_p = m_p.update(f_prio)
    cmd_p = combat.decide_combat(f_prio, m_p, mem_p, cfg)
    assert cmd_p is not None and cmd_p.WhichOneof("command") == "attackMonster" and cmd_p.attackMonster.index == 11

    combat._swings_on_target = cfg.melee_stalemate_swings
    combat._last_target_index = 11
    f_prio.monsterData.add(index=12, name="Skeleton", x=21, y=11)
    cmd_rot = combat.decide_combat(f_prio, m_p, mem_p, cfg)
    assert cmd_rot is not None and cmd_rot.WhichOneof("command") == "attackMonster" and cmd_rot.attackMonster.index != 11

    # 7. Real-time choke hold stays in doorway > 6 ticks while monster approaches
    combat_hold = TacticalCombatController()
    m_hold = FogOfWarMapper()
    f_hold = _make_bot_frame(currlevel=2, px=20, py=10, hp=60, max_hp=70)
    for x in range(18, 26):
        for y in range(8, 13):
            solid = (x in {19, 20, 21}) and y != 10
            f_hold.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_hold.monsterData.add(index=1, name="Skeleton", x=24, y=10)
    f_hold.monsterData.add(index=2, name="Skeleton", x=24, y=11)
    mem_hold = m_hold.update(f_hold)
    for _ in range(10):
        c_h = combat_hold.decide_combat(f_hold, m_hold, mem_hold, cfg)
        assert c_h is None and combat_hold.holding_choke is True

    # 8. 2D InvGrid rect skips occupied cells & empty body swap omits redundant paste-back
    grid = [-1] * 40
    # Block cols 0..3 in row 0 so 2x3 armor cannot start at cols 0..3 -> must pick col 4 (idx 4)
    for col in range(4):
        grid[col] = 99
    armor_2x3 = data_pb2.ItemData(ID=40, _itype=ItemType.MEDIUM_ARMOR, _iName="Ring Mail")
    assert item_grid_size(armor_2x3) == (2, 3)
    assert find_free_grid_rect(grid, 2, 3) == 4

    rm_eq = EpsilonResourceManager()
    f_empty_body = _make_bot_frame(currlevel=2, px=20, py=10, hero_class=HeroClass.WARRIOR)
    f_empty_body.playerData[0].InvGrid[:] = [40] + [-1] * 39
    f_empty_body.itemData.append(data_pb2.ItemData(ID=40, _itype=ItemType.MEDIUM_ARMOR, _iName="Ring Mail", _iAC=19, _iDurability=20, _iMaxDur=20))
    f_empty_body.playerData[0].InvList[0] = 40
    c_eb = rm_eq.maybe_maintain_equipment(f_empty_body, cfg, in_combat=False)
    assert c_eb is not None
    # Sequence on empty BODY: toggleInventory, putInCursor(40), putCursorItem(BODY), toggleInventory (4 cmds, no Inv paste)
    seq_eb = [c_eb, *rm_eq.pending_actions]
    assert [c.WhichOneof("command") for c in seq_eb] == [
        "toggleInventory",
        "putInCursor",
        "putCursorItem",
        "toggleInventory",
    ]

    # 9. Book of Healing looted & read; learned Healing spell self-cast; Town Portal skipped; pure melee skips Mana pot
    rm_sp = EpsilonResourceManager()
    f_sp = _make_bot_frame(currlevel=2, px=20, py=10, hp=40, max_hp=70, hero_class=HeroClass.WARRIOR)
    for x in range(18, 23):
        for y in range(8, 13):
            f_sp.dPiece.add(x=x, y=y, solid=False, type=1)
    f_sp.playerData[0].InvGrid[:] = [-1] * 40
    f_sp.itemData.extend([
        data_pb2.ItemData(ID=50, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_BOOK, _iSpell=SpellID.TOWN_PORTAL, _iName="Book of Town Portal", _ix=21, _iy=10),
        data_pb2.ItemData(ID=51, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_MANA, _iName="Potion of Mana", _ix=21, _iy=11),
        data_pb2.ItemData(ID=52, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_BOOK, _iSpell=SpellID.HEALING, _iName="Book of Healing", _ix=21, _iy=9),
    ])
    f_sp.groundItemID.extend([50, 51, 52])
    mem_sp = mapper.update(f_sp)
    c_loot_sp = km.maybe_pickup_loot(f_sp, mapper, mem_sp, cfg)
    assert c_loot_sp is not None and c_loot_sp.WhichOneof("command") == "getItem" and c_loot_sp.getItem.ID == 52
    # Read Book of Healing out of combat
    f_sp.playerData[0].InvList[0] = 52
    c_read = rm_sp.maybe_maintain_equipment(f_sp, cfg, in_combat=False)
    assert c_read is not None and c_read.WhichOneof("command") == "useItem" and c_read.useItem.ID == 52
    # Learned Healing spell self-casts when injured
    f_sp.playerData[0].InvList[0] = -1
    f_sp.playerData[0]._pMemSpells = 1 << (SpellID.HEALING - 1)
    f_sp.playerData[0]._pRSpell = SpellID.HEALING
    f_sp.playerData[0]._pRsplType = SpellType.SPELL
    c_heal = rm_sp.maybe_maintain_equipment(f_sp, cfg, in_combat=False)
    assert c_heal is not None and c_heal.WhichOneof("command") == "castXY"

    # 10. Burst-aware belt-first potion drinking: drinks from belt at 45% HP when 3 monsters are nearby
    rm_pot = EpsilonResourceManager()
    f_pot = _make_bot_frame(currlevel=2, px=20, py=10, hp=45, max_hp=100, hero_class=HeroClass.WARRIOR)
    f_pot.itemData.extend([
        data_pb2.ItemData(ID=60, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_HEAL),
        data_pb2.ItemData(ID=61, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_HEAL),
    ])
    f_pot.playerData[0].InvList[0] = 60
    f_pot.playerData[0].SpdList[2] = 61
    f_pot.monsterData.add(index=1, name="Skeleton", x=21, y=10)
    f_pot.monsterData.add(index=2, name="Skeleton", x=20, y=11)
    f_pot.monsterData.add(index=3, name="Skeleton", x=19, y=10)
    c_pot = rm_pot.maybe_drink_potion(f_pot, cfg)
    assert c_pot is not None and c_pot.WhichOneof("command") == "useBeltItem" and c_pot.useBeltItem.slot == 2

    # 11. Unreachable closed door behind solid wall is skipped by find_exploration_frontier
    m_unreach = FogOfWarMapper()
    f_unr = _make_bot_frame(currlevel=2, px=10, py=10)
    for x in range(8, 16):
        for y in range(8, 13):
            solid = x == 12 or (x == 14 and y == 10)
            f_unr.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_unr.objectData.add(index=90, type=ObjectId.OBJ_L1LDOOR, x=14, y=10, solid=True, doorState=0)
    mem_unr = m_unreach.update(f_unr)
    # Mark all west tiles seen so no frontier remains there
    for x in range(7, 13):
        for y in range(7, 14):
            mem_unr.seen.add((x, y))
    mem_unr.frontier_candidates = {p for p in mem_unr.frontier_candidates if p[0] > 12}
    ft_tile, ft_door = m_unreach.find_exploration_frontier(mem_unr, 10, 10, set())
    assert ft_tile is None and ft_door is None


def test_warrior_shield_repair_guard_blind_equip_belt_scroll_and_escape_fixes() -> None:
    from dait.constants import PlayerMode

    cfg_dx = BotConfig.for_devilutionx()
    rm = EpsilonResourceManager()

    # 1. SkillRepair does NOT fire on 5/6 or 4/5 Buckler (prevents max_dur self-destruction)
    f_dur = _make_bot_frame(currlevel=2, px=20, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    f_dur.playerData[0]._pAblSpells = 1 << (SpellID.ITEM_REPAIR - 1)
    f_dur.itemData.append(data_pb2.ItemData(ID=1, _itype=ItemType.SWORD, _iDurability=20, _iMaxDur=24, _iIdentified=True))
    f_dur.itemData.append(data_pb2.ItemData(ID=2, _itype=ItemType.SHIELD, _iName="Buckler", _iDurability=5, _iMaxDur=6, _iAC=3, _iIdentified=True))
    f_dur.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f_dur.playerData[0].InvBody[EquipSlot.RIGHTHAND] = 2
    assert rm.maybe_maintain_equipment(f_dur, cfg_dx, in_combat=False) is None
    f_dur.itemData[1]._iDurability = 4
    f_dur.itemData[1]._iMaxDur = 5
    assert rm.maybe_maintain_equipment(f_dur, cfg_dx, in_combat=False) is None

    # SkillRepair does NOT fire at <32% HP in combat for non-weapon slots
    f_low = _make_bot_frame(currlevel=2, px=20, py=10, hp=20, max_hp=74, hero_class=HeroClass.WARRIOR)
    f_low.playerData[0]._pAblSpells = 1 << (SpellID.ITEM_REPAIR - 1)
    f_low.itemData.append(data_pb2.ItemData(ID=1, _itype=ItemType.SWORD, _iDurability=20, _iMaxDur=24, _iIdentified=True))
    f_low.itemData.append(data_pb2.ItemData(ID=2, _itype=ItemType.SHIELD, _iName="Buckler", _iDurability=2, _iMaxDur=16, _iAC=3, _iIdentified=True))
    f_low.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f_low.playerData[0].InvBody[EquipSlot.RIGHTHAND] = 2
    assert rm.maybe_maintain_equipment(f_low, cfg_dx, in_combat=True) is None

    # 2. avoid_blind_cursed_equip=True refuses unidentified Magic Buckler even when slot is empty
    f_unid = _make_bot_frame(currlevel=2, px=20, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    f_unid.playerData[0].InvGrid[:] = [-1] * 40
    f_unid.itemData.append(data_pb2.ItemData(ID=1, _itype=ItemType.SWORD, _iDurability=20, _iMaxDur=24, _iIdentified=True))
    f_unid.itemData.append(data_pb2.ItemData(ID=99, _itype=ItemType.SHIELD, _iName="Buckler", _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iAC=3, _iDurability=16, _iMaxDur=16))
    f_unid.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f_unid.playerData[0].InvList[0] = 99
    assert rm.maybe_maintain_equipment(f_unid, cfg_dx, in_combat=False) is None

    # 3. Belt Scroll of Healing and Scroll of Identify emit setSpell(..., SCROLL) + castXY (not useBeltItem)
    rm_sc = EpsilonResourceManager()
    f_sc = _make_bot_frame(currlevel=2, px=20, py=10, hp=15, max_hp=74, hero_class=HeroClass.WARRIOR)
    f_sc.itemData.append(data_pb2.ItemData(ID=10, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_SCROLL, _iSpell=SpellID.HEALING, _iName="Scroll of Healing"))
    f_sc.playerData[0].SpdList[0] = 10
    c_sc1 = rm_sc.maybe_drink_potion(f_sc, cfg_dx)
    assert c_sc1 is not None and c_sc1.WhichOneof("command") == "setSpell"
    assert c_sc1.setSpell.spellID == SpellID.HEALING and c_sc1.setSpell.spellType == SpellType.SCROLL
    assert rm_sc._pot_cooldown == 0
    f_sc.playerData[0]._pRSpell = SpellID.HEALING
    f_sc.playerData[0]._pRsplType = SpellType.SCROLL
    c_sc2 = rm_sc.maybe_drink_potion(f_sc, cfg_dx)
    assert c_sc2 is not None and c_sc2.WhichOneof("command") == "castXY"

    rm_id = EpsilonResourceManager()
    f_bid = _make_bot_frame(currlevel=2, px=20, py=10, hero_class=HeroClass.WARRIOR)
    f_bid.itemData.extend([
        data_pb2.ItemData(ID=1, _itype=ItemType.SWORD, _iDurability=20, _iMaxDur=24, _iMinDam=8, _iMaxDam=14, _iIdentified=True),
        data_pb2.ItemData(ID=11, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_SCROLL, _iSpell=SpellID.IDENTIFY, _iName="Scroll of Identify"),
        data_pb2.ItemData(ID=12, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_SCROLL, _iSpell=SpellID.IDENTIFY, _iName="Scroll of Identify"),
        data_pb2.ItemData(ID=13, _itype=ItemType.SWORD, _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iValue=1600),
    ])
    f_bid.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f_bid.playerData[0].SpdList[0] = 11
    f_bid.playerData[0].InvList[0] = 12
    f_bid.playerData[0].InvList[1] = 13
    c_id1 = rm_id.maybe_use_identify_scroll(f_bid, cfg_dx)
    assert c_id1 is not None and c_id1.WhichOneof("command") == "setSpell"
    assert c_id1.setSpell.spellID == SpellID.IDENTIFY and c_id1.setSpell.spellType == SpellType.SCROLL
    f_bid.playerData[0]._pRSpell = SpellID.IDENTIFY
    f_bid.playerData[0]._pRsplType = SpellType.SCROLL
    c_id2 = rm_id.maybe_use_identify_scroll(f_bid, cfg_dx)
    assert c_id2 is not None and c_id2.WhichOneof("command") == "castXY"

    # 4. Loot pursuit timeout ignores unpickupable item & macro-stall watchdog locks sticky descent
    bot = IronmanExampleBot(BotConfig.default())
    f_loop = _make_bot_frame(currlevel=1, px=10, py=10, hero_class=HeroClass.WARRIOR)
    for x in range(8, 16):
        for y in range(8, 13):
            f_loop.dPiece.add(x=x, y=y, solid=False, type=1)
    f_loop.playerData[0].InvGrid[:] = [-1] * 40
    f_loop.triggerData.add(lvl=2, x=14, y=10, type=TriggerType.WM_DIABNEXTLVL)
    f_loop.itemData.append(data_pb2.ItemData(ID=55, _itype=ItemType.LIGHT_ARMOR, _iName="Rags", _iMagical=ItemQuality.MAGIC, _ix=11, _iy=10))
    f_loop.groundItemID.append(55)
    for _ in range(130):
        bot.decide(f_loop)
    assert 55 in bot._ignored_ground_ids
    bot._macro_stall_ticks = 900
    cmds_desc = bot.decide(f_loop)
    assert bot._commit_descend_floor == (int(Difficulty.NORMAL), 1)
    assert cmds_desc and cmds_desc[0].WhichOneof("command") == "move"

    # 5. _find_surround_escape_step refuses diagonal squeezing past a solid wall corner
    mapper = FogOfWarMapper()
    combat = TacticalCombatController()
    f_esc = _make_bot_frame(currlevel=2, px=10, py=10, hero_class=HeroClass.WARRIOR)
    for x in range(8, 13):
        for y in range(8, 13):
            # Solid wall at (9, 10) blocks NW diagonal (9, 9) from (10, 10)
            solid = (x == 9 and y == 10) or (x == 10 and y == 9)
            f_esc.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_esc.monsterData.add(index=1, name="Skeleton", x=11, y=10)
    f_esc.monsterData.add(index=2, name="Skeleton", x=10, y=11)
    f_esc.monsterData.add(index=3, name="Skeleton", x=11, y=11)
    mem_esc = mapper.update(f_esc)
    mobs_esc = {(int(m.x), int(m.y)) for m in f_esc.monsterData}
    esc_step = combat._find_surround_escape_step(mapper, mem_esc, 10, 10, mobs_esc, current_adj=3)
    assert esc_step != (9, 9)


def test_warrior_firebolt_melee_stance_retreat_stall_breakout_and_leoric_focus() -> None:
    cfg_dx = BotConfig.for_devilutionx()

    # 1. Warrior with Firebolt learned stays melee (_has_ranged_option -> (False, False)) and swings sword
    mapper_fb = FogOfWarMapper()
    combat_fb = TacticalCombatController()
    f_fb = _make_bot_frame(currlevel=2, px=20, py=10, hp=60, max_hp=74, hero_class=HeroClass.WARRIOR)
    f_fb.playerData[0]._pMemSpells = 1 << (SpellID.FIREBOLT - 1)
    f_fb.itemData.append(
        data_pb2.ItemData(ID=1, _itype=ItemType.SWORD, _iDurability=20, _iMaxDur=24, _iMinDam=6, _iMaxDam=12, _iIdentified=True)
    )
    f_fb.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    for x in range(16, 25):
        for y in range(7, 14):
            f_fb.dPiece.add(x=x, y=y, solid=False, type=1)
    for idx, (mx, my) in enumerate(((21, 10), (21, 11), (20, 11)), start=1):
        f_fb.monsterData.add(index=idx, name="Fallen One", x=mx, y=my)
    mem_fb = mapper_fb.update(f_fb)
    assert combat_fb._has_ranged_option(f_fb, f_fb.playerData[0]) == (False, False)
    combat_fb._retreat_cooldown = 20
    combat_fb._escape_cooldown = 20
    cmd_fb = combat_fb.decide_combat(f_fb, mapper_fb, mem_fb, cfg_dx)
    assert cmd_fb is not None and cmd_fb.WhichOneof("command") == "attackMonster"

    # 2. Retreat-stall breakout clears committed choke retreat after 3 stagnant moves and swings melee
    mapper_st = FogOfWarMapper()
    combat_st = TacticalCombatController()

    def _build_choke_room(px: int, py: int) -> game_pb2.FrameUpdate:
        fr = _make_bot_frame(currlevel=2, px=px, py=py, hp=60, max_hp=74, hero_class=HeroClass.WARRIOR)
        for x in range(15, 26):
            for y in range(7, 14):
                solid = (
                    (x == 18 and y in (7, 8, 9, 11, 12, 13))
                    or (x == 15)
                    or (x == 25)
                    or (y == 7)
                    or (y == 13)
                )
                fr.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
        return fr

    # Visit doorway at (18, 10) first so mapper recognizes it as a visited doorway choke
    f_visit = _build_choke_room(18, 10)
    mapper_st.update(f_visit)
    f_trap = _build_choke_room(22, 10)
    f_trap.itemData.append(
        data_pb2.ItemData(ID=1, _itype=ItemType.SWORD, _iDurability=20, _iMaxDur=24, _iMinDam=6, _iMaxDam=12, _iIdentified=True)
    )
    f_trap.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f_trap.monsterData.add(index=1, name="Fallen One", x=23, y=10)
    f_trap.monsterData.add(index=2, name="Fallen One", x=23, y=11)
    mem_trap = mapper_st.update(f_trap)

    retreat_moves = []
    for _ in range(3):
        c_ret = combat_st.decide_combat(f_trap, mapper_st, mem_trap, cfg_dx)
        assert c_ret is not None and c_ret.WhichOneof("command") == "move"
        retreat_moves.append(c_ret)
    assert len(retreat_moves) == 3

    c_break = combat_st.decide_combat(f_trap, mapper_st, mem_trap, cfg_dx)
    assert c_break is not None and c_break.WhichOneof("command") == "attackMonster"
    assert combat_st._active_choke_goal is None
    assert combat_st._retreat_cooldown == 20
    assert combat_st._escape_cooldown == 20

    # 3. Adjacent melee priority focuses King Leoric over Skeleton even past melee_stalemate_swings
    mapper_leo = FogOfWarMapper()
    combat_leo = TacticalCombatController()
    f_leo = _make_bot_frame(currlevel=3, px=20, py=10, hp=70, max_hp=80, hero_class=HeroClass.WARRIOR)
    for x in range(17, 24):
        for y in range(7, 14):
            f_leo.dPiece.add(x=x, y=y, solid=False, type=1)
    f_leo.itemData.append(
        data_pb2.ItemData(ID=1, _itype=ItemType.MACE, _iDurability=20, _iMaxDur=24, _iMinDam=6, _iMaxDam=12, _iIdentified=True)
    )
    f_leo.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f_leo.monsterData.add(index=1, name="King Leoric", unique=True, x=21, y=10)
    f_leo.monsterData.add(index=2, name="Skeleton", x=20, y=11)
    mem_leo = mapper_leo.update(f_leo)
    combat_leo._retreat_cooldown = 20
    combat_leo._escape_cooldown = 20
    combat_leo._last_target_index = 1
    combat_leo._swings_on_target = cfg_dx.melee_stalemate_swings + 2
    cmd_leo = combat_leo.decide_combat(f_leo, mapper_leo, mem_leo, cfg_dx)
    assert cmd_leo is not None and cmd_leo.WhichOneof("command") == "attackMonster"
    assert cmd_leo.attackMonster.index == 1

    # 4. Non-summoner Unique (Rotskull) is deprioritized behind normal Skeleton to shed surround DPS
    mapper_rot = FogOfWarMapper()
    combat_rot = TacticalCombatController()
    f_rot = _make_bot_frame(currlevel=1, px=20, py=10, hp=60, max_hp=72, hero_class=HeroClass.WARRIOR)
    for x in range(17, 24):
        for y in range(7, 14):
            f_rot.dPiece.add(x=x, y=y, solid=False, type=1)
    f_rot.itemData.append(
        data_pb2.ItemData(ID=1, _itype=ItemType.SWORD, _iDurability=20, _iMaxDur=24, _iMinDam=2, _iMaxDam=6, _iIdentified=True)
    )
    f_rot.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f_rot.monsterData.add(index=60, name="Rotskull the Unclean (Skeleton)", unique=True, x=21, y=10)
    f_rot.monsterData.add(index=46, name="Skeleton", unique=False, x=20, y=11)
    mem_rot = mapper_rot.update(f_rot)
    combat_rot._retreat_cooldown = 20
    combat_rot._escape_cooldown = 20
    cmd_rot = combat_rot.decide_combat(f_rot, mapper_rot, mem_rot, cfg_dx)
    assert cmd_rot is not None and cmd_rot.WhichOneof("command") == "attackMonster"
    assert cmd_rot.attackMonster.index == 46


def test_rogue_weapon_scoring_no_short_bow_downgrade() -> None:
    """Rogue with Short Bow (2-5) must not swap to Magic Short Bow (1-4, +24% dam) whose integer damage is 1-4."""
    rm = EpsilonResourceManager()
    cfg = BotConfig()
    f = _make_bot_frame(currlevel=2, px=22, py=10, hp=55, max_hp=60, hero_class=HeroClass.ROGUE)
    f.itemData.append(
        data_pb2.ItemData(
            ID=1,
            _itype=ItemType.BOW,
            _iMinDam=2,
            _iMaxDam=5,
            _iDurability=30,
            _iMaxDur=30,
            _iIdentified=True,
        )
    )
    f.itemData.append(
        data_pb2.ItemData(
            ID=2,
            _itype=ItemType.BOW,
            _iMagical=ItemQuality.MAGIC,
            _iMinDam=1,
            _iMaxDam=4,
            _iPLDam=24,
            _iDurability=30,
            _iMaxDur=30,
            _iIdentified=True,
        )
    )
    f.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f.playerData[0].InvList[0] = 2
    f.playerData[0].InvGrid[0] = 3

    cmd = rm.maybe_maintain_equipment(f, cfg, in_combat=False)
    assert cmd is None


def test_rogue_holds_doorway_vs_leoric_with_skeletons_behind_and_casts_holy_bolt() -> None:
    """Bow Rogue holds a 1-tile doorway against Leoric+Skeletons behind him and casts Holy Bolt."""
    mapper = FogOfWarMapper()
    combat = TacticalCombatController()
    cfg = BotConfig.for_devilutionx()
    f = _make_bot_frame(currlevel=3, px=20, py=45, hp=55, max_hp=64, hero_class=HeroClass.ROGUE)
    p = f.playerData[0]
    p._pMemSpells = 1 << (SpellID.HOLY_BOLT - 1)
    p._pMana = display_to_raw_hp(40)
    p._pMaxMana = display_to_raw_hp(40)
    solid_tiles = {(19, 44), (19, 46), (20, 44), (20, 46), (21, 44), (21, 46)}
    for x in range(16, 25):
        for y in range(42, 49):
            is_s = (x, y) in solid_tiles
            f.dPiece.add(x=x, y=y, solid=is_s, type=10 if is_s else 1)
    f.itemData.append(
        data_pb2.ItemData(
            ID=1,
            _itype=ItemType.BOW,
            _iMinDam=2,
            _iMaxDam=5,
            _iDurability=30,
            _iMaxDur=30,
            _iIdentified=True,
        )
    )
    p.InvBody[EquipSlot.LEFTHAND] = 1
    f.monsterData.add(index=1, name="King Leoric", unique=True, x=21, y=45)
    f.monsterData.add(index=2, name="Skeleton Captain", x=22, y=45)

    mem = mapper.update(f)
    cmd1 = combat.decide_combat(f, mapper, mem, cfg)
    assert cmd1 is not None and cmd1.WhichOneof("command") == "setSpell"
    assert cmd1.setSpell.spellID == SpellID.HOLY_BOLT

    p._pRSpell = SpellID.HOLY_BOLT
    p._pRsplType = SpellType.SPELL
    cmd2 = combat.decide_combat(f, mapper, mem, cfg)
    assert cmd2 is not None and cmd2.WhichOneof("command") == "castMonster"
    assert cmd2.castMonster.index == 1


def test_rogue_kites_dist2_black_death_and_casts_healing_spell_in_stand() -> None:
    """Rogue kites dist-2 Black Death proactively and uses Healing spell in PM_STAND when safe."""
    from dait.constants import PlayerMode

    mapper = FogOfWarMapper()
    combat = TacticalCombatController()
    cfg = BotConfig.for_devilutionx()
    for px_step in (8, 9):
        f_vis = _make_bot_frame(currlevel=3, px=px_step, py=10, hp=60, max_hp=60, hero_class=HeroClass.ROGUE)
        for x in range(6, 15):
            for y in range(6, 15):
                f_vis.dPiece.add(x=x, y=y, solid=False, type=1)
        mapper.update(f_vis)

    f_bd = _make_bot_frame(currlevel=3, px=10, py=10, hp=60, max_hp=60, hero_class=HeroClass.ROGUE)
    for x in range(6, 15):
        for y in range(6, 15):
            f_bd.dPiece.add(x=x, y=y, solid=False, type=1)
    f_bd.itemData.append(
        data_pb2.ItemData(ID=1, _itype=ItemType.BOW, _iMinDam=2, _iMaxDam=5, _iDurability=30, _iMaxDur=30, _iIdentified=True)
    )
    f_bd.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f_bd.monsterData.add(index=5, name="Black Death", x=12, y=10)
    mem = mapper.update(f_bd)

    cmd_bd = combat.decide_combat(f_bd, mapper, mem, cfg)
    assert cmd_bd is not None and cmd_bd.WhichOneof("command") == "move"
    assert cmd_bd.move.targetX < 10

    rm = EpsilonResourceManager()
    f_heal = _make_bot_frame(currlevel=3, px=10, py=10, hp=25, max_hp=60, hero_class=HeroClass.ROGUE)
    p_h = f_heal.playerData[0]
    p_h._pmode = PlayerMode.PM_STAND
    p_h._pMemSpells = 1 << (SpellID.HEALING - 1)
    p_h._pMana = display_to_raw_hp(20)
    p_h._pMaxMana = display_to_raw_hp(30)
    f_heal.monsterData.add(index=6, name="Skeleton", x=12, y=10)

    cmd_set = rm.maybe_drink_potion(f_heal, cfg)
    assert cmd_set is not None and cmd_set.WhichOneof("command") == "setSpell"
    assert cmd_set.setSpell.spellID == SpellID.HEALING

    p_h._pRSpell = SpellID.HEALING
    p_h._pRsplType = SpellType.SPELL
    cmd_cast = rm.maybe_drink_potion(f_heal, cfg)
    assert cmd_cast is not None and cmd_cast.WhichOneof("command") == "castXY"


def test_rogue_commits_to_leoric_mid_fight_when_pots_drop() -> None:
    """Once engaged with King Leoric, Bow Rogue does not forfeit mid-fight when potions run low."""
    bot = IronmanExampleBot(BotConfig.for_devilutionx())
    f = _make_bot_frame(currlevel=3, px=20, py=45, hp=40, max_hp=64, hero_class=HeroClass.ROGUE)
    p = f.playerData[0]
    p._pLevel = 5
    p._pMana = display_to_raw_hp(4)
    p._pMaxMana = display_to_raw_hp(30)
    f.itemData.append(
        data_pb2.ItemData(ID=1, _itype=ItemType.BOW, _iMinDam=2, _iMaxDam=5, _iDurability=30, _iMaxDur=30, _iIdentified=True)
    )
    f.itemData.append(data_pb2.ItemData(ID=2, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_HEAL))
    p.InvBody[EquipSlot.LEFTHAND] = 1
    p.SpdList[0] = 2

    items_by_id = {it.ID: it for it in f.itemData}
    mem = bot.mapper.update(f)
    mem.down_stairs = (49, 48)
    bot._active_mem = mem
    assert bot._has_strength_for_leoric(f, p, items_by_id) is False

    bot._leoric_engage_ticks[(int(Difficulty.NORMAL), 3)] = 100
    assert bot._has_strength_for_leoric(f, p, items_by_id) is True


def test_rogue_breaks_adjacent_black_death_stunlock_after_failed_kite() -> None:
    """Rogue kites dist-3 Black Death and shoots adjacent BD if a kite move is hit-canceled on the same tile."""
    mapper = FogOfWarMapper()
    combat = TacticalCombatController()
    cfg = BotConfig.for_devilutionx()
    for px_step in (8, 9):
        f_vis = _make_bot_frame(currlevel=3, px=px_step, py=10, hp=60, max_hp=60, hero_class=HeroClass.ROGUE)
        for x in range(6, 16):
            for y in range(6, 15):
                f_vis.dPiece.add(x=x, y=y, solid=False, type=1)
        mapper.update(f_vis)

    f_d3 = _make_bot_frame(currlevel=3, px=10, py=10, hp=60, max_hp=60, hero_class=HeroClass.ROGUE)
    for x in range(6, 16):
        for y in range(6, 15):
            f_d3.dPiece.add(x=x, y=y, solid=False, type=1)
    f_d3.itemData.append(
        data_pb2.ItemData(ID=1, _itype=ItemType.BOW, _iMinDam=2, _iMaxDam=5, _iDurability=30, _iMaxDur=30, _iIdentified=True)
    )
    f_d3.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f_d3.monsterData.add(index=5, name="Black Death", x=13, y=10)
    mem = mapper.update(f_d3)

    cmd_d3 = combat.decide_combat(f_d3, mapper, mem, cfg)
    assert cmd_d3 is not None and cmd_d3.WhichOneof("command") == "move"
    assert cmd_d3.move.targetX < 10

    # Reset move-since-attack & put BD adjacent at (11,10): first attempt retreats; second same-tile shoots BD
    combat._moves_since_attack = 0
    f_d3.monsterData[0].x = 11
    cmd_adj1 = combat.decide_combat(f_d3, mapper, mem, cfg)
    assert cmd_adj1 is not None and cmd_adj1.WhichOneof("command") == "move"
    assert cmd_adj1.move.targetX < 10

    cmd_adj2 = combat.decide_combat(f_d3, mapper, mem, cfg)
    assert cmd_adj2 is not None and cmd_adj2.WhichOneof("command") == "attackMonster"
    assert cmd_adj2.attackMonster.index == 5


def test_rogue_drinks_mana_for_holy_bolt_vs_leoric() -> None:
    """Rogue with Holy Bolt refills mana vs Leoric when not starving Heal spell, and reserves mana pots for Heal otherwise."""
    rm = EpsilonResourceManager()
    cfg = BotConfig.for_devilutionx()
    f = _make_bot_frame(currlevel=3, px=10, py=10, hp=60, max_hp=60, hero_class=HeroClass.ROGUE)
    p = f.playerData[0]
    p._pMana = display_to_raw_hp(4)
    p._pMaxMana = display_to_raw_hp(40)
    p._pMemSpells = 1 << (SpellID.HOLY_BOLT - 1)
    f.itemData.append(
        data_pb2.ItemData(ID=1, _itype=ItemType.BOW, _iMinDam=2, _iMaxDam=5, _iDurability=30, _iMaxDur=30, _iIdentified=True)
    )
    f.itemData.append(data_pb2.ItemData(ID=2, _iMiscId=ItemMiscId.IMISC_MANA, _iName="Potion of Mana"))
    p.InvBody[EquipSlot.LEFTHAND] = 1
    p.SpdList[0] = 2
    f.monsterData.add(index=7, name="King Leoric", x=14, y=10, unique=True)

    cmd = rm.maybe_drink_potion(f, cfg)
    assert cmd is not None and cmd.WhichOneof("command") == "useBeltItem"
    assert cmd.useBeltItem.slot == 0

    # When Heal spell is also memorized and healing pots are low, reserve mana pots for Heal
    p._pMemSpells |= 1 << (SpellID.HEALING - 1)
    assert rm.maybe_drink_potion(f, cfg) is None


def test_rogue_avoids_black_death_adjacent_tiles_when_pathing() -> None:
    """Ranged Rogue routes around tiles adjacent to a visible Black Death when approaching another monster."""
    mapper = FogOfWarMapper()
    combat = TacticalCombatController()
    cfg = BotConfig.for_devilutionx()
    f = _make_bot_frame(currlevel=3, px=8, py=10, hp=60, max_hp=60, hero_class=HeroClass.ROGUE)
    walls = {(9, 10), (10, 9), (10, 11), (11, 10), (12, 10)}
    for x in range(6, 17):
        for y in range(7, 14):
            f.dPiece.add(
                x=x,
                y=y,
                solid=(x, y) in walls,
                type=2 if (x, y) in walls else 1,
            )
    f.itemData.append(
        data_pb2.ItemData(ID=1, _itype=ItemType.BOW, _iMinDam=2, _iMaxDam=5, _iDurability=30, _iMaxDur=30, _iIdentified=True)
    )
    f.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f.monsterData.add(index=5, name="Black Death", x=10, y=10)
    f.monsterData.add(index=6, name="Skeleton", x=14, y=10)
    mem = mapper.update(f)
    mem.stop_missile.update(walls)
    combat._moves_since_attack = 1  # bypass non-adj BD kite so pathing runs

    cmd = combat.decide_combat(f, mapper, mem, cfg)
    assert cmd is not None and cmd.WhichOneof("command") == "move"
    assert max(abs(cmd.move.targetX - 10), abs(cmd.move.targetY - 10)) > 1


def test_rogue_corner_ambush_holds_behind_wall_after_breaking_archer_los() -> None:
    """After stepping behind a wall to break LoS to archers, Bow Rogue holds briefly instead of walking back into volley."""
    mapper = FogOfWarMapper()
    combat = TacticalCombatController()
    cfg = BotConfig.for_devilutionx()
    # Wall at x=11 with doorway gap at (11,10); archers inside room at (14,9) and (14,11)
    walls = {(11, y) for y in range(7, 14) if y != 10}
    f = _make_bot_frame(currlevel=4, px=11, py=10, hp=55, max_hp=60, hero_class=HeroClass.ROGUE)
    for x in range(8, 17):
        for y in range(7, 14):
            f.dPiece.add(x=x, y=y, solid=(x, y) in walls, type=2 if (x, y) in walls else 1)
    f.itemData.append(
        data_pb2.ItemData(ID=1, _itype=ItemType.BOW, _iMinDam=2, _iMaxDam=5, _iDurability=30, _iMaxDur=30, _iIdentified=True)
    )
    f.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f.monsterData.add(index=5, name="Skeleton Archer", x=14, y=9)
    f.monsterData.add(index=6, name="Skeleton Archer", x=14, y=11)
    mem = mapper.update(f)
    mem.stop_missile.update(walls)
    mem.visited_tiles.add((10, 9))
    mem.visited_tiles.add((10, 10))

    cmd1 = combat.decide_combat(f, mapper, mem, cfg)
    assert cmd1 is not None and cmd1.WhichOneof("command") == "move"
    assert combat._corner_ambush_ticks > 0

    # On next tick at the tucked corner tile (10, 9) with 0 LoS to archers, Rogue holds instead of walking back to (11,10)
    f.playerData[0]._px = 10
    f.playerData[0]._py = 9
    cmd2 = combat.decide_combat(f, mapper, mem, cfg)
    assert cmd2 is None
    assert combat.holding_choke is True


def test_sorcerer_holds_choke_without_los_guards_melee_and_scales_vit() -> None:
    """Sorcerer holds doorway chokes without missile LoS, skips Fallen melee conservation when hurt, and adds early VIT after MAG 40."""
    from examples.ironman_bot.inventory import KnapsackManager

    # 1. Hold doorway choke when monster is nearby with no missile LoS yet
    mapper = FogOfWarMapper()
    combat = TacticalCombatController()
    cfg = BotConfig.for_devilutionx()
    f_choke = _make_bot_frame(currlevel=2, px=12, py=10, hp=45, max_hp=52, hero_class=HeroClass.SORCERER)
    walls = {(12, 9), (12, 11), (13, 9), (13, 11), (13, 12), (14, 10), (14, 11)}
    for x in range(10, 17):
        for y in range(8, 14):
            is_w = (x, y) in walls
            f_choke.dPiece.add(x=x, y=y, solid=is_w, stopMissile=is_w, type=10 if is_w else 1)
    f_choke.playerData[0]._pMemSpells = 1 << (SpellID.FIREBOLT - 1)
    f_choke.playerData[0]._pMana = display_to_raw_hp(40)
    f_choke.playerData[0]._pMaxMana = display_to_raw_hp(60)
    f_choke.monsterData.add(index=1, name="Skeleton", x=15, y=11)
    f_choke.monsterData.add(index=2, name="Skeleton", x=15, y=12)
    mem_choke = mapper.update(f_choke)
    cmd_choke = combat.decide_combat(f_choke, mapper, mem_choke, cfg)
    assert cmd_choke is None
    assert combat.holding_choke is True

    # 2. Hurt Sorcerer (70.8% HP < 0.72, low mana, 2 pots) casts Firebolt instead of meleeing an isolated Fallen One
    mapper2 = FogOfWarMapper()
    combat2 = TacticalCombatController()
    f_melee = _make_bot_frame(currlevel=1, px=10, py=10, hp=34, max_hp=48, hero_class=HeroClass.SORCERER)
    for x in range(8, 13):
        for y in range(8, 13):
            f_melee.dPiece.add(x=x, y=y, solid=False, type=1)
    for pid in (50, 51):
        f_melee.itemData.append(data_pb2.ItemData(ID=pid, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_HEAL))
    f_melee.playerData[0].SpdList[0] = 50
    f_melee.playerData[0].SpdList[1] = 51
    f_melee.playerData[0]._pMemSpells = 1 << (SpellID.FIREBOLT - 1)
    f_melee.playerData[0]._pMana = display_to_raw_hp(12)
    f_melee.playerData[0]._pMaxMana = display_to_raw_hp(60)
    f_melee.playerData[0]._pRSpell = SpellID.FIREBOLT
    f_melee.playerData[0]._pRsplType = SpellType.SPELL
    f_melee.monsterData.add(index=7, name="Fallen One", x=11, y=10)
    mem_melee = mapper2.update(f_melee)
    cmd_cast = combat2.decide_combat(f_melee, mapper2, mem_melee, cfg)
    assert cmd_cast is not None and cmd_cast.WhichOneof("command") == "castMonster"

    # 3. Early VIT scaling after MAG reaches 40 (avoids staying at 20 VIT / ~50 HP through clvl 6)
    km = KnapsackManager()
    f_stat = _make_bot_frame(currlevel=2, px=10, py=10, hp=50, max_hp=50, hero_class=HeroClass.SORCERER)
    f_stat.playerData[0]._pBaseMag = 40
    f_stat.playerData[0]._pBaseVit = 20
    f_stat.playerData[0]._pStatPts = 5
    from dait.constants import StatCommand

    cmd_stat = km.maybe_allocate_stat(f_stat)
    assert cmd_stat is not None and cmd_stat.WhichOneof("command") == "increaseStat"
    assert cmd_stat.increaseStat.stat == StatCommand.ADDVIT


def test_sorcerer_spell_range_firewall_exclusion_and_los_guard() -> None:
    """Sorcerer favors Firebolt at range>=4, excludes Fire Wall from direct-target pool, and skips blocked castMonster."""
    mapper = FogOfWarMapper()
    combat = TacticalCombatController()
    cfg = BotConfig.for_devilutionx()
    f = _make_bot_frame(currlevel=2, px=10, py=10, hp=50, max_hp=52, hero_class=HeroClass.SORCERER)
    p = f.playerData[0]
    p._pMemSpells = (1 << (SpellID.FIREBOLT - 1)) | (1 << (SpellID.FIREWALL - 1))
    p._pMana = display_to_raw_hp(60)
    p._pMaxMana = display_to_raw_hp(60)
    p._pRSpell = SpellID.FIREWALL
    p._pRsplType = SpellType.SPELL
    st = data_pb2.ItemData(
        ID=1,
        _itype=ItemType.STAFF,
        _iSpell=SpellID.CHARGED_BOLT,
        _iCharges=20,
        _iMaxCharges=30,
        _iDurability=25,
        _iMaxDur=25,
        _iIdentified=True,
    )
    p.InvBody[EquipSlot.LEFTHAND] = 1
    f.itemData.append(st)
    mob = f.monsterData.add(index=5, name="Skeleton", x=15, y=10)
    items_by_id = {1: st}

    # At distance 5, Firebolt (100% dmg) beats Charged Bolt (1 bolt) and Fire Wall is never picked directly
    far_sp = combat._ranged_spell_choice(p, items_by_id=items_by_id, target=mob, nearby_pack=3, target_dist=5)
    assert far_sp == (int(SpellID.FIREBOLT), int(SpellType.SPELL))

    # At distance 2, Charged Bolt staff (2 bolts, free mana) beats Firebolt
    mob.x = 12
    close_sp = combat._ranged_spell_choice(p, items_by_id=items_by_id, target=mob, nearby_pack=1, target_dist=2)
    assert close_sp == (int(SpellID.CHARGED_BOLT), int(SpellType.CHARGES))

    # With a solid pillar blocking LoS to target at dist 4, castMonster is NOT fired into the wall
    for x in range(8, 17):
        for y in range(8, 13):
            is_wall = (x == 12 and y == 10)
            f.dPiece.add(x=x, y=y, solid=is_wall, stopMissile=is_wall, type=2 if is_wall else 1)
    mob.x = 14
    mem = mapper.update(f)
    cmd_blocked = combat.decide_combat(f, mapper, mem, cfg)
    assert cmd_blocked is None or cmd_blocked.WhichOneof("command") != "castMonster"


def test_sorcerer_keeps_charged_staff_and_recharges_inventory_staff() -> None:
    """Sorcerer never drops a charged Holy Bolt staff for a Dagger, and recharges/keeps 0-charge staves out of combat."""
    rm = EpsilonResourceManager()
    cfg = BotConfig.for_devilutionx()
    f = _make_bot_frame(currlevel=2, px=10, py=10, hp=50, max_hp=52, hero_class=HeroClass.SORCERER)
    p = f.playerData[0]
    p._pAblSpells = 1 << (SpellID.STAFF_RECHARGE - 1)
    p._pMana = display_to_raw_hp(2)
    p._pMaxMana = display_to_raw_hp(60)
    p.InvGrid[:] = [-1] * 40
    holy_staff = data_pb2.ItemData(
        ID=10,
        _itype=ItemType.STAFF,
        _iName="Short Staff",
        _iSpell=SpellID.HOLY_BOLT,
        _iCharges=20,
        _iMaxCharges=28,
        _iDurability=25,
        _iMaxDur=25,
        _iIdentified=True,
    )
    dagger = data_pb2.ItemData(
        ID=11,
        _itype=ItemType.SWORD,
        _iName="Dagger",
        _iMinDam=1,
        _iMaxDam=4,
        _iDurability=16,
        _iMaxDur=16,
        _iIdentified=True,
    )
    f.itemData.extend([holy_staff, dagger])
    p.InvBody[EquipSlot.LEFTHAND] = 10
    p.InvList[0] = 11
    f.monsterData.add(index=3, name="Scavenger", x=12, y=10)
    # Non-undead target makes Holy Bolt staff score < 0, but Sorcerer must NOT swap to Dagger!
    assert rm.maybe_maintain_equipment(f, cfg, in_combat=True) is None

    # Out of combat holding a Mace with a known-safe 0-charge Charged Bolt staff in inventory -> swap it in to recharge
    rm2 = EpsilonResourceManager()
    f2 = _make_bot_frame(currlevel=2, px=10, py=10, hp=50, max_hp=52, hero_class=HeroClass.SORCERER)
    p2 = f2.playerData[0]
    p2._pAblSpells = 1 << (SpellID.STAFF_RECHARGE - 1)
    p2.InvGrid[:] = [20] + [-1] * 39
    mace = data_pb2.ItemData(
        ID=19,
        _itype=ItemType.MACE,
        _iName="Mace",
        _iMinDam=1,
        _iMaxDam=8,
        _iDurability=30,
        _iMaxDur=32,
        _iIdentified=True,
    )
    empty_cb = data_pb2.ItemData(
        ID=20,
        _itype=ItemType.STAFF,
        _iName="Short Staff",
        _iSpell=SpellID.CHARGED_BOLT,
        _iCharges=0,
        _iMaxCharges=28,
        _iDurability=24,
        _iMaxDur=24,
        _iIdentified=True,
        _iMagical=ItemQuality.MAGIC,
    )
    f2.itemData.extend([mace, empty_cb])
    p2.InvBody[EquipSlot.LEFTHAND] = 19
    p2.InvList[0] = 20
    cmd_rech = rm2.maybe_maintain_equipment(f2, cfg, in_combat=False)
    assert cmd_rech is not None and any(
        c.WhichOneof("command") == "putInCursor" and c.putInCursor.ID == 20
        for c in [cmd_rech, *rm2.pending_actions]
    )

    # Trimming excess weapons preserves a 0-charge rechargeable staff (ID=20)
    rm3 = EpsilonResourceManager()
    f3 = _make_bot_frame(currlevel=2, px=10, py=10, hp=50, max_hp=52, hero_class=HeroClass.SORCERER)
    p3 = f3.playerData[0]
    p3._pAblSpells = 1 << (SpellID.STAFF_RECHARGE - 1)
    p3.InvGrid[:] = [0] * 10 + [-1] * 30
    f3.itemData.extend([
        mace,
        empty_cb,
        data_pb2.ItemData(ID=21, _itype=ItemType.SWORD, _iName="Falchion", _iMinDam=4, _iMaxDam=8, _iDurability=20, _iMaxDur=20, _iIdentified=True),
        data_pb2.ItemData(ID=22, _itype=ItemType.MACE, _iName="Morning Star", _iMinDam=4, _iMaxDam=7, _iDurability=28, _iMaxDur=30, _iIdentified=True),
        data_pb2.ItemData(ID=23, _itype=ItemType.SWORD, _iName="Short Sword", _iMinDam=2, _iMaxDam=6, _iDurability=20, _iMaxDur=24, _iIdentified=True),
    ])
    p3.InvBody[EquipSlot.LEFTHAND] = 19
    p3.InvList[0] = 21
    p3.InvList[1] = 22
    p3.InvList[2] = 20
    p3.InvList[3] = 23
    rm3._repair_cast_cooldown = 5  # reach inv_weapons trimming directly instead of recharge swap
    cmd_trim = rm3.maybe_maintain_equipment(f3, cfg, in_combat=False)
    trim_seq = [cmd_trim, *rm3.pending_actions] if cmd_trim is not None else []
    assert 20 not in rm3.dropped_item_ids
    assert not any(c.WhichOneof("command") == "dropCursorItem" for c in trim_seq) or not any(
        c.WhichOneof("command") == "putInCursor" and c.putInCursor.ID == 20 for c in trim_seq
    )


def test_sorcerer_casts_healing_spell_when_out_of_potions_and_safe() -> None:
    """Sorcerer uses memorized Healing spell in combat sight when out of healing potions and no enemy is adjacent."""
    rm = EpsilonResourceManager()
    cfg = BotConfig.for_devilutionx()
    f = _make_bot_frame(currlevel=2, px=10, py=10, hp=20, max_hp=52, hero_class=HeroClass.SORCERER)
    p = f.playerData[0]
    p._pMemSpells = 1 << (SpellID.HEALING - 1)
    p._pMana = display_to_raw_hp(30)
    p._pMaxMana = display_to_raw_hp(60)
    f.monsterData.add(index=4, name="Skeleton", x=15, y=10)
    cmd = rm.maybe_drink_potion(f, cfg)
    assert cmd is not None and cmd.WhichOneof("command") == "setSpell"
    assert cmd.setSpell.spellID == SpellID.HEALING


def test_warrior_two_handed_livelock_fix_shield_penalty_and_repair_dur_health() -> None:
    """Warrior recognizes 2H swords/mauls (no Claymore<->Buckler livelock), values inventory shields, and keeps dur>3 weapons over Daggers."""
    from examples.ironman_bot.resources import is_two_handed_weapon

    assert is_two_handed_weapon(data_pb2.ItemData(ID=1, _itype=ItemType.SWORD, _iName="Claymore")) is True
    assert is_two_handed_weapon(data_pb2.ItemData(ID=2, _itype=ItemType.SWORD, _iName="Short Sword")) is False
    assert is_two_handed_weapon(data_pb2.ItemData(ID=3, _itype=ItemType.MACE, _iName="Maul")) is True
    assert is_two_handed_weapon(data_pb2.ItemData(ID=4, _itype=ItemType.MACE, _iName="Mace")) is False
    assert is_two_handed_weapon(data_pb2.ItemData(ID=5, _itype=ItemType.AXE, _iName="Small Axe")) is True

    # 1. Holding a Claymore (2H sword) with a Buckler in inventory must NOT try to equip the Buckler (which would unequip the Claymore)
    rm = EpsilonResourceManager()
    cfg = BotConfig.for_devilutionx()
    f = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    p = f.playerData[0]
    p._pAblSpells = 1 << (SpellID.ITEM_REPAIR - 1)
    p.InvGrid[:] = [0] * 10 + [-1] * 30
    claymore = data_pb2.ItemData(ID=10, _itype=ItemType.SWORD, _iName="Claymore", _iMinDam=1, _iMaxDam=12, _iDurability=36, _iMaxDur=36, _iIdentified=True)
    buckler = data_pb2.ItemData(ID=11, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=4, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    f.itemData.extend([claymore, buckler])
    p.InvBody[EquipSlot.LEFTHAND] = 10
    p.InvList[0] = 11
    assert rm.maybe_maintain_equipment(f, cfg, in_combat=False) is None

    # 2. Holding a 2H Small Axe with Short Sword + Buckler in inventory swaps back to Short Sword (inventory shield penalty)
    rm2 = EpsilonResourceManager()
    f2 = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    p2 = f2.playerData[0]
    p2._pAblSpells = 1 << (SpellID.ITEM_REPAIR - 1)
    p2.InvGrid[:] = [0] * 10 + [-1] * 30
    small_axe = data_pb2.ItemData(ID=20, _itype=ItemType.AXE, _iName="Small Axe", _iMinDam=2, _iMaxDam=10, _iDurability=24, _iMaxDur=24, _iIdentified=True)
    short_sword = data_pb2.ItemData(ID=21, _itype=ItemType.SWORD, _iName="Short Sword", _iMinDam=2, _iMaxDam=6, _iDurability=22, _iMaxDur=24, _iIdentified=True)
    f2.itemData.extend([small_axe, short_sword, buckler])
    p2.InvBody[EquipSlot.LEFTHAND] = 20
    p2.InvList[0] = 21
    p2.InvList[1] = 11
    cmd_sw = rm2.maybe_maintain_equipment(f2, cfg, in_combat=False)
    assert cmd_sw is not None and any(
        c.WhichOneof("command") == "putInCursor" and c.putInCursor.ID == 21
        for c in [cmd_sw, *rm2.pending_actions]
    )

    # 3. Repair-aware durability health: Warrior does NOT swap off Short Sword (6/23) onto Dagger (10/16)
    rm3 = EpsilonResourceManager()
    f3 = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    p3 = f3.playerData[0]
    p3._pAblSpells = 1 << (SpellID.ITEM_REPAIR - 1)
    p3.InvGrid[:] = [0] * 10 + [-1] * 30
    ss_low = data_pb2.ItemData(ID=30, _itype=ItemType.SWORD, _iName="Short Sword", _iMinDam=2, _iMaxDam=6, _iDurability=6, _iMaxDur=23, _iIdentified=True)
    dagger = data_pb2.ItemData(ID=31, _itype=ItemType.SWORD, _iName="Dagger", _iMinDam=1, _iMaxDam=4, _iDurability=10, _iMaxDur=16, _iIdentified=True)
    f3.itemData.extend([ss_low, dagger])
    p3.InvBody[EquipSlot.LEFTHAND] = 30
    p3.InvList[0] = 31
    assert rm3.maybe_maintain_equipment(f3, cfg, in_combat=False) is None

    # 4. Floor-stable out-of-combat upgrade scoring: Warrior on Cathedral L2 holding Club does NOT swap to Short Sword for a single distant Scavenger
    rm4 = EpsilonResourceManager()
    f4 = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    p4 = f4.playerData[0]
    p4._pAblSpells = 1 << (SpellID.ITEM_REPAIR - 1)
    p4.InvGrid[:] = [0] * 10 + [-1] * 30
    club = data_pb2.ItemData(ID=40, _itype=ItemType.MACE, _iName="Club", _iMinDam=1, _iMaxDam=6, _iDurability=20, _iMaxDur=20, _iIdentified=True)
    ss = data_pb2.ItemData(ID=41, _itype=ItemType.SWORD, _iName="Short Sword", _iMinDam=2, _iMaxDam=6, _iDurability=24, _iMaxDur=24, _iIdentified=True)
    f4.itemData.extend([club, ss])
    p4.InvBody[EquipSlot.LEFTHAND] = 40
    p4.InvList[0] = 41
    scav = f4.monsterData.add(index=5, name="Scavenger", x=15, y=10)
    # Use _weapon_score(use_target_mult=False) for regular out-of-combat upgrades -> ratio below 1.85x mismatch bar
    assert rm4.maybe_maintain_equipment(f4, cfg, in_combat=False, active_monsters=[scav]) is None


def test_warrior_cursed_stats_repair_thresholds_and_urgent_identify() -> None:
    """Warrior rejects cursed -STR weapons, repairs Bucklers earlier/in-combat at dur<=1, and IDs urgent 1H upgrades & empty-slot rings."""
    cfg = BotConfig.for_devilutionx()

    # 1. Cursed stat affix (_iPLStr < 0, e.g. Falchion of Weakness) is never equipped
    rm = EpsilonResourceManager()
    f_c = _make_bot_frame(currlevel=3, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    p_c = f_c.playerData[0]
    p_c.InvGrid[:] = [0] * 10 + [-1] * 30
    club = data_pb2.ItemData(ID=1, _itype=ItemType.MACE, _iName="Club", _iMinDam=1, _iMaxDam=6, _iDurability=20, _iMaxDur=20, _iIdentified=True)
    weak_falchion = data_pb2.ItemData(
        ID=2,
        _itype=ItemType.SWORD,
        _iName="Falchion of Weakness",
        _iMagical=ItemQuality.MAGIC,
        _iIdentified=True,
        _iMinDam=4,
        _iMaxDam=8,
        _iPLStr=-5,
        _iDurability=20,
        _iMaxDur=20,
    )
    f_c.itemData.extend([club, weak_falchion])
    p_c.InvBody[EquipSlot.LEFTHAND] = 1
    p_c.InvList[0] = 2
    assert rm.maybe_maintain_equipment(f_c, cfg, in_combat=False) is None

    # 2. Buckler at 5/10 gets proactive out-of-combat repair; at 1/10 gets critical in-combat repair even at low HP (<32%)
    rm_rep = EpsilonResourceManager()
    f_r = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    p_r = f_r.playerData[0]
    p_r._pAblSpells = 1 << (SpellID.ITEM_REPAIR - 1)
    buckler = data_pb2.ItemData(ID=10, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=3, _iDurability=5, _iMaxDur=10, _iIdentified=True)
    f_r.itemData.extend([club, buckler])
    p_r.InvBody[EquipSlot.LEFTHAND] = 1
    p_r.InvBody[EquipSlot.RIGHTHAND] = 10
    cmd_pro = rm_rep.maybe_maintain_equipment(f_r, cfg, in_combat=False)
    assert cmd_pro is not None and cmd_pro.WhichOneof("command") == "setSpell"
    assert cmd_pro.setSpell.spellID == SpellID.ITEM_REPAIR

    rm_rep2 = EpsilonResourceManager()
    f_r.itemData[1]._iDurability = 1
    p_r._pHitPoints = display_to_raw_hp(20)  # 27% < 32%
    cmd_crit = rm_rep2.maybe_maintain_equipment(f_r, cfg, in_combat=True)
    assert cmd_crit is not None and cmd_crit.WhichOneof("command") == "setSpell"
    assert cmd_crit.setSpell.spellID == SpellID.ITEM_REPAIR

    # 3. Last Identify scroll (count==1) is spent on a 1H War Hammer upgrade (not a 2H Broad Axe) and on a high-value Ring with empty slot
    rm_id = EpsilonResourceManager()
    f_id = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    p_id = f_id.playerData[0]
    p_id._pStrength = 40
    ss = data_pb2.ItemData(ID=20, _itype=ItemType.SWORD, _iName="Short Sword", _iMinDam=2, _iMaxDam=6, _iDurability=24, _iMaxDur=24, _iIdentified=True)
    scr = data_pb2.ItemData(ID=21, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_SCROLL, _iSpell=SpellID.IDENTIFY, _iName="Scroll of Identify")
    b_axe = data_pb2.ItemData(ID=22, _itype=ItemType.AXE, _iName="Broad Axe", _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iMinDam=8, _iMaxDam=16, _iValue=1400, _iMinStr=30)
    wh = data_pb2.ItemData(ID=23, _itype=ItemType.MACE, _iName="War Hammer", _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iMinDam=5, _iMaxDam=9, _iValue=1250, _iMinStr=35)
    f_id.itemData.extend([ss, scr, b_axe, wh])
    p_id.InvBody[EquipSlot.LEFTHAND] = 20
    p_id.InvList[0] = 21
    p_id.InvList[1] = 22
    p_id.InvList[2] = 23
    cmd_id = rm_id.maybe_use_identify_scroll(f_id, cfg)
    assert cmd_id is not None and cmd_id.WhichOneof("command") == "useItem"
    assert rm_id._active_identify_item_id == 23

    rm_id2 = EpsilonResourceManager()
    f_id2 = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    p_id2 = f_id2.playerData[0]
    m_star = data_pb2.ItemData(ID=30, _itype=ItemType.MACE, _iName="Morning Star", _iMinDam=4, _iMaxDam=10, _iDurability=30, _iMaxDur=30, _iIdentified=True)
    ring = data_pb2.ItemData(ID=31, _itype=ItemType.RING, _iName="Ring", _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iValue=1200)
    f_id2.itemData.extend([m_star, scr, ring])
    p_id2.InvBody[EquipSlot.LEFTHAND] = 30
    p_id2.InvList[0] = 21
    p_id2.InvList[1] = 31
    cmd_id2 = rm_id2.maybe_use_identify_scroll(f_id2, cfg)
    assert cmd_id2 is not None and cmd_id2.WhichOneof("command") == "useItem"
    assert rm_id2._active_identify_item_id == 31


def test_warrior_shield_breakage_and_repair_preservation() -> None:
    """Warrior defers proactive repair at max_dur<=8, loots backup shields, and spends last ID scroll on a shield when broken."""
    from examples.ironman_bot.inventory import KnapsackManager

    cfg = BotConfig.for_devilutionx()
    club = data_pb2.ItemData(ID=1, _itype=ItemType.MACE, _iName="Club", _iMinDam=1, _iMaxDam=6, _iDurability=20, _iMaxDur=20, _iIdentified=True)
    scr = data_pb2.ItemData(ID=2, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_SCROLL, _iSpell=SpellID.IDENTIFY, _iName="Scroll of Identify")

    # 1. Out-of-combat Buckler at 3/8 is NOT proactively repaired (waits until dur <= 2 to preserve max_dur)
    rm_rep = EpsilonResourceManager()
    f_r = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    p_r = f_r.playerData[0]
    p_r._pAblSpells = 1 << (SpellID.ITEM_REPAIR - 1)
    buckler_8 = data_pb2.ItemData(ID=10, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=3, _iDurability=3, _iMaxDur=8, _iIdentified=True)
    f_r.itemData.extend([club, buckler_8])
    p_r.InvBody[EquipSlot.LEFTHAND] = 1
    p_r.InvBody[EquipSlot.RIGHTHAND] = 10
    assert rm_rep.maybe_maintain_equipment(f_r, cfg, in_combat=False) is None

    # At 2/8 it does repair
    f_r.itemData[1]._iDurability = 2
    cmd_rep = rm_rep.maybe_maintain_equipment(f_r, cfg, in_combat=False)
    assert cmd_rep is not None and cmd_rep.WhichOneof("command") == "setSpell"
    assert cmd_rep.setSpell.spellID == SpellID.ITEM_REPAIR

    # 2. Warrior picks up a ground replacement shield when equipped Buckler has max_dur <= 8
    km = KnapsackManager()
    mapper = FogOfWarMapper()
    f_loot = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    for x in range(8, 13):
        for y in range(8, 13):
            f_loot.dPiece.add(x=x, y=y, solid=False, type=1)
    f_loot.playerData[0].InvGrid[:] = [-1] * 40
    ground_buckler = data_pb2.ItemData(ID=11, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=3, _iDurability=16, _iMaxDur=16, _ix=11, _iy=10)
    f_loot.itemData.extend([club, buckler_8, ground_buckler])
    f_loot.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f_loot.playerData[0].InvBody[EquipSlot.RIGHTHAND] = 10
    f_loot.groundItemID.append(11)
    mem_loot = mapper.update(f_loot)
    cmd_loot = km.maybe_pickup_loot(f_loot, mapper, mem_loot, cfg)
    assert cmd_loot is not None and cmd_loot.WhichOneof("command") == "getItem" and cmd_loot.getItem.ID == 11

    # 3. Last Identify scroll (count==1) is spent on an unID'd Small Shield when Buckler is broken/unrepairable (0/2)
    rm_id = EpsilonResourceManager()
    f_id = _make_bot_frame(currlevel=3, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    p_id = f_id.playerData[0]
    p_id._pStrength = 35
    broken_buckler = data_pb2.ItemData(ID=20, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=3, _iDurability=0, _iMaxDur=2, _iIdentified=True)
    small_shield = data_pb2.ItemData(
        ID=21, _itype=ItemType.SHIELD, _iName="Small Shield", _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iAC=8, _iDurability=24, _iMaxDur=24, _iMinStr=25, _iValue=440
    )
    f_id.itemData.extend([club, scr, broken_buckler, small_shield])
    p_id.InvBody[EquipSlot.LEFTHAND] = 1
    p_id.InvBody[EquipSlot.RIGHTHAND] = 20
    p_id.InvList[0] = 2
    p_id.InvList[1] = 21
    cmd_id = rm_id.maybe_use_identify_scroll(f_id, cfg)
    assert cmd_id is not None and cmd_id.WhichOneof("command") == "useItem"
    assert rm_id._active_identify_item_id == 21


def test_warrior_stuck_loop_fixes() -> None:
    """Verify fixes for s58 (unreadable book spam), s19 (doorway choke vs ranged), and s40/s30 (retreat ping-pong)."""
    cfg = BotConfig.for_devilutionx()

    # 1. Book of Holy Bolt that fails to disappear is blacklisted after 3 useItem attempts (s58)
    rm = EpsilonResourceManager()
    f_b = _make_bot_frame(currlevel=2, px=40, py=34, hp=73, max_hp=73, hero_class=HeroClass.WARRIOR)
    p_b = f_b.playerData[0]
    p_b._pMagic = 17
    book = data_pb2.ItemData(
        ID=114, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_BOOK, _iSpell=SpellID.HOLY_BOLT, _iName="Book of Holy Bolt", _iMinMag=15
    )
    f_b.itemData.append(book)
    p_b.InvList[0] = 114
    for _ in range(3):
        c_b = rm.maybe_maintain_equipment(f_b, cfg, in_combat=False)
        assert c_b is not None and c_b.WhichOneof("command") == "useItem" and c_b.useItem.ID == 114
    assert rm.maybe_maintain_equipment(f_b, cfg, in_combat=False) is None
    assert 114 in rm._unreadable_item_ids

    # 2. Melee Warrior does NOT freeze in doorway choke hold when all visible aggro mobs are ranged shooters with LoS (s19)
    mapper = FogOfWarMapper()
    combat = TacticalCombatController()
    f_ch = _make_bot_frame(currlevel=3, px=37, py=13, hp=54, max_hp=80, hero_class=HeroClass.WARRIOR)
    for x in range(34, 44):
        for y in range(10, 17):
            solid = x == 37 and y != 13
            f_ch.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_ch.itemData.append(
        data_pb2.ItemData(ID=1, _itype=ItemType.SWORD, _iDurability=20, _iMaxDur=24, _iMinDam=6, _iMaxDam=12, _iIdentified=True)
    )
    f_ch.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f_ch.monsterData.add(index=6, name="Corpse Bow", x=39, y=13)
    f_ch.monsterData.add(index=7, name="Corpse Bow", x=42, y=13)
    mem_ch = mapper.update(f_ch)
    cmd_ch = combat.decide_combat(f_ch, mapper, mem_ch, cfg)
    assert combat.holding_choke is False
    assert cmd_ch is not None and cmd_ch.WhichOneof("command") != "attackXY"

    # 3. Repeated retreats to the exact same choke tile without fighting suppress retreat on the 3rd attempt (s40/s30)
    mapper_r = FogOfWarMapper()
    combat_r = TacticalCombatController()
    f_r = _make_bot_frame(currlevel=1, px=61, py=37, hp=52, max_hp=72, hero_class=HeroClass.WARRIOR)
    for x in range(55, 67):
        for y in range(32, 46):
            solid = (x in (57, 58, 59) and y != 34) or x in (55, 66) or y in (32, 45)
            f_r.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_r.itemData.append(
        data_pb2.ItemData(ID=1, _itype=ItemType.MACE, _iDurability=20, _iMaxDur=24, _iMinDam=4, _iMaxDam=8, _iIdentified=True)
    )
    f_r.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f_r.monsterData.add(index=70, name="Skeleton", x=60, y=42)
    f_r.monsterData.add(index=71, name="Scavenger", x=64, y=42)
    f_r.monsterData.add(index=74, name="Scavenger", x=65, y=41)
    # Seed the choke doorway as visited
    f_vis = _make_bot_frame(currlevel=1, px=58, py=34, hp=52, max_hp=72, hero_class=HeroClass.WARRIOR)
    for x in range(55, 67):
        for y in range(32, 46):
            solid = (x in (57, 58, 59) and y != 34) or x in (55, 66) or y in (32, 45)
            f_vis.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    mapper_r.update(f_vis)
    mem_r = mapper_r.update(f_r)
    combat_r._retreat_dest_floor = (int(f_r.gnDifficulty), int(f_r.currlevel))
    combat_r._retreat_dest_counts[(58, 34)] = 2
    cmd_r = combat_r.decide_combat(f_r, mapper_r, mem_r, cfg)
    assert combat_r._retreat_cooldown == 40
    assert combat_r.is_retreating is False
    assert cmd_r is not None


def test_staff_of_identify_pickup_and_charges() -> None:
    """Warrior loots Staff of Identify with charges and casts IDENTIFY via CHARGES before spending scrolls."""
    from examples.ironman_bot.inventory import KnapsackManager

    cfg = BotConfig.for_devilutionx()
    km = KnapsackManager()
    mapper = FogOfWarMapper()
    f_loot = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    for x in range(8, 13):
        for y in range(8, 13):
            f_loot.dPiece.add(x=x, y=y, solid=False, type=1)
    f_loot.playerData[0].InvGrid[:] = [-1] * 40
    id_staff = data_pb2.ItemData(
        ID=50,
        _itype=ItemType.STAFF,
        _iName="Staff of Identify",
        _iSpell=SpellID.IDENTIFY,
        _iCharges=6,
        _iMaxCharges=6,
        _iDurability=20,
        _iMaxDur=20,
        _ix=11,
        _iy=10,
    )
    f_loot.itemData.append(id_staff)
    f_loot.groundItemID.append(50)
    mem = mapper.update(f_loot)
    c_loot = km.maybe_pickup_loot(f_loot, mapper, mem, cfg)
    assert c_loot is not None and c_loot.WhichOneof("command") == "getItem" and c_loot.getItem.ID == 50

    # Equipped Staff of Identify casts IDENTIFY via SpellType.CHARGES with 0 scrolls
    rm = EpsilonResourceManager()
    f_id = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    unid_ring = data_pb2.ItemData(ID=51, _itype=ItemType.RING, _iName="Ring", _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iValue=900)
    f_id.itemData.extend([id_staff, unid_ring])
    f_id.playerData[0].InvBody[EquipSlot.LEFTHAND] = 50
    f_id.playerData[0].InvList[0] = 51
    c_set = rm.maybe_use_identify_scroll(f_id, cfg)
    assert c_set is not None and c_set.WhichOneof("command") == "setSpell"
    assert c_set.setSpell.spellID == SpellID.IDENTIFY and c_set.setSpell.spellType == SpellType.CHARGES
    f_id.playerData[0]._pRSpell = SpellID.IDENTIFY
    f_id.playerData[0]._pRsplType = SpellType.CHARGES
    c_cast = rm.maybe_use_identify_scroll(f_id, cfg)
    assert c_cast is not None and c_cast.WhichOneof("command") == "castXY"


def test_bot_scores_fhr_and_weapon_speed() -> None:
    """Bot rewards weapon speed suffixes (Haste/Swiftness) and non-stacking FHR suffixes (Harmony/Stability/Balance)."""
    cfg = BotConfig.for_devilutionx()

    # 1. Short Sword of Haste beats plain Short Sword
    rm_w = EpsilonResourceManager()
    f_w = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    ss = data_pb2.ItemData(ID=1, _itype=ItemType.SWORD, _iName="Short Sword", _iMinDam=2, _iMaxDam=6, _iDurability=24, _iMaxDur=24, _iIdentified=True)
    ss_haste = data_pb2.ItemData(
        ID=2, _itype=ItemType.SWORD, _iName="Short Sword of Haste", _iIName="Short Sword of Haste", _iMagical=ItemQuality.MAGIC, _iMinDam=2, _iMaxDam=6, _iDurability=24, _iMaxDur=24, _iIdentified=True
    )
    f_w.itemData.extend([ss, ss_haste])
    f_w.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f_w.playerData[0].InvList[0] = 2
    cmd_w = rm_w.maybe_maintain_equipment(f_w, cfg, in_combat=False)
    assert cmd_w is not None and any(c.WhichOneof("command") == "putInCursor" and c.putInCursor.ID == 2 for c in rm_w.pending_actions)

    # 2. Leather Armor of Harmony beats plain Leather Armor when no FHR is worn
    rm_a = EpsilonResourceManager()
    f_a = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    arm_plain = data_pb2.ItemData(ID=10, _itype=ItemType.LIGHT_ARMOR, _iName="Leather Armor", _iAC=10, _iDurability=30, _iMaxDur=30, _iIdentified=True)
    arm_harm = data_pb2.ItemData(
        ID=11, _itype=ItemType.LIGHT_ARMOR, _iName="Leather Armor of Harmony", _iIName="Leather Armor of Harmony", _iMagical=ItemQuality.MAGIC, _iAC=10, _iDurability=30, _iMaxDur=30, _iIdentified=True
    )
    f_a.itemData.extend([arm_plain, arm_harm])
    f_a.playerData[0].InvBody[EquipSlot.BODY] = 10
    f_a.playerData[0].InvList[0] = 11
    cmd_a = rm_a.maybe_maintain_equipment(f_a, cfg, in_combat=False)
    assert cmd_a is not None and any(c.WhichOneof("command") == "putInCursor" and c.putInCursor.ID == 11 for c in rm_a.pending_actions)

    # When already wearing a Helm of Harmony, Leather Armor of Harmony does NOT get a duplicate FHR bonus
    rm_a2 = EpsilonResourceManager()
    helm_harm = data_pb2.ItemData(
        ID=12, _itype=ItemType.HELM, _iName="Cap of Harmony", _iIName="Cap of Harmony", _iMagical=ItemQuality.MAGIC, _iAC=2, _iDurability=15, _iMaxDur=15, _iIdentified=True
    )
    f_a.itemData.append(helm_harm)
    f_a.playerData[0].InvBody[EquipSlot.HEAD] = 12
    assert rm_a2.maybe_maintain_equipment(f_a, cfg, in_combat=False) is None
