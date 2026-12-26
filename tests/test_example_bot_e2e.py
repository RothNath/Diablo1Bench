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


def test_warrior_non_unique_weapon_swap_and_mixed_pack_guard() -> None:
    """Warrior pre-engage swaps Mace -> Short Sword against non-unique Scavenger, and skips mixed Skeleton+Scavenger packs."""
    cfg = BotConfig.for_devilutionx()
    mace = data_pb2.ItemData(ID=1, _itype=ItemType.MACE, _iName="Mace", _iMinDam=1, _iMaxDam=8, _iDurability=30, _iMaxDur=30, _iIdentified=True)
    sword = data_pb2.ItemData(ID=2, _itype=ItemType.SWORD, _iName="Short Sword", _iMinDam=2, _iMaxDam=6, _iDurability=24, _iMaxDur=24, _iIdentified=True)
    shield = data_pb2.ItemData(ID=3, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=3, _iDurability=16, _iMaxDur=16, _iIdentified=True)

    # 1. Pure Scavenger (Animal) pack at dist=3 -> swap Mace -> Short Sword
    rm = EpsilonResourceManager()
    f = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    f.playerData[0].InvGrid[:] = [0] * 10 + [-1] * 30
    f.itemData.extend([mace, sword, shield])
    f.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f.playerData[0].InvBody[EquipSlot.RIGHTHAND] = 3
    f.playerData[0].InvList[0] = 2
    f.monsterData.add(index=10, name="Scavenger", unique=False, x=13, y=10)
    items_by_id = {it.ID: it for it in f.itemData}
    mobs = list(f.monsterData)
    assert rm.has_warrior_type_mismatch(f, items_by_id, mobs) is True
    cmd = rm.maybe_maintain_equipment(f, cfg, in_combat=True, items_by_id=items_by_id, active_monsters=mobs)
    assert cmd is not None and any(c.WhichOneof("command") == "putInCursor" and c.putInCursor.ID == 2 for c in rm.pending_actions)

    # 2. Mixed pack (Scavenger + Skeleton within dist<=5) -> do NOT swap
    rm_mix = EpsilonResourceManager()
    f.monsterData.add(index=11, name="Skeleton", unique=False, x=14, y=10)
    mobs_mix = list(f.monsterData)
    assert rm_mix.has_warrior_type_mismatch(f, items_by_id, mobs_mix) is False
    assert rm_mix.maybe_maintain_equipment(f, cfg, in_combat=True, items_by_id=items_by_id, active_monsters=mobs_mix) is None


