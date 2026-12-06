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
    TriggerType,
    display_to_raw_hp,
)
from dait.dashboard import render_leaderboard_html
from dait.ledger import LedgerStore
from dait.proto import data_pb2, game_pb2
from dait.proxy import IronmanEvaluatorProxy
from dait.rules import EnforcementMode
from dait.simulator import InteractiveDAPIServer
from examples.ironman_bot.combat import TacticalCombatController
from examples.ironman_bot.config import BotConfig
from examples.ironman_bot.mapper import FogOfWarMapper
from examples.ironman_bot.resources import EpsilonResourceManager
from examples.ironman_bot.run_bot import run_bot_async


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


def test_resource_manager_disciplined_vs_greedy() -> None:
    rm_disc = EpsilonResourceManager()
    rm_greedy = EpsilonResourceManager()
    disc = BotConfig.for_profile("disciplined")
    greedy = BotConfig.for_profile("greedy_baseline")

    # 1. Potion overheal check: at 82% HP, disciplined refuses to drink; greedy drinks!
    f = _make_bot_frame(hp=49, max_hp=60)
    f.itemData.append(data_pb2.ItemData(ID=10, _itype=ItemType.MISC, _iMiscId=ItemMiscId.IMISC_HEAL))
    f.playerData[0].SpdList[0] = 10
    assert rm_disc.maybe_drink_potion(f, disc) is None
    assert rm_greedy.maybe_drink_potion(f, greedy) is not None

    # 2. Cursed blind equip check & durability swap
    f2 = _make_bot_frame(hp=50, max_hp=60)
    f2.itemData.append(data_pb2.ItemData(ID=1, _itype=ItemType.SWORD, _iDurability=4, _iMaxDur=28, _iIdentified=True, _iMinDam=5, _iMaxDam=8))
    f2.itemData.append(data_pb2.ItemData(ID=2, _itype=ItemType.SWORD, _iDurability=24, _iMaxDur=24, _iIdentified=True, _iMinDam=7, _iMaxDam=11))
    f2.itemData.append(data_pb2.ItemData(ID=3, _itype=ItemType.RING, _iMagical=ItemQuality.MAGIC, _iIdentified=False))
    f2.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    f2.playerData[0].InvList[0] = 2
    f2.playerData[0].InvList[1] = 3

    eq_disc = rm_disc.maybe_maintain_equipment(f2, disc)
    assert eq_disc is not None  # triggers swap to backup sword ID=2
    assert any(c.WhichOneof("command") == "putInCursor" and c.putInCursor.ID == 2 for c in [eq_disc, *rm_disc.pending_actions])

    eq_greedy = rm_greedy.maybe_maintain_equipment(f2, greedy)
    assert eq_greedy is not None  # blind-equips unidentified ring ID=3!
    assert any(c.WhichOneof("command") == "putInCursor" and c.putInCursor.ID == 3 for c in [eq_greedy, *rm_greedy.pending_actions])

    # 3. Shrine risk check
    assert rm_disc.should_use_shrine(ObjectId.OBJ_SHRINEL, ShrineType.DIVINE, f2, disc) is True
    assert rm_disc.should_use_shrine(ObjectId.OBJ_GOATSHRINE, ShrineType.SACRED, f2, disc) is False
    assert rm_greedy.should_use_shrine(ObjectId.OBJ_GOATSHRINE, ShrineType.SACRED, f2, greedy) is True


def test_combat_controller_kites_to_doorway_and_avoids_black_death_melee() -> None:
    mapper = FogOfWarMapper()
    combat = TacticalCombatController()
    disc = BotConfig.for_profile("disciplined")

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
    cmd = combat.decide_combat(f, mapper, mem, disc)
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
    cmd_bd = combat.decide_combat(f_bd, mapper, mem_bd, disc)
    assert cmd_bd is not None and cmd_bd.WhichOneof("command") == "move"
    assert cmd_bd.move.targetX < 22  # stepping away from Black Death melee range!


async def _run_interactive_match(
    *,
    seed: int,
    profile: str,
    ledger_path: Path,
    runs_dir: Path,
    hero_class: int = HeroClass.WARRIOR,
    max_ticks: int = 1600,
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
            agent_id=f"test-bot-{profile}",
            agent_version="0.1",
            mode=EnforcementMode.OFFICIAL,
        )
        proxy_task = asyncio.create_task(proxy.serve_one_run(timeout=60.0))
        while proxy.bound_port == 0:
            await asyncio.sleep(0.01)

        await run_bot_async(
            host="127.0.0.1",
            port=proxy.bound_port,
            profile=profile,  # type: ignore[arg-type]
            max_ticks=max_ticks,
        )
        return await proxy_task


@pytest.mark.asyncio
async def test_e2e_example_bot_disciplined_outperforms_greedy_and_passes_harness(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.sqlite"
    runs_dir = tmp_path / "runs"

    disc_depths: list[int] = []
    greedy_depths: list[int] = []
    disc_pot_effs: list[float] = []
    greedy_pot_effs: list[float] = []

    for seed in (101, 202):
        res_disc = await _run_interactive_match(
            seed=seed,
            profile="disciplined",
            ledger_path=ledger_path,
            runs_dir=runs_dir,
            inject_leaks=(seed == 101),
        )
        res_greedy = await _run_interactive_match(
            seed=seed,
            profile="greedy_baseline",
            ledger_path=ledger_path,
            runs_dir=runs_dir,
        )

        # Disciplined bot must comply 100% with Rules #1-#11 (zero violations, zero blocked commands)
        assert res_disc.status in {"DEATH", "VICTORY"}
        assert res_disc.violations_count == 0
        assert res_disc.blocked_commands_count == 0
        assert res_disc.max_depth >= 3
        if seed == 101:
            assert res_disc.sanitization_totals["stripped_triggers"] >= 1

        disc_depths.append(res_disc.max_depth)
        greedy_depths.append(res_greedy.max_depth)
        disc_pot_effs.append(res_disc.autopsy_report.potion_epsilon_efficiency)
        greedy_pot_effs.append(res_greedy.autopsy_report.potion_epsilon_efficiency)

    # Across paired seeds, disciplined Ironman policy outperforms greedy baseline
    assert sum(disc_depths) > sum(greedy_depths)
    assert (sum(disc_pot_effs) / len(disc_pot_effs)) > (sum(greedy_pot_effs) / len(greedy_pot_effs))

    store = LedgerStore(ledger_path)
    ok, errs = store.verify_chain()
    assert ok and errs == []
    lb = store.get_leaderboard(mode="official")
    assert lb[0].agent_id == "test-bot-disciplined"
    assert lb[0].hero_class == "Warrior"
    assert lb[0].best_depth == max(disc_depths)


@pytest.mark.asyncio
async def test_e2e_rogue_and_sorcerer_no_oscillation_and_class_leaderboard(tmp_path: Path) -> None:
    ledger_path = tmp_path / "class_ledger.sqlite"
    runs_dir = tmp_path / "runs"

    res_rogue = await _run_interactive_match(
        seed=101,
        profile="disciplined",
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
        profile="disciplined",
        hero_class=HeroClass.SORCERER,
        ledger_path=ledger_path,
        runs_dir=runs_dir,
        max_ticks=4000,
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
