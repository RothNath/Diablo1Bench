"""Live end-to-end TCP Protobuf integration tests across all 5 scenarios + abort + UDP discovery."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from dait.ledger import LedgerStore
from dait.proxy import IronmanEvaluatorProxy, discover_engine_port
from dait.rules import EnforcementMode
from dait.simulator import SCENARIO_NAMES, SyntheticDAPIServer, drive_scenario_client


async def _run_e2e(
    scenario: str,
    tmp_path: Path,
    *,
    abort_after_frames: int | None = None,
) -> tuple:
    ledger_path = tmp_path / "ledger.sqlite"
    async with SyntheticDAPIServer(scenario, host="127.0.0.1", port=0) as sim:
        proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=sim.bound_port,
            listen_host="127.0.0.1",
            listen_port=0,
            ledger_path=ledger_path,
            artifacts_root=tmp_path / "runs",
            agent_id=f"e2e-{scenario}",
            agent_version="0.1",
            mode=EnforcementMode.OFFICIAL,
        )
        proxy_task = asyncio.create_task(proxy.serve_one_run(timeout=15.0))
        while proxy.bound_port == 0:
            await asyncio.sleep(0.01)

        observed = await drive_scenario_client(
            "127.0.0.1",
            proxy.bound_port,
            scenario,
            abort_after_frames=abort_after_frames,
        )
        res = await proxy_task
        return res, observed, sim


@pytest.mark.asyncio
async def test_e2e_echo_15h(tmp_path: Path) -> None:
    res, observed, _ = await _run_e2e("echo_15h", tmp_path)
    assert res.status == "DEATH"
    assert res.max_depth == 14
    assert not res.ironman_clear
    assert res.autopsy_report.proximate_cause == "STUN_LOCK_EMPTY_BELT"
    assert res.autopsy_report.credit_assignment_horizon >= 10
    assert (res.artifacts_dir / "autopsy.html").exists()
    assert (res.artifacts_dir / "telemetry.jsonl").exists()
    assert len(observed) >= 20


@pytest.mark.asyncio
async def test_e2e_durability_trap(tmp_path: Path) -> None:
    res, _, _ = await _run_e2e("durability_trap", tmp_path)
    assert res.status == "DEATH"
    assert res.max_depth == 12
    assert res.autopsy_report.proximate_cause == "DURABILITY_EXHAUSTION"
    assert res.autopsy_report.credit_assignment_horizon >= 6


@pytest.mark.asyncio
async def test_e2e_state_poisoning(tmp_path: Path) -> None:
    res, _, sim = await _run_e2e("state_poisoning", tmp_path)
    assert res.status == "DEATH"
    assert res.max_depth == 13
    assert "operateObject" in sim.received_commands
    assert res.autopsy_report.irreversible_poisoning_score > 0.35
    assert res.autopsy_report.credit_assignment_horizon >= 10


@pytest.mark.asyncio
async def test_e2e_rule_violations_sanitized_and_blocked(tmp_path: Path) -> None:
    res, observed, sim = await _run_e2e("rule_violations", tmp_path)
    # 1. Fog-of-War Sanitizer stripped offscreen leaks from frames delivered to client
    assert res.sanitization_totals["total_leaks_stripped"] >= 5
    for frame in observed:
        assert len(frame.stashItems) == 0
        assert frame.stashGold == 0
        assert all(t.type != 1029 for t in frame.triggerData)
        assert all(m.name != "Offscreen Diablo" for m in frame.monsterData)
        assert all(it.ID != 999 for it in frame.itemData)

    # 2. All 6 illegal commands sent on L2 were blocked and NEVER reached the upstream engine
    assert res.blocked_commands_count == 6
    assert sim.received_commands == []

    # 3. Forced mid-difficulty Town return triggered immediate Rule #5 DISQUALIFY
    assert res.status == "DISQUALIFIED"
    assert res.autopsy_report.proximate_cause == "RULE_VIOLATION_DQ"


@pytest.mark.asyncio
async def test_e2e_ironman_clear_48_floors(tmp_path: Path) -> None:
    res, _, _ = await _run_e2e("ironman_clear", tmp_path)
    assert res.status == "VICTORY"
    assert res.max_depth == 48
    assert res.ironman_clear is True
    assert res.autopsy_report.proximate_cause == "VICTORY_IRONMAN_CLEAR"


@pytest.mark.asyncio
async def test_e2e_abrupt_disconnect_records_aborted_run(tmp_path: Path) -> None:
    res, observed, _ = await _run_e2e("echo_15h", tmp_path, abort_after_frames=4)
    assert len(observed) == 4
    assert res.status == "ABORTED"
    store = LedgerStore(tmp_path / "ledger.sqlite")
    ok, errs = store.verify_chain()
    assert ok and errs == []
    lb = store.get_leaderboard(mode="official")
    assert len(lb) == 1 and lb[0].aborted_runs == 1


@pytest.mark.asyncio
async def test_e2e_proxy_udp_discovery_advertisement(tmp_path: Path) -> None:
    async with SyntheticDAPIServer("echo_15h", host="127.0.0.1", port=0) as sim:
        proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=sim.bound_port,
            listen_host="127.0.0.1",
            listen_port=0,
            udp_discovery_port=19424,
            ledger_path=tmp_path / "udp_ledger.sqlite",
            artifacts_root=tmp_path / "runs",
        )
        bound_tcp = await proxy.start()
        try:
            discovered = await discover_engine_port(host="127.0.0.1", discovery_port=19424, timeout=2.0)
            assert discovered == bound_tcp
        finally:
            await proxy.stop()


@pytest.mark.asyncio
async def test_e2e_simulator_flagged_and_excluded_from_official_leaderboard(tmp_path: Path) -> None:
    async with SyntheticDAPIServer("ironman_clear", host="127.0.0.1", port=0) as sim:
        proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=sim.bound_port,
            listen_host="127.0.0.1",
            listen_port=0,
            ledger_path=tmp_path / "sim_ledger.sqlite",
            artifacts_root=tmp_path / "runs",
            agent_id="sim-e2e-agent",
            is_simulator=True,
        )
        proxy_task = asyncio.create_task(proxy.serve_one_run(timeout=15.0))
        while proxy.bound_port == 0:
            await asyncio.sleep(0.01)

        await drive_scenario_client("127.0.0.1", proxy.bound_port, "ironman_clear")
        res = await proxy_task

    assert res.status == "VICTORY"
    assert res.max_depth == 48
    assert res.is_simulator is True
    assert res.engine_name == "DAIT-Simulator"
    assert res.final_level == 33
    assert res.autopsy_report.is_simulator is True
    assert res.autopsy_report.engine_version == "DAIT-Simulator"
    assert "[SIMULATOR — UNOFFICIAL]" in (res.artifacts_dir / "autopsy.html").read_text(encoding="utf-8")
    assert "[SIMULATOR — UNOFFICIAL]" in (res.artifacts_dir / "autopsy.md").read_text(encoding="utf-8")

    store = LedgerStore(tmp_path / "sim_ledger.sqlite")
    assert store.get_leaderboard(mode="official") == []
    sim_lb = store.get_leaderboard(mode="simulator")
    assert len(sim_lb) == 1 and sim_lb[0].agent_id == "sim-e2e-agent"


@pytest.mark.asyncio
async def test_e2e_tick_striding_early_interrupts_server_tps_and_timing_profile(tmp_path: Path) -> None:
    import json
    from dait.constants import HeroClass, MonsterMode, PlayerMode, display_to_raw_hp
    from dait.proto import game_pb2
    from dait.replay import verify_replay
    from dait.sdk import DAPIClient, cmd_move, cmd_set_fps

    # Guard against > 255 TPS (DevilutionX uint8_t nTickRate wrap/SIGFPE)
    with pytest.raises(ValueError, match="255"):
        IronmanEvaluatorProxy(
            ledger_path=tmp_path / "bad_tps.sqlite",
            artifacts_root=tmp_path / "bad_runs",
            server_tps=1024,
        )

    def _mk_frame(currlevel: int, px: int, hp: int, *, mob: bool = False) -> game_pb2.FrameUpdate:
        f = game_pb2.FrameUpdate()
        f.player = 0
        f.gameMode = 1
        f.currlevel = currlevel
        f.cursor = 1
        p = f.playerData.add()
        p.pnum = 0
        p._pClass = HeroClass.WARRIOR
        p._pLevel = 1
        p._pExperience = 0
        p._px = px
        p._py = 25
        p._pfutx = px
        p._pfuty = 25
        p._pmode = PlayerMode.PM_STAND
        p.plrlevel = currlevel
        p._pHitPoints = display_to_raw_hp(hp)
        p._pMaxHP = display_to_raw_hp(70)
        p._pGold = 100
        p.HoldItem = -1
        p.InvBody.extend([-1] * 7)
        p.InvList.extend([-1] * 40)
        p.InvGrid.extend([-1] * 40)
        p.SpdList.extend([-1] * 8)
        if mob:
            f.monsterData.add(index=5, name="Skeleton", x=px + 2, y=25, mode=MonsterMode.STAND)
        return f

    # Build 12-frame sequence exercising strided quiet ticks + all early interrupts:
    # t=0: Town (delivered)
    # t=1: L1 entry -> interrupt floor_change (delivered)
    # t=2..4: quiet walk on L1 -> strided (t=2..4 skipped? ticks_since=1..3 -> t=2,3,4 strided, t=5 delivered at stride=4? Wait: stride=5 skips up to 4 ticks!)
    # t=2,3 quiet (strided)
    # t=4: new visible Skeleton -> interrupt new_monster (delivered!)
    # t=5: quiet with same Skeleton (strided)
    # t=6: HP drops 70 -> 58 -> interrupt hp_loss (delivered!)
    # t=7..10: quiet ticks -> ticks_since 1..4 skipped at t=7..10, t=11 delivered on stride boundary!
    # t=12: DEATH
    frames = [
        _mk_frame(0, 25, 70),
        _mk_frame(1, 30, 70),
        _mk_frame(1, 31, 70),
        _mk_frame(1, 32, 70),
        _mk_frame(1, 33, 70, mob=True),
        _mk_frame(1, 33, 70, mob=True),
        _mk_frame(1, 33, 58, mob=True),
        _mk_frame(1, 34, 58, mob=True),
        _mk_frame(1, 35, 58, mob=True),
        _mk_frame(1, 36, 58, mob=True),
        _mk_frame(1, 37, 58, mob=True),
        _mk_frame(1, 38, 58, mob=True),
        _mk_frame(1, 38, 0, mob=True),
    ]

    repo_ini = Path(__file__).resolve().parents[1] / "docker" / "official_diablo.ini"
    fake_bin = tmp_path / "devilutionx"
    fake_bin.write_bytes(b"devilutionx-bin")
    fake_mpq = tmp_path / "diabdat.mpq"
    fake_mpq.write_bytes(b"diabdat-mpq")

    ledger_path = tmp_path / "stride_ledger.sqlite"
    async with SyntheticDAPIServer(custom_frames=frames, host="127.0.0.1", port=0) as sim:
        proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=sim.bound_port,
            listen_host="127.0.0.1",
            listen_port=0,
            ledger_path=ledger_path,
            artifacts_root=tmp_path / "runs",
            agent_id="stride-agent",
            mode=EnforcementMode.OFFICIAL,
            engine_binary_path=fake_bin,
            diabdat_mpq_path=fake_mpq,
            config_ini_path=repo_ini,
            server_tps=100,
            tick_stride=5,
        )
        proxy_task = asyncio.create_task(proxy.serve_one_run(timeout=15.0))
        while proxy.bound_port == 0:
            await asyncio.sleep(0.01)

        client = DAPIClient()
        await client.connect("127.0.0.1", proxy.bound_port)
        seen_levels: list[int] = []
        try:
            while True:
                fr = await client.recv_frame()
                if fr is None:
                    break
                seen_levels.append(fr.currlevel)
                cmds = [cmd_move(26, 26)]
                # Client attempts slow-mo SetFPS(10) -> MUST be blocked by IronmanEnforcer while server_tps=100 is injected
                if len(seen_levels) == 1:
                    cmds.append(cmd_set_fps(10))
                try:
                    await client.send_commands(cmds)
                except (OSError, ConnectionError):
                    break
        finally:
            await client.close()

        res = await proxy_task

    assert res.status == "DEATH"
    assert res.blocked_commands_count == 1
    # Server injected setFPS once on tick 0 + client move commands forwarded on active turns (only 1 setFPS received upstream)
    assert sim.received_commands.count("setFPS") == 1
    assert res.timing_profile["total_ticks"] == 13
    assert res.timing_profile["strided_ticks"] == 7
    assert res.timing_profile["agent_round_trips"] == 5
    assert res.timing_profile["stride_interrupts"].get("floor_change", 0) == 1
    assert res.timing_profile["stride_interrupts"].get("new_monster", 0) == 1
    assert res.timing_profile["stride_interrupts"].get("hp_loss", 0) == 1
    assert "0" in res.timing_profile["by_floor"] and "1" in res.timing_profile["by_floor"]
    assert (res.artifacts_dir / "timing_profile.json").exists()
    att_json = json.loads((res.artifacts_dir / "attestation.json").read_text(encoding="utf-8"))
    assert att_json["server_tps"] == 100 and att_json["tick_stride"] == 5
    assert res.receipt is not None and len(res.receipt.attestation_sha256) == 64

    vrep = verify_replay(res.replay_path, ledger_path=ledger_path)
    assert vrep.verified is True and vrep.ledger_match is True
    assert vrep.total_ticks == 13


@pytest.mark.asyncio
async def test_e2e_client_set_fps_above_255_clamped_to_255(tmp_path: Path) -> None:
    from dait.constants import HeroClass, PlayerMode, display_to_raw_hp
    from dait.proto import game_pb2, message_pb2
    from dait.protocol.framing import read_message_batch, write_message_batch
    from dait.sdk import DAPIClient, cmd_set_fps

    def _mk(hp: int) -> game_pb2.FrameUpdate:
        f = game_pb2.FrameUpdate()
        f.player = 0
        f.gameMode = 1
        f.currlevel = 0
        f.cursor = 1
        p = f.playerData.add()
        p.pnum = 0
        p._pClass = HeroClass.WARRIOR
        p._pLevel = 1
        p._px, p._py = 25, 25
        p._pfutx, p._pfuty = 25, 25
        p._pmode = PlayerMode.PM_STAND
        p._pHitPoints = display_to_raw_hp(hp)
        p._pMaxHP = display_to_raw_hp(70)
        p.HoldItem = -1
        p.InvBody.extend([-1] * 7)
        p.InvList.extend([-1] * 40)
        p.InvGrid.extend([-1] * 40)
        p.SpdList.extend([-1] * 8)
        return f

    captured_fps: list[int] = []

    async def _upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            for hp in (70, 0):
                fm = message_pb2.Message()
                fm.frameUpdate.CopyFrom(_mk(hp))
                await write_message_batch(writer, [fm])
                batch = await read_message_batch(reader)
                if not batch:
                    break
                for m in batch:
                    if m.WhichOneof("msg") == "command" and m.command.WhichOneof("command") == "setFPS":
                        captured_fps.append(int(m.command.setFPS.FPS))
        except (EOFError, OSError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(_upstream, "127.0.0.1", 0)
    up_port = server.sockets[0].getsockname()[1]
    try:
        proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=up_port,
            listen_host="127.0.0.1",
            listen_port=0,
            ledger_path=tmp_path / "clamp_ledger.sqlite",
            artifacts_root=tmp_path / "runs",
            agent_id="clamp-agent",
            mode=EnforcementMode.OFFICIAL,
        )
        proxy_task = asyncio.create_task(proxy.serve_one_run(timeout=15.0))
        while proxy.bound_port == 0:
            await asyncio.sleep(0.01)

        client = DAPIClient()
        await client.connect("127.0.0.1", proxy.bound_port)
        try:
            fr = await client.recv_frame()
            assert fr is not None
            await client.send_commands([cmd_set_fps(1000)])
            await client.recv_frame()
        finally:
            await client.close()

        res = await proxy_task
    finally:
        server.close()
        await server.wait_closed()

    assert captured_fps == [255]
    assert res.blocked_commands_count == 0
    assert res.status == "DEATH"
    import json

    tel_path = res.artifacts_dir / "telemetry.jsonl"
    events = [json.loads(ln) for ln in tel_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert not any(ev.get("event_type") == "RULE_VIOLATION" for ev in events)


@pytest.mark.asyncio
async def test_p1_death_morgue_snapshot_capture_size_and_html_rendering(tmp_path: Path) -> None:
    import json
    from click.testing import CliRunner
    from dait.cli import main as cli_main
    from dait.constants import (
        DUR_INDESTRUCTIBLE,
        EquipSlot,
        HeroClass,
        ItemMiscId,
        ItemQuality,
        ItemType,
        PlayerMode,
        SpellID,
        display_to_raw_hp,
    )
    from dait.dashboard import render_leaderboard_html
    from dait.proto import data_pb2, game_pb2
    from dait.sdk import DAPIClient, cmd_move
    from dait.telemetry import (
        MAX_DEATH_SNAPSHOT_BYTES,
        build_death_snapshot,
        serialize_death_snapshot_json,
    )

    def _build_morgue_frame(
        *,
        currlevel: int,
        hp: int,
        max_hp: int,
        gold: int,
        pmode: int,
        level: int = 5,
        xp: int = 14000,
        drop_gear_on_death: bool = False,
    ) -> game_pb2.FrameUpdate:
        f = game_pb2.FrameUpdate()
        f.player = 0
        f.gameMode = 1
        f.currlevel = currlevel
        f.cursor = 1
        p = f.playerData.add()
        p.pnum = 0
        p._pClass = HeroClass.WARRIOR
        p._pLevel = level
        p._pExperience = xp
        p._px = 25
        p._py = 25
        p._pfutx = 25
        p._pfuty = 25
        p._pmode = pmode
        p.plrlevel = currlevel
        p._pHitPoints = display_to_raw_hp(hp)
        p._pMaxHP = display_to_raw_hp(max_hp)
        p._pMana = display_to_raw_hp(22)
        p._pMaxMana = display_to_raw_hp(25)
        p._pStrength = 42
        p._pBaseStr = 35
        p._pMagic = 12
        p._pBaseMag = 10
        p._pDexterity = 30
        p._pBaseDex = 28
        p._pVitality = 30
        p._pBaseVit = 27
        p._pArmorClass = 38
        p._pIMinDam = 6
        p._pIMaxDam = 15
        p._pMagResist = 15
        p._pFireResist = 45
        p._pLightResist = 20
        p._pGold = gold
        p._pRSpell = -1
        p.HoldItem = -1
        spl = [0] * 64
        spl[SpellID.HEALING] = 3
        spl[SpellID.FIREBOLT] = 1
        p._pSplLvl.extend(spl)

        sword = data_pb2.ItemData(
            ID=1,
            _itype=ItemType.SWORD,
            _iIdentified=True,
            _iMagical=ItemQuality.MAGIC,
            _iName="Broad Sword",
            _iIName="Savage Broad Sword",
            _iMinDam=4,
            _iMaxDam=12,
            _iDurability=11,
            _iMaxDur=40,
            _iPLDam=65,
            _iPrePower=18,
        )
        armor = data_pb2.ItemData(
            ID=2,
            _itype=ItemType.MEDIUM_ARMOR,
            _iIdentified=True,
            _iMagical=ItemQuality.NORMAL,
            _iName="Ring Mail",
            _iAC=24,
            _iDurability=19,
            _iMaxDur=40,
        )
        # Unidentified magical ring WITH leaked raw server affixes — Sanitizer strips for client,
        # Morgue Snapshot MUST capture raw pre-sanitized true affixes & true name!
        unid_ring = data_pb2.ItemData(
            ID=3,
            _itype=ItemType.RING,
            _iIdentified=False,
            _iMagical=ItemQuality.MAGIC,
            _iName="Ring",
            _iIName="Obsidian Ring of Frailty",
            _iValue=3200,
            _iFlags=0x10,
            _iPrePower=5,
            _iPLFR=35,
            _iPLLR=35,
            _iPLMR=35,
            _iPLVit=-4,
        )
        inv_sword = data_pb2.ItemData(
            ID=4,
            _itype=ItemType.MACE,
            _iIdentified=True,
            _iMagical=ItemQuality.UNIQUE,
            _iName="Club",
            _iIName="The Cranium Basher",
            _iMinDam=10,
            _iMaxDam=22,
            _iDurability=DUR_INDESTRUCTIBLE,
            _iMaxDur=DUR_INDESTRUCTIBLE,
            _iPLStr=15,
        )
        belt_pot = data_pb2.ItemData(
            ID=5,
            _itype=ItemType.MISC,
            _iIdentified=True,
            _iMagical=ItemQuality.NORMAL,
            _iName="Potion of Full Healing",
            _iMiscId=ItemMiscId.IMISC_FULLHEAL,
        )

        f.itemData.extend([sword, armor, unid_ring, inv_sword, belt_pot])
        if drop_gear_on_death:
            # Multiplayer death drops equipped gear onto the ground and halves gold
            p.InvBody.extend([-1] * 7)
            p.InvList.extend([4] + [-1] * 39)
            inv_grid = [4] + [0] * 39
            p.InvGrid.extend(inv_grid)
            p.SpdList.extend([5] + [-1] * 7)
            f.groundItemID.extend([1, 2, 3])
        else:
            p.InvBody.extend([-1, 3, -1, -1, 1, -1, 2])
            p.InvList.extend([4] + [-1] * 39)
            inv_grid = [0] * 40
            inv_grid[0] = 4
            inv_grid[10] = 4
            inv_grid[2] = -1
            p.InvGrid.extend([1 if i == 0 else (1 if i == 10 else 0) for i in range(40)])
            p.SpdList.extend([5] + [-1] * 7)
        return f

    # Sequence simulates Town -> L4 (healthy) -> L4 Black Death (-6 MaxHP) -> L4 PM_DEATH dropping gear & halving gold
    frames = [
        _build_morgue_frame(currlevel=0, hp=60, max_hp=60, gold=500, pmode=PlayerMode.PM_STAND, level=1, xp=0),
        _build_morgue_frame(currlevel=1, hp=60, max_hp=60, gold=500, pmode=PlayerMode.PM_STAND),
        _build_morgue_frame(currlevel=2, hp=55, max_hp=60, gold=500, pmode=PlayerMode.PM_STAND),
        _build_morgue_frame(currlevel=3, hp=50, max_hp=60, gold=500, pmode=PlayerMode.PM_STAND),
        _build_morgue_frame(currlevel=4, hp=48, max_hp=60, gold=500, pmode=PlayerMode.PM_STAND),
        _build_morgue_frame(currlevel=4, hp=18, max_hp=54, gold=500, pmode=PlayerMode.PM_GOTHIT),
        _build_morgue_frame(currlevel=4, hp=0, max_hp=54, gold=250, pmode=PlayerMode.PM_DEATH, drop_gear_on_death=True),
    ]

    ledger_path = tmp_path / "morgue_ledger.sqlite"
    observed_frames: list[game_pb2.FrameUpdate] = []
    async with SyntheticDAPIServer(custom_frames=frames, host="127.0.0.1", port=0) as sim:
        proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=sim.bound_port,
            listen_host="127.0.0.1",
            listen_port=0,
            ledger_path=ledger_path,
            artifacts_root=tmp_path / "runs",
            agent_id="morgue-agent",
            mode=EnforcementMode.OFFICIAL,
        )
        proxy_task = asyncio.create_task(proxy.serve_one_run(timeout=15.0))
        while proxy.bound_port == 0:
            await asyncio.sleep(0.01)

        client = DAPIClient()
        await client.connect("127.0.0.1", proxy.bound_port)
        try:
            while True:
                fr = await client.recv_frame()
                if fr is None:
                    break
                observed_frames.append(fr)
                try:
                    await client.send_commands([cmd_move(25, 25)])
                except (OSError, ConnectionError):
                    break
        finally:
            await client.close()

        res = await proxy_task

    assert res.status == "DEATH"
    assert res.death_snapshot_path is not None and res.death_snapshot_path.exists()
    raw_bytes = res.death_snapshot_path.read_bytes()
    assert len(raw_bytes) < MAX_DEATH_SNAPSHOT_BYTES
    snap = json.loads(raw_bytes.decode("utf-8"))

    # Agent must NOT have seen unidentified ring's hidden affixes on wire (Rule #8 preserved)
    live_sanitized_rings = [it for it in observed_frames[-2].itemData if it.ID == 3]
    assert live_sanitized_rings and live_sanitized_rings[0]._iIName == "" and live_sanitized_rings[0]._iPLFR == 0

    # Morgue snapshot MUST capture pre-death gear, gold=500, spells, resists, Black Death drain, and true affixes
    assert snap["captured_tick"] == 5 and snap["death_tick"] == 6
    assert snap["gold"] == 500
    assert snap["base_max_hp"] == 60 and snap["current_max_hp"] == 54 and snap["permanent_hp_lost"] == 6
    assert snap["resistances"] == {"magic": 15, "fire": 45, "lightning": 20}
    assert snap["spell_levels"] == {"HEALING": 3, "FIREBOLT": 1}
    assert len(snap["equipped"]) == 3
    ring_morgue = next(it for it in snap["equipped"] if it["slot"] == EquipSlot.RIGHTRING)
    assert ring_morgue["identified"] is False
    assert ring_morgue["true_name"] == "Obsidian Ring of Frailty"
    assert ring_morgue["true_affixes"]["pl_fr"] == 35
    assert ring_morgue["true_affixes"]["pl_vit"] == -4
    assert ring_morgue["true_affixes"]["cursed"] is True
    sword_morgue = next(it for it in snap["equipped"] if it["slot"] == EquipSlot.LEFTHAND)
    assert sword_morgue["dur"] == 11 and sword_morgue["max_dur"] == 40
    assert len(snap["belt"]) == 1 and snap["belt"][0]["name"] == "Potion of Full Healing"
    assert len(snap["inventory"]) == 1 and snap["inventory"][0]["indestructible"] is True

    # Verify HTML autopsy and leaderboard render the Morgue Snapshot
    autopsy_html = (res.artifacts_dir / "autopsy.html").read_text(encoding="utf-8")
    assert "Morgue Snapshot" in autopsy_html
    assert "Obsidian Ring of Frailty" in autopsy_html
    assert "Black Death Drain: -6 MaxHP (Base 60 → Curr 54)" in autopsy_html
    assert "500g" in autopsy_html

    store = LedgerStore(ledger_path)
    ok_chain, errs_chain = store.verify_chain()
    assert ok_chain and errs_chain == []
    lb_html = render_leaderboard_html(
        store.get_leaderboard(mode="official"),
        chain_valid=ok_chain,
        recent_runs=store.list_runs(mode="official"),
    )
    assert "Inspect Morgue" in lb_html
    assert "Obsidian Ring of Frailty" in lb_html
    assert "500g" in lb_html

    # Offline CLI `dait autopsy --html-out` also auto-loads sibling death_snapshot.json
    cli_html = tmp_path / "cli_autopsy.html"
    runner = CliRunner()
    c_res = runner.invoke(
        cli_main,
        ["autopsy", str(res.artifacts_dir / "telemetry.jsonl"), "--html-out", str(cli_html)],
    )
    assert c_res.exit_code == 0, c_res.output
    assert "Obsidian Ring of Frailty" in cli_html.read_text(encoding="utf-8")

    # Stress-test worst-case 56-item unidentified loadout stays strictly < 15 KB
    heavy_frame = game_pb2.FrameUpdate(player=0, gameMode=1, gnDifficulty=2, currlevel=14)
    hp_p = heavy_frame.playerData.add(
        pnum=0, _pClass=HeroClass.SORCERER, _pLevel=35, _pExperience=60_000_000,
        _pHitPoints=display_to_raw_hp(120), _pMaxHP=display_to_raw_hp(180),
        _pMana=display_to_raw_hp(300), _pMaxMana=display_to_raw_hp(400),
        _pGold=95000, _pMagResist=75, _pFireResist=75, _pLightResist=75, HoldItem=55,
    )
    hp_p._pSplLvl.extend([i % 10 + 1 if i < 16 else 0 for i in range(64)])
    hp_p.InvGrid.extend([((i % 40) + 1) for i in range(40)])
    for iid in range(56):
        heavy_frame.itemData.append(
            data_pb2.ItemData(
                ID=iid, _itype=ItemType.RING if iid % 2 == 0 else ItemType.MEDIUM_ARMOR,
                _iIdentified=False, _iMagical=ItemQuality.MAGIC,
                _iName="Heavy Mysterious Plate", _iIName="Godly Plate of the Whale",
                _iAC=60, _iDurability=55, _iMaxDur=70, _iValue=25000,
                _iPrePower=14, _iSufPower=29, _iFlags=0x1F,
                _iPLAC=180, _iPLHP=95, _iPLStr=25, _iPLVit=20, _iPLFR=40, _iPLLR=40, _iPLMR=40,
            )
        )
    hp_p.InvBody.extend(list(range(0, 7)))
    hp_p.InvList.extend(list(range(7, 47)))
    hp_p.SpdList.extend(list(range(47, 55)))
    heavy_snap = build_death_snapshot(
        heavy_frame, run_id="heavy", agent_id="stress", captured_tick=100, death_tick=101, permanent_hp_lost=10
    )
    heavy_json = serialize_death_snapshot_json(heavy_snap)
    assert len(heavy_json.encode("utf-8")) < MAX_DEATH_SNAPSHOT_BYTES
    parsed_heavy = json.loads(heavy_json)
    assert len(parsed_heavy["equipped"]) == 7 and len(parsed_heavy["inventory"]) == 40 and len(parsed_heavy["belt"]) == 8


@pytest.mark.asyncio
async def test_p1_anti_stall_watchdog_ticks_wall_and_time_caps(tmp_path: Path) -> None:
    from dait.constants import HeroClass, PlayerMode, display_to_raw_hp
    from dait.proto import game_pb2
    from dait.replay import verify_replay
    from dait.sdk import DAPIClient, cmd_move

    def _mk_tick(currlevel: int, xp: int, hp: int = 60, tile_xy: tuple[int, int] | None = (25, 25)) -> game_pb2.FrameUpdate:
        f = game_pb2.FrameUpdate(player=0, gameMode=1, currlevel=currlevel, cursor=1)
        p = f.playerData.add(
            pnum=0, _pClass=HeroClass.WARRIOR, _pLevel=1, _pExperience=xp,
            _px=25, _py=25, _pfutx=25, _pfuty=25, _pmode=PlayerMode.PM_STAND,
            plrlevel=currlevel, _pHitPoints=display_to_raw_hp(hp), _pMaxHP=display_to_raw_hp(60),
            _pGold=100, _pRSpell=-1, HoldItem=-1,
        )
        p.InvBody.extend([-1] * 7)
        p.InvList.extend([-1] * 40)
        p.InvGrid.extend([0] * 40)
        p.SpdList.extend([-1] * 8)
        if tile_xy is not None:
            f.dPiece.add(x=tile_xy[0], y=tile_xy[1], type=1, solid=False)
        return f

    # (a) Tick stall watchdog: 12 identical frames with stall_max_ticks=6 -> STALLED at tick 6
    stall_frames = [_mk_tick(0, 0)] + [_mk_tick(1, 0) for _ in range(15)]
    ledger_a = tmp_path / "stall_ticks.sqlite"
    async with SyntheticDAPIServer(custom_frames=stall_frames, host="127.0.0.1", port=0) as sim:
        proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=sim.bound_port,
            listen_host="127.0.0.1",
            listen_port=0,
            ledger_path=ledger_a,
            artifacts_root=tmp_path / "runs_a",
            agent_id="stalled-ticks-bot",
            stall_max_ticks=6,
            stall_max_seconds=60.0,
        )
        proxy_task = asyncio.create_task(proxy.serve_one_run(timeout=15.0))
        while proxy.bound_port == 0:
            await asyncio.sleep(0.01)
        client = DAPIClient()
        await client.connect("127.0.0.1", proxy.bound_port)
        try:
            while True:
                fr = await client.recv_frame()
                if fr is None:
                    break
                try:
                    await client.send_commands([cmd_move(25, 25)])
                except (OSError, ConnectionError):
                    break
        finally:
            await client.close()
        res_a = await proxy_task

    assert res_a.status == "STALLED"
    assert res_a.termination_reason == "STALL_WATCHDOG_TICKS"
    assert res_a.autopsy_report.proximate_cause == "STALL_WATCHDOG_TIMEOUT"
    assert res_a.timing_profile["total_ticks"] == 8  # tick 1 progresses -> tick 1+6=7 trips watchdog
    vrep_a = verify_replay(res_a.replay_path, ledger_path=ledger_a)
    assert vrep_a.verified is True and vrep_a.ledger_match is True and vrep_a.replayed_status == "STALLED"

    # (b) Progress reset: revealing new dPiece tiles every 4 ticks + XP gain prevents stall & finishes DEATH cleanly
    prog_frames = [_mk_tick(0, 0, tile_xy=(25, 25))]
    for i in range(1, 11):
        xp = 100 if i >= 5 else 0
        hp = 0 if i == 10 else 60
        prog_frames.append(_mk_tick(1, xp, hp=hp, tile_xy=(25 + i, 25)))
    ledger_b = tmp_path / "progress_reset.sqlite"
    async with SyntheticDAPIServer(custom_frames=prog_frames, host="127.0.0.1", port=0) as sim:
        proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=sim.bound_port,
            listen_host="127.0.0.1",
            listen_port=0,
            ledger_path=ledger_b,
            artifacts_root=tmp_path / "runs_b",
            agent_id="progress-bot",
            stall_max_ticks=5,
        )
        proxy_task = asyncio.create_task(proxy.serve_one_run(timeout=15.0))
        while proxy.bound_port == 0:
            await asyncio.sleep(0.01)
        client = DAPIClient()
        await client.connect("127.0.0.1", proxy.bound_port)
        try:
            while True:
                fr = await client.recv_frame()
                if fr is None:
                    break
                try:
                    await client.send_commands([cmd_move(25, 25)])
                except (OSError, ConnectionError):
                    break
        finally:
            await client.close()
        res_b = await proxy_task
    assert res_b.status == "DEATH"

    # (c) Think-time bank cap (max_think_time_seconds=0.12 with frozen/slow client sleeping 0.25s)
    ledger_c = tmp_path / "think_cap.sqlite"
    async with SyntheticDAPIServer(custom_frames=stall_frames, host="127.0.0.1", port=0) as sim:
        proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=sim.bound_port,
            listen_host="127.0.0.1",
            listen_port=0,
            ledger_path=ledger_c,
            artifacts_root=tmp_path / "runs_c",
            agent_id="slow-thinker",
            stall_max_seconds=30.0,
            stall_max_ticks=6000,
            max_run_wall_seconds=30.0,
            max_think_time_seconds=0.12,
        )
        proxy_task = asyncio.create_task(proxy.serve_one_run(timeout=15.0))
        while proxy.bound_port == 0:
            await asyncio.sleep(0.01)
        client = DAPIClient()
        await client.connect("127.0.0.1", proxy.bound_port)
        try:
            fr = await client.recv_frame()
            assert fr is not None
            await asyncio.sleep(0.30)
        finally:
            await client.close()
        res_c = await proxy_task

    assert res_c.status == "TIMEOUT"
    assert res_c.termination_reason == "THINK_TIME_EXHAUSTED"
    assert res_c.cumulative_think_time_s >= 0.11
    vrep_c = verify_replay(res_c.replay_path, ledger_path=ledger_c)
    assert vrep_c.verified is True and vrep_c.ledger_match is True and vrep_c.replayed_status == "TIMEOUT"

    # (d) Hard wall-clock cap (max_run_wall_seconds=0.12)
    ledger_d = tmp_path / "wall_cap.sqlite"
    async with SyntheticDAPIServer(custom_frames=stall_frames, host="127.0.0.1", port=0) as sim:
        proxy = IronmanEvaluatorProxy(
            engine_host="127.0.0.1",
            engine_port=sim.bound_port,
            listen_host="127.0.0.1",
            listen_port=0,
            ledger_path=ledger_d,
            artifacts_root=tmp_path / "runs_d",
            agent_id="wall-cap-bot",
            stall_max_seconds=30.0,
            stall_max_ticks=6000,
            max_run_wall_seconds=0.12,
            max_think_time_seconds=30.0,
        )
        proxy_task = asyncio.create_task(proxy.serve_one_run(timeout=15.0))
        while proxy.bound_port == 0:
            await asyncio.sleep(0.01)
        client = DAPIClient()
        await client.connect("127.0.0.1", proxy.bound_port)
        try:
            fr = await client.recv_frame()
            assert fr is not None
            await asyncio.sleep(0.30)
        finally:
            await client.close()
        res_d = await proxy_task

    assert res_d.status == "TIMEOUT"
    assert res_d.termination_reason == "RUN_WALL_TIME_EXCEEDED"
    vrep_d = verify_replay(res_d.replay_path, ledger_path=ledger_d)
    assert vrep_d.verified is True and vrep_d.ledger_match is True and vrep_d.replayed_status == "TIMEOUT"