def test_warrior_shield_block_surround_and_corridor_pull() -> None:
    """Shielded Warrior holds ground vs 2 adjacent mobs if escape keeps adj>=1 in open space, and pulls deeper into open8<=2 corridors."""
    cfg = BotConfig.for_devilutionx()
    shield = data_pb2.ItemData(ID=3, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=3, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    sword = data_pb2.ItemData(ID=1, _itype=ItemType.SWORD, _iName="Short Sword", _iMinDam=2, _iMaxDam=6, _iDurability=24, _iMaxDur=24, _iIdentified=True)

    # 1. With shield + 2 adjacent mobs at healthy HP in open room where any step still leaves adj=1 in open space -> swing instead of dropping block
    mapper1 = FogOfWarMapper()
    combat1 = TacticalCombatController()
    f1 = _make_bot_frame(currlevel=2, px=20, py=10, hp=65, max_hp=74, hero_class=HeroClass.WARRIOR)
    for x in range(16, 25):
        for y in range(6, 15):
            f1.dPiece.add(x=x, y=y, solid=False, type=1)
    f1.itemData.extend([sword, shield])
    f1.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f1.playerData[0].InvBody[EquipSlot.RIGHTHAND] = 3
    f1.monsterData.add(index=1, name="Fallen One", x=21, y=10)
    f1.monsterData.add(index=2, name="Fallen One", x=20, y=11)
    mem1 = mapper1.update(f1)
    items1 = {it.ID: it for it in f1.itemData}
    cmd1 = combat1.decide_combat(f1, mapper1, mem1, cfg, items_by_id=items1)
    assert cmd1 is not None and cmd1.WhichOneof("command") == "attackMonster"

    # 2. Standing at open8=4 doorway mouth with adj=0 and 2 approaching mobs -> pulls deeper into open8<=2 corridor
    mapper2 = FogOfWarMapper()
    combat2 = TacticalCombatController()

    def _build_corridor(px: int, py: int) -> game_pb2.FrameUpdate:
        fr = _make_bot_frame(currlevel=2, px=px, py=py, hp=65, max_hp=74, hero_class=HeroClass.WARRIOR)
        for x in range(15, 25):
            for y in range(7, 14):
                # 1-tile corridor at y=10 from x=16..18 (open8=2 at (17,10)), opening at (19,10) (open8=4)
                solid = (
                    (x <= 18 and y in (8, 9, 11, 12))
                    or (x == 19 and y in (8, 12))
                    or (x == 15)
                    or (y == 7)
                    or (y == 13)
                )
                fr.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
        return fr

    mapper2.update(_build_corridor(17, 10))
    f2 = _build_corridor(19, 10)
    f2.itemData.extend([sword, shield])
    f2.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f2.playerData[0].InvBody[EquipSlot.RIGHTHAND] = 3
    f2.monsterData.add(index=1, name="Fallen One", x=22, y=10)
    f2.monsterData.add(index=2, name="Fallen One", x=22, y=11)
    mem2 = mapper2.update(f2)
    items2 = {it.ID: it for it in f2.itemData}
    cmd2 = combat2.decide_combat(f2, mapper2, mem2, cfg, items_by_id=items2)
    assert cmd2 is not None and cmd2.WhichOneof("command") == "move"
    assert cmd2.move.targetX < 19


def test_warrior_sanitized_class_and_tier_identify_gating() -> None:
    """Under Rule #8 sanitization (_iValue=-1, _iMaxDam=-1), Warrior skips off-class/low-tier bases and IDs strong upgrades."""
    cfg = BotConfig.for_devilutionx()
    ss = data_pb2.ItemData(ID=1, _itype=ItemType.SWORD, _iName="Short Sword", _iMinDam=2, _iMaxDam=6, _iDurability=24, _iMaxDur=24, _iIdentified=True)
    mstar_id = data_pb2.ItemData(ID=2, _itype=ItemType.MACE, _iName="Morning Star", _iMinDam=4, _iMaxDam=10, _iDurability=30, _iMaxDur=30, _iIdentified=True)
    buckler = data_pb2.ItemData(ID=3, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=3, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    cloak = data_pb2.ItemData(ID=4, _itype=ItemType.LIGHT_ARMOR, _iName="Cloak", _iAC=6, _iDurability=18, _iMaxDur=18, _iIdentified=True)
    scr1 = data_pb2.ItemData(ID=10, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_SCROLL, _iSpell=SpellID.IDENTIFY, _iName="Scroll of Identify")
    scr2 = data_pb2.ItemData(ID=11, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_SCROLL, _iSpell=SpellID.IDENTIFY, _iName="Scroll of Identify")
    scr3 = data_pb2.ItemData(ID=12, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_SCROLL, _iSpell=SpellID.IDENTIFY, _iName="Scroll of Identify")

    # 1. With 3 scrolls and only off-class/low-tier sanitized drops (Long Bow, Dagger, Club, Cap, Cape), Warrior saves all scrolls
    rm_skip = EpsilonResourceManager()
    f_skip = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    p_skip = f_skip.playerData[0]
    trash = [
        data_pb2.ItemData(ID=20, _itype=ItemType.BOW, _iName="Long Bow", _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iValue=-1, _iMaxDam=-1),
        data_pb2.ItemData(ID=21, _itype=ItemType.SWORD, _iName="Dagger", _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iValue=-1, _iMaxDam=-1),
        data_pb2.ItemData(ID=22, _itype=ItemType.MACE, _iName="Club", _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iValue=-1, _iMaxDam=-1),
        data_pb2.ItemData(ID=23, _itype=ItemType.HELM, _iName="Cap", _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iValue=-1, _iAC=-1),
        data_pb2.ItemData(ID=24, _itype=ItemType.LIGHT_ARMOR, _iName="Cape", _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iValue=-1, _iAC=-1),
    ]
    f_skip.itemData.extend([mstar_id, buckler, cloak, scr1, scr2, scr3, *trash])
    p_skip.InvBody[EquipSlot.LEFTHAND] = 2
    p_skip.InvBody[EquipSlot.RIGHTHAND] = 3
    p_skip.InvBody[EquipSlot.BODY] = 4
    for idx, iid in enumerate([10, 11, 12, 20, 21, 22, 23, 24]):
        p_skip.InvList[idx] = iid
    assert rm_skip.maybe_use_identify_scroll(f_skip, cfg) is None

    # 2. With 1 scroll and starter Short Sword, sanitized magic Morning Star triggers urgent Identify
    rm_ms = EpsilonResourceManager()
    f_ms = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    f_ms.playerData[0]._pStrength = 35
    unid_ms = data_pb2.ItemData(ID=30, _itype=ItemType.MACE, _iName="Morning Star", _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iValue=-1, _iMaxDam=-1)
    f_ms.itemData.extend([ss, buckler, scr1, unid_ms])
    f_ms.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f_ms.playerData[0].InvBody[EquipSlot.RIGHTHAND] = 3
    f_ms.playerData[0].InvList[0] = 10
    f_ms.playerData[0].InvList[1] = 30
    cmd_ms = rm_ms.maybe_use_identify_scroll(f_ms, cfg)
    assert cmd_ms is not None and cmd_ms.WhichOneof("command") == "useItem"
    assert rm_ms._active_identify_item_id == 30

    # 3. With 2 scrolls and strong weapon equipped, sanitized Hard Leather Armor, Small Shield, and Helm are all identified
    for item_id, itype, iname in (
        (40, ItemType.LIGHT_ARMOR, "Hard Leather Armor"),
        (41, ItemType.SHIELD, "Small Shield"),
        (42, ItemType.HELM, "Helm"),
    ):
        rm_g = EpsilonResourceManager()
        f_g = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
        unid_g = data_pb2.ItemData(ID=item_id, _itype=itype, _iName=iname, _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iValue=-1, _iAC=-1)
        f_g.itemData.extend([mstar_id, buckler, scr1, scr2, unid_g])
        f_g.playerData[0].InvBody[EquipSlot.LEFTHAND] = 2
        f_g.playerData[0].InvBody[EquipSlot.RIGHTHAND] = 3
        f_g.playerData[0].InvList[0] = 10
        f_g.playerData[0].InvList[1] = 11
        f_g.playerData[0].InvList[2] = item_id
        cmd_g = rm_g.maybe_use_identify_scroll(f_g, cfg)
        assert cmd_g is not None and cmd_g.WhichOneof("command") == "useItem"
        assert rm_g._active_identify_item_id == item_id


def test_warrior_blind_equip_raw_base_id_priority_and_curse_drop() -> None:
    """Blind-equips sanitized unID'd Hard Leather Armor & Morning Star, prioritizes equipped items for ID, and swaps off curses."""
    cfg = BotConfig.for_devilutionx()
    rm = EpsilonResourceManager()

    ss = data_pb2.ItemData(ID=1, _itype=ItemType.SWORD, _iName="Short Sword", _iMinDam=2, _iMaxDam=6, _iDurability=24, _iMaxDur=24, _iIdentified=True)
    cloak = data_pb2.ItemData(ID=2, _itype=ItemType.LIGHT_ARMOR, _iName="Cloak", _iAC=4, _iDurability=18, _iMaxDur=18, _iIdentified=True)
    buckler = data_pb2.ItemData(ID=3, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=3, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    unid_hla = data_pb2.ItemData(ID=20, _itype=ItemType.LIGHT_ARMOR, _iName="Hard Leather Armor", _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iValue=-1, _iAC=-1, _iDurability=-1, _iMaxDur=-1)
    unid_ms = data_pb2.ItemData(ID=21, _itype=ItemType.MACE, _iName="Morning Star", _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iValue=-1, _iMinDam=-1, _iMaxDam=-1, _iDurability=-1, _iMaxDur=-1)
    unid_ring = data_pb2.ItemData(ID=22, _itype=ItemType.RING, _iName="Ring", _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iValue=-1)
    scr1 = data_pb2.ItemData(ID=30, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_SCROLL, _iSpell=SpellID.IDENTIFY, _iName="Scroll of Identify")

    # 1. Blind-equips sanitized unID'd Hard Leather Armor over Cloak
    f1 = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    f1.playerData[0].InvGrid[:] = [0] * 10 + [-1] * 30
    f1.playerData[0]._pStrength = 35
    f1.itemData.extend([ss, cloak, buckler, unid_hla])
    f1.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f1.playerData[0].InvBody[EquipSlot.BODY] = 2
    f1.playerData[0].InvBody[EquipSlot.RIGHTHAND] = 3
    f1.playerData[0].InvList[0] = 20
    cmd1 = rm.maybe_maintain_equipment(f1, cfg, in_combat=False)
    assert cmd1 is not None and any(
        c.WhichOneof("command") == "putInCursor" and c.putInCursor.ID == 20
        for c in rm.pending_actions
    )

    # 2. Blind-equips sanitized unID'd Morning Star over Short Sword
    rm2 = EpsilonResourceManager()
    f2 = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    f2.playerData[0].InvGrid[:] = [0] * 10 + [-1] * 30
    f2.playerData[0]._pStrength = 35
    f2.itemData.extend([ss, cloak, buckler, unid_ms])
    f2.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f2.playerData[0].InvBody[EquipSlot.BODY] = 2
    f2.playerData[0].InvBody[EquipSlot.RIGHTHAND] = 3
    f2.playerData[0].InvList[0] = 21
    cmd2 = rm2.maybe_maintain_equipment(f2, cfg, in_combat=False)
    assert cmd2 is not None and any(
        c.WhichOneof("command") == "putInCursor" and c.putInCursor.ID == 21
        for c in rm2.pending_actions
    )

    # 3a. With 1 scroll, worn unID'd Hard Leather Armor + spare Cloak in inventory + empty-slot Ring, IDs the empty-slot Ring first
    rm3 = EpsilonResourceManager()
    f3 = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    f3.playerData[0]._pStrength = 35
    f3.itemData.extend([ss, cloak, buckler, unid_hla, unid_ring, scr1])
    f3.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f3.playerData[0].InvBody[EquipSlot.BODY] = 20
    f3.playerData[0].InvBody[EquipSlot.RIGHTHAND] = 3
    f3.playerData[0].InvList[0] = 2
    f3.playerData[0].InvList[1] = 22
    f3.playerData[0].InvList[2] = 30
    cmd3 = rm3.maybe_use_identify_scroll(f3, cfg)
    assert cmd3 is not None and cmd3.WhichOneof("command") == "useItem"
    assert rm3._active_identify_item_id == 22

    # 3b. With 2 scrolls, worn unID'd Hard Leather Armor + unequipped unID'd Small Shield, prioritizes equipped armor first
    rm3b = EpsilonResourceManager()
    scr2 = data_pb2.ItemData(ID=31, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_SCROLL, _iSpell=SpellID.IDENTIFY, _iName="Scroll of Identify")
    unid_sh = data_pb2.ItemData(ID=23, _itype=ItemType.SHIELD, _iName="Small Shield", _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iValue=-1, _iAC=-1)
    f3b = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    f3b.playerData[0]._pStrength = 35
    f3b.itemData.extend([ss, cloak, buckler, unid_hla, unid_sh, scr1, scr2])
    f3b.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f3b.playerData[0].InvBody[EquipSlot.BODY] = 20
    f3b.playerData[0].InvBody[EquipSlot.RIGHTHAND] = 3
    f3b.playerData[0].InvList[0] = 2
    f3b.playerData[0].InvList[1] = 23
    f3b.playerData[0].InvList[2] = 30
    f3b.playerData[0].InvList[3] = 31
    cmd3b = rm3b.maybe_use_identify_scroll(f3b, cfg)
    assert cmd3b is not None and cmd3b.WhichOneof("command") == "useItem"
    assert rm3b._active_identify_item_id == 20

    # 4. Once revealed cursed (-80% AC), immediately swaps back to Cloak even on cooldown
    cursed_hla = data_pb2.ItemData(ID=20, _itype=ItemType.LIGHT_ARMOR, _iName="Vulnerable Hard Leather Armor", _iMagical=ItemQuality.MAGIC, _iIdentified=True, _iAC=8, _iPLAC=-80, _iDurability=35, _iMaxDur=35)
    f4 = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    f4.playerData[0].InvGrid[:] = [0] * 10 + [-1] * 30
    f4.itemData.extend([ss, cloak, buckler, cursed_hla])
    f4.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f4.playerData[0].InvBody[EquipSlot.BODY] = 20
    f4.playerData[0].InvBody[EquipSlot.RIGHTHAND] = 3
    f4.playerData[0].InvList[0] = 2
    rm3._equip_cooldown_ticks = 99
    cmd4 = rm3.maybe_maintain_equipment(f4, cfg, in_combat=False)
    assert cmd4 is not None and any(
        c.WhichOneof("command") == "putInCursor" and c.putInCursor.ID == 2
        for c in rm3.pending_actions
    )


def test_door_peek_stepback_waits_out_latency_and_behind_doorway_funnel_holds() -> None:
    """_door_peek_stepback holds through 2-tick latency; behind-doorway funnel is recognized and held with stride=1."""
    from examples.ironman_bot.bot import IronmanExampleBot

    cfg = BotConfig.for_devilutionx()
    bot = IronmanExampleBot(config=cfg)

    def _door_frame(px: int, py: int, door_state: int) -> game_pb2.FrameUpdate:
        fr = _make_bot_frame(currlevel=1, px=px, py=py, hp=70, max_hp=70, hero_class=HeroClass.WARRIOR)
        for x in range(10, 17):
            for y in range(8, 13):
                # 1-tile thick wall at x=13 with open doorway at (13, 10)
                solid = (x == 13 and y != 10) or x == 10 or x == 16 or y == 8 or y == 12
                fr.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
        fr.objectData.add(index=50, type=ObjectId.OBJ_L1LDOOR, x=13, y=10, solid=(door_state == 0), doorState=door_state)
        return fr

    # Visit tile behind door (11,10) and step up to (12,10)
    bot.mapper.update(_door_frame(11, 10, 0))
    f_open = _door_frame(12, 10, 1)
    bot._door_peek_stepback = ((13, 10), 8, None)
    # First decision emits step-back move to (11, 10)
    cmds1 = bot.decide(f_open)
    assert cmds1 and cmds1[0].WhichOneof("command") == "move"
    assert (cmds1[0].move.targetX, cmds1[0].move.targetY) == (11, 10)
    # Second tick still at (12, 10) due to 2-tick latency -> returns [] instead of overwriting move
    cmds2 = bot.decide(f_open)
    assert cmds2 == []
    # Arriving at (11, 10) clears stepback
    bot.decide(_door_frame(11, 10, 1))
    assert bot._door_peek_stepback is None

    # Behind-doorway funnel recognition: (12, 10) is adjacent to gap (13, 10) with walls at (13,9) and (13,11)
    mapper = FogOfWarMapper()
    f_fun = _door_frame(12, 10, 1)
    f_fun.monsterData.add(index=1, name="Fallen One", x=14, y=10)
    f_fun.monsterData.add(index=2, name="Fallen One", x=15, y=10)
    mem_fun = mapper.update(f_fun)
    assert mapper.open_neighbor_count(mem_fun, 12, 10) >= 5  # room tile, NOT caught by is_doorway_choke
    assert mapper.is_behind_doorway_funnel(mem_fun, 12, 10, {(14, 10), (15, 10)}) is True
    # Combat holds behind the doorway instead of lunging into the room
    combat = TacticalCombatController()
    cmd_hold = combat.decide_combat(f_fun, mapper, mem_fun, cfg)
    assert cmd_hold is None or cmd_hold.WhichOneof("command") != "move"
    assert combat.holding_choke is True or (cmd_hold is not None and cmd_hold.WhichOneof("command") == "attackXY")

    # Melee approach stride drops to 1 when approaching >= 2 mobs in a room/corridor
    mapper3 = FogOfWarMapper()
    combat3 = TacticalCombatController()
    f_app = _make_bot_frame(currlevel=1, px=11, py=10, hp=70, max_hp=70, hero_class=HeroClass.WARRIOR)
    for x in range(10, 22):
        for y in range(7, 14):
            solid = x == 10 or x == 21 or y == 7 or y == 13
            f_app.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_app.monsterData.add(index=1, name="Skeleton", x=18, y=10)
    f_app.monsterData.add(index=2, name="Skeleton", x=19, y=10)
    mem3 = mapper3.update(f_app)
    cmd_app = combat3.decide_combat(f_app, mapper3, mem3, cfg)
    assert cmd_app is not None and cmd_app.WhichOneof("command") == "move"
    assert max(abs(cmd_app.move.targetX - 11), abs(cmd_app.move.targetY - 10)) == 1


def test_warrior_shaman_behind_funnel_pullback_and_avoid_early_down_stairs() -> None:
    """Breaks Shaman loops in behind-doorway funnels with retreat cooldown, and routes around down_stairs while exploring."""
    from dait.constants import TriggerType
    from examples.ironman_bot.bot import IronmanExampleBot

    cfg = BotConfig.for_devilutionx()

    # 1. Behind-doorway funnel (23, 12) facing doorway (22, 12) with wall at x=22, Shaman at (17, 12) (dist 6), Fallen One at (22, 12)
    mapper = FogOfWarMapper()
    combat = TacticalCombatController()
    f_sh = _make_bot_frame(currlevel=2, px=23, py=12, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    for x in range(16, 26):
        for y in range(10, 15):
            solid = (x == 22 and y != 12) or x == 16 or x == 25 or y == 10 or y == 14
            f_sh.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_sh.objectData.add(index=50, type=ObjectId.OBJ_L1LDOOR, x=22, y=12, solid=False, doorState=1)
    f_sh.monsterData.add(index=1, name="Fallen Shaman", x=17, y=12)
    f_sh.monsterData.add(index=2, name="Fallen One", x=22, y=12)
    mem_sh = mapper.update(f_sh)
    mem_sh.visited_tiles.update({(23, 12), (24, 12), (24, 11), (24, 13)})
    assert mapper.is_behind_doorway_funnel(mem_sh, 23, 12, {(17, 12), (22, 12)}) is True

    pull_cmd = None
    for _ in range(26):
        cmd = combat.decide_combat(f_sh, mapper, mem_sh, cfg)
        if cmd is not None and cmd.WhichOneof("command") == "move":
            pull_cmd = cmd
            break
    assert pull_cmd is not None and pull_cmd.move.targetX == 24
    assert combat._shaman_stall_retreat_ticks > 0

    # Next tick after stepping back to (24, 12): does NOT immediately pull back into the doorway at (23, 12)
    f_sh.playerData[0]._px = 24
    f_sh.playerData[0]._py = 12
    f_sh.monsterData[1].x = 23
    cmd_after = combat.decide_combat(f_sh, mapper, mem_sh, cfg)
    assert cmd_after is None or not (
        cmd_after.WhichOneof("command") == "move"
        and (cmd_after.move.targetX, cmd_after.move.targetY) == (23, 12)
    )

    # 1b. Corridor (19, 12) o8=2 with Fallen Shaman + 4 aggro mobs must NOT pull back into open room (18, 12) o8>=4
    mapper_c = FogOfWarMapper()
    combat_c = TacticalCombatController()
    f_sc = _make_bot_frame(currlevel=2, px=19, py=12, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    for x in range(15, 25):
        for y in range(9, 16):
            solid = (
                (x in (19, 20) and y != 12)
                or (x == 18 and y in (11, 13))
                or x == 15
                or x == 24
                or y == 9
                or y == 15
            )
            f_sc.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_sc.monsterData.add(index=1, name="Fallen Shaman", x=23, y=12)
    f_sc.monsterData.add(index=2, name="Fallen One", x=20, y=12)
    f_sc.monsterData.add(index=3, name="Skeleton", x=21, y=12)
    f_sc.monsterData.add(index=4, name="Skeleton", x=22, y=12)
    # Non-adjacent mob on the room side so (18, 12) is not a behind-doorway funnel
    f_sc.monsterData.add(index=5, name="Fallen One", x=16, y=10)
    mem_sc = mapper_c.update(f_sc)
    mem_sc.visited_tiles.update({(18, 12), (17, 11), (17, 12), (17, 13)})
    assert mapper_c.open_neighbor_count(mem_sc, 19, 12) <= 2
    assert mapper_c.open_neighbor_count(mem_sc, 18, 12) >= 4
    assert mapper_c.is_behind_doorway_funnel(mem_sc, 18, 12, {(23, 12), (20, 12), (21, 12), (22, 12), (16, 10)}) is False
    for _ in range(26):
        cmd_sc = combat_c.decide_combat(f_sc, mapper_c, mem_sc, cfg)
        assert not (
            cmd_sc is not None
            and cmd_sc.WhichOneof("command") == "move"
            and cmd_sc.move.targetX < 19
        )

    # 1c. Pure Fallen+Shaman (_non_res_aggro == 0) in corridor DOES step back after 24 ticks to break the loop
    combat_f = TacticalCombatController()
    f_sf = _make_bot_frame(currlevel=2, px=19, py=12, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    for x in range(15, 25):
        for y in range(9, 16):
            solid = (
                (x in (19, 20) and y != 12)
                or (x == 18 and y in (11, 13))
                or x == 15
                or x == 24
                or y == 9
                or y == 15
            )
            f_sf.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_sf.monsterData.add(index=1, name="Fallen Shaman", x=23, y=12)
    f_sf.monsterData.add(index=2, name="Fallen One", x=20, y=12)
    f_sf.monsterData.add(index=3, name="Fallen One", x=21, y=12)
    f_sf.monsterData.add(index=4, name="Fallen One", x=22, y=12)
    f_sf.monsterData.add(index=5, name="Fallen One", x=16, y=10)
    mapper_f = FogOfWarMapper()
    mem_sf = mapper_f.update(f_sf)
    mem_sf.visited_tiles.update({(18, 12), (17, 11), (17, 12), (17, 13)})
    pulled_f = None
    for _ in range(26):
        cmd_sf = combat_f.decide_combat(f_sf, mapper_f, mem_sf, cfg)
        if cmd_sf is not None and cmd_sf.WhichOneof("command") == "move":
            pulled_f = cmd_sf
            break
    assert pulled_f is not None and pulled_f.move.targetX < 19

    # 2. Avoid stepping onto or cutting across down_stairs (12, 64) at clvl 2 while exploring toward frontier (15, 67)
    bot = IronmanExampleBot(config=cfg)
    f_st = _make_bot_frame(currlevel=1, px=11, py=64, hp=70, max_hp=70, hero_class=HeroClass.WARRIOR)
    f_st.playerData[0]._pLevel = 2
    f_st.playerData[0]._pExperience = 3651
    for x in range(10, 17):
        for y in range(62, 69):
            solid = x == 10 or x == 16 or y == 62 or y == 68
            f_st.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_st.triggerData.add(type=TriggerType.WM_DIABNEXTLVL, x=12, y=64)
    mem_st = bot.mapper.update(f_st)
    mem_st.down_stairs = (12, 64)
    mem_st.frontier_candidates.clear()
    mem_st.frontier_candidates.add((15, 67))
    cmds_st = bot.decide(f_st)
    assert cmds_st and cmds_st[0].WhichOneof("command") == "move"
    tx, ty = cmds_st[0].move.targetX, cmds_st[0].move.targetY
    assert (tx, ty) != (12, 64)
    assert max(abs(tx - 11), abs(ty - 64)) == 1


def test_open_room_preswing_suppressed_and_watchdog_choke_protected() -> None:
    """Suppresses open-room dist-2 pre-swing vs multi-mob packs and keeps watchdog from kicking out of tight chokes."""
    from examples.ironman_bot.bot import IronmanExampleBot

    cfg = BotConfig.for_devilutionx()

    # 1. Open room (o8 == 8) with 2+ aggro monsters (one at dist 2) -> does NOT freeze on attackXY pre-swing
    mapper1 = FogOfWarMapper()
    combat1 = TacticalCombatController()
    f_open = _make_bot_frame(currlevel=1, px=15, py=15, hp=70, max_hp=70, hero_class=HeroClass.WARRIOR)
    for x in range(10, 21):
        for y in range(10, 21):
            solid = x == 10 or x == 20 or y == 10 or y == 20
            f_open.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_open.monsterData.add(index=1, name="Fallen One", x=17, y=15)
    f_open.monsterData.add(index=2, name="Skeleton", x=18, y=16)
    mem_open = mapper1.update(f_open)
    cmd_open = combat1.decide_combat(f_open, mapper1, mem_open, cfg)
    assert cmd_open is None or cmd_open.WhichOneof("command") != "attackXY"

    # 1b. Open room with isolated 1v1 (len(aggro_monsters) == 1) at dist 2 -> still fires pre-swing attackXY
    mapper1b = FogOfWarMapper()
    combat1b = TacticalCombatController()
    f_iso = _make_bot_frame(currlevel=1, px=15, py=15, hp=70, max_hp=70, hero_class=HeroClass.WARRIOR)
    for x in range(10, 21):
        for y in range(10, 21):
            solid = x == 10 or x == 20 or y == 10 or y == 20
            f_iso.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_iso.monsterData.add(index=1, name="Fallen One", x=17, y=15)
    mem_iso = mapper1b.update(f_iso)
    cmd_iso = combat1b.decide_combat(f_iso, mapper1b, mem_iso, cfg)
    assert cmd_iso is not None and cmd_iso.WhichOneof("command") == "attackXY"

    # 2. Watchdog at 179 ticks inside tight corridor (o8 <= 2) with monsters at dist 2 -> does NOT ignore mobs or kick out
    bot = IronmanExampleBot(config=cfg)
    f_cor = _make_bot_frame(currlevel=1, px=21, py=29, hp=70, max_hp=70, hero_class=HeroClass.WARRIOR)
    for x in range(18, 25):
        for y in range(27, 32):
            solid = (x in (20, 21, 22) and y in (28, 30)) or x == 18 or x == 24 or y == 27 or y == 31
            f_cor.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_cor.monsterData.add(index=30, name="Fallen One", x=19, y=29)
    f_cor.monsterData.add(index=31, name="Skeleton", x=19, y=28)
    bot._watchdog_anchor = (21, 29)
    bot._watchdog_ticks = 179
    bot._watchdog_xp = 0
    mem_cor = bot.mapper.update(f_cor)
    bot._watchdog_seen = len(mem_cor.seen)
    cmds_cor = bot.decide(f_cor)
    assert 30 not in bot.combat._ignored_monsters
    assert 31 not in bot.combat._ignored_monsters
    assert bot._kickout_frontier_ticks == 0
    assert not (cmds_cor and cmds_cor[0].WhichOneof("command") == "move" and cmds_cor[0].move.targetX > 21)


def test_warrior_butcher_leoric_gates_and_door_open_unignore() -> None:
    """Warrior gates Butcher/Leoric on shield/blunt weapon/AC/heals, unignores non-bosses on door open, and engages dist<=2 mobs."""
    from examples.ironman_bot.bot import IronmanExampleBot

    cfg = BotConfig.for_devilutionx()
    bot = IronmanExampleBot(config=cfg)

    def _make_pot(item_id: int) -> data_pb2.ItemData:
        return data_pb2.ItemData(ID=item_id, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_HEAL, _iName="Potion of Healing")

    club = data_pb2.ItemData(ID=1, _itype=ItemType.MACE, _iName="Club", _iMinDam=1, _iMaxDam=6, _iDurability=20, _iMaxDur=20, _iIdentified=True)
    falchion = data_pb2.ItemData(ID=2, _itype=ItemType.SWORD, _iName="Falchion", _iMinDam=4, _iMaxDam=8, _iDurability=20, _iMaxDur=20, _iIdentified=True)
    bsword = data_pb2.ItemData(ID=3, _itype=ItemType.SWORD, _iName="Broad Sword", _iMinDam=4, _iMaxDam=12, _iDurability=50, _iMaxDur=50, _iIdentified=True)
    mstar = data_pb2.ItemData(ID=4, _itype=ItemType.MACE, _iName="Morning Star", _iMinDam=1, _iMaxDam=10, _iDurability=40, _iMaxDur=40, _iIdentified=True)
    buckler = data_pb2.ItemData(ID=5, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=3, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    pots = [_make_pot(100 + i) for i in range(8)]

    # 1. Butcher gate: Club/Falchion + AC 24 fails; Broad Sword + Buckler + AC 28 + clvl 6 + 8 heals passes
    for w in (club, falchion):
        fb = _make_bot_frame(currlevel=2, px=10, py=10, hp=80, max_hp=80, hero_class=HeroClass.WARRIOR)
        pb = fb.playerData[0]
        pb._pLevel = 5
        pb._pArmorClass = 24
        fb.itemData.extend([w, buckler, *pots[:6]])
        pb.InvBody[EquipSlot.LEFTHAND] = w.ID
        pb.InvBody[EquipSlot.RIGHTHAND] = buckler.ID
        for idx, pt in enumerate(pots[:6]):
            pb.SpdList[idx] = pt.ID
        items_b = {it.ID: it for it in fb.itemData}
        assert bot._has_strength_for_butcher(fb, pb, items_b) is False
        assert bot.combat._is_butcher_ready(pb, items_b, has_bow=False, can_cast_ranged=False) is False

    fb_ok = _make_bot_frame(currlevel=2, px=10, py=10, hp=84, max_hp=84, hero_class=HeroClass.WARRIOR)
    pb_ok = fb_ok.playerData[0]
    pb_ok._pLevel = 6
    pb_ok._pArmorClass = 28
    fb_ok.itemData.extend([bsword, buckler, *pots])
    pb_ok.InvBody[EquipSlot.LEFTHAND] = bsword.ID
    pb_ok.InvBody[EquipSlot.RIGHTHAND] = buckler.ID
    for idx, pt in enumerate(pots):
        pb_ok.SpdList[idx] = pt.ID
    items_ok = {it.ID: it for it in fb_ok.itemData}
    assert bot._has_strength_for_butcher(fb_ok, pb_ok, items_ok) is True
    assert bot.combat._is_butcher_ready(pb_ok, items_ok, has_bow=False, can_cast_ranged=False) is True

    # 2. Leoric gate: Broad Sword (0.5x vs Undead) fails; Morning Star + AC 26 + clvl 6 + 7 heals passes
    fl_sw = _make_bot_frame(currlevel=3, px=10, py=10, hp=84, max_hp=84, hero_class=HeroClass.WARRIOR)
    pl_sw = fl_sw.playerData[0]
    pl_sw._pLevel = 6
    pl_sw._pArmorClass = 28
    fl_sw.itemData.extend([bsword, buckler, *pots[:7]])
    pl_sw.InvBody[EquipSlot.LEFTHAND] = bsword.ID
    pl_sw.InvBody[EquipSlot.RIGHTHAND] = buckler.ID
    for idx, pt in enumerate(pots[:7]):
        pl_sw.SpdList[idx] = pt.ID
    assert bot._has_strength_for_leoric(fl_sw, pl_sw, {it.ID: it for it in fl_sw.itemData}) is False

    fl_ms = _make_bot_frame(currlevel=3, px=10, py=10, hp=84, max_hp=84, hero_class=HeroClass.WARRIOR)
    pl_ms = fl_ms.playerData[0]
    pl_ms._pLevel = 6
    pl_ms._pArmorClass = 26
    fl_ms.itemData.extend([mstar, buckler, *pots[:7]])
    pl_ms.InvBody[EquipSlot.LEFTHAND] = mstar.ID
    pl_ms.InvBody[EquipSlot.RIGHTHAND] = buckler.ID
    for idx, pt in enumerate(pots[:7]):
        pl_ms.SpdList[idx] = pt.ID
    assert bot._has_strength_for_leoric(fl_ms, pl_ms, {it.ID: it for it in fl_ms.itemData}) is True

    # 3. _clear_non_boss_ignored_monsters clears non-bosses while keeping skipped Butcher ignored;
    #    decide_combat still engages an ignored non-boss at dist == 2
    bot2 = IronmanExampleBot(config=cfg)
    f_d = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    for x in range(8, 15):
        for y in range(8, 13):
            solid = (x == 11 and y != 10) or x == 8 or x == 14 or y == 8 or y == 12
            f_d.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_d.objectData.add(index=50, type=ObjectId.OBJ_L1LDOOR, x=11, y=10, solid=True, doorState=0)
    m_skel = f_d.monsterData.add(index=10, name="Skeleton", x=12, y=10)
    m_butcher = f_d.monsterData.add(index=99, name="The Butcher", unique=True, x=13, y=10)
    bot2.combat._ignored_monsters[10] = 100
    bot2.combat._ignored_monsters[99] = 100
    bot2._clear_non_boss_ignored_monsters([m_skel, m_butcher])
    assert 10 not in bot2.combat._ignored_monsters
    assert 99 in bot2.combat._ignored_monsters

    # Non-boss ignored mob at dist == 2 is still included in combat candidates
    combat_ig = TacticalCombatController()
    mapper_ig = FogOfWarMapper()
    f_ig = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    for x in range(8, 15):
        for y in range(8, 13):
            solid = x == 8 or x == 14 or y == 8 or y == 12
            f_ig.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_ig.monsterData.add(index=10, name="Skeleton", x=12, y=10)
    mem_ig = mapper_ig.update(f_ig)
    combat_ig._ignored_monsters[10] = 100
    cmd_ig = combat_ig.decide_combat(f_ig, mapper_ig, mem_ig, cfg)
    assert cmd_ig is not None


def test_warrior_v7_shield_over_2h_healing_and_identify() -> None:
    """Warrior keeps 1H+shield over 2H axe, casts Healing in safe 1v1 (never 2+ adj), and uses last ID scroll on L3+ upgrade."""
    cfg = BotConfig.for_devilutionx()

    # 1. Warrior with 1H Morning Star + unID Small Shield in inv does NOT swap to 2H Large Axe
    rm = EpsilonResourceManager()
    f_w = _make_bot_frame(currlevel=3, px=10, py=10, hp=85, max_hp=90, hero_class=HeroClass.WARRIOR)
    pw = f_w.playerData[0]
    pw._pStrength = 45
    pw._pDexterity = 30
    pw._pLevel = 6
    mstar = data_pb2.ItemData(ID=1, _itype=ItemType.MACE, _iName="Morning Star", _iMinDam=1, _iMaxDam=10, _iDurability=40, _iMaxDur=40, _iIdentified=True, _iMinStr=26)
    laxe = data_pb2.ItemData(ID=2, _itype=ItemType.AXE, _iName="Large Axe", _iMinDam=6, _iMaxDam=16, _iDurability=40, _iMaxDur=40, _iIdentified=True, _iMinStr=30)
    sshield = data_pb2.ItemData(ID=3, _itype=ItemType.SHIELD, _iName="Small Shield", _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iAC=-1, _iDurability=-1, _iMaxDur=-1, _iMinStr=25)
    f_w.itemData.extend([mstar, laxe, sshield])
    pw.InvBody[EquipSlot.LEFTHAND] = mstar.ID
    pw.InvList[0] = laxe.ID
    pw.InvList[1] = sshield.ID
    pw.InvGrid[0] = 1
    pw.InvGrid[1] = 2
    cmd_sw = rm.maybe_maintain_equipment(f_w, cfg)
    # Should NOT queue equipping the 2H Large Axe (may equip the shield instead, or do nothing)
    if cmd_sw is not None and cmd_sw.WhichOneof("command") == "putInCursor":
        assert cmd_sw.putInCursor.ID != laxe.ID

    # 2. Warrior with Healing learned casts Healing at hp_pct <= 0.62 in safe 1v1 even with 3+ pots,
    #    and refuses to drop shield block (PM_SPELL) when >= 2 mobs are adjacent with pots available.
    rm_h = EpsilonResourceManager()
    f_h1 = _make_bot_frame(currlevel=3, px=10, py=10, hp=55, max_hp=90, hero_class=HeroClass.WARRIOR)
    ph1 = f_h1.playerData[0]
    ph1._pMana = display_to_raw_hp(20)
    ph1._pMaxMana = display_to_raw_hp(20)
    ph1._pMemSpells = 1 << (SpellID.HEALING - 1)
    ph1._pRSpell = SpellID.HEALING
    ph1._pRsplType = SpellType.SPELL
    for i in range(4):
        f_h1.itemData.append(data_pb2.ItemData(ID=200 + i, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_HEAL, _iName="Potion of Healing"))
        ph1.SpdList[i] = 200 + i
    f_h1.monsterData.add(index=1, name="Skeleton", x=11, y=10)
    cmd_h1 = rm_h.maybe_drink_potion(f_h1, cfg)
    assert cmd_h1 is not None and cmd_h1.WhichOneof("command") == "castXY"

    rm_h2 = EpsilonResourceManager()
    f_h2 = _make_bot_frame(currlevel=3, px=10, py=10, hp=55, max_hp=90, hero_class=HeroClass.WARRIOR)
    ph2 = f_h2.playerData[0]
    ph2._pMana = display_to_raw_hp(20)
    ph2._pMaxMana = display_to_raw_hp(20)
    ph2._pMemSpells = 1 << (SpellID.HEALING - 1)
    ph2._pRSpell = SpellID.HEALING
    ph2._pRsplType = SpellType.SPELL
    for i in range(4):
        f_h2.itemData.append(data_pb2.ItemData(ID=210 + i, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_HEAL, _iName="Potion of Healing"))
        ph2.SpdList[i] = 210 + i
    f_h2.monsterData.add(index=1, name="Skeleton", x=11, y=10)
    f_h2.monsterData.add(index=2, name="Skeleton", x=10, y=11)
    cmd_h2 = rm_h2.maybe_drink_potion(f_h2, cfg)
    assert cmd_h2 is None or cmd_h2.WhichOneof("command") != "castXY"

    # 3. Warrior on L3+ with 1 Identify scroll uses it on non-low-tier unID Morning Star / Small Shield / Helm upgrade
    rm_id = EpsilonResourceManager()
    f_id = _make_bot_frame(currlevel=3, px=10, py=10, hp=80, max_hp=80, hero_class=HeroClass.WARRIOR)
    pid = f_id.playerData[0]
    pid._pStrength = 40
    pid._pDexterity = 30
    pid._pLevel = 6
    pid.InvBody[EquipSlot.LEFTHAND] = 10
    pid.InvBody[EquipSlot.RIGHTHAND] = 11
    pid.InvBody[EquipSlot.HEAD] = 12
    pid.InvList[0] = 13
    pid.InvList[1] = 14
    f_id.itemData.extend([
        data_pb2.ItemData(ID=10, _itype=ItemType.MACE, _iName="Morning Star", _iMagical=ItemQuality.NORMAL, _iIdentified=True, _iMinDam=1, _iMaxDam=10, _iDurability=35, _iMaxDur=40),
        data_pb2.ItemData(ID=11, _itype=ItemType.SHIELD, _iName="Buckler", _iMagical=ItemQuality.NORMAL, _iIdentified=True, _iAC=3, _iDurability=12, _iMaxDur=16),
        data_pb2.ItemData(ID=12, _itype=ItemType.HELM, _iName="Skull Cap", _iMagical=ItemQuality.NORMAL, _iIdentified=True, _iAC=4, _iDurability=15, _iMaxDur=20),
        data_pb2.ItemData(ID=13, _itype=ItemType.SHIELD, _iName="Small Shield", _iMagical=ItemQuality.MAGIC, _iIdentified=False, _iAC=-1, _iDurability=-1, _iMaxDur=-1, _iValue=-1, _iMinStr=25),
        data_pb2.ItemData(ID=14, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_SCROLL, _iSpell=SpellID.IDENTIFY, _iName="Scroll of Identify"),
    ])
    cmd_id = rm_id.maybe_use_identify_scroll(f_id, cfg)
    assert cmd_id is not None


def test_warrior_v7_shaman_corridor_guard_leoric_hold_and_corner_stride() -> None:
    """Shaman pullback stays in tight corridor against approaching Fallen; Leoric corridor hold prevents bolting into open; corner turn uses stride 1."""
    from examples.ironman_bot.bot import IronmanExampleBot

    cfg = BotConfig.for_devilutionx()

    # 1. Shaman stall pullback in o8=2 corridor does NOT step west into o8>=4 open tile toward approaching Fallen Ones
    combat = TacticalCombatController()
    mapper = FogOfWarMapper()
    f_sh = _make_bot_frame(currlevel=2, px=19, py=12, hp=50, max_hp=74, hero_class=HeroClass.WARRIOR)
    for x in range(15, 25):
        for y in range(9, 16):
            # Narrow E-W corridor at x=19,y=12 (walls at y=11,y=13 for x>=19); open room to the west (x<=18)
            solid = (x in (19, 20) and y != 12) or (x == 18 and y in (11, 13)) or y in (9, 15) or x in (15, 24)
            f_sh.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_sh.monsterData.add(index=1, name="Fallen One", x=20, y=12)
    f_sh.monsterData.add(index=2, name="Fallen Shaman", x=23, y=12)
    f_sh.monsterData.add(index=3, name="Fallen One", x=16, y=12)
    f_sh.monsterData.add(index=4, name="Fallen One", x=16, y=11)
    mem_sh = mapper.update(f_sh)
    combat._shaman_stall_pos = (19, 12)
    combat._shaman_stall_ticks = 25
    cmd_sh = combat.decide_combat(f_sh, mapper, mem_sh, cfg)
    assert cmd_sh is not None and cmd_sh.WhichOneof("command") == "attackMonster"

    # 2. Warrior holding o8=2 corridor with King Leoric at dist=2 does NOT bolt out into an open room toward down_stairs
    bot = IronmanExampleBot(config=cfg)
    f_leo = _make_bot_frame(currlevel=3, px=19, py=12, hp=70, max_hp=90, hero_class=HeroClass.WARRIOR)
    pl = f_leo.playerData[0]
    pl._pLevel = 5
    pl._pArmorClass = 22
    for x in range(15, 25):
        for y in range(9, 16):
            solid = (x in (19, 20) and y != 12) or (x == 18 and y in (11, 13)) or y in (9, 15) or x in (15, 24)
            f_leo.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_leo.monsterData.add(index=99, name="King Leoric", unique=True, x=21, y=12)
    f_leo.monsterData.add(index=5, name="Skeleton", x=20, y=12)
    f_leo.triggerData.add(lvl=4, x=16, y=12, type=TriggerType.WM_DIABNEXTLVL)
    cmds_leo = bot.decide(f_leo)
    # Must NOT step west into open tile (18,12) to bolt past corridor
    if cmds_leo and cmds_leo[0].WhichOneof("command") == "move":
        assert cmds_leo[0].move.targetX >= 19

    # 3. Retreat path turning a corner uses max_stride=1 (first step (39,27), NOT diagonal jump (41,25))
    combat_c = TacticalCombatController()
    mapper_c = FogOfWarMapper()
    f_cr = _make_bot_frame(currlevel=4, px=38, py=27, hp=70, max_hp=87, hero_class=HeroClass.WARRIOR)
    for x in range(34, 44):
        for y in range(23, 31):
            solid = (y <= 24) or (y == 25 and x <= 39) or (y == 26 and 35 <= x <= 39) or (x == 43 and y == 28)
            f_cr.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_cr.monsterData.add(index=10, name="Fallen One", x=35, y=27)
    f_cr.monsterData.add(index=11, name="Hidden", x=35, y=28)
    f_cr.monsterData.add(index=12, name="Flesh Clan Archer", x=34, y=29)
    mem_cr = mapper_c.update(f_cr)
    for tx in range(38, 43):
        for ty in range(25, 29):
            if (tx, ty) not in mem_cr.solid:
                mem_cr.visited_tiles.add((tx, ty))
    cmd_cr = combat_c.decide_combat(f_cr, mapper_c, mem_cr, cfg)
    if cmd_cr is not None and cmd_cr.WhichOneof("command") == "move":
        assert max(abs(cmd_cr.move.targetX - 38), abs(cmd_cr.move.targetY - 27)) == 1


def test_warrior_v8_archer_corridor_break_and_no_yoyo() -> None:
    """Warrior breaks LoS from corridor mouth to 0-LoS cover, never peels off adj Archer, and respects _archer_los_break_cd."""
    cfg = BotConfig.for_devilutionx()

    # 1. Straight corridor (29, 22) (open8=2) with 2 Archers south at (30, 25) and (29, 26) -> retreats north into 0-LoS cover
    #    (room opens north of y=19, corridor runs at x=29 for y=19..23, wall at y=23 except x=29)
    mapper = FogOfWarMapper()
    combat = TacticalCombatController()
    f_a = _make_bot_frame(currlevel=2, px=29, py=22, hp=60, max_hp=74, hero_class=HeroClass.WARRIOR)
    for x in range(25, 36):
        for y in range(17, 28):
            solid = (19 <= y <= 23 and x != 29) or y in (17, 27) or x in (25, 35)
            f_a.dPiece.add(x=x, y=y, solid=solid, stopMissile=solid, type=10 if solid else 1)
    f_a.monsterData.add(index=1, name="Skeleton Archer", x=30, y=25)
    f_a.monsterData.add(index=2, name="Skeleton Archer", x=29, y=26)
    mem_a = mapper.update(f_a)
    for tx in range(27, 32):
        for ty in range(18, 24):
            if (tx, ty) not in mem_a.solid:
                mem_a.visited_tiles.add((tx, ty))
    cmd_a = combat.decide_combat(f_a, mapper, mem_a, cfg)
    assert cmd_a is not None and cmd_a.WhichOneof("command") == "move"
    assert cmd_a.move.targetY < 22
    assert combat._corner_ambush_ticks > 0

    # 2. Adjacent Archer (dist == 1) with 2 more Archers visible: Warrior attacks the adjacent Archer, never peels off
    combat_adj = TacticalCombatController()
    mapper_adj = FogOfWarMapper()
    f_adj = _make_bot_frame(currlevel=4, px=20, py=20, hp=65, max_hp=85, hero_class=HeroClass.WARRIOR)
    for x in range(16, 26):
        for y in range(16, 26):
            solid = x in (16, 25) or y in (16, 25)
            f_adj.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_adj.monsterData.add(index=10, name="Flesh Clan Archer", x=21, y=20)
    f_adj.monsterData.add(index=11, name="Flesh Clan Archer", x=23, y=20)
    f_adj.monsterData.add(index=12, name="Flesh Clan Archer", x=23, y=21)
    mem_adj = mapper_adj.update(f_adj)
    for tx in range(17, 25):
        for ty in range(17, 25):
            mem_adj.visited_tiles.add((tx, ty))
    cmd_adj = combat_adj.decide_combat(f_adj, mapper_adj, mem_adj, cfg)
    assert cmd_adj is not None and cmd_adj.WhichOneof("command") == "attackMonster"
    assert cmd_adj.attackMonster.index == 10

    # 3. With _archer_los_break_cd > 0, Warrior does NOT bounce back into LoS-break; advances toward Archers
    combat_cd = TacticalCombatController()
    combat_cd._retreat_dest_floor = (int(f_a.gnDifficulty), int(f_a.currlevel))
    combat_cd._archer_los_break_cd = 20
    cmd_cd = combat_cd.decide_combat(f_a, mapper, mem_a, cfg)
    assert cmd_cd is not None
    if cmd_cd.WhichOneof("command") == "move":
        assert cmd_cd.move.targetY >= 22
    else:
        assert cmd_cd.WhichOneof("command") == "attackMonster"


def test_warrior_v8_no_heal_cast_adj3_and_holy_bolt_book_armor_upgrade() -> None:
    """Warrior never casts desperation Healing with adj>=3; Book of Holy Bolt does not lock Warrior in Robe of Magic."""
    cfg = BotConfig.for_devilutionx()

    # 1. adj == 3, 0 potions, mana == 22, hp == 30/91 -> must NOT cast Healing (drops shield block)
    rm = EpsilonResourceManager()
    f_s = _make_bot_frame(currlevel=4, px=10, py=10, hp=30, max_hp=91, hero_class=HeroClass.WARRIOR)
    ps = f_s.playerData[0]
    ps._pMana = display_to_raw_hp(22)
    ps._pMaxMana = display_to_raw_hp(22)
    ps._pMemSpells = 1 << (SpellID.HEALING - 1)
    ps._pRSpell = SpellID.HEALING
    ps._pRsplType = SpellType.SPELL
    f_s.monsterData.add(index=1, name="Skeleton", x=11, y=10)
    f_s.monsterData.add(index=2, name="Scavenger", x=10, y=11)
    f_s.monsterData.add(index=3, name="Fallen One", x=9, y=10)
    cmd_s = rm.maybe_drink_potion(f_s, cfg)
    assert cmd_s is None or cmd_s.WhichOneof("command") != "castXY"

    # 2. Warrior carrying Book of Holy Bolt equips Hard Leather Armor (AC 11) over Robe of Magic (AC 6, +5 MAG)
    rm_hb = EpsilonResourceManager()
    f_hb = _make_bot_frame(currlevel=4, px=10, py=10, hp=90, max_hp=100, hero_class=HeroClass.WARRIOR)
    phb = f_hb.playerData[0]
    phb._pStrength = 40
    phb._pMagic = 21
    robe = data_pb2.ItemData(ID=1, _itype=ItemType.LIGHT_ARMOR, _iName="Robe", _iIName="Robe of Magic", _iMagical=ItemQuality.MAGIC, _iIdentified=True, _iAC=6, _iPLMag=5, _iDurability=21, _iMaxDur=24)
    hla = data_pb2.ItemData(ID=2, _itype=ItemType.LIGHT_ARMOR, _iName="Hard Leather Armor", _iMagical=ItemQuality.NORMAL, _iIdentified=True, _iAC=11, _iDurability=40, _iMaxDur=40)
    b_hb = data_pb2.ItemData(ID=3, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_BOOK, _iSpell=SpellID.HOLY_BOLT, _iName="Book of Holy Bolt", _iMinMag=25)
    f_hb.itemData.extend([robe, hla, b_hb])
    phb.InvBody[EquipSlot.BODY] = robe.ID
    phb.InvList[0] = hla.ID
    phb.InvList[1] = b_hb.ID
    phb.InvGrid[0] = 1
    phb.InvGrid[1] = 2
    cmd_hb = rm_hb.maybe_maintain_equipment(f_hb, cfg)
    assert cmd_hb is not None
    # Verify queued cursor swap targets the Hard Leather Armor
    actions_hb = [cmd_hb, *rm_hb.pending_actions]
    assert any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == hla.ID for a in actions_hb)

    # 3. Warrior carrying an unlearned Book of Healing (with p._pMagic < min_mag) still keeps Robe of Magic
    rm_hl = EpsilonResourceManager()
    f_hl = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    phl = f_hl.playerData[0]
    phl._pStrength = 35
    phl._pMagic = 14
    phl._pMemSpells = 0
    b_hl = data_pb2.ItemData(ID=4, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_BOOK, _iSpell=SpellID.HEALING, _iName="Book of Healing", _iMinMag=17)
    f_hl.itemData.extend([robe, hla, b_hl])
    phl.InvBody[EquipSlot.BODY] = robe.ID
    phl.InvList[0] = hla.ID
    phl.InvList[1] = b_hl.ID
    phl.InvGrid[0] = 1
    phl.InvGrid[1] = 2
    cmd_hl = rm_hl.maybe_maintain_equipment(f_hl, cfg)
    if cmd_hl is not None:
        actions_hl = [cmd_hl, *rm_hl.pending_actions]
        assert not any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == hla.ID for a in actions_hl)


def test_warrior_v9_percentage_plac_open_pack_pull_and_book_filter() -> None:
    """Percentage _iPLAC fixes Fine Rags AC (7 vs 29); open-room adj=1 pulls to choke when reachable_nearby>=3; unreadable books skipped."""
    from examples.ironman_bot.inventory import KnapsackManager
    from examples.ironman_bot.resources import effective_item_ac

    cfg = BotConfig.for_devilutionx()

    # 1. effective_item_ac uses percentage math matching DevilutionX (Fine Rags ac=6, pl_ac=23 -> 7; Ring ac=0, pl_ac=15 -> 15)
    fine_rags = data_pb2.ItemData(
        ID=1,
        _itype=ItemType.LIGHT_ARMOR,
        _iName="Rags",
        _iIName="Fine Rags of Balance",
        _iMagical=ItemQuality.MAGIC,
        _iIdentified=True,
        _iAC=6,
        _iPLAC=23,
        _iDurability=5,
        _iMaxDur=5,
    )
    stud_unid = data_pb2.ItemData(
        ID=2,
        _itype=ItemType.LIGHT_ARMOR,
        _iName="Studded Leather Armor",
        _iMagical=ItemQuality.MAGIC,
        _iIdentified=False,
        _iAC=-1,
        _iDurability=-1,
        _iMaxDur=-1,
        _ix=11,
        _iy=10,
    )
    ring_ac = data_pb2.ItemData(
        ID=3,
        _itype=ItemType.RING,
        _iName="Ring",
        _iMagical=ItemQuality.MAGIC,
        _iIdentified=True,
        _iAC=0,
        _iPLAC=15,
    )
    assert effective_item_ac(fine_rags) == 7
    assert effective_item_ac(ring_ac) == 15

    # KnapsackManager picks up Studded Leather Armor over Fine Rags; EpsilonResourceManager equips it even unID'd
    km = KnapsackManager()
    mp = FogOfWarMapper()
    f_l = _make_bot_frame(currlevel=4, px=10, py=10, hp=80, max_hp=90, hero_class=HeroClass.WARRIOR)
    pl = f_l.playerData[0]
    pl._pStrength = 40
    pl.InvBody[EquipSlot.BODY] = fine_rags.ID
    f_l.itemData.extend([fine_rags, stud_unid])
    f_l.groundItemID.append(stud_unid.ID)
    for x in range(8, 14):
        for y in range(8, 14):
            f_l.dPiece.add(x=x, y=y, solid=False, type=1)
    mem_l = mp.update(f_l)
    loot_cmd = km.maybe_pickup_loot(f_l, mp, mem_l, cfg)
    assert loot_cmd is not None and loot_cmd.WhichOneof("command") == "getItem" and loot_cmd.getItem.ID == stud_unid.ID

    rm = EpsilonResourceManager()
    f_eq = _make_bot_frame(currlevel=4, px=10, py=10, hp=80, max_hp=90, hero_class=HeroClass.WARRIOR)
    peq = f_eq.playerData[0]
    peq._pStrength = 40
    peq.InvBody[EquipSlot.BODY] = fine_rags.ID
    peq.InvList[0] = stud_unid.ID
    peq.InvGrid[0] = 1
    f_eq.itemData.extend([fine_rags, stud_unid])
    eq_cmd = rm.maybe_maintain_equipment(f_eq, cfg)
    assert eq_cmd is not None
    eq_acts = [eq_cmd, *rm.pending_actions]
    assert any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == stud_unid.ID for a in eq_acts)

    # 2. Open-room adj=1 with 2 more mobs at dist 2 stands ground and attacks to keep shield block active
    combat = TacticalCombatController()
    mp_p = FogOfWarMapper()
    f_p = _make_bot_frame(currlevel=1, px=12, py=12, hp=65, max_hp=70, hero_class=HeroClass.WARRIOR)
    for x in range(8, 18):
        for y in range(8, 17):
            solid = (x == 15 and y != 12) or x in (8, 17) or y in (8, 16)
            f_p.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_p.monsterData.add(index=1, name="Skeleton", x=11, y=12)
    f_p.monsterData.add(index=2, name="Fallen One", x=10, y=11)
    f_p.monsterData.add(index=3, name="Scavenger", x=10, y=13)
    mem_p = mp_p.update(f_p)
    for tx in range(11, 17):
        for ty in range(10, 15):
            if (tx, ty) not in mem_p.solid:
                mem_p.visited_tiles.add((tx, ty))
    cmd_p = combat.decide_combat(f_p, mp_p, mem_p, cfg)
    assert cmd_p is not None and cmd_p.WhichOneof("command") == "attackMonster"
    assert cmd_p.attackMonster.index == 1

    # 3. Warrior skips unreadable Book of Fire Wall / Chain Lightning while still looting Book of Healing
    b_fw = data_pb2.ItemData(ID=10, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_BOOK, _iSpell=SpellID.FIREWALL, _iName="Book of Fire Wall", _ix=11, _iy=10)
    b_cl = data_pb2.ItemData(ID=11, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_BOOK, _iSpell=SpellID.CHAIN_LIGHTNING, _iName="Book of Chain Lightning", _ix=11, _iy=11)
    b_hl = data_pb2.ItemData(ID=12, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_BOOK, _iSpell=SpellID.HEALING, _iName="Book of Healing", _ix=12, _iy=10)
    f_b = _make_bot_frame(currlevel=2, px=10, py=10, hp=70, max_hp=74, hero_class=HeroClass.WARRIOR)
    for x in range(8, 14):
        for y in range(8, 14):
            f_b.dPiece.add(x=x, y=y, solid=False, type=1)
    f_b.itemData.extend([b_fw, b_cl, b_hl])
    f_b.groundItemID.extend([b_fw.ID, b_cl.ID, b_hl.ID])
    mem_b = mp.update(f_b)
    cmd_b = km.maybe_pickup_loot(f_b, mp, mem_b, cfg)
    assert cmd_b is not None and cmd_b.WhichOneof("command") == "move"
    assert (cmd_b.move.targetX, cmd_b.move.targetY) == (12, 10)

    # 4. Choke-hold pre-swing stops emitting attackXY after 3 swings (_preswing_streak == 3)
    c_ps = TacticalCombatController()
    mp_ps = FogOfWarMapper()
    f_ps = _make_bot_frame(currlevel=1, px=20, py=20, hp=55, max_hp=70, hero_class=HeroClass.WARRIOR)
    for x in range(17, 24):
        for y in range(17, 25):
            solid = (y in (19, 20) and x != 20) or x in (17, 23) or y in (17, 24)
            f_ps.dPiece.add(x=x, y=y, solid=solid, stopMissile=solid, type=10 if solid else 1)
    f_ps.monsterData.add(index=1, name="Skeleton", x=20, y=22)
    f_ps.monsterData.add(index=2, name="Zombie", x=19, y=23)
    mem_ps = mp_ps.update(f_ps)
    ps_attacks = 0
    for _ in range(5):
        cmd_ps = c_ps.decide_combat(f_ps, mp_ps, mem_ps, cfg)
        if cmd_ps is not None and cmd_ps.WhichOneof("command") == "attackXY":
            ps_attacks += 1
        elif cmd_ps is None:
            break
    assert ps_attacks == 3 and c_ps._preswing_streak == 3

    # 5. Corridor watchdog breaks the stall once _macro_stall_ticks >= 360 instead of deferring to 170
    from examples.ironman_bot.bot import IronmanExampleBot

    bot_wd = IronmanExampleBot(config=cfg)
    f_wd = _make_bot_frame(currlevel=1, px=21, py=29, hp=60, max_hp=70, hero_class=HeroClass.WARRIOR)
    for x in range(18, 25):
        for y in range(27, 32):
            solid = (x in (20, 21, 22) and y in (28, 30)) or x == 18 or x == 24 or y == 27 or y == 31
            f_wd.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    f_wd.monsterData.add(index=30, name="Skeleton", x=19, y=29)
    mem_wd = bot_wd.mapper.update(f_wd)
    bot_wd._watchdog_floor_key = (int(f_wd.gnDifficulty), int(f_wd.currlevel))
    bot_wd._watchdog_anchor = (21, 29)
    bot_wd._watchdog_ticks = 179
    bot_wd._watchdog_xp = 0
    bot_wd._watchdog_seen = len(mem_wd.seen)
    bot_wd._macro_xp = 0
    bot_wd._macro_seen = len(mem_wd.seen)
    bot_wd._macro_stall_ticks = 360
    bot_wd.decide(f_wd)
    assert bot_wd._watchdog_ticks < 170
    assert bot_wd._kickout_frontier_ticks > 0


def test_warrior_v10_exceptional_early_descent_and_weapon_swap_cooldown() -> None:
    """Early descent fires only under exceptional L3+ conditions; global weapon-swap cooldown stops 5-tick ping-pong."""
    from examples.ironman_bot.bot import IronmanExampleBot

    cfg = BotConfig.for_devilutionx()

    # 1. L2 with 20% HP, 0 heals, and unexplored frontier remaining must NOT descend early
    bot_l2 = IronmanExampleBot(config=cfg)
    f_l2 = _make_bot_frame(currlevel=2, px=10, py=10, hp=14, max_hp=70, hero_class=HeroClass.WARRIOR)
    pl2 = f_l2.playerData[0]
    pl2._pLevel = 5
    pl2.SpdList[:] = [-1] * 8
    pl2.InvList[:] = [-1] * 40
    pl2.InvGrid[:] = [-1] * 40
    for x in range(8, 22):
        for y in range(8, 16):
            f_l2.dPiece.add(x=x, y=y, solid=False, type=1)
    f_l2.triggerData.add(lvl=3, x=11, y=10, type=TriggerType.WM_DIABNEXTLVL)
    mem_l2 = bot_l2.mapper.update(f_l2)
    mem_l2.seen.update((x, y) for x in range(100, 140) for y in range(100, 120))  # >= 750 seen
    mem_l2.frontier_candidates.update([(20, 10), (20, 11), (20, 12), (20, 13)])
    bot_l2.decide(f_l2)
    assert bot_l2._commit_descend_floor is None
    assert bot_l2._last_goal != (11, 10)

    # 2. L3 with 20% HP, 0 heals, no heal spell/fountain, and <=2 frontier tiles left DOES descend early
    bot_l3 = IronmanExampleBot(config=cfg)
    f_l3 = _make_bot_frame(currlevel=3, px=10, py=10, hp=14, max_hp=70, hero_class=HeroClass.WARRIOR)
    pl3 = f_l3.playerData[0]
    pl3._pLevel = 6
    pl3.SpdList[:] = [-1] * 8
    pl3.InvList[:] = [-1] * 40
    pl3.InvGrid[:] = [-1] * 40
    for x in range(8, 16):
        for y in range(8, 14):
            f_l3.dPiece.add(x=x, y=y, solid=False, type=1)
    f_l3.triggerData.add(lvl=4, x=11, y=10, type=TriggerType.WM_DIABNEXTLVL)
    mem_l3 = bot_l3.mapper.update(f_l3)
    mem_l3.seen.update((x, y) for x in range(100, 140) for y in range(100, 120))
    mem_l3.frontier_candidates.clear()
    mem_l3.frontier_candidates.add((15, 13))
    cmds_l3 = bot_l3.decide(f_l3)
    assert cmds_l3 and cmds_l3[0].WhichOneof("command") == "move"
    assert (cmds_l3[0].move.targetX, cmds_l3[0].move.targetY) == (11, 10)

    # 3. L3 ticks_on_floor=8000 (Leoric never spotted) with frontiers left must NOT set _commit_descend_floor
    bot_lt = IronmanExampleBot(config=cfg)
    f_lt = _make_bot_frame(currlevel=3, px=10, py=10, hp=70, max_hp=70, hero_class=HeroClass.WARRIOR)
    plt = f_lt.playerData[0]
    plt._pLevel = 6
    plt.SpdList[:] = [-1] * 8
    plt.InvList[:] = [-1] * 40
    plt.InvGrid[:] = [-1] * 40
    for x in range(8, 22):
        for y in range(8, 16):
            f_lt.dPiece.add(x=x, y=y, solid=False, type=1)
    f_lt.triggerData.add(lvl=4, x=14, y=10, type=TriggerType.WM_DIABNEXTLVL)
    mem_lt = bot_lt.mapper.update(f_lt)
    mem_lt.ticks_on_floor = 8000
    mem_lt.frontier_candidates.update([(20, 10), (20, 11), (20, 12), (20, 13)])
    bot_lt.decide(f_lt)
    assert bot_lt._commit_descend_floor is None
    assert (int(f_lt.gnDifficulty), 3) not in bot_lt._leoric_skipped_floors

    # 4. Skipping Leoric while healthy with non-Leoric frontiers left must NOT set _commit_descend_floor
    bot_ls = IronmanExampleBot(config=cfg)
    f_ls = _make_bot_frame(currlevel=3, px=10, py=10, hp=70, max_hp=70, hero_class=HeroClass.WARRIOR)
    pls = f_ls.playerData[0]
    pls._pLevel = 6
    pls.SpdList[:] = [-1] * 8
    pls.InvList[:] = [-1] * 40
    pls.InvGrid[:] = [-1] * 40
    pot1 = data_pb2.ItemData(ID=90, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_HEAL)
    pot2 = data_pb2.ItemData(ID=91, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_HEAL)
    f_ls.itemData.extend([pot1, pot2])
    pls.SpdList[0] = pot1.ID
    pls.SpdList[1] = pot2.ID
    for x in range(8, 25):
        for y in range(8, 20):
            f_ls.dPiece.add(x=x, y=y, solid=False, type=1)
    f_ls.triggerData.add(lvl=4, x=14, y=10, type=TriggerType.WM_DIABNEXTLVL)
    f_ls.monsterData.add(index=77, name="Skeleton King", x=18, y=10, unique=1)
    mem_ls = bot_ls.mapper.update(f_ls)
    mem_ls.frontier_candidates.update([(35, 35), (36, 35)])
    bot_ls.decide(f_ls)
    assert (int(f_ls.gnDifficulty), 3) in bot_ls._leoric_skipped_floors
    assert bot_ls._commit_descend_floor is None

    # 5. Global _weapon_swap_cooldown stops immediate Falchion -> Mace swap 5 ticks after Morning Star -> Falchion
    rm_ws = EpsilonResourceManager()
    f_ws = _make_bot_frame(currlevel=3, px=10, py=10, hp=70, max_hp=70, hero_class=HeroClass.WARRIOR)
    pws = f_ws.playerData[0]
    pws._pStrength = 40
    mstar = data_pb2.ItemData(
        ID=1, _itype=ItemType.MACE, _iName="Morning Star", _iMagical=ItemQuality.NORMAL,
        _iIdentified=True, _iMinDam=1, _iMaxDam=10, _iDurability=35, _iMaxDur=40,
    )
    falchion = data_pb2.ItemData(
        ID=2, _itype=ItemType.SWORD, _iName="Falchion", _iMagical=ItemQuality.NORMAL,
        _iIdentified=True, _iMinDam=4, _iMaxDam=8, _iDurability=20, _iMaxDur=20,
    )
    mace = data_pb2.ItemData(
        ID=3, _itype=ItemType.MACE, _iName="Mace", _iMagical=ItemQuality.NORMAL,
        _iIdentified=True, _iMinDam=1, _iMaxDam=8, _iDurability=30, _iMaxDur=32,
    )
    pws.InvBody[EquipSlot.LEFTHAND] = mstar.ID
    pws.InvList[0] = falchion.ID
    pws.InvGrid[0] = 1
    pws.InvList[1] = mace.ID
    pws.InvGrid[1] = 2
    f_ws.itemData.extend([mstar, falchion, mace])
    f_ws.monsterData.add(index=1, name="Scavenger", x=12, y=10)
    cmd_sw = rm_ws.maybe_maintain_equipment(
        f_ws, cfg, in_combat=True, active_monsters=list(f_ws.monsterData)
    )
    assert cmd_sw is not None and rm_ws._weapon_swap_cooldown == 40
    # Simulate swap completed into Falchion; Mace is healthy in inventory and Morning Star is on cooldown
    rm_ws.pending_actions.clear()
    f_ws2 = _make_bot_frame(currlevel=3, px=10, py=10, hp=70, max_hp=70, hero_class=HeroClass.WARRIOR)
    pws2 = f_ws2.playerData[0]
    pws2._pStrength = 40
    pws2.InvBody[EquipSlot.LEFTHAND] = falchion.ID
    pws2.InvList[0] = mstar.ID
    pws2.InvGrid[0] = 1
    pws2.InvList[1] = mace.ID
    pws2.InvGrid[1] = 2
    f_ws2.itemData.extend([mstar, falchion, mace])
    f_ws2.monsterData.add(index=2, name="Skeleton", x=12, y=10)
    # 5 ticks later, global cooldown still blocks Falchion -> Mace double-swap
    for _ in range(5):
        c_next = rm_ws.maybe_maintain_equipment(
            f_ws2, cfg, in_combat=True, active_monsters=list(f_ws2.monsterData)
        )
        assert c_next is None
    assert rm_ws._weapon_swap_cooldown > 0

    # 6. s116 regression: 1-wide corridor at (45,24) with Skeleton at (44,26) (tdist==2)
    #    must emit 3 attackXY(45,25) then keep emitting move(45,25) without resetting _preswing_streak
    c_dl = TacticalCombatController()
    mp_dl = FogOfWarMapper()
    f_dl = _make_bot_frame(currlevel=1, px=45, py=24, hp=63, max_hp=70, hero_class=HeroClass.WARRIOR)
    for x in range(41, 50):
        for y in range(21, 30):
            if y <= 25:
                solid = x != 45
            elif y == 29:
                solid = x in (43, 46, 48)
            else:
                solid = False
            f_dl.dPiece.add(x=x, y=y, solid=solid, stopMissile=solid, type=10 if solid else 1)
    f_dl.monsterData.add(index=27, name="Skeleton", x=44, y=26)
    f_dl.monsterData.add(index=9, name="Zombie", x=42, y=27)
    f_dl.monsterData.add(index=44, name="Scavenger", x=47, y=27)
    mem_dl = mp_dl.update(f_dl)
    dl_cmds = [c_dl.decide_combat(f_dl, mp_dl, mem_dl, cfg) for _ in range(5)]
    for i in range(3):
        assert dl_cmds[i] is not None and dl_cmds[i].WhichOneof("command") == "attackXY"
        assert (dl_cmds[i].attackXY.x, dl_cmds[i].attackXY.y) == (45, 25)
    for i in (3, 4):
        assert dl_cmds[i] is None
    assert c_dl._preswing_streak == 3
    c_dl._choke_hold_ticks = cfg.choke_hold_max_ticks
    for _ in range(2):
        post_cmd = c_dl.decide_combat(f_dl, mp_dl, mem_dl, cfg)
        assert post_cmd is not None and post_cmd.WhichOneof("command") == "move"
        assert (post_cmd.move.targetX, post_cmd.move.targetY) == (45, 25)
    assert c_dl._preswing_streak == 3


def test_warrior_v12_catacombs_dex_plan_2h_evict_broken_weapon_and_acid_los() -> None:
    """v12: DEX-first stats, no dup Healing book MAG, skip/evict 2H axes, broken weapon drop, empty-slot unID, Acid LoS, mixed Demon swap guard."""
    from dait.constants import StatCommand
    from examples.ironman_bot.bot import IronmanExampleBot
    from examples.ironman_bot.inventory import KnapsackManager

    cfg = BotConfig.for_devilutionx()
    km = KnapsackManager()

    # 1. Warrior L3+ allocates DEX up to 60 after DEX 45/STR 45; ignores dup Book of Healing MAG once known
    f_st = _make_bot_frame(currlevel=4, px=10, py=10, hp=80, max_hp=90, hero_class=HeroClass.WARRIOR)
    pst = f_st.playerData[0]
    pst._pBaseStr = 45
    pst._pBaseDex = 45
    pst._pBaseVit = 35
    pst._pBaseMag = 17
    pst._pStrength = 45
    pst._pDexterity = 45
    pst._pVitality = 35
    pst._pMagic = 17
    pst._pStatPts = 1
    pst._pMemSpells = 1 << (SpellID.HEALING - 1)
    dup_book = data_pb2.ItemData(
        ID=50, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_BOOK,
        _iSpell=SpellID.HEALING, _iMinMag=25, _iName="Book of Healing",
    )
    f_st.itemData.append(dup_book)
    pst.InvList[0] = dup_book.ID
    pst.InvGrid[0] = 1
    stat_cmd = km.maybe_allocate_stat(f_st)
    assert stat_cmd is not None and stat_cmd.WhichOneof("command") == "increaseStat"
    assert stat_cmd.increaseStat.stat == StatCommand.ADDDEX

    # 2. Warrior holding a shield skips looting non-unique Large Axe and evicts carried Large Axe (40/40)
    mp_ax = FogOfWarMapper()
    f_ax = _make_bot_frame(currlevel=4, px=10, py=10, hp=80, max_hp=90, hero_class=HeroClass.WARRIOR)
    pax = f_ax.playerData[0]
    pax._pStrength = 45
    eq_mace = data_pb2.ItemData(
        ID=1, _itype=ItemType.MACE, _iName="Morning Star", _iMagical=ItemQuality.NORMAL,
        _iIdentified=True, _iMinDam=1, _iMaxDam=10, _iDurability=30, _iMaxDur=40,
    )
    eq_sh = data_pb2.ItemData(
        ID=2, _itype=ItemType.SHIELD, _iName="Buckler", _iMagical=ItemQuality.NORMAL,
        _iIdentified=True, _iAC=3, _iDurability=14, _iMaxDur=16,
    )
    ground_axe = data_pb2.ItemData(
        ID=3, _itype=ItemType.AXE, _iName="Large Axe", _iMagical=ItemQuality.NORMAL,
        _iIdentified=True, _iMinDam=6, _iMaxDam=16, _iDurability=40, _iMaxDur=40, _iMinStr=30, _ix=11, _iy=10,
    )
    pax.InvBody[EquipSlot.LEFTHAND] = eq_mace.ID
    pax.InvBody[EquipSlot.RIGHTHAND] = eq_sh.ID
    f_ax.itemData.extend([eq_mace, eq_sh, ground_axe])
    f_ax.groundItemID.append(ground_axe.ID)
    for x in range(8, 14):
        for y in range(8, 14):
            f_ax.dPiece.add(x=x, y=y, solid=False, type=1)
    mem_ax = mp_ax.update(f_ax)
    assert km.maybe_pickup_loot(f_ax, mp_ax, mem_ax, cfg) is None

    rm_ev = EpsilonResourceManager()
    f_ev = _make_bot_frame(currlevel=4, px=10, py=10, hp=80, max_hp=90, hero_class=HeroClass.WARRIOR)
    pev = f_ev.playerData[0]
    pev._pStrength = 45
    carried_axe = data_pb2.ItemData(
        ID=4, _itype=ItemType.AXE, _iName="Large Axe", _iMagical=ItemQuality.NORMAL,
        _iIdentified=True, _iMinDam=6, _iMaxDam=16, _iDurability=40, _iMaxDur=40, _iMinStr=30,
    )
    pev.InvBody[EquipSlot.LEFTHAND] = eq_mace.ID
    pev.InvBody[EquipSlot.RIGHTHAND] = eq_sh.ID
    pev.InvList[0] = carried_axe.ID
    pev.InvGrid[0] = 1
    f_ev.itemData.extend([eq_mace, eq_sh, carried_axe])
    ev_cmd = rm_ev.maybe_maintain_equipment(f_ev, cfg)
    assert ev_cmd is not None
    ev_acts = [ev_cmd, *rm_ev.pending_actions]
    assert any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == carried_axe.ID for a in ev_acts)
    assert any(a.WhichOneof("command") == "dropCursorItem" for a in ev_acts)

    # 3. Broken LEFTHAND weapon triggers swap + dropCursorItem in bot.decide() even with monster at dist 4
    bot_bw = IronmanExampleBot(config=cfg)
    f_bw = _make_bot_frame(currlevel=5, px=10, py=10, hp=70, max_hp=105, hero_class=HeroClass.WARRIOR)
    pbw = f_bw.playerData[0]
    pbw._pStrength = 40
    broken_ms = data_pb2.ItemData(
        ID=10, _itype=ItemType.MACE, _iName="Morning Star", _iMagical=ItemQuality.MAGIC,
        _iIdentified=False, _iMinDam=1, _iMaxDam=10, _iDurability=0, _iMaxDur=40,
    )
    backup_mace = data_pb2.ItemData(
        ID=11, _itype=ItemType.MACE, _iName="Mace", _iMagical=ItemQuality.NORMAL,
        _iIdentified=True, _iMinDam=1, _iMaxDam=8, _iDurability=31, _iMaxDur=31,
    )
    pbw.InvBody[EquipSlot.LEFTHAND] = broken_ms.ID
    pbw.InvList[0] = backup_mace.ID
    pbw.InvGrid[0] = 1
    f_bw.itemData.extend([broken_ms, backup_mace])
    f_bw.monsterData.add(index=5, name="Overlord", x=14, y=10)
    for x in range(8, 16):
        for y in range(8, 14):
            f_bw.dPiece.add(x=x, y=y, solid=False, type=1)
    bw_cmds = bot_bw.decide(f_bw)
    bw_all = [*bw_cmds, *bot_bw.resources.pending_actions]
    assert any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == backup_mace.ID for a in bw_all)
    assert any(a.WhichOneof("command") == "dropCursorItem" for a in bw_all)

    # 4. Empty HEAD slot on L4 prioritizes Scroll of Identify on unID Skull Cap (no blind low-tier equip)
    rm_hl = EpsilonResourceManager()
    f_hl = _make_bot_frame(currlevel=4, px=10, py=10, hp=80, max_hp=90, hero_class=HeroClass.WARRIOR)
    phl = f_hl.playerData[0]
    phl._pStrength = 40
    unid_cap = data_pb2.ItemData(
        ID=20, _itype=ItemType.HELM, _iName="Skull Cap", _iMagical=ItemQuality.MAGIC,
        _iIdentified=False, _iAC=2, _iDurability=20, _iMaxDur=20,
    )
    id_scroll = data_pb2.ItemData(
        ID=21, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_SCROLL,
        _iSpell=SpellID.IDENTIFY, _iName="Scroll of Identify",
    )
    phl.InvList[0] = unid_cap.ID
    phl.InvGrid[0] = 1
    phl.InvList[1] = id_scroll.ID
    phl.InvGrid[1] = 2
    f_hl.itemData.extend([unid_cap, id_scroll])
    phl.SpdList[0] = id_scroll.ID
    id_hl_cmd = rm_hl.maybe_use_identify_scroll(f_hl, cfg)
    assert id_hl_cmd is not None and id_hl_cmd.WhichOneof("command") == "setSpell"
    assert id_hl_cmd.setSpell.spellID == SpellID.IDENTIFY
    assert rm_hl._active_identify_item_id == unid_cap.ID

    # 5. Acid Beast at dist 2 in direct LoS is NOT added to _ignored_monsters at low HP / 0 heals
    bot_ab = IronmanExampleBot(config=cfg)
    f_ab = _make_bot_frame(currlevel=5, px=10, py=10, hp=20, max_hp=100, hero_class=HeroClass.WARRIOR)
    f_ab.playerData[0].SpdList[:] = [-1] * 8
    f_ab.playerData[0].InvList[:] = [-1] * 40
    f_ab.playerData[0].InvGrid[:] = [-1] * 40
    for x in range(8, 16):
        for y in range(8, 14):
            f_ab.dPiece.add(x=x, y=y, solid=False, stopMissile=False, type=1)
    f_ab.monsterData.add(index=33, name="Acid Beast", x=12, y=10)
    bot_ab.decide(f_ab)
    assert 33 not in bot_ab.combat._ignored_monsters

    # 6. type_mismatch_swap does NOT swap Morning Star -> Short Sword on L5 with Overlord nearby
    rm_tm = EpsilonResourceManager()
    f_tm = _make_bot_frame(currlevel=5, px=10, py=10, hp=90, max_hp=110, hero_class=HeroClass.WARRIOR)
    ptm = f_tm.playerData[0]
    ptm._pStrength = 40
    ms_l5 = data_pb2.ItemData(
        ID=30, _itype=ItemType.MACE, _iName="Morning Star", _iMagical=ItemQuality.NORMAL,
        _iIdentified=True, _iMinDam=1, _iMaxDam=10, _iDurability=35, _iMaxDur=40,
    )
    ss_l5 = data_pb2.ItemData(
        ID=31, _itype=ItemType.SWORD, _iName="Short Sword", _iMagical=ItemQuality.NORMAL,
        _iIdentified=True, _iMinDam=2, _iMaxDam=6, _iDurability=24, _iMaxDur=24,
    )
    ptm.InvBody[EquipSlot.LEFTHAND] = ms_l5.ID
    ptm.InvList[0] = ss_l5.ID
    ptm.InvGrid[0] = 1
    f_tm.itemData.extend([ms_l5, ss_l5])
    f_tm.monsterData.add(index=1, name="Night Clan", x=12, y=10)
    f_tm.monsterData.add(index=2, name="Overlord", x=13, y=10)
    assert rm_tm.maybe_maintain_equipment(
        f_tm, cfg, in_combat=True, active_monsters=list(f_tm.monsterData)
    ) is None


def test_warrior_v13_archer_volley_no_heal_freeze_no_inv_and_los_break() -> None:
    """v13: Warrior does not freeze casting HEALING or open inventory under 2+ Archer fire, and breaks LoS from straight corridor or open room."""
    from examples.ironman_bot.bot import IronmanExampleBot

    cfg = BotConfig.for_devilutionx()

    # 1. Warrior at 60% HP with Healing known and 2 Stone Clan Archers at dist 5 does NOT cast Healing (PM_SPELL = 0% block)
    rm_h = EpsilonResourceManager()
    f_h = _make_bot_frame(currlevel=5, px=10, py=10, hp=60, max_hp=100, hero_class=HeroClass.WARRIOR)
    ph = f_h.playerData[0]
    ph._pMemSpells = 1 << (SpellID.HEALING - 1)
    ph._pMana = 25 * 64
    ph._pMaxMana = 25 * 64
    f_h.monsterData.add(index=1, name="Stone Clan Archer", x=15, y=10)
    f_h.monsterData.add(index=2, name="Stone Clan Archer", x=15, y=11)
    assert rm_h.maybe_drink_potion(f_h, cfg, active_monsters=list(f_h.monsterData)) is None

    # 2. bot.decide() does NOT open inventory to restock belt when 2 Stone Clan Archers have LoS at dist 5
    bot_i = IronmanExampleBot(config=cfg)
    f_i = _make_bot_frame(currlevel=5, px=15, py=15, hp=90, max_hp=100, hero_class=HeroClass.WARRIOR)
    pi = f_i.playerData[0]
    pi.SpdList[:] = [-1] * 8
    pi.InvList[:] = [-1] * 40
    pi.InvGrid[:] = [-1] * 40
    pot_h = data_pb2.ItemData(ID=80, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_HEAL)
    f_i.itemData.append(pot_h)
    pi.InvList[0] = pot_h.ID
    pi.InvGrid[0] = 1
    for x in range(10, 23):
        for y in range(10, 20):
            # Straight corridor walls around player so holding_choke could fire
            solid = (y in (14, 16) and x <= 17)
            f_i.dPiece.add(x=x, y=y, solid=solid, stopMissile=solid, type=10 if solid else 1)
    f_i.monsterData.add(index=1, name="Stone Clan Archer", x=20, y=15)
    f_i.monsterData.add(index=2, name="Stone Clan Archer", x=20, y=16)
    cmds_i = bot_i.decide(f_i)
    assert not any(c.WhichOneof("command") == "toggleInventory" for c in cmds_i)

    # 3. Straight corridor holding_choke breaks out when 1 Gargoyle + 2 Stone Clan Archers have direct LoS
    c_ch = TacticalCombatController()
    mp_ch = FogOfWarMapper()
    f_ch = _make_bot_frame(currlevel=5, px=15, py=15, hp=70, max_hp=100, hero_class=HeroClass.WARRIOR)
    for x in range(10, 24):
        for y in range(10, 20):
            # 1-wide horizontal corridor from x=12..16 at y=15, L-bend north at x=12
            if x < 17:
                solid = not ((y == 15 and x >= 12) or (x == 12 and 12 <= y <= 15))
            else:
                solid = x in (23,) or y in (10, 19)
            f_ch.dPiece.add(x=x, y=y, solid=solid, stopMissile=solid, type=10 if solid else 1)
    f_ch.monsterData.add(index=1, name="Gargoyle", x=18, y=15)
    f_ch.monsterData.add(index=2, name="Stone Clan Archer", x=20, y=15)
    f_ch.monsterData.add(index=3, name="Stone Clan Archer", x=20, y=16)
    mem_ch = mp_ch.update(f_ch)
    for tx in range(12, 16):
        mem_ch.visited_tiles.add((tx, 15))
    for ty in range(12, 16):
        mem_ch.visited_tiles.add((12, ty))
    cmd_ch = c_ch.decide_combat(f_ch, mp_ch, mem_ch, cfg)
    assert not c_ch.holding_choke
    assert cmd_ch is not None and cmd_ch.WhichOneof("command") == "move"
    assert cmd_ch.move.targetX < 15

    # 4. Open room (o8=8) with 1 adj Gargoyle + 3 Stone Clan Archers and shield equipped
    #    keeps shield block active by attacking the Gargoyle instead of burst_kiting at 0% block
    c_op = TacticalCombatController()
    mp_op = FogOfWarMapper()
    f_op = _make_bot_frame(currlevel=6, px=20, py=15, hp=80, max_hp=108, hero_class=HeroClass.WARRIOR)
    sh_op = data_pb2.ItemData(ID=99, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=3, _iDurability=16, _iMaxDur=16)
    f_op.itemData.append(sh_op)
    f_op.playerData[0].InvBody[EquipSlot.RIGHTHAND] = sh_op.ID
    for x in range(12, 27):
        for y in range(10, 22):
            solid = (x == 13 and y != 15) or x in (12, 26) or y in (10, 21)
            f_op.dPiece.add(x=x, y=y, solid=solid, stopMissile=solid, type=10 if solid else 1)
    f_op.monsterData.add(index=1, name="Gargoyle", x=21, y=15)
    f_op.monsterData.add(index=2, name="Stone Clan Archer", x=24, y=13)
    f_op.monsterData.add(index=3, name="Stone Clan Archer", x=24, y=15)
    f_op.monsterData.add(index=4, name="Stone Clan Archer", x=24, y=17)
    mem_op = mp_op.update(f_op)
    for tx in range(13, 21):
        for ty in range(12, 19):
            if (tx, ty) not in mem_op.solid:
                mem_op.visited_tiles.add((tx, ty))
    cmd_op = c_op.decide_combat(f_op, mp_op, mem_op, cfg)
    assert cmd_op is not None and cmd_op.WhichOneof("command") == "attackMonster"
    assert cmd_op.attackMonster.index == 1


def test_warrior_v14_no_burst_kite_dex_gear_empty_belt_restock_and_book_drop() -> None:
    """v14: Shield Warrior does not burst_kite on L5; skips Holy Bolt & L1 Mana pots; drops Holy Bolt; emergency empty-belt restock; values +DEX gear."""
    from examples.ironman_bot.inventory import KnapsackManager

    cfg = BotConfig.for_devilutionx()

    # 1. Shield Warrior on L5 at 70/100 HP with 1 adj Gargoyle + 2 Archers does NOT burst_kite
    c_bk = TacticalCombatController()
    mp_bk = FogOfWarMapper()
    f_bk = _make_bot_frame(currlevel=5, px=20, py=15, hp=70, max_hp=100, hero_class=HeroClass.WARRIOR)
    sh_bk = data_pb2.ItemData(ID=1, _itype=ItemType.SHIELD, _iName="Small Shield", _iAC=6, _iDurability=24, _iMaxDur=24)
    f_bk.itemData.append(sh_bk)
    f_bk.playerData[0].InvBody[EquipSlot.RIGHTHAND] = sh_bk.ID
    for x in range(12, 28):
        for y in range(10, 22):
            solid = x in (12, 27) or y in (10, 21)
            f_bk.dPiece.add(x=x, y=y, solid=solid, stopMissile=solid, type=10 if solid else 1)
    f_bk.monsterData.add(index=1, name="Gargoyle", x=21, y=15)
    f_bk.monsterData.add(index=2, name="Stone Clan Archer", x=25, y=14)
    f_bk.monsterData.add(index=3, name="Stone Clan Archer", x=25, y=16)
    mem_bk = mp_bk.update(f_bk)
    cmd_bk = c_bk.decide_combat(f_bk, mp_bk, mem_bk, cfg)
    assert cmd_bk is not None and cmd_bk.WhichOneof("command") == "attackMonster"
    assert cmd_bk.attackMonster.index == 1

    # 2. Warrior skips looting Book of Holy Bolt and L1 Mana potions before knowing Healing
    km = KnapsackManager()
    mp_l = FogOfWarMapper()
    f_l = _make_bot_frame(currlevel=1, px=10, py=10, hp=70, max_hp=70, hero_class=HeroClass.WARRIOR)
    for x in range(8, 14):
        for y in range(8, 14):
            f_l.dPiece.add(x=x, y=y, solid=False, type=1)
    hb_book = data_pb2.ItemData(
        ID=10, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_BOOK,
        _iSpell=SpellID.HOLY_BOLT, _iName="Book of Holy Bolt", _iMinMag=20, _ix=11, _iy=10,
    )
    mana_pot = data_pb2.ItemData(
        ID=11, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_MANA,
        _iName="Potion of Mana", _ix=10, _iy=11,
    )
    f_l.itemData.extend([hb_book, mana_pot])
    f_l.groundItemID.extend([hb_book.ID, mana_pot.ID])
    mem_l = mp_l.update(f_l)
    assert km.maybe_pickup_loot(f_l, mp_l, mem_l, cfg) is None

    # 3. Warrior drops carried Book of Holy Bolt when inventory is filling up
    rm_bd = EpsilonResourceManager()
    f_bd = _make_bot_frame(currlevel=4, px=10, py=10, hp=80, max_hp=90, hero_class=HeroClass.WARRIOR)
    pbd = f_bd.playerData[0]
    pbd.InvGrid[:] = [99] * 32 + [-1] * 8  # 8 free cells < 10
    pbd.InvList[0] = hb_book.ID
    f_bd.itemData.append(hb_book)
    bd_cmd = rm_bd.maybe_maintain_equipment(f_bd, cfg)
    assert bd_cmd is not None
    bd_acts = [bd_cmd, *rm_bd.pending_actions]
    assert any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == hb_book.ID for a in bd_acts)
    assert any(a.WhichOneof("command") == "dropCursorItem" for a in bd_acts)

    # 4. Empty-belt Warrior with Potion of Healing in InvList and adj==0 restocks belt even when in_combat=True
    rm_eb = EpsilonResourceManager()
    f_eb = _make_bot_frame(currlevel=5, px=10, py=10, hp=80, max_hp=100, hero_class=HeroClass.WARRIOR)
    peb = f_eb.playerData[0]
    peb.SpdList[:] = [-1] * 8
    peb.InvList[:] = [-1] * 40
    peb.InvGrid[:] = [-1] * 40
    heal_p = data_pb2.ItemData(ID=30, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_HEAL, _iName="Potion of Healing")
    peb.InvList[0] = heal_p.ID
    peb.InvGrid[0] = 1
    f_eb.itemData.append(heal_p)
    f_eb.monsterData.add(index=1, name="Stone Clan Archer", x=15, y=10)
    eb_cmd = rm_eb.maybe_maintain_equipment(f_eb, cfg, in_combat=True, active_monsters=list(f_eb.monsterData))
    assert eb_cmd is not None
    eb_acts = [eb_cmd, *rm_eb.pending_actions]
    assert any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == heal_p.ID for a in eb_acts)
    assert any(a.WhichOneof("command") == "putCursorItem" and a.putCursorItem.target == EquipSlot.BELT1 for a in eb_acts)

    # 5. +12 DEX ring beats plain +5 AC ring for Warrior when DEX < 85
    rm_dx = EpsilonResourceManager()
    f_dx = _make_bot_frame(currlevel=5, px=10, py=10, hp=90, max_hp=100, hero_class=HeroClass.WARRIOR)
    pdx = f_dx.playerData[0]
    pdx._pDexterity = 45
    ring_ac = data_pb2.ItemData(
        ID=40, _itype=ItemType.RING, _iName="Ring", _iMagical=ItemQuality.MAGIC,
        _iIdentified=True, _iAC=0, _iPLAC=5,
    )
    ring_dex = data_pb2.ItemData(
        ID=41, _itype=ItemType.RING, _iName="Ring of the Fox", _iMagical=ItemQuality.MAGIC,
        _iIdentified=True, _iAC=0, _iPLDex=12,
    )
    pdx.InvBody[EquipSlot.LEFTRING] = ring_ac.ID
    pdx.InvBody[EquipSlot.RIGHTRING] = ring_ac.ID + 100
    ring_ac2 = data_pb2.ItemData(
        ID=140, _itype=ItemType.RING, _iName="Ring", _iMagical=ItemQuality.MAGIC,
        _iIdentified=True, _iAC=0, _iPLAC=5,
    )
    pdx.InvList[0] = ring_dex.ID
    pdx.InvGrid[0] = 1
    f_dx.itemData.extend([ring_ac, ring_ac2, ring_dex])
    dx_cmd = rm_dx.maybe_maintain_equipment(f_dx, cfg)
    assert dx_cmd is not None
    dx_acts = [dx_cmd, *rm_dx.pending_actions]
    assert any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == ring_dex.ID for a in dx_acts)


