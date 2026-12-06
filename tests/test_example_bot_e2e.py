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
    Difficulty,
    EquipSlot,
    HeroClass,
    ItemMiscId,
    ItemQuality,
    ItemType,
    ObjectId,
    ShrineType,
    SpellID,
    StoreOption,
    TriggerType,
    display_to_raw_hp,
)
from dait.dashboard import render_leaderboard_html
from dait.ledger import LedgerStore
from dait.proto import data_pb2, game_pb2
from dait.proxy import IronmanEvaluatorProxy
from dait.rules import EnforcementMode
from dait.simulator import InteractiveDAPIServer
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
            mode=EnforcementMode.OFFICIAL,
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
        assert res.status in {"DEATH", "VICTORY"}
        assert res.violations_count == 0
        assert res.blocked_commands_count == 0
        assert res.max_depth >= 12
        if seed == 101:
            assert res.sanitization_totals["stripped_triggers"] >= 1
        depths.append(res.max_depth)

    store = LedgerStore(ledger_path)
    ok, errs = store.verify_chain()
    assert ok and errs == []
    lb = store.get_leaderboard(mode="official")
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
    assert res_rogue.status in {"DEATH", "VICTORY"}
    assert res_rogue.max_depth >= 16
    assert res_rogue.difficulties_beaten >= 1
    assert res_rogue.violations_count == 0
    assert res_rogue.blocked_commands_count == 0

    res_sorc = await _run_interactive_match(
        seed=101,
        hero_class=HeroClass.SORCERER,
        ledger_path=ledger_path,
        runs_dir=runs_dir,
        max_ticks=12000,
    )
    assert res_sorc.status in {"DEATH", "VICTORY"}
    assert res_sorc.max_depth >= 3
    assert res_sorc.violations_count == 0
    assert res_sorc.blocked_commands_count == 0

    store = LedgerStore(ledger_path)
    ok, errs = store.verify_chain()
    assert ok and errs == []

    lb_all = store.get_leaderboard(mode="official")
    assert {e.hero_class for e in lb_all} == {"Rogue", "Sorcerer"}

    lb_rogue = store.get_leaderboard(mode="official", hero_class="Rogue")
    assert len(lb_rogue) == 1
    assert lb_rogue[0].hero_class == "Rogue"
    assert lb_rogue[0].best_depth == res_rogue.max_depth
    assert lb_rogue[0].crowns >= 1

    html = render_leaderboard_html(lb_all, chain_valid=ok, recent_runs=store.list_runs())
    assert "Warrior" in html and "Rogue" in html and "Sorcerer" in html
    assert "Best Depth" in html and "Crowns" in html
    assert "👑" in html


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