def test_rogue_v2_shield_melee_equip_pickup_no_burst_kite_and_mana_shield() -> None:
    """Rogue v2 picks up normal Shield/1H, swaps Short Bow -> 1H + Shield, disables L5+ burst_kite with Shield, and refreshes Mana Shield."""
    from examples.ironman_bot.inventory import KnapsackManager

    cfg = BotConfig.for_devilutionx()

    # 1. Rogue picks up a ground Buckler (even without Fast Block) and Short Sword
    km = KnapsackManager()
    mapper_p = FogOfWarMapper()
    f_pk = _make_bot_frame(currlevel=1, px=10, py=10, hp=45, max_hp=45, hero_class=HeroClass.ROGUE)
    for x in range(8, 15):
        for y in range(8, 15):
            f_pk.dPiece.add(x=x, y=y, solid=False, type=1)
    bow0 = data_pb2.ItemData(ID=1, _itype=ItemType.BOW, _iName="Short Bow", _iMinDam=1, _iMaxDam=4, _iDurability=30, _iMaxDur=30, _iIdentified=True)
    buckler = data_pb2.ItemData(ID=2, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=3, _iMinStr=10, _iDurability=16, _iMaxDur=16, _iIdentified=True, _ix=11, _iy=10)
    sword = data_pb2.ItemData(ID=3, _itype=ItemType.SWORD, _iName="Short Sword", _iMinDam=2, _iMaxDam=6, _iMinStr=18, _iDurability=24, _iMaxDur=24, _iIdentified=True, _ix=12, _iy=10)
    f_pk.itemData.extend([bow0, buckler, sword])
    f_pk.playerData[0].InvBody[EquipSlot.LEFTHAND] = bow0.ID
    f_pk.groundItemID.extend([buckler.ID, sword.ID])
    mem_p = mapper_p.update(f_pk)
    cmd_pk_sh = km.maybe_pickup_loot(f_pk, mapper_p, mem_p, cfg)
    assert cmd_pk_sh is not None and cmd_pk_sh.WhichOneof("command") == "getItem"
    assert cmd_pk_sh.getItem.ID == buckler.ID

    f_pk.groundItemID.remove(buckler.ID)
    f_pk.playerData[0].InvList[0] = buckler.ID
    cmd_pk_sw = km.maybe_pickup_loot(f_pk, mapper_p, mem_p, cfg)
    assert cmd_pk_sw is not None and cmd_pk_sw.WhichOneof("command") in {"move", "getItem"}
    assert km.last_target_item_id == sword.ID

    # 2. Rogue at L3 (DEX 55, Small Shield AC 6) swaps Short Bow -> 1H + Shield
    rm_eq = EpsilonResourceManager()
    f_eq = _make_bot_frame(currlevel=3, px=10, py=10, hp=45, max_hp=45, hero_class=HeroClass.ROGUE)
    p_eq = f_eq.playerData[0]
    p_eq._pLevel = 3
    p_eq._pStrength = 25
    p_eq._pDexterity = 55
    f_eq.itemData.extend([
        data_pb2.ItemData(ID=11, _itype=ItemType.BOW, _iName="Short Bow", _iMinDam=1, _iMaxDam=4, _iDurability=30, _iMaxDur=30, _iIdentified=True),
        data_pb2.ItemData(ID=12, _itype=ItemType.SHIELD, _iName="Small Shield", _iAC=6, _iMinStr=20, _iDurability=24, _iMaxDur=24, _iIdentified=True),
        data_pb2.ItemData(ID=13, _itype=ItemType.SWORD, _iName="Short Sword", _iMinDam=2, _iMaxDam=6, _iMinStr=18, _iDurability=24, _iMaxDur=24, _iIdentified=True),
    ])
    p_eq.InvBody[EquipSlot.LEFTHAND] = 11
    p_eq.InvList[0] = 12
    p_eq.InvList[1] = 13
    p_eq.InvGrid[0] = 13
    p_eq.InvGrid[1] = 14
    cmd_sw = rm_eq.maybe_maintain_equipment(f_eq, cfg, in_combat=False)
    assert cmd_sw is not None
    sw_acts = [cmd_sw, *rm_eq.pending_actions]
    assert any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == 13 for a in sw_acts)
    assert any(a.WhichOneof("command") == "putCursorItem" and a.putCursorItem.target == EquipSlot.LEFTHAND for a in sw_acts)

    rm_eq.pending_actions.clear()
    p_eq.InvBody[EquipSlot.LEFTHAND] = 13
    p_eq.InvList[1] = 11
    cmd_sh = rm_eq.maybe_maintain_equipment(f_eq, cfg, in_combat=False)
    assert cmd_sh is not None
    sh_acts = [cmd_sh, *rm_eq.pending_actions]
    assert any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == 12 for a in sh_acts)
    assert any(a.WhichOneof("command") == "putCursorItem" and a.putCursorItem.target == EquipSlot.RIGHTHAND for a in sh_acts)

    # 3. Shield Rogue on L5+ does NOT trigger burst_kite (keeps shield block active instead of PM_WALK)
    mapper_bk = FogOfWarMapper()
    combat_bk = TacticalCombatController()
    f_bk = _make_bot_frame(currlevel=5, px=10, py=10, hp=25, max_hp=70, hero_class=HeroClass.ROGUE)
    for x in range(6, 16):
        for y in range(6, 16):
            f_bk.dPiece.add(x=x, y=y, solid=False, type=1)
    f_bk.itemData.extend([
        data_pb2.ItemData(ID=21, _itype=ItemType.SWORD, _iName="Broad Sword", _iMinDam=4, _iMaxDam=12, _iDurability=40, _iMaxDur=40, _iIdentified=True),
        data_pb2.ItemData(ID=22, _itype=ItemType.SHIELD, _iName="Large Shield", _iAC=8, _iDurability=32, _iMaxDur=32, _iIdentified=True),
    ])
    f_bk.playerData[0].InvBody[EquipSlot.LEFTHAND] = 21
    f_bk.playerData[0].InvBody[EquipSlot.RIGHTHAND] = 22
    f_bk.monsterData.add(index=1, name="Stone Clan", x=11, y=10)
    f_bk.monsterData.add(index=2, name="Stone Clan Archer", x=14, y=10)
    f_bk.monsterData.add(index=3, name="Stone Clan Archer", x=14, y=11)
    mem_bk = mapper_bk.update(f_bk)
    mem_bk.visited_tiles.update({(9, 10), (8, 10), (10, 10)})
    combat_bk._archer_los_break_cd = 20  # isolate burst_kite gate
    cmd_bk = combat_bk.decide_combat(f_bk, mapper_bk, mem_bk, cfg)
    assert cmd_bk is not None and cmd_bk.WhichOneof("command") == "attackMonster"

    # 4. Rogue refreshes Mana Shield when memorized and inactive
    rm = EpsilonResourceManager()
    f_ms = _make_bot_frame(currlevel=4, px=10, py=10, hp=60, max_hp=65, hero_class=HeroClass.ROGUE)
    p_ms = f_ms.playerData[0]
    p_ms._pMemSpells = 1 << (SpellID.MANA_SHIELD - 1)
    p_ms.pManaShield = False
    p_ms._pMana = display_to_raw_hp(30)
    p_ms._pMaxMana = display_to_raw_hp(35)
    cmd_ms1 = rm.maybe_maintain_equipment(f_ms, cfg, in_combat=False)
    assert cmd_ms1 is not None and cmd_ms1.WhichOneof("command") == "setSpell"
    assert cmd_ms1.setSpell.spellID == SpellID.MANA_SHIELD
    p_ms._pRSpell = SpellID.MANA_SHIELD
    p_ms._pRsplType = SpellType.SPELL
    cmd_ms2 = rm.maybe_maintain_equipment(f_ms, cfg, in_combat=False)
    assert cmd_ms2 is not None and cmd_ms2.WhichOneof("command") == "castXY"


def test_rogue_v3_unid_1h_shield_equip_and_dex_first_curve() -> None:
    """Rogue v3 equips a Buckler in combat with an unID 1H Mace already equipped (no Bow swap-back) and prioritizes DEX over 40-STR armor."""
    from dait.constants import StatCommand
    from examples.ironman_bot.inventory import KnapsackManager

    cfg = BotConfig.for_devilutionx()

    # 1. UnID magic Mace equipped + Buckler & Short Bow in InvList, in_combat=True with adj==0 -> equips Buckler, never swaps to Bow
    rm = EpsilonResourceManager()
    f = _make_bot_frame(currlevel=1, px=10, py=10, hp=45, max_hp=45, hero_class=HeroClass.ROGUE)
    p = f.playerData[0]
    p._pStrength = 20
    p._pDexterity = 30
    unid_mace = data_pb2.ItemData(
        ID=127, _itype=ItemType.MACE, _iName="Mace", _iMagical=ItemQuality.MAGIC,
        _iIdentified=False, _iMinDam=1, _iMaxDam=8, _iDurability=27, _iMaxDur=32,
    )
    buckler = data_pb2.ItemData(
        ID=122, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=5,
        _iMinStr=0, _iDurability=16, _iMaxDur=16, _iIdentified=True,
    )
    bow = data_pb2.ItemData(
        ID=101, _itype=ItemType.BOW, _iName="Short Bow", _iMinDam=1, _iMaxDam=4,
        _iDurability=30, _iMaxDur=30, _iIdentified=True,
    )
    f.itemData.extend([unid_mace, buckler, bow])
    p.InvBody[EquipSlot.LEFTHAND] = unid_mace.ID
    p.InvList[0] = buckler.ID
    p.InvList[1] = bow.ID
    p.InvGrid[0] = buckler.ID + 1
    p.InvGrid[1] = bow.ID + 1
    f.monsterData.add(index=1, name="Skeleton", x=14, y=10)
    cmd = rm.maybe_maintain_equipment(f, cfg, in_combat=True, active_monsters=list(f.monsterData))
    assert cmd is not None
    acts = [cmd, *rm.pending_actions]
    assert any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == buckler.ID for a in acts)
    assert any(a.WhichOneof("command") == "putCursorItem" and a.putCursorItem.target == EquipSlot.RIGHTHAND for a in acts)
    assert not any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == bow.ID for a in acts)

    # 2. Rogue at L3 with DEX=40, STR=20 and 40-STR armor in InvList picks ADDDEX instead of ADDSTR
    km = KnapsackManager()
    f_st = _make_bot_frame(currlevel=3, px=10, py=10, hp=50, max_hp=50, hero_class=HeroClass.ROGUE)
    p_st = f_st.playerData[0]
    p_st._pBaseStr = 20
    p_st._pStrength = 20
    p_st._pBaseDex = 40
    p_st._pDexterity = 40
    p_st._pStatPts = 5
    plate = data_pb2.ItemData(
        ID=200, _itype=ItemType.HEAVY_ARMOR, _iName="Plate Mail", _iAC=45, _iMinStr=40, _iIdentified=True,
    )
    f_st.itemData.append(plate)
    p_st.InvList[0] = plate.ID
    cmd_st = km.maybe_allocate_stat(f_st)
    assert cmd_st is not None and cmd_st.WhichOneof("command") == "increaseStat"
    assert cmd_st.increaseStat.stat == StatCommand.ADDDEX


def test_rogue_v4_hybrid_bow_shield_switching_and_spares() -> None:
    """Rogue v4 prefers Bow on L1, keeps Bow without evicting, switches tactically vs Black Death/Shaman/Archers, loots spare Bow when low dur, and restocks belt in combat when <2 heals."""
    from examples.ironman_bot.inventory import KnapsackManager

    cfg = BotConfig.for_devilutionx()

    # 1. L1 Bow preference with Hunter's Bow + Buckler + Short Sword, and never evicts best Bow even at high fill
    rm1 = EpsilonResourceManager()
    f1 = _make_bot_frame(currlevel=1, px=10, py=10, hp=45, max_hp=45, hero_class=HeroClass.ROGUE)
    p1 = f1.playerData[0]
    p1._pStrength = 20
    p1._pDexterity = 30
    p1.InvGrid[:] = [1] * 40
    for _gc in (0, 1, 10, 11):
        p1.InvGrid[_gc] = -1
    hbow = data_pb2.ItemData(ID=301, _itype=ItemType.BOW, _iName="Hunter's Bow", _iMinDam=2, _iMaxDam=5, _iDurability=35, _iMaxDur=35, _iIdentified=True)
    buckler = data_pb2.ItemData(ID=302, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=3, _iMinStr=0, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    ssword = data_pb2.ItemData(ID=303, _itype=ItemType.SWORD, _iName="Short Sword", _iMinDam=2, _iMaxDam=6, _iMinStr=18, _iDurability=24, _iMaxDur=24, _iIdentified=True)
    f1.itemData.extend([hbow, buckler, ssword])
    p1.InvBody[EquipSlot.LEFTHAND] = ssword.ID
    p1.InvBody[EquipSlot.RIGHTHAND] = buckler.ID
    p1.InvList[0] = hbow.ID
    cmd1 = rm1.maybe_maintain_equipment(f1, cfg, in_combat=False)
    assert cmd1 is not None
    acts1 = [cmd1, *rm1.pending_actions]
    assert not any(a.WhichOneof("command") == "dropCursorItem" for a in acts1)
    assert any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == hbow.ID for a in acts1)

    # 2. Tactical switch Shield+1H -> Bow vs Black Death and vs Fallen Shaman (with grid space for Shield)
    for mob_name in ("Black Death", "Fallen Shaman"):
        rm_bd = EpsilonResourceManager()
        f_bd = _make_bot_frame(currlevel=3, px=10, py=10, hp=60, max_hp=60, hero_class=HeroClass.ROGUE)
        p_bd = f_bd.playerData[0]
        p_bd._pLevel = 5
        p_bd._pStrength = 25
        p_bd._pDexterity = 55
        p_bd.InvGrid[:] = [-1] * 40
        bow_bd = data_pb2.ItemData(ID=311, _itype=ItemType.BOW, _iName="Hunter's Bow", _iMinDam=2, _iMaxDam=5, _iDurability=30, _iMaxDur=30, _iIdentified=True)
        sh_bd = data_pb2.ItemData(ID=312, _itype=ItemType.SHIELD, _iName="Small Shield", _iAC=6, _iMinStr=20, _iDurability=24, _iMaxDur=24, _iIdentified=True)
        mace_bd = data_pb2.ItemData(ID=313, _itype=ItemType.MACE, _iName="Mace", _iMinDam=1, _iMaxDam=8, _iMinStr=16, _iDurability=32, _iMaxDur=32, _iIdentified=True)
        f_bd.itemData.extend([bow_bd, sh_bd, mace_bd])
        p_bd.InvBody[EquipSlot.LEFTHAND] = mace_bd.ID
        p_bd.InvBody[EquipSlot.RIGHTHAND] = sh_bd.ID
        p_bd.InvList[0] = bow_bd.ID
        p_bd.InvGrid[0] = bow_bd.ID + 1
        f_bd.monsterData.add(index=1, name=mob_name, x=14, y=10)
        cmd_bd = rm_bd.maybe_maintain_equipment(f_bd, cfg, in_combat=True, active_monsters=list(f_bd.monsterData))
        assert cmd_bd is not None
        acts_bd = [cmd_bd, *rm_bd.pending_actions]
        assert any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == bow_bd.ID for a in acts_bd)

    # 3. Tactical switch Bow -> Shield+1H vs 2 Skeleton Archers at L3 (DEX 55)
    rm_ar = EpsilonResourceManager()
    f_ar = _make_bot_frame(currlevel=3, px=10, py=10, hp=60, max_hp=60, hero_class=HeroClass.ROGUE)
    p_ar = f_ar.playerData[0]
    p_ar._pLevel = 5
    p_ar._pStrength = 25
    p_ar._pDexterity = 55
    p_ar.InvGrid[:] = [-1] * 40
    lbow_ar = data_pb2.ItemData(ID=321, _itype=ItemType.BOW, _iName="Long Bow", _iMinDam=5, _iMaxDam=12, _iDurability=35, _iMaxDur=35, _iIdentified=True)
    sh_ar = data_pb2.ItemData(ID=322, _itype=ItemType.SHIELD, _iName="Small Shield", _iAC=6, _iMinStr=20, _iDurability=24, _iMaxDur=24, _iIdentified=True)
    mace_ar = data_pb2.ItemData(ID=323, _itype=ItemType.MACE, _iName="Mace", _iMinDam=1, _iMaxDam=8, _iMinStr=16, _iDurability=32, _iMaxDur=32, _iIdentified=True)
    f_ar.itemData.extend([lbow_ar, sh_ar, mace_ar])
    p_ar.InvBody[EquipSlot.LEFTHAND] = lbow_ar.ID
    p_ar.InvList[0] = sh_ar.ID
    p_ar.InvList[1] = mace_ar.ID
    p_ar.InvGrid[0] = sh_ar.ID + 1
    p_ar.InvGrid[1] = mace_ar.ID + 1
    f_ar.monsterData.add(index=1, name="Skeleton Archer", x=15, y=10)
    f_ar.monsterData.add(index=2, name="Skeleton Archer", x=15, y=11)
    cmd_ar = rm_ar.maybe_maintain_equipment(f_ar, cfg, in_combat=True, active_monsters=list(f_ar.monsterData))
    assert cmd_ar is not None
    acts_ar = [cmd_ar, *rm_ar.pending_actions]
    assert any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == mace_ar.ID for a in acts_ar)

    # 4. Low-durability Bow causes Rogue to loot a spare Bow from the ground
    km_sp = KnapsackManager()
    mapper_sp = FogOfWarMapper()
    f_sp = _make_bot_frame(currlevel=2, px=10, py=10, hp=50, max_hp=50, hero_class=HeroClass.ROGUE)
    for x in range(8, 15):
        for y in range(8, 15):
            f_sp.dPiece.add(x=x, y=y, solid=False, type=1)
    p_sp = f_sp.playerData[0]
    p_sp.InvGrid[:] = [-1] * 40
    eq_bow = data_pb2.ItemData(ID=331, _itype=ItemType.BOW, _iName="Hunter's Bow", _iMinDam=2, _iMaxDam=6, _iDurability=10, _iMaxDur=35, _iIdentified=True)
    gr_bow = data_pb2.ItemData(ID=332, _itype=ItemType.BOW, _iName="Hunter's Bow", _iMinDam=2, _iMaxDam=5, _iDurability=35, _iMaxDur=35, _iIdentified=True, _ix=11, _iy=10)
    f_sp.itemData.extend([eq_bow, gr_bow])
    p_sp.InvBody[EquipSlot.LEFTHAND] = eq_bow.ID
    f_sp.groundItemID.append(gr_bow.ID)
    mem_sp = mapper_sp.update(f_sp)
    cmd_sp = km_sp.maybe_pickup_loot(f_sp, mapper_sp, mem_sp, cfg)
    assert cmd_sp is not None and cmd_sp.WhichOneof("command") == "getItem"
    assert cmd_sp.getItem.ID == gr_bow.ID

    # 5. In-combat adj==0 belt restock fires when belt has only 1 healing potion and inventory has more
    rm_br = EpsilonResourceManager()
    f_br = _make_bot_frame(currlevel=2, px=10, py=10, hp=45, max_hp=50, hero_class=HeroClass.ROGUE)
    p_br = f_br.playerData[0]
    pot1 = data_pb2.ItemData(ID=341, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_HEAL)
    pot2 = data_pb2.ItemData(ID=342, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_HEAL)
    f_br.itemData.extend([pot1, pot2])
    p_br.SpdList[0] = pot1.ID
    p_br.InvList[0] = pot2.ID
    f_br.monsterData.add(index=1, name="Skeleton", x=14, y=10)
    cmd_br = rm_br.maybe_maintain_equipment(f_br, cfg, in_combat=True, active_monsters=list(f_br.monsterData))
    assert cmd_br is not None
    acts_br = [cmd_br, *rm_br.pending_actions]
    assert any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == pot2.ID for a in acts_br)
    assert any(a.WhichOneof("command") == "putCursorItem" and a.putCursorItem.target == EquipSlot.BELT1 + 1 for a in acts_br)


def test_rogue_v5_book_of_healing_l1_no_adj_heal_loop_and_mace_durability() -> None:
    """Rogue v5 unlocks Book of Healing MAG on L1, equips Morning Star STR, stops adj>=2 Healing spell loop, keeps 8/32 Mace, and escapes Short Bow on L1 with Shield+1H."""
    from dait.constants import StatCommand
    from examples.ironman_bot.inventory import KnapsackManager

    cfg = BotConfig.for_devilutionx()
    km = KnapsackManager()

    # 1. L1 Rogue (MAG 15) with Book of Healing (minMag 17) allocates ADDMAG
    f1 = _make_bot_frame(currlevel=1, px=10, py=10, hp=45, max_hp=45, hero_class=HeroClass.ROGUE)
    p1 = f1.playerData[0]
    p1._pBaseStr, p1._pStrength = 20, 20
    p1._pBaseDex, p1._pDexterity = 30, 30
    p1._pBaseMag, p1._pMagic = 15, 15
    p1._pStatPts = 5
    book_h = data_pb2.ItemData(ID=401, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_BOOK, _iSpell=SpellID.HEALING, _iMinMag=17, _iName="Book of Healing")
    f1.itemData.append(book_h)
    p1.InvList[0] = book_h.ID
    cmd1 = km.maybe_allocate_stat(f1)
    assert cmd1 is not None and cmd1.WhichOneof("command") == "increaseStat"
    assert cmd1.increaseStat.stat == StatCommand.ADDMAG

    # 2. L2 Rogue (STR 25) with Morning Star (minStr 26) allocates ADDSTR
    f2 = _make_bot_frame(currlevel=2, px=10, py=10, hp=49, max_hp=49, hero_class=HeroClass.ROGUE)
    p2 = f2.playerData[0]
    p2._pBaseStr, p2._pStrength = 25, 25
    p2._pBaseDex, p2._pDexterity = 40, 40
    p2._pBaseMag, p2._pMagic = 17, 17
    p2._pStatPts = 5
    mstar = data_pb2.ItemData(ID=402, _itype=ItemType.MACE, _iName="Morning Star", _iMinDam=1, _iMaxDam=10, _iMinStr=26, _iDurability=40, _iMaxDur=40, _iIdentified=True)
    f2.itemData.append(mstar)
    p2.InvList[0] = mstar.ID
    cmd2 = km.maybe_allocate_stat(f2)
    assert cmd2 is not None and cmd2.WhichOneof("command") == "increaseStat"
    assert cmd2.increaseStat.stat == StatCommand.ADDSTR

    # 3. Unshielded Bow Rogue with adj==3 and 0 healing potions does NOT cast Healing spell
    rm3 = EpsilonResourceManager()
    f3 = _make_bot_frame(currlevel=2, px=10, py=10, hp=15, max_hp=49, hero_class=HeroClass.ROGUE)
    p3 = f3.playerData[0]
    p3._pMemSpells = 1 << (SpellID.HEALING - 1)
    p3._pMana = display_to_raw_hp(25)
    p3._pMaxMana = display_to_raw_hp(28)
    p3._pRSpell = SpellID.HEALING
    p3._pRsplType = SpellType.SPELL
    bow3 = data_pb2.ItemData(ID=403, _itype=ItemType.BOW, _iName="Short Bow", _iMinDam=1, _iMaxDam=4, _iDurability=20, _iMaxDur=30, _iIdentified=True)
    f3.itemData.append(bow3)
    p3.InvBody[EquipSlot.LEFTHAND] = bow3.ID
    for idx, pos in enumerate(((11, 10), (10, 11), (9, 10)), start=1):
        f3.monsterData.add(index=idx, name="Skeleton", x=pos[0], y=pos[1])
    assert rm3.maybe_drink_potion(f3, cfg, active_monsters=list(f3.monsterData)) is None

    # 4. Rogue on L3 with Mace (8/32, 25%) does NOT prematurely swap to Falchion (20/20)
    rm4 = EpsilonResourceManager()
    f4 = _make_bot_frame(currlevel=3, px=10, py=10, hp=50, max_hp=53, hero_class=HeroClass.ROGUE)
    p4 = f4.playerData[0]
    p4._pLevel = 5
    p4._pStrength = 30
    p4._pDexterity = 45
    p4.InvGrid[:] = [-1] * 40
    mace4 = data_pb2.ItemData(ID=404, _itype=ItemType.MACE, _iName="Mace", _iMinDam=1, _iMaxDam=8, _iDurability=8, _iMaxDur=32, _iIdentified=True)
    fal4 = data_pb2.ItemData(ID=405, _itype=ItemType.SWORD, _iName="Falchion", _iMinDam=4, _iMaxDam=8, _iDurability=20, _iMaxDur=20, _iIdentified=True)
    sh4 = data_pb2.ItemData(ID=406, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=4, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    f4.itemData.extend([mace4, fal4, sh4])
    p4.InvBody[EquipSlot.LEFTHAND] = mace4.ID
    p4.InvBody[EquipSlot.RIGHTHAND] = sh4.ID
    p4.InvList[0] = fal4.ID
    p4.InvGrid[0] = fal4.ID + 1
    assert rm4.maybe_maintain_equipment(f4, cfg, in_combat=False) is None

    # 5a. L1 Rogue stuck on Short Bow (1-4) holding Falchion (4-8) + Buckler (AC 4) switches to Shield+1H
    rm5a = EpsilonResourceManager()
    f5a = _make_bot_frame(currlevel=1, px=10, py=10, hp=45, max_hp=45, hero_class=HeroClass.ROGUE)
    p5a = f5a.playerData[0]
    p5a._pStrength = 25
    p5a._pDexterity = 35
    p5a.InvGrid[:] = [-1] * 40
    sbow5 = data_pb2.ItemData(ID=411, _itype=ItemType.BOW, _iName="Short Bow", _iMinDam=1, _iMaxDam=4, _iDurability=30, _iMaxDur=30, _iIdentified=True)
    fal5 = data_pb2.ItemData(ID=412, _itype=ItemType.SWORD, _iName="Falchion", _iMinDam=4, _iMaxDam=8, _iMinStr=20, _iDurability=20, _iMaxDur=20, _iIdentified=True)
    sh5 = data_pb2.ItemData(ID=413, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=4, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    f5a.itemData.extend([sbow5, fal5, sh5])
    p5a.InvBody[EquipSlot.LEFTHAND] = sbow5.ID
    p5a.InvList[0] = fal5.ID
    p5a.InvList[1] = sh5.ID
    p5a.InvGrid[0] = fal5.ID + 1
    p5a.InvGrid[1] = sh5.ID + 1
    cmd5a = rm5a.maybe_maintain_equipment(f5a, cfg, in_combat=False)
    assert cmd5a is not None
    acts5a = [cmd5a, *rm5a.pending_actions]
    assert any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == fal5.ID for a in acts5a)

    # 5b. L1 Rogue holding Hunter's Bow (2-5) stays on Bow
    rm5b = EpsilonResourceManager()
    f5b = _make_bot_frame(currlevel=1, px=10, py=10, hp=45, max_hp=45, hero_class=HeroClass.ROGUE)
    p5b = f5b.playerData[0]
    p5b._pStrength = 25
    p5b._pDexterity = 35
    p5b.InvGrid[:] = [-1] * 40
    hbow5 = data_pb2.ItemData(ID=421, _itype=ItemType.BOW, _iName="Hunter's Bow", _iMinDam=2, _iMaxDam=5, _iDurability=35, _iMaxDur=35, _iIdentified=True)
    fal5b = data_pb2.ItemData(ID=422, _itype=ItemType.SWORD, _iName="Falchion", _iMinDam=4, _iMaxDam=8, _iMinStr=20, _iDurability=20, _iMaxDur=20, _iIdentified=True)
    sh5b = data_pb2.ItemData(ID=423, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=4, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    f5b.itemData.extend([hbow5, fal5b, sh5b])
    p5b.InvBody[EquipSlot.LEFTHAND] = hbow5.ID
    p5b.InvList[0] = fal5b.ID
    p5b.InvList[1] = sh5b.ID
    p5b.InvGrid[0] = fal5b.ID + 1
    p5b.InvGrid[1] = sh5b.ID + 1
    assert rm5b.maybe_maintain_equipment(f5b, cfg, in_combat=False) is None


def test_rogue_v6_griswold_no_dup_armor_buckler_first_and_l3_shield_retention() -> None:
    """Rogue v6 buys Buckler before Cloak at Griswold L0 with no duplicate armor buys, and keeps Morning Star + Buckler on L3 over Short Bow (1-4) while switching for a stunlocking Short War Bow."""
    from examples.ironman_bot.town import TownWindowController

    cfg = BotConfig.for_devilutionx()

    # 1. Griswold L0 with Buckler (AC 2, 30g), Cloak (AC 5, 40g), Rags (AC 4, 5g)
    tw = TownWindowController()
    mapper = FogOfWarMapper()
    f_g = _make_bot_frame(currlevel=0, px=50, py=50, hp=45, max_hp=45, hero_class=HeroClass.ROGUE)
    p_g = f_g.playerData[0]
    p_g._pGold = 100
    p_g._pStrength = 20
    p_g._pDexterity = 30
    p_g.InvGrid[:] = [-1] * 40
    f_g.stextflag = 1
    f_g.storeOption.append(StoreOption.BACK)
    buck = data_pb2.ItemData(ID=501, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=2, _iValue=30, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    clk = data_pb2.ItemData(ID=502, _itype=ItemType.LIGHT_ARMOR, _iName="Cloak", _iAC=5, _iValue=40, _iDurability=18, _iMaxDur=18, _iIdentified=True)
    rags = data_pb2.ItemData(ID=503, _itype=ItemType.LIGHT_ARMOR, _iName="Rags", _iAC=4, _iValue=5, _iDurability=6, _iMaxDur=6, _iIdentified=True)
    sbow = data_pb2.ItemData(ID=504, _itype=ItemType.BOW, _iName="Short Bow", _iMinDam=1, _iMaxDam=4, _iDurability=30, _iMaxDur=30, _iIdentified=True)
    f_g.itemData.extend([buck, clk, rags, sbow])
    p_g.InvBody[EquipSlot.LEFTHAND] = sbow.ID
    f_g.storeItems.extend([buck.ID, clk.ID, rags.ID])
    mem_g = mapper.update(f_g)

    cmd_g1 = tw.decide_town(f_g, mapper, mem_g, cfg)
    assert cmd_g1 is not None and cmd_g1.WhichOneof("command") == "buyItem" and cmd_g1.buyItem.ID == buck.ID

    # Move Buckler into InvList, spend 30g -> buys Cloak next
    f_g.storeItems.remove(buck.ID)
    p_g.InvList[0] = buck.ID
    p_g.InvGrid[0] = buck.ID + 1
    p_g._pGold = 70
    cmd_g2 = tw.decide_town(f_g, mapper, mem_g, cfg)
    assert cmd_g2 is not None and cmd_g2.WhichOneof("command") == "buyItem" and cmd_g2.buyItem.ID == clk.ID

    # Move Cloak into InvList, spend 40g -> buys NO duplicate Rags (leaves store!)
    f_g.storeItems.remove(clk.ID)
    p_g.InvList[1] = clk.ID
    p_g.InvGrid[1] = clk.ID + 1
    p_g._pGold = 30
    cmd_g3 = tw.decide_town(f_g, mapper, mem_g, cfg)
    assert cmd_g3 is None or cmd_g3.WhichOneof("command") != "buyItem"

    # 2a. L3 Rogue (clvl 4, DEX 38) holding Morning Star (1-10) + Buckler (AC 4) + Short Bow (1-4) keeps Shield+1H
    rm_l3 = EpsilonResourceManager()
    f_l3 = _make_bot_frame(currlevel=3, px=10, py=10, hp=50, max_hp=53, hero_class=HeroClass.ROGUE)
    p_l3 = f_l3.playerData[0]
    p_l3._pLevel = 4
    p_l3._pStrength = 30
    p_l3._pDexterity = 38
    p_l3.InvGrid[:] = [-1] * 40
    mstar_l3 = data_pb2.ItemData(ID=511, _itype=ItemType.MACE, _iName="Morning Star", _iMinDam=1, _iMaxDam=10, _iMinStr=26, _iDurability=40, _iMaxDur=40, _iIdentified=True)
    buck_l3 = data_pb2.ItemData(ID=512, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=4, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    sbow_l3 = data_pb2.ItemData(ID=513, _itype=ItemType.BOW, _iName="Short Bow", _iMinDam=1, _iMaxDam=4, _iDurability=30, _iMaxDur=30, _iIdentified=True)
    f_l3.itemData.extend([mstar_l3, buck_l3, sbow_l3])
    p_l3.InvBody[EquipSlot.LEFTHAND] = mstar_l3.ID
    p_l3.InvBody[EquipSlot.RIGHTHAND] = buck_l3.ID
    p_l3.InvList[0] = sbow_l3.ID
    p_l3.InvGrid[0] = sbow_l3.ID + 1
    assert rm_l3.maybe_maintain_equipment(f_l3, cfg, in_combat=False) is None

    # 2b. L3 Rogue holding a high-raw-damage stunlocking Short War Bow (4-8, +50% dam) switches to Bow
    rm_swb = EpsilonResourceManager()
    f_swb = _make_bot_frame(currlevel=3, px=10, py=10, hp=50, max_hp=53, hero_class=HeroClass.ROGUE)
    p_swb = f_swb.playerData[0]
    p_swb._pLevel = 4
    p_swb._pStrength = 30
    p_swb._pDexterity = 38
    p_swb.InvGrid[:] = [-1] * 40
    mstar_swb = data_pb2.ItemData(ID=521, _itype=ItemType.MACE, _iName="Morning Star", _iMinDam=1, _iMaxDam=10, _iMinStr=26, _iDurability=40, _iMaxDur=40, _iIdentified=True)
    buck_swb = data_pb2.ItemData(ID=522, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=4, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    swb = data_pb2.ItemData(ID=523, _itype=ItemType.BOW, _iName="Short War Bow", _iMinDam=4, _iMaxDam=8, _iPLDam=50, _iMagical=ItemQuality.MAGIC, _iDurability=55, _iMaxDur=55, _iIdentified=True)
    f_swb.itemData.extend([mstar_swb, buck_swb, swb])
    p_swb.InvBody[EquipSlot.LEFTHAND] = mstar_swb.ID
    p_swb.InvBody[EquipSlot.RIGHTHAND] = buck_swb.ID
    p_swb.InvList[0] = swb.ID
    p_swb.InvGrid[0] = swb.ID + 1
    cmd_swb = rm_swb.maybe_maintain_equipment(f_swb, cfg, in_combat=False)
    assert cmd_swb is not None
    acts_swb = [cmd_swb, *rm_swb.pending_actions]
    assert any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == swb.ID for a in acts_swb)


def test_rogue_v7_no_firebolt_melee_buckler_ac2_shaman_shortbow_and_mana_for_heal() -> None:
    """Rogue v7 disables Firebolt caster mode, equips Buckler AC 2 on L2, ignores Short Bow for Shamans, blocks Mace->Dagger swaps, and drinks belt Mana potion in PM_GOTHIT when HEALING needs mana."""
    cfg = BotConfig.for_devilutionx()

    # 1. Shield+1H Rogue knowing Firebolt & Charged Bolt has can_cast=False and attacks in melee (not castMonster)
    mapper1 = FogOfWarMapper()
    combat1 = TacticalCombatController()
    f1 = _make_bot_frame(currlevel=2, px=10, py=10, hp=49, max_hp=49, hero_class=HeroClass.ROGUE)
    for x in range(8, 15):
        for y in range(8, 15):
            f1.dPiece.add(x=x, y=y, solid=False, type=1)
    p1 = f1.playerData[0]
    p1._pMemSpells = (1 << (SpellID.FIREBOLT - 1)) | (1 << (SpellID.CHARGED_BOLT - 1))
    p1._pMana = display_to_raw_hp(28)
    p1._pMaxMana = display_to_raw_hp(28)
    mace1 = data_pb2.ItemData(ID=601, _itype=ItemType.MACE, _iName="Mace", _iMinDam=1, _iMaxDam=8, _iDurability=32, _iMaxDur=32, _iIdentified=True)
    sh1 = data_pb2.ItemData(ID=602, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=4, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    f1.itemData.extend([mace1, sh1])
    p1.InvBody[EquipSlot.LEFTHAND] = mace1.ID
    p1.InvBody[EquipSlot.RIGHTHAND] = sh1.ID
    f1.monsterData.add(index=1, name="Skeleton", x=11, y=10)
    assert combat1._has_ranged_option(f1, p1, items_by_id={601: mace1, 602: sh1}) == (False, False)
    mem1 = mapper1.update(f1)
    cmd1 = combat1.decide_combat(f1, mapper1, mem1, cfg)
    assert cmd1 is not None and cmd1.WhichOneof("command") == "attackMonster"

    # 2. L2 Rogue with Buckler (AC 2) + Sabre (1-8) + Short Bow (1-4) switches to Sabre + Buckler
    rm2 = EpsilonResourceManager()
    f2 = _make_bot_frame(currlevel=2, px=10, py=10, hp=49, max_hp=49, hero_class=HeroClass.ROGUE)
    p2 = f2.playerData[0]
    p2._pLevel = 3
    p2._pStrength = 22
    p2._pDexterity = 40
    p2.InvGrid[:] = [-1] * 40
    sbow2 = data_pb2.ItemData(ID=611, _itype=ItemType.BOW, _iName="Short Bow", _iMinDam=1, _iMaxDam=4, _iDurability=21, _iMaxDur=30, _iIdentified=True)
    sabre2 = data_pb2.ItemData(ID=612, _itype=ItemType.SWORD, _iName="Sabre", _iMinDam=1, _iMaxDam=8, _iMinStr=17, _iDurability=45, _iMaxDur=45, _iIdentified=True)
    buck2 = data_pb2.ItemData(ID=613, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=2, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    f2.itemData.extend([sbow2, sabre2, buck2])
    p2.InvBody[EquipSlot.LEFTHAND] = sbow2.ID
    p2.InvList[0] = sabre2.ID
    p2.InvList[1] = buck2.ID
    p2.InvGrid[0] = sabre2.ID + 1
    p2.InvGrid[1] = buck2.ID + 1
    cmd2 = rm2.maybe_maintain_equipment(f2, cfg, in_combat=False)
    assert cmd2 is not None
    acts2 = [cmd2, *rm2.pending_actions]
    assert any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == sabre2.ID for a in acts2)

    # 3. L2 Rogue with Mace + Buckler + Short Bow (1-4) seeing a Fallen Shaman stays on Mace + Buckler
    rm3 = EpsilonResourceManager()
    f3 = _make_bot_frame(currlevel=2, px=10, py=10, hp=49, max_hp=49, hero_class=HeroClass.ROGUE)
    p3 = f3.playerData[0]
    p3._pLevel = 3
    p3._pStrength = 25
    p3._pDexterity = 40
    p3.InvGrid[:] = [-1] * 40
    mace3 = data_pb2.ItemData(ID=621, _itype=ItemType.MACE, _iName="Mace", _iMinDam=1, _iMaxDam=8, _iMinStr=16, _iDurability=20, _iMaxDur=32, _iIdentified=True)
    buck3 = data_pb2.ItemData(ID=622, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=5, _iDurability=13, _iMaxDur=16, _iIdentified=True)
    sbow3 = data_pb2.ItemData(ID=623, _itype=ItemType.BOW, _iName="Short Bow", _iMinDam=1, _iMaxDam=4, _iDurability=28, _iMaxDur=30, _iIdentified=True)
    f3.itemData.extend([mace3, buck3, sbow3])
    p3.InvBody[EquipSlot.LEFTHAND] = mace3.ID
    p3.InvBody[EquipSlot.RIGHTHAND] = buck3.ID
    p3.InvList[0] = sbow3.ID
    p3.InvGrid[0] = sbow3.ID + 1
    f3.monsterData.add(index=1, name="Fallen Shaman", x=14, y=10)
    assert rm3.maybe_maintain_equipment(f3, cfg, in_combat=True, active_monsters=list(f3.monsterData)) is None

    # 4. Shield Rogue with Mace (1-8) and Dagger (1-4) facing Scavenger on L2 does NOT swap to Dagger
    rm4 = EpsilonResourceManager()
    f4 = _make_bot_frame(currlevel=2, px=10, py=10, hp=49, max_hp=49, hero_class=HeroClass.ROGUE)
    p4 = f4.playerData[0]
    p4._pLevel = 4
    p4._pStrength = 25
    p4._pDexterity = 40
    p4.InvGrid[:] = [-1] * 40
    mace4 = data_pb2.ItemData(ID=631, _itype=ItemType.MACE, _iName="Mace", _iMinDam=1, _iMaxDam=8, _iMinStr=16, _iDurability=18, _iMaxDur=32, _iIdentified=True)
    buck4 = data_pb2.ItemData(ID=632, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=4, _iDurability=10, _iMaxDur=16, _iIdentified=True)
    dag4 = data_pb2.ItemData(ID=633, _itype=ItemType.SWORD, _iName="Dagger", _iMinDam=1, _iMaxDam=4, _iDurability=12, _iMaxDur=16, _iIdentified=True)
    f4.itemData.extend([mace4, buck4, dag4])
    p4.InvBody[EquipSlot.LEFTHAND] = mace4.ID
    p4.InvBody[EquipSlot.RIGHTHAND] = buck4.ID
    p4.InvList[0] = dag4.ID
    p4.InvGrid[0] = dag4.ID + 1
    f4.monsterData.add(index=1, name="Scavenger", x=13, y=10)
    assert rm4.maybe_maintain_equipment(f4, cfg, in_combat=True, active_monsters=list(f4.monsterData)) is None

    # 5. Shield Rogue with HEALING memorized, 0 mana, 0 heal pots, PM_GOTHIT, and belt Potion of Mana drinks it
    rm5 = EpsilonResourceManager()
    f5 = _make_bot_frame(currlevel=2, px=10, py=10, hp=25, max_hp=49, hero_class=HeroClass.ROGUE)
    p5 = f5.playerData[0]
    from dait.constants import PlayerMode

    p5._pmode = PlayerMode.PM_GOTHIT
    p5._pMemSpells = 1 << (SpellID.HEALING - 1)
    p5._pMana = 0
    p5._pMaxMana = display_to_raw_hp(30)
    sh5 = data_pb2.ItemData(ID=641, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=4, _iDurability=10, _iMaxDur=16, _iIdentified=True)
    mpot = data_pb2.ItemData(ID=642, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_MANA, _iName="Potion of Mana")
    f5.itemData.extend([sh5, mpot])
    p5.InvBody[EquipSlot.RIGHTHAND] = sh5.ID
    p5.SpdList[0] = mpot.ID
    f5.monsterData.add(index=1, name="Skeleton", x=11, y=10)
    cmd5 = rm5.maybe_drink_potion(f5, cfg, active_monsters=list(f5.monsterData))
    assert cmd5 is not None and cmd5.WhichOneof("command") == "useBeltItem" and cmd5.useBeltItem.slot == 0


def test_rogue_v8_premelee_spell_sniping_longbow_l2_club_guard_and_griswold_robe() -> None:
    """Rogue v8 snipes with spells when adj==0 (reserving Healing mana), keeps Long Bow on L2, blocks Sabre->Club swap, and buys Robe before Buckler when Buckler locks out Robe."""
    from dait.constants import StoreOption
    from examples.ironman_bot.town import TownWindowController

    cfg = BotConfig.for_devilutionx()

    # 1a. Shield+1H Rogue with Holy Bolt at dist==4, adj==0, ample mana -> casts/selects Holy Bolt while _has_ranged_option stays (False, False)
    mapper1 = FogOfWarMapper()
    combat1 = TacticalCombatController()
    f1 = _make_bot_frame(currlevel=2, px=10, py=10, hp=49, max_hp=49, hero_class=HeroClass.ROGUE)
    for x in range(8, 17):
        for y in range(8, 15):
            f1.dPiece.add(x=x, y=y, solid=False, type=1)
    p1 = f1.playerData[0]
    p1._pMemSpells = (1 << (SpellID.HOLY_BOLT - 1)) | (1 << (SpellID.HEALING - 1))
    p1._pMana = display_to_raw_hp(25)
    p1._pMaxMana = display_to_raw_hp(30)
    mace1 = data_pb2.ItemData(ID=701, _itype=ItemType.MACE, _iName="Mace", _iMinDam=1, _iMaxDam=8, _iDurability=32, _iMaxDur=32, _iIdentified=True)
    sh1 = data_pb2.ItemData(ID=702, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=4, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    f1.itemData.extend([mace1, sh1])
    p1.InvBody[EquipSlot.LEFTHAND] = mace1.ID
    p1.InvBody[EquipSlot.RIGHTHAND] = sh1.ID
    f1.monsterData.add(index=1, name="Skeleton", x=14, y=10)
    assert combat1._has_ranged_option(f1, p1, items_by_id={701: mace1, 702: sh1}) == (False, False)
    mem1 = mapper1.update(f1)
    cmd1 = combat1.decide_combat(f1, mapper1, mem1, cfg)
    assert cmd1 is not None and cmd1.WhichOneof("command") in {"setSpell", "castMonster"}
    if cmd1.WhichOneof("command") == "setSpell":
        assert cmd1.setSpell.spellID == SpellID.HOLY_BOLT
        p1._pRSpell = SpellID.HOLY_BOLT
        p1._pRsplType = SpellType.SPELL
        cmd1b = combat1.decide_combat(f1, mapper1, mem1, cfg)
        assert cmd1b is not None and cmd1b.WhichOneof("command") == "castMonster"

    # 1b. With HEALING memorized, hp_pct < 0.85, and mana == 15 (< 7 + 12), Rogue reserves mana and does NOT cast
    p1._pHitPoints = display_to_raw_hp(35)
    p1._pMana = display_to_raw_hp(15)
    cmd1_res = combat1.decide_combat(f1, mapper1, mem1, cfg)
    assert cmd1_res is None or cmd1_res.WhichOneof("command") not in {"setSpell", "castMonster"}

    # 1c. At dist == 1, Shield+1H Rogue attacks in melee (never drops shield block to cast)
    f1_adj = _make_bot_frame(currlevel=2, px=10, py=10, hp=49, max_hp=49, hero_class=HeroClass.ROGUE)
    for x in range(8, 17):
        for y in range(8, 15):
            f1_adj.dPiece.add(x=x, y=y, solid=False, type=1)
    p1a = f1_adj.playerData[0]
    p1a._pMemSpells = (1 << (SpellID.HOLY_BOLT - 1)) | (1 << (SpellID.FIREBOLT - 1))
    p1a._pMana = display_to_raw_hp(30)
    p1a._pMaxMana = display_to_raw_hp(30)
    f1_adj.itemData.extend([mace1, sh1])
    p1a.InvBody[EquipSlot.LEFTHAND] = mace1.ID
    p1a.InvBody[EquipSlot.RIGHTHAND] = sh1.ID
    f1_adj.monsterData.add(index=1, name="Skeleton", x=11, y=10)
    mem1a = mapper1.update(f1_adj)
    cmd1a = combat1.decide_combat(f1_adj, mapper1, mem1a, cfg)
    assert cmd1a is not None and cmd1a.WhichOneof("command") == "attackMonster"

    # 2. L2 Rogue holding a stunlocking Composite Bow (3-6, +50% dam) + Sabre (1-8) + Buckler (AC 5) keeps Bow equipped
    rm2 = EpsilonResourceManager()
    f2 = _make_bot_frame(currlevel=2, px=10, py=10, hp=49, max_hp=49, hero_class=HeroClass.ROGUE)
    p2 = f2.playerData[0]
    p2._pLevel = 4
    p2._pStrength = 25
    p2._pDexterity = 40
    p2.InvGrid[:] = [-1] * 40
    lbow2 = data_pb2.ItemData(ID=711, _itype=ItemType.BOW, _iName="Composite Bow", _iMinDam=3, _iMaxDam=6, _iPLDam=50, _iMagical=ItemQuality.MAGIC, _iDurability=45, _iMaxDur=45, _iIdentified=True)
    sabre2 = data_pb2.ItemData(ID=712, _itype=ItemType.SWORD, _iName="Sabre", _iMinDam=1, _iMaxDam=8, _iMinStr=17, _iDurability=45, _iMaxDur=45, _iIdentified=True)
    buck2 = data_pb2.ItemData(ID=713, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=5, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    f2.itemData.extend([lbow2, sabre2, buck2])
    p2.InvBody[EquipSlot.LEFTHAND] = lbow2.ID
    p2.InvList[0] = sabre2.ID
    p2.InvList[1] = buck2.ID
    p2.InvGrid[0] = sabre2.ID + 1
    p2.InvGrid[1] = buck2.ID + 1
    assert rm2.maybe_maintain_equipment(f2, cfg, in_combat=False) is None

    # 3. Shield Rogue with Sabre (1-8) + Club (1-6, 20 dur) facing Skeleton on L1 does NOT swap to Club
    rm3 = EpsilonResourceManager()
    f3 = _make_bot_frame(currlevel=1, px=10, py=10, hp=45, max_hp=45, hero_class=HeroClass.ROGUE)
    p3 = f3.playerData[0]
    p3._pLevel = 2
    p3._pStrength = 20
    p3._pDexterity = 35
    p3.InvGrid[:] = [-1] * 40
    sabre3 = data_pb2.ItemData(ID=721, _itype=ItemType.SWORD, _iName="Sabre", _iMinDam=1, _iMaxDam=8, _iMinStr=17, _iDurability=40, _iMaxDur=45, _iIdentified=True)
    buck3 = data_pb2.ItemData(ID=722, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=5, _iDurability=14, _iMaxDur=16, _iIdentified=True)
    club3 = data_pb2.ItemData(ID=723, _itype=ItemType.MACE, _iName="Club", _iMinDam=1, _iMaxDam=6, _iDurability=20, _iMaxDur=20, _iIdentified=True)
    f3.itemData.extend([sabre3, buck3, club3])
    p3.InvBody[EquipSlot.LEFTHAND] = sabre3.ID
    p3.InvBody[EquipSlot.RIGHTHAND] = buck3.ID
    p3.InvList[0] = club3.ID
    p3.InvGrid[0] = club3.ID + 1
    f3.monsterData.add(index=1, name="Skeleton", x=13, y=10)
    assert rm3.maybe_maintain_equipment(f3, cfg, in_combat=True, active_monsters=list(f3.monsterData)) is None

    # 4. Griswold L0 with gold=100, Buckler (30g, AC 5), Robe (75g, AC 6), Rags (5g, AC 2): buys Robe first
    tw = TownWindowController()
    mapper_g = FogOfWarMapper()
    f_g = _make_bot_frame(currlevel=0, px=10, py=10, hp=45, max_hp=45, hero_class=HeroClass.ROGUE)
    p_g = f_g.playerData[0]
    p_g._pGold = 100
    p_g.InvGrid[:] = [-1] * 40
    buck = data_pb2.ItemData(ID=731, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=5, _iValue=30, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    robe = data_pb2.ItemData(ID=732, _itype=ItemType.LIGHT_ARMOR, _iName="Robe", _iAC=6, _iValue=75, _iDurability=24, _iMaxDur=24, _iIdentified=True)
    rags = data_pb2.ItemData(ID=733, _itype=ItemType.LIGHT_ARMOR, _iName="Rags", _iAC=2, _iValue=5, _iDurability=6, _iMaxDur=6, _iIdentified=True)
    f_g.itemData.extend([buck, robe, rags])
    f_g.stextflag = 1
    f_g.storeOption.append(StoreOption.BACK)
    f_g.storeItems.extend([buck.ID, robe.ID, rags.ID])
    mem_g = mapper_g.update(f_g)
    cmd_g = tw.decide_town(f_g, mapper_g, mem_g, cfg)
    assert cmd_g is not None and cmd_g.WhichOneof("command") == "buyItem" and cmd_g.buyItem.ID == robe.ID


def test_rogue_v9_black_death_shield_guard_shaman_pullback_str26_and_club_prior() -> None:
    """Rogue v9 keeps Shield vs BD+ranged or BD+Holy Bolt, overrides Healing reserve for BD Holy Bolt, pulls back from Shaman in 10 ticks, favors Short Sword over Club on fresh L2, and takes STR 26 at DEX 45."""
    from dait.constants import StatCommand
    from examples.ironman_bot.inventory import KnapsackManager

    cfg = BotConfig.for_devilutionx()

    # 1a. Shield+1H Rogue facing Black Death + Corpse Bow does NOT drop Shield for Short Bow
    rm1 = EpsilonResourceManager()
    f1 = _make_bot_frame(currlevel=3, px=10, py=10, hp=53, max_hp=53, hero_class=HeroClass.ROGUE)
    p1 = f1.playerData[0]
    p1._pLevel = 5
    p1._pStrength = 26
    p1._pDexterity = 45
    p1.InvGrid[:] = [-1] * 40
    mstar = data_pb2.ItemData(ID=801, _itype=ItemType.MACE, _iName="Morning Star", _iMinDam=1, _iMaxDam=10, _iMinStr=26, _iDurability=35, _iMaxDur=40, _iIdentified=True)
    buck = data_pb2.ItemData(ID=802, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=4, _iDurability=12, _iMaxDur=16, _iIdentified=True)
    sbow = data_pb2.ItemData(ID=803, _itype=ItemType.BOW, _iName="Short Bow", _iMinDam=1, _iMaxDam=4, _iDurability=28, _iMaxDur=30, _iIdentified=True)
    f1.itemData.extend([mstar, buck, sbow])
    p1.InvBody[EquipSlot.LEFTHAND] = mstar.ID
    p1.InvBody[EquipSlot.RIGHTHAND] = buck.ID
    p1.InvList[0] = sbow.ID
    p1.InvGrid[0] = sbow.ID + 1
    f1.monsterData.add(index=1, name="Black Death", x=13, y=10)
    f1.monsterData.add(index=2, name="Corpse Bow", x=15, y=10)
    assert rm1.maybe_maintain_equipment(f1, cfg, in_combat=True, active_monsters=list(f1.monsterData)) is None

    # 1b. Facing lone Black Death with Holy Bolt and mana==10 (even with HEALING & hp<0.85): stays Shield+1H and casts Holy Bolt
    f1b = _make_bot_frame(currlevel=3, px=10, py=10, hp=35, max_hp=53, hero_class=HeroClass.ROGUE)
    for x in range(8, 17):
        for y in range(8, 15):
            f1b.dPiece.add(x=x, y=y, solid=False, type=1)
    p1b = f1b.playerData[0]
    p1b._pLevel = 5
    p1b._pStrength = 26
    p1b._pDexterity = 45
    p1b._pMemSpells = (1 << (SpellID.HOLY_BOLT - 1)) | (1 << (SpellID.HEALING - 1))
    p1b._pMana = display_to_raw_hp(10)
    p1b._pMaxMana = display_to_raw_hp(30)
    p1b.InvGrid[:] = [-1] * 40
    f1b.itemData.extend([mstar, buck, sbow])
    p1b.InvBody[EquipSlot.LEFTHAND] = mstar.ID
    p1b.InvBody[EquipSlot.RIGHTHAND] = buck.ID
    p1b.InvList[0] = sbow.ID
    p1b.InvGrid[0] = sbow.ID + 1
    f1b.monsterData.add(index=1, name="Black Death", x=14, y=10)
    assert rm1.maybe_maintain_equipment(f1b, cfg, in_combat=True, active_monsters=list(f1b.monsterData)) is None

    mapper_bd = FogOfWarMapper()
    combat_bd = TacticalCombatController()
    mem_bd = mapper_bd.update(f1b)
    cmd_bd = combat_bd.decide_combat(f1b, mapper_bd, mem_bd, cfg)
    assert cmd_bd is not None and cmd_bd.WhichOneof("command") == "setSpell" and cmd_bd.setSpell.spellID == SpellID.HOLY_BOLT

    # 2. Rogue Shaman stall pullback triggers at 10 ticks and sets _shaman_stall_ticks=6 when still <=6 tiles from Shaman
    mapper_sh = FogOfWarMapper()
    combat_sh = TacticalCombatController()
    f_sh = _make_bot_frame(currlevel=2, px=19, py=12, hp=45, max_hp=49, hero_class=HeroClass.ROGUE)
    for x in range(15, 26):
        for y in range(10, 15):
            solid = y in (10, 14) or (x >= 19 and y != 12)
            f_sh.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    p_sh = f_sh.playerData[0]
    mace_sh = data_pb2.ItemData(ID=811, _itype=ItemType.MACE, _iName="Mace", _iMinDam=1, _iMaxDam=8, _iDurability=32, _iMaxDur=32, _iIdentified=True)
    sh_sh = data_pb2.ItemData(ID=812, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=4, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    f_sh.itemData.extend([mace_sh, sh_sh])
    p_sh.InvBody[EquipSlot.LEFTHAND] = mace_sh.ID
    p_sh.InvBody[EquipSlot.RIGHTHAND] = sh_sh.ID
    f_sh.monsterData.add(index=1, name="Fallen One", x=20, y=12)
    f_sh.monsterData.add(index=2, name="Fallen Shaman", x=23, y=12)
    mem_sh = mapper_sh.update(f_sh)
    combat_sh._shaman_stall_pos = (19, 12)
    combat_sh._shaman_stall_ticks = 15
    cmd_sh = combat_sh.decide_combat(f_sh, mapper_sh, mem_sh, cfg)
    assert cmd_sh is not None and cmd_sh.WhichOneof("command") == "move" and cmd_sh.move.targetX < 19
    assert combat_sh._shaman_stall_ticks == 10

    # 3. Fresh L2 floor (total < 4): Rogue holding Short Sword (2-6) does NOT swap to Club (1-6)
    rm_p = EpsilonResourceManager()
    f_p = _make_bot_frame(currlevel=2, px=10, py=10, hp=49, max_hp=49, hero_class=HeroClass.ROGUE)
    p_p = f_p.playerData[0]
    p_p._pLevel = 3
    p_p._pStrength = 22
    p_p._pDexterity = 40
    p_p.InvGrid[:] = [-1] * 40
    club_p = data_pb2.ItemData(ID=821, _itype=ItemType.MACE, _iName="Club", _iMinDam=1, _iMaxDam=6, _iDurability=20, _iMaxDur=20, _iIdentified=True)
    ss_p = data_pb2.ItemData(ID=822, _itype=ItemType.SWORD, _iName="Short Sword", _iMinDam=2, _iMaxDam=6, _iMinStr=18, _iDurability=24, _iMaxDur=24, _iIdentified=True)
    buck_p = data_pb2.ItemData(ID=823, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=4, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    f_p.itemData.extend([club_p, ss_p, buck_p])
    p_p.InvBody[EquipSlot.LEFTHAND] = ss_p.ID
    p_p.InvBody[EquipSlot.RIGHTHAND] = buck_p.ID
    p_p.InvList[0] = club_p.ID
    p_p.InvGrid[0] = club_p.ID + 1
    assert rm_p.maybe_maintain_equipment(f_p, cfg, in_combat=False) is None

    # 4. Rogue stat allocation: DEX=45, STR=20 -> ADDSTR; DEX=40, STR=20 -> ADDDEX
    km = KnapsackManager()
    f_s1 = _make_bot_frame(currlevel=2, px=10, py=10, hp=49, max_hp=49, hero_class=HeroClass.ROGUE)
    ps1 = f_s1.playerData[0]
    ps1._pBaseDex = 45
    ps1._pDexterity = 45
    ps1._pBaseStr = 20
    ps1._pStrength = 20
    ps1._pStatPts = 5
    cs1 = km.maybe_allocate_stat(f_s1)
    assert cs1 is not None and cs1.increaseStat.stat == StatCommand.ADDSTR

    ps1._pBaseDex = 40
    ps1._pDexterity = 40
    cs2 = km.maybe_allocate_stat(f_s1)
    assert cs2 is not None and cs2.increaseStat.stat == StatCommand.ADDDEX


def test_rogue_v10_pre_engage_swap_hook_and_no_adj_heal_interrupt_loop() -> None:
    """Rogue v10 runs pre-engage swaps & shield equips through IronmanExampleBot.decide(), never loops HEALING vs Uniques, and backs off after an interrupted adj HEALING cast."""
    from dait.constants import PlayerMode

    cfg = BotConfig.for_devilutionx()

    # 1. Full IronmanExampleBot.decide(): Shield+1H Rogue approaching Scavenger at dist==3 swaps Morning Star -> Sabre
    bot1 = IronmanExampleBot(config=cfg)
    f1 = _make_bot_frame(currlevel=3, px=10, py=10, hp=53, max_hp=53, hero_class=HeroClass.ROGUE)
    for x in range(8, 16):
        for y in range(8, 13):
            f1.dPiece.add(x=x, y=y, solid=False, type=1)
    p1 = f1.playerData[0]
    p1._pLevel = 5
    p1._pStrength = 26
    p1._pDexterity = 45
    p1.InvGrid[:] = [-1] * 40
    mstar = data_pb2.ItemData(ID=901, _itype=ItemType.MACE, _iName="Morning Star", _iMinDam=1, _iMaxDam=10, _iMinStr=26, _iDurability=35, _iMaxDur=40, _iIdentified=True)
    sabre = data_pb2.ItemData(ID=902, _itype=ItemType.SWORD, _iName="Sabre", _iMinDam=1, _iMaxDam=8, _iMinStr=17, _iDurability=40, _iMaxDur=45, _iIdentified=True)
    buck = data_pb2.ItemData(ID=903, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=4, _iDurability=14, _iMaxDur=16, _iIdentified=True)
    f1.itemData.extend([mstar, sabre, buck])
    p1.InvBody[EquipSlot.LEFTHAND] = mstar.ID
    p1.InvBody[EquipSlot.RIGHTHAND] = buck.ID
    p1.InvList[0] = sabre.ID
    p1.InvGrid[0] = sabre.ID + 1
    f1.monsterData.add(index=1, name="Scavenger", x=13, y=10)
    cmds1 = bot1.decide(f1)
    assert cmds1
    all1 = [*cmds1, *bot1.resources.pending_actions]
    assert any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == sabre.ID for a in all1)

    # 2. Full IronmanExampleBot.decide(): Rogue holding Mace with empty RIGHTHAND & Buckler in bag equips Buckler at dist==3
    bot2 = IronmanExampleBot(config=cfg)
    f2 = _make_bot_frame(currlevel=2, px=10, py=10, hp=49, max_hp=49, hero_class=HeroClass.ROGUE)
    for x in range(8, 16):
        for y in range(8, 13):
            f2.dPiece.add(x=x, y=y, solid=False, type=1)
    p2 = f2.playerData[0]
    p2._pLevel = 3
    p2._pStrength = 25
    p2._pDexterity = 40
    p2.InvGrid[:] = [-1] * 40
    mace2 = data_pb2.ItemData(ID=911, _itype=ItemType.MACE, _iName="Mace", _iMinDam=1, _iMaxDam=8, _iDurability=30, _iMaxDur=32, _iIdentified=True)
    buck2 = data_pb2.ItemData(ID=912, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=4, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    f2.itemData.extend([mace2, buck2])
    p2.InvBody[EquipSlot.LEFTHAND] = mace2.ID
    p2.InvList[0] = buck2.ID
    p2.InvGrid[0] = buck2.ID + 1
    f2.monsterData.add(index=1, name="Skeleton", x=13, y=10)
    cmds2 = bot2.decide(f2)
    assert cmds2
    all2 = [*cmds2, *bot2.resources.pending_actions]
    assert any(a.WhichOneof("command") == "putInCursor" and a.putInCursor.ID == buck2.ID for a in all2)

    # 3a. Shield+1H Rogue at adj==1 against Unique Ashwing with HEALING & 0 pots does NOT castXY
    rm3 = EpsilonResourceManager()
    f3 = _make_bot_frame(currlevel=3, px=10, py=10, hp=25, max_hp=55, hero_class=HeroClass.ROGUE)
    p3 = f3.playerData[0]
    p3._pMemSpells = 1 << (SpellID.HEALING - 1)
    p3._pRSpell = SpellID.HEALING
    p3._pRsplType = SpellType.SPELL
    p3._pMana = display_to_raw_hp(30)
    p3._pMaxMana = display_to_raw_hp(35)
    f3.itemData.extend([mstar, buck])
    p3.InvBody[EquipSlot.LEFTHAND] = mstar.ID
    p3.InvBody[EquipSlot.RIGHTHAND] = buck.ID
    f3.monsterData.add(index=1, name="Ashwing the Unclean", unique=True, x=11, y=10)
    cmd3u = rm3.maybe_drink_potion(f3, cfg, active_monsters=list(f3.monsterData))
    assert cmd3u is None or cmd3u.WhichOneof("command") != "castXY"

    # 3b. Interrupted adj==1 HEALING cast against normal Skeleton sets _heal_cast_interrupt_cd > 0 and blocks re-cast
    rm4 = EpsilonResourceManager()
    f4 = _make_bot_frame(currlevel=2, px=10, py=10, hp=22, max_hp=51, hero_class=HeroClass.ROGUE)
    p4 = f4.playerData[0]
    p4._pmode = PlayerMode.PM_STAND
    p4._pMemSpells = 1 << (SpellID.HEALING - 1)
    p4._pRSpell = SpellID.HEALING
    p4._pRsplType = SpellType.SPELL
    p4._pMana = display_to_raw_hp(30)
    p4._pMaxMana = display_to_raw_hp(30)
    f4.itemData.extend([mstar, buck])
    p4.InvBody[EquipSlot.LEFTHAND] = mstar.ID
    p4.InvBody[EquipSlot.RIGHTHAND] = buck.ID
    f4.monsterData.add(index=1, name="Skeleton", x=11, y=10)
    cmd4a = rm4.maybe_drink_potion(f4, cfg, active_monsters=list(f4.monsterData))
    assert cmd4a is not None and cmd4a.WhichOneof("command") == "castXY"
    assert rm4._last_heal_cast_adj_mana == 30
    # Simulate cast interrupted: still PM_STAND with mana == 30
    rm4._heal_cast_cooldown = 0
    cmd4b = rm4.maybe_drink_potion(f4, cfg, active_monsters=list(f4.monsterData))
    assert rm4._heal_cast_interrupt_cd > 0
    assert cmd4b is None or cmd4b.WhichOneof("command") != "castXY"


def test_rogue_v12_doorway_hold_shaman_breaker_corridor_guard_and_spare_buckler() -> None:
    """Rogue v12 holds 1-tile doorways with Bow, rushes Shamans during the Fallen-flee window, steps sideways via Euclidean pullback when wall-backed, refuses to leave tight corridors into open rooms with 2+ non-Shaman aggro, and picks up a spare Buckler on L2."""
    from examples.ironman_bot.inventory import KnapsackManager

    cfg = BotConfig.for_devilutionx()

    # 1. Bow Rogue in a 1-tile doorway choke with 1 adjacent Skeleton holds the doorway and attacks instead of abandoning it
    mapper1 = FogOfWarMapper()
    combat1 = TacticalCombatController()
    f1 = _make_bot_frame(currlevel=1, px=15, py=10, hp=45, max_hp=45, hero_class=HeroClass.ROGUE)
    for x in range(8, 20):
        for y in range(8, 13):
            solid = y in (8, 12) or (x <= 15 and y != 10)
            f1.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    p1 = f1.playerData[0]
    bow1 = data_pb2.ItemData(ID=951, _itype=ItemType.BOW, _iName="Short Bow", _iMinDam=1, _iMaxDam=4, _iDurability=30, _iMaxDur=30, _iIdentified=True)
    f1.itemData.append(bow1)
    p1.InvBody[EquipSlot.LEFTHAND] = bow1.ID
    f1.monsterData.add(index=1, name="Skeleton", x=16, y=10)
    mem1 = mapper1.update(f1)
    for x in range(10, 16):
        mem1.visited_tiles.add((x, 10))
    cmd1 = combat1.decide_combat(f1, mapper1, mem1, cfg)
    assert cmd1 is not None and cmd1.WhichOneof("command") == "attackMonster" and cmd1.attackMonster.index == 1
    assert combat1.is_retreating is False

    # 2a. Melee Shield+1H Rogue rushes Shaman at dist 4 even with 4 fleeing Fallen Ones at dist >= 4 right after a Fallen kill
    mapper2 = FogOfWarMapper()
    combat2 = TacticalCombatController()
    f2a = _make_bot_frame(currlevel=2, px=15, py=10, hp=49, max_hp=49, hero_class=HeroClass.ROGUE)
    for x in range(10, 25):
        for y in range(5, 16):
            f2a.dPiece.add(x=x, y=y, solid=False, type=1)
    p2a = f2a.playerData[0]
    p2a._pExperience = 1000
    mace2 = data_pb2.ItemData(ID=952, _itype=ItemType.MACE, _iName="Mace", _iMinDam=1, _iMaxDam=8, _iDurability=32, _iMaxDur=32, _iIdentified=True)
    sh2 = data_pb2.ItemData(ID=953, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=4, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    f2a.itemData.extend([mace2, sh2])
    p2a.InvBody[EquipSlot.LEFTHAND] = mace2.ID
    p2a.InvBody[EquipSlot.RIGHTHAND] = sh2.ID
    f2a.monsterData.add(index=10, name="Fallen One", x=16, y=10)
    f2a.monsterData.add(index=11, name="Fallen One", x=19, y=8)
    f2a.monsterData.add(index=12, name="Fallen One", x=19, y=9)
    f2a.monsterData.add(index=13, name="Fallen One", x=19, y=11)
    f2a.monsterData.add(index=14, name="Fallen One", x=19, y=12)
    f2a.monsterData.add(index=15, name="Fallen Shaman", x=19, y=10)
    mem2 = mapper2.update(f2a)
    combat2.decide_combat(f2a, mapper2, mem2, cfg)

    f2b = _make_bot_frame(currlevel=2, px=15, py=10, hp=49, max_hp=49, hero_class=HeroClass.ROGUE)
    for x in range(10, 25):
        for y in range(5, 16):
            f2b.dPiece.add(x=x, y=y, solid=False, type=1)
    p2b = f2b.playerData[0]
    p2b._pExperience = 1085
    f2b.itemData.extend([mace2, sh2])
    p2b.InvBody[EquipSlot.LEFTHAND] = mace2.ID
    p2b.InvBody[EquipSlot.RIGHTHAND] = sh2.ID
    f2b.monsterData.add(index=11, name="Fallen One", x=19, y=8)
    f2b.monsterData.add(index=12, name="Fallen One", x=19, y=9)
    f2b.monsterData.add(index=13, name="Fallen One", x=19, y=11)
    f2b.monsterData.add(index=14, name="Fallen One", x=19, y=12)
    f2b.monsterData.add(index=15, name="Fallen Shaman", x=19, y=10)
    mem2 = mapper2.update(f2b)
    cmd2 = combat2.decide_combat(f2b, mapper2, mem2, cfg)
    assert combat2._fallen_flee_window > 0
    assert cmd2 is not None
    if cmd2.WhichOneof("command") == "attackMonster":
        assert cmd2.attackMonster.index == 15
    else:
        assert cmd2.WhichOneof("command") == "move" and cmd2.move.targetX > 15
        assert combat2._last_target_index == 15

    # 2b. Wall-backed Melee Rogue at (23,6) with Shaman at (23,11) steps sideways along the wall on _shaman_stall_ticks >= 8
    mapper2b = FogOfWarMapper()
    combat2b = TacticalCombatController()
    f2w = _make_bot_frame(currlevel=2, px=23, py=6, hp=45, max_hp=49, hero_class=HeroClass.ROGUE)
    for x in range(20, 27):
        for y in range(5, 13):
            solid = y == 5 or (y == 6 and x not in (22, 23, 24)) or (y == 7 and x != 23)
            f2w.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    p2w = f2w.playerData[0]
    f2w.itemData.extend([mace2, sh2])
    p2w.InvBody[EquipSlot.LEFTHAND] = mace2.ID
    p2w.InvBody[EquipSlot.RIGHTHAND] = sh2.ID
    f2w.monsterData.add(index=21, name="Fallen One", x=23, y=7)
    f2w.monsterData.add(index=22, name="Fallen Shaman", x=23, y=11)
    mem2b = mapper2b.update(f2w)
    combat2b._shaman_stall_pos = (23, 6)
    combat2b._shaman_stall_ticks = 8
    cmd2w = combat2b.decide_combat(f2w, mapper2b, mem2b, cfg)
    assert cmd2w is not None and cmd2w.WhichOneof("command") == "move"
    assert (cmd2w.move.targetX, cmd2w.move.targetY) in ((22, 6), (24, 6))

    # 3. Melee Rogue in tight corridor (cur_open<=3) with 2 Fallen Ones + Shaman does NOT exit into open room (open_c>=4)
    mapper3 = FogOfWarMapper()
    combat3 = TacticalCombatController()
    f3 = _make_bot_frame(currlevel=2, px=19, py=12, hp=45, max_hp=49, hero_class=HeroClass.ROGUE)
    for x in range(15, 26):
        for y in range(9, 16):
            solid = y in (9, 15) or (x >= 19 and y != 12) or (x == 18 and y == 12)
            f3.dPiece.add(x=x, y=y, solid=solid, type=10 if solid else 1)
    p3 = f3.playerData[0]
    mace3 = data_pb2.ItemData(ID=961, _itype=ItemType.MACE, _iName="Mace", _iMinDam=1, _iMaxDam=8, _iDurability=32, _iMaxDur=32, _iIdentified=True)
    sh3 = data_pb2.ItemData(ID=962, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=4, _iDurability=16, _iMaxDur=16, _iIdentified=True)
    f3.itemData.extend([mace3, sh3])
    p3.InvBody[EquipSlot.LEFTHAND] = mace3.ID
    p3.InvBody[EquipSlot.RIGHTHAND] = sh3.ID
    f3.monsterData.add(index=1, name="Fallen One", x=20, y=12)
    f3.monsterData.add(index=2, name="Fallen One", x=21, y=12)
    f3.monsterData.add(index=3, name="Fallen Shaman", x=23, y=12)
    mem3 = mapper3.update(f3)
    combat3._shaman_stall_pos = (19, 12)
    combat3._shaman_stall_ticks = 15
    cmd3 = combat3.decide_combat(f3, mapper3, mem3, cfg)
    assert cmd3 is None or cmd3.WhichOneof("command") != "move" or cmd3.move.targetX >= 19

    # 4. L2 Rogue wearing a Buckler (14/16, max_dur=16) picks up a ground spare Buckler
    km4 = KnapsackManager()
    mapper4 = FogOfWarMapper()
    f4 = _make_bot_frame(currlevel=2, px=10, py=10, hp=49, max_hp=49, hero_class=HeroClass.ROGUE)
    for x in range(8, 15):
        for y in range(8, 15):
            f4.dPiece.add(x=x, y=y, solid=False, type=1)
    p4 = f4.playerData[0]
    p4.InvGrid[:] = [-1] * 40
    eq_b = data_pb2.ItemData(ID=971, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=4, _iDurability=14, _iMaxDur=16, _iIdentified=True)
    gr_b = data_pb2.ItemData(ID=972, _itype=ItemType.SHIELD, _iName="Buckler", _iAC=3, _iDurability=16, _iMaxDur=16, _iIdentified=True, _ix=11, _iy=10)
    f4.itemData.extend([eq_b, gr_b])
    p4.InvBody[EquipSlot.RIGHTHAND] = eq_b.ID
    f4.groundItemID.append(gr_b.ID)
    mem4 = mapper4.update(f4)
    cmd4 = km4.maybe_pickup_loot(f4, mapper4, mem4, cfg)
    assert cmd4 is not None and cmd4.WhichOneof("command") == "getItem" and cmd4.getItem.ID == gr_b.ID







