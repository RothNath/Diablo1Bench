"""Tests for live `/dev/shm` rolling `ffmpeg` Xvfb ring-buffer death-clip capture."""

from __future__ import annotations

import asyncio
import ctypes
import os
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

import pytest
from click.testing import CliRunner

from dait.capture import (
    LiveRingBufferRecorder,
    RingBufferConfig,
    order_ring_segments,
    probe_video_metadata,
)
from dait.cli import main as cli_main
from dait.constants import HeroClass, PlayerMode, display_to_raw_hp
from dait.ledger.store import LedgerStore
from dait.proto import game_pb2
from dait.proxy import IronmanEvaluatorProxy
from dait.rules import EnforcementMode
from dait.sdk import DAPIClient, cmd_move
from dait.simulator.dapi_sim import SyntheticDAPIServer


def _find_free_x_display(start: int = 75) -> str:
    for d in range(start, 97):
        if not Path(f"/tmp/.X11-unix/X{d}").exists() and not Path(f"/tmp/.X{d}-lock").exists():
            return f":{d}"
    return ":75"


def _draw_x11_animation_thread(display: str, stop_ev: threading.Event) -> None:
    """Paint changing rectangles directly into an Xvfb window using libX11 via ctypes."""
    x11 = ctypes.CDLL("libX11.so.6")
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XDefaultScreen.argtypes = [ctypes.c_void_p]
    x11.XDefaultScreen.restype = ctypes.c_int
    x11.XRootWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x11.XRootWindow.restype = ctypes.c_ulong
    x11.XCreateSimpleWindow.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.c_uint,
        ctypes.c_uint,
        ctypes.c_ulong,
        ctypes.c_ulong,
    ]
    x11.XCreateSimpleWindow.restype = ctypes.c_ulong
    x11.XMapWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x11.XCreateGC.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p]
    x11.XCreateGC.restype = ctypes.c_void_p
    x11.XSetForeground.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    x11.XFillRectangle.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.c_uint,
    ]
    x11.XFlush.argtypes = [ctypes.c_void_p]
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]

    dpy = x11.XOpenDisplay(display.encode("ascii"))
    if not dpy:
        return
    try:
        scr = x11.XDefaultScreen(dpy)
        root = x11.XRootWindow(dpy, scr)
        win = x11.XCreateSimpleWindow(dpy, root, 0, 0, 640, 480, 0, 0xFFFFFF, 0x101824)
        x11.XMapWindow(dpy, win)
        gc = x11.XCreateGC(dpy, win, 0, None)
        step = 0
        palette = [0xC92A2A, 0xE67700, 0x2B8A3E, 0x1864AB, 0x862E9C]
        while not stop_ev.is_set():
            x11.XSetForeground(dpy, gc, 0x0B0E14)
            x11.XFillRectangle(dpy, win, gc, 0, 0, 640, 480)
            color = palette[step % len(palette)]
            x11.XSetForeground(dpy, gc, color)
            bx = (step * 23) % 520
            by = (step * 13) % 360
            x11.XFillRectangle(dpy, win, gc, bx, by, 110, 90)
            x11.XFlush(dpy)
            step += 1
            time.sleep(0.05)
    finally:
        x11.XCloseDisplay(dpy)


def test_order_ring_segments_wraparound_and_mtime_fallback(tmp_path: Path) -> None:
    ring_dir = tmp_path / "ring"
    ring_dir.mkdir(parents=True)

    # Create 5 wrapped segments where chronological order is 03 -> 04 -> 00 -> 01 -> 02
    base_ns = 1_700_000_000_000_000_000
    chronological = ["seg_03.ts", "seg_04.ts", "seg_00.ts", "seg_01.ts", "seg_02.ts"]
    for idx, name in enumerate(chronological):
        p = ring_dir / name
        p.write_bytes(b"TS" + bytes([idx]) * 32)
        ns = base_ns + idx * 1_000_000_000
        os.utime(p, ns=(ns, ns))

    # Empty stale slot must be ignored
    empty_seg = ring_dir / "seg_05.ts"
    empty_seg.write_bytes(b"")

    # Case 1: ring.m3u8 reflects wrapped playlist [03, 04, 00, 01] while active seg_02 is newer on disk
    (ring_dir / "ring.m3u8").write_text(
        "#EXTM3U\n#EXT-X-VERSION:3\nseg_03.ts\nseg_04.ts\nseg_00.ts\nseg_01.ts\n",
        encoding="utf-8",
    )
    ordered = order_ring_segments(ring_dir)
    assert [p.name for p in ordered] == chronological

    # Case 2: seg_03 gets overwritten as newest (stale in playlist + newer mtime on disk)
    newest = ring_dir / "seg_03.ts"
    newest.write_bytes(b"NEW_SEG_03" * 8)
    os.utime(newest, ns=(base_ns + 10_000_000_000, base_ns + 10_000_000_000))
    ordered_overwritten = order_ring_segments(ring_dir)
    assert [p.name for p in ordered_overwritten] == ["seg_04.ts", "seg_00.ts", "seg_01.ts", "seg_02.ts", "seg_03.ts"]

    # Case 3: Missing ring.m3u8 falls back cleanly to mtime ascending
    (ring_dir / "ring.m3u8").unlink()
    ordered_fallback = order_ring_segments(ring_dir)
    assert [p.name for p in ordered_fallback] == ["seg_04.ts", "seg_00.ts", "seg_01.ts", "seg_02.ts", "seg_03.ts"]


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("Xvfb")), reason="Requires ffmpeg and Xvfb")
def test_live_xvfb_ring_buffer_wrap_and_export_webm_and_mp4(tmp_path: Path) -> None:
    display = _find_free_x_display(76)
    xvfb = subprocess.Popen(
        ["Xvfb", display, "-screen", "0", "640x480x24", "-nolisten", "tcp"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    stop_ev = threading.Event()
    painter = threading.Thread(target=_draw_x11_animation_thread, args=(display, stop_ev), daemon=True)
    shm_root = Path("/dev/shm/dait_clips")
    run_id = f"test_ring_{uuid.uuid4().hex[:8]}"
    recorder = LiveRingBufferRecorder(
        RingBufferConfig(
            display=display,
            shm_root=shm_root,
            width=640,
            height=480,
            fps=20,
            segment_time=2,
            segment_wrap=3,
            pre_death_seconds=5.0,
            post_death_seconds=1.0,
            output_format="webm",
        )
    )
    try:
        time.sleep(0.4)
        painter.start()
        ring_dir = recorder.start(run_id)
        assert ring_dir.exists() and str(ring_dir).startswith("/dev/shm/")

        # Capture ~6.6s so segment_time=2 + segment_wrap=3 wraps past 3 segments
        time.sleep(6.6)
        recorder.stop()
        segs = order_ring_segments(ring_dir)
        assert len(segs) >= 2 and len(segs) <= 3

        # Duplicate segments into a temporary copy dir to verify both WebM and MP4 export paths
        mp4_rec = LiveRingBufferRecorder(
            RingBufferConfig(
                display=display,
                shm_root=shm_root,
                fps=20,
                segment_time=2,
                segment_wrap=3,
                pre_death_seconds=5.0,
                post_death_seconds=1.0,
                output_format="mp4",
            )
        )
        mp4_ring = shm_root / f"{run_id}_mp4copy"
        mp4_ring.mkdir(parents=True, exist_ok=True)
        for p in ring_dir.glob("seg_*.ts"):
            shutil.copy2(p, mp4_ring / p.name)
        if (ring_dir / "ring.m3u8").exists():
            shutil.copy2(ring_dir / "ring.m3u8", mp4_ring / "ring.m3u8")
        mp4_rec._ring_dir = mp4_ring
        mp4_rec._stopped = True

        webm_out = tmp_path / "clip.webm"
        res_webm = recorder.finalize_death_clip(webm_out)
        assert res_webm is not None and res_webm.exists()
        meta_webm = probe_video_metadata(res_webm)
        assert meta_webm["width"] == 640 and meta_webm["height"] == 480
        assert meta_webm["fps"] == pytest.approx(20.0, abs=0.2)
        assert meta_webm["duration_s"] >= 2.0
        assert 0 < meta_webm["size_bytes"] < 2_000_000

        mp4_out = tmp_path / "clip.mp4"
        res_mp4 = mp4_rec.finalize_death_clip(mp4_out)
        assert res_mp4 is not None and res_mp4.exists()
        meta_mp4 = probe_video_metadata(res_mp4)
        assert meta_mp4["width"] == 640 and meta_mp4["height"] == 480
        assert meta_mp4["fps"] == pytest.approx(20.0, abs=0.2)
        assert meta_mp4["duration_s"] >= 2.0
        assert 0 < meta_mp4["size_bytes"] < 2_000_000
    finally:
        stop_ev.set()
        painter.join(timeout=2.0)
        recorder.cleanup()
        shutil.rmtree(shm_root / f"{run_id}_mp4copy", ignore_errors=True)
        xvfb.terminate()
        try:
            xvfb.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            xvfb.kill()
        assert not (shm_root / run_id).exists()


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("Xvfb")), reason="Requires ffmpeg and Xvfb")
@pytest.mark.asyncio
async def test_proxy_capture_display_death_and_dq_lifecycle(tmp_path: Path) -> None:
    def _mk_frame(currlevel: int, hp: int, pmode: int, *, level: int = 1, xp: int = 0) -> game_pb2.FrameUpdate:
        f = game_pb2.FrameUpdate(player=0, gameMode=1, currlevel=currlevel, cursor=1)
        p = f.playerData.add(
            pnum=0,
            _pClass=HeroClass.WARRIOR,
            _pLevel=level,
            _pExperience=xp,
            _px=25,
            _py=25,
            _pfutx=25,
            _pfuty=25,
            _pmode=pmode,
            plrlevel=currlevel,
            _pHitPoints=display_to_raw_hp(hp),
            _pMaxHP=display_to_raw_hp(60),
            _pMana=display_to_raw_hp(20),
            _pMaxMana=display_to_raw_hp(20),
            _pStrength=30,
            _pBaseStr=30,
            _pMagic=10,
            _pBaseMag=10,
            _pDexterity=20,
            _pBaseDex=20,
            _pVitality=25,
            _pBaseVit=25,
            _pGold=100,
            _pRSpell=-1,
            HoldItem=-1,
        )
        p._pSplLvl.extend([0] * 64)
        p.InvBody.extend([-1] * 7)
        p.InvList.extend([-1] * 40)
        p.InvGrid.extend([0] * 40)
        p.SpdList.extend([-1] * 8)
        return f

    death_frames = [
        _mk_frame(0, 60, PlayerMode.PM_STAND, level=1, xp=0),
        _mk_frame(1, 60, PlayerMode.PM_STAND, level=1, xp=0),
        *[_mk_frame(1, 45, PlayerMode.PM_GOTHIT, level=1, xp=120) for _ in range(10)],
        _mk_frame(1, 0, PlayerMode.PM_DEATH, level=1, xp=120),
    ]
    dq_frames = [
        _mk_frame(0, 60, PlayerMode.PM_STAND, level=1, xp=0),
        _mk_frame(5, 60, PlayerMode.PM_STAND, level=1, xp=0),  # Legal violation: skipped L1..L4 (Rule #4)
    ]

    display = _find_free_x_display(80)
    xvfb = subprocess.Popen(
        ["Xvfb", display, "-screen", "0", "640x480x24", "-nolisten", "tcp"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    stop_ev = threading.Event()
    painter = threading.Thread(target=_draw_x11_animation_thread, args=(display, stop_ev), daemon=True)
    shm_root = Path("/dev/shm") / f"dait_test_clips_{uuid.uuid4().hex[:8]}"
    ledger_path = tmp_path / "capture_ledger.sqlite"
    runs_dir = tmp_path / "runs"

    try:
        time.sleep(0.4)
        painter.start()

        # 1) Run A -> Authentic DEATH produces death_clip.webm, seals hash, embeds <video>, cleans /dev/shm
        async with SyntheticDAPIServer(custom_frames=death_frames, host="127.0.0.1", port=0) as sim:
            proxy = IronmanEvaluatorProxy(
                engine_host="127.0.0.1",
                engine_port=sim.bound_port,
                listen_host="127.0.0.1",
                listen_port=0,
                ledger_path=ledger_path,
                artifacts_root=runs_dir,
                agent_id="clip-death-agent",
                mode=EnforcementMode.OFFICIAL,
                capture_display=display,
                capture_shm_root=shm_root,
                capture_format="webm",
                capture_segment_time=2,
                capture_segment_wrap=3,
                capture_pre_death_seconds=5.0,
                capture_post_death_seconds=1.2,
            )
            proxy_task = asyncio.create_task(proxy.serve_one_run(timeout=20.0))
            while proxy.bound_port == 0:
                await asyncio.sleep(0.01)

            client = DAPIClient()
            await client.connect("127.0.0.1", proxy.bound_port)
            try:
                while True:
                    fr = await client.recv_frame()
                    if fr is None:
                        break
                    await asyncio.sleep(0.22)
                    try:
                        await client.send_commands([cmd_move(25, 25)])
                    except (OSError, ConnectionError):
                        break
            finally:
                await client.close()

            res_death = await proxy_task

        assert res_death.status == "DEATH"
        assert res_death.death_clip_path is not None and res_death.death_clip_path.exists()
        assert res_death.death_clip_sha256 != ""
        assert res_death.receipt is not None and res_death.receipt.death_clip_sha256 == res_death.death_clip_sha256
        meta = probe_video_metadata(res_death.death_clip_path)
        assert meta["width"] == 640 and meta["height"] == 480
        assert meta["fps"] == pytest.approx(20.0, abs=0.2)
        assert meta["duration_s"] >= 1.5
        assert not (shm_root / res_death.run_id).exists()

        autopsy_html = (res_death.artifacts_dir / "autopsy.html").read_text(encoding="utf-8")
        assert "Death Clip Replay" in autopsy_html and "death_clip.webm" in autopsy_html

        cli_html = tmp_path / "cli_clip_autopsy.html"
        c_res = CliRunner().invoke(
            cli_main,
            ["autopsy", str(res_death.artifacts_dir / "telemetry.jsonl"), "--html-out", str(cli_html)],
        )
        assert c_res.exit_code == 0, c_res.output
        assert "death_clip.webm" in cli_html.read_text(encoding="utf-8")

        store = LedgerStore(ledger_path)
        ok_before, errs_before = store.verify_chain()
        assert ok_before and errs_before == []

        # 2) Run B -> DISQUALIFIED produces no death_clip and leaves zero /dev/shm files
        async with SyntheticDAPIServer(custom_frames=dq_frames, host="127.0.0.1", port=0) as sim_dq:
            proxy_dq = IronmanEvaluatorProxy(
                engine_host="127.0.0.1",
                engine_port=sim_dq.bound_port,
                listen_host="127.0.0.1",
                listen_port=0,
                ledger_path=ledger_path,
                artifacts_root=runs_dir,
                agent_id="clip-dq-agent",
                mode=EnforcementMode.OFFICIAL,
                capture_display=display,
                capture_shm_root=shm_root,
                capture_format="webm",
                capture_segment_time=2,
                capture_segment_wrap=3,
                capture_post_death_seconds=0.5,
            )
            proxy_dq_task = asyncio.create_task(proxy_dq.serve_one_run(timeout=15.0))
            while proxy_dq.bound_port == 0:
                await asyncio.sleep(0.01)

            client_dq = DAPIClient()
            await client_dq.connect("127.0.0.1", proxy_dq.bound_port)
            try:
                while True:
                    fr = await client_dq.recv_frame()
                    if fr is None:
                        break
                    try:
                        await client_dq.send_commands([cmd_move(25, 25)])
                    except (OSError, ConnectionError):
                        break
            finally:
                await client_dq.close()

            res_dq = await proxy_dq_task

        assert res_dq.status == "DISQUALIFIED"
        assert res_dq.death_clip_path is None
        assert not (res_dq.artifacts_dir / "death_clip.webm").exists()
        assert not (shm_root / res_dq.run_id).exists()

        # Verify ledger tampering on death_clip.webm is detected by verify_chain()
        res_death.death_clip_path.write_bytes(b"tampered-clip")
        ok_after, errs_after = store.verify_chain()
        assert not ok_after and any("death_clip file" in e and "SHA-256 mismatch" in e for e in errs_after)
    finally:
        stop_ev.set()
        painter.join(timeout=2.0)
        shutil.rmtree(shm_root, ignore_errors=True)
        xvfb.terminate()
        try:
            xvfb.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            xvfb.kill()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="Requires ffmpeg")
def test_leaderboard_interactive_official_deaths_modal_and_embed_clips(tmp_path: Path) -> None:
    import json
    from dait.constants import ItemQuality, ItemType
    from dait.dashboard import render_leaderboard_html
    from dait.proto import data_pb2
    from dait.replay.models import ReplayFooter, ReplayHeader
    from dait.replay.recorder import ReplayRecorder
    from dait.telemetry.models import AutopsyReport
    from dait.telemetry.morgue import build_death_snapshot, serialize_death_snapshot_json

    ledger_path = tmp_path / "official_ledger.sqlite"
    store = LedgerStore(ledger_path)

    # 1) Official Run 1: sealed death_snapshot.json + death_clip.webm
    r1_dir = tmp_path / "runs" / "run-official-001"
    r1_dir.mkdir(parents=True, exist_ok=True)
    clip_path = r1_dir / "death_clip.webm"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=640x480:d=0.5",
            "-r",
            "20",
            "-c:v",
            "libvpx-vp9",
            "-b:v",
            "150k",
            "-an",
            str(clip_path),
        ],
        check=True,
    )
    assert clip_path.exists() and clip_path.stat().st_size > 0

    f1 = game_pb2.FrameUpdate(player=0, gameMode=1, gnDifficulty=0, currlevel=4)
    p1 = f1.playerData.add(
        pnum=0,
        _pClass=HeroClass.ROGUE,
        _pLevel=9,
        _pExperience=18_500,
        _pHitPoints=display_to_raw_hp(44),
        _pMaxHP=display_to_raw_hp(88),
        _pMana=display_to_raw_hp(30),
        _pMaxMana=display_to_raw_hp(40),
        _pGold=777,
        _pStrength=35,
        _pBaseStr=30,
        _pMagic=20,
        _pBaseMag=20,
        _pDexterity=55,
        _pBaseDex=50,
        _pVitality=35,
        _pBaseVit=35,
        _pArmorClass=42,
        _pFireResist=40,
        _pLightResist=15,
        _pMagResist=10,
        HoldItem=-1,
    )
    p1._pSplLvl.extend([0] * 64)
    p1._pSplLvl[1] = 2  # FIREBOLT
    f1.itemData.append(
        data_pb2.ItemData(
            ID=10,
            _itype=ItemType.BOW,
            _iIdentified=True,
            _iMagical=ItemQuality.MAGIC,
            _iName="Composite Bow of Readiness",
            _iIName="Composite Bow of Readiness",
            _iMinDam=4,
            _iMaxDam=12,
            _iDurability=19,
            _iMaxDur=30,
            _iPrePower=0,
        )
    )
    f1.itemData.append(
        data_pb2.ItemData(
            ID=11,
            _itype=ItemType.RING,
            _iIdentified=False,
            _iMagical=ItemQuality.MAGIC,
            _iName="Ring",
            _iIName="Obsidian Ring of the Zodiac",
            _iPrePower=14,
            _iSufPower=29,
            _iPLMR=35,
            _iPLFR=35,
            _iPLLR=35,
            _iPLStr=18,
            _iPLVit=-3,
        )
    )
    f1.itemData.append(
        data_pb2.ItemData(
            ID=12,
            _itype=ItemType.MISC,
            _iIdentified=True,
            _iName="Potion of Full Healing",
        )
    )
    f1.itemData.append(
        data_pb2.ItemData(
            ID=13,
            _itype=ItemType.MISC,
            _iIdentified=True,
            _iName="Scroll of Identify",
        )
    )
    p1.InvBody.extend([-1, 11, -1, -1, 10, -1, -1])
    p1.InvList.extend([13] + [-1] * 39)
    p1.InvGrid.extend([13] + [0] * 39)
    p1.SpdList.extend([12] + [-1] * 7)

    snap1 = build_death_snapshot(
        f1,
        run_id="run-official-001",
        agent_id="rogue-champ",
        captured_tick=399,
        death_tick=400,
        permanent_hp_lost=4,
    )
    ds1_path = r1_dir / "death_snapshot.json"
    ds1_path.write_text(serialize_death_snapshot_json(snap1), encoding="utf-8")
    tel1_path = r1_dir / "telemetry.jsonl"
    tel1_path.write_text("", encoding="utf-8")

    rec1 = store.commit_run_start(
        run_id="run-official-001",
        agent_id="rogue-champ",
        agent_version="0.5.0",
        hero_class="Rogue",
        engine_version="DevilutionX-DAPI",
        mode="official",
    )
    store.finalize_run(
        run_id=rec1.run_id,
        status="DEATH",
        max_depth=4,
        final_xp=18_500,
        ironman_clear=False,
        hero_class="Rogue",
        autopsy_report=AutopsyReport(
            run_id=rec1.run_id,
            agent_id="rogue-champ",
            hero_class="Rogue",
            terminal_status="DEATH",
            dait_depth=4,
            final_xp=18_500,
            final_level=9,
            ironman_clear=False,
            engine_version="DevilutionX-DAPI",
            is_simulator=False,
            proximate_cause="SURROUND_STUN_LOCK",
        ),
        telemetry_path=tel1_path,
        death_snapshot_path=ds1_path,
        death_clip_path=clip_path,
    )

    # 2) Official Legacy Run 2: NO death_snapshot.json & NO death_clip, only replay.dait.gz
    r2_dir = tmp_path / "runs" / "run-official-002"
    r2_dir.mkdir(parents=True, exist_ok=True)
    rp2_path = r2_dir / "replay.dait.gz"
    tel2_path = r2_dir / "telemetry.jsonl"
    tel2_path.write_text("", encoding="utf-8")

    f2_alive = game_pb2.FrameUpdate(player=0, gameMode=1, gnDifficulty=0, currlevel=2)
    p2a = f2_alive.playerData.add(
        pnum=0,
        _pClass=HeroClass.WARRIOR,
        _pLevel=4,
        _pExperience=2_500,
        _pmode=PlayerMode.PM_STAND,
        _pHitPoints=display_to_raw_hp(40),
        _pMaxHP=display_to_raw_hp(70),
        _pMana=display_to_raw_hp(15),
        _pMaxMana=display_to_raw_hp(15),
        _pGold=250,
        HoldItem=-1,
    )
    p2a._pSplLvl.extend([0] * 64)
    f2_alive.itemData.append(
        data_pb2.ItemData(
            ID=1,
            _itype=ItemType.SWORD,
            _iIdentified=True,
            _iName="Short Sword",
            _iDurability=18,
            _iMaxDur=24,
        )
    )
    p2a.InvBody.extend([-1, -1, -1, -1, 1, -1, -1])
    p2a.InvList.extend([-1] * 40)
    p2a.InvGrid.extend([0] * 40)
    p2a.SpdList.extend([-1] * 8)

    f2_dead = game_pb2.FrameUpdate()
    f2_dead.CopyFrom(f2_alive)
    f2_dead.playerData[0]._pHitPoints = 0
    f2_dead.playerData[0]._pmode = PlayerMode.PM_DEATH
    f2_dead.playerData[0].InvBody[4] = -1

    rr = ReplayRecorder(
        rp2_path,
        ReplayHeader(
            run_id="run-official-002",
            agent_id="legacy-warrior",
            engine_name="DevilutionX-DAPI",
            mode="official",
            started_at="2026-12-07T00:00:00+00:00",
        ),
    )
    rr.record_tick(100, f2_alive)
    rr.record_tick(101, f2_dead)
    rr.finalize(
        ReplayFooter(
            terminal_status="DEATH",
            max_depth=2,
            final_level=4,
            final_xp=2_500,
            total_ticks=2,
            proximate_cause="DURABILITY_EXHAUSTION",
        )
    )

    rec2 = store.commit_run_start(
        run_id="run-official-002",
        agent_id="legacy-warrior",
        agent_version="0.4.0",
        hero_class="Warrior",
        engine_version="DevilutionX-DAPI",
        mode="official",
    )
    store.finalize_run(
        run_id=rec2.run_id,
        status="DEATH",
        max_depth=2,
        final_xp=2_500,
        ironman_clear=False,
        hero_class="Warrior",
        autopsy_report=AutopsyReport(
            run_id=rec2.run_id,
            agent_id="legacy-warrior",
            hero_class="Warrior",
            terminal_status="DEATH",
            dait_depth=2,
            final_xp=2_500,
            final_level=4,
            ironman_clear=False,
            engine_version="DevilutionX-DAPI",
            is_simulator=False,
            proximate_cause="DURABILITY_EXHAUSTION",
        ),
        telemetry_path=tel2_path,
        replay_path=rp2_path,
    )

    ok_chain, errs_chain = store.verify_chain()
    assert ok_chain and errs_chain == []

    rel_html = render_leaderboard_html(
        store.get_leaderboard(mode="official"),
        chain_valid=ok_chain,
        recent_runs=store.list_runs(mode="official"),
        output_dir=tmp_path,
        embed_clips=False,
    )
    assert "Official Run Deaths" in rel_html
    assert 'id="dait-death-modal"' in rel_html
    assert 'data-open-death="run-official-001"' in rel_html
    assert 'data-open-death="run-official-002"' in rel_html
    assert "Inspect Morgue" in rel_html
    assert "<video " in rel_html
    assert 'src="runs/run-official-001/death_clip.webm"' in rel_html
    assert "Obsidian Ring of the Zodiac" in rel_html
    assert "777g" in rel_html
    # Legacy replay recovery also surfaced
    assert "Short Sword" in rel_html
    assert "250g" in rel_html

    # Export via CLI with --embed-clips
    embed_out = tmp_path / "leaderboard_standalone.html"
    res_cli = CliRunner().invoke(
        cli_main,
        [
            "leaderboard",
            "--db",
            str(ledger_path),
            "--mode",
            "official",
            "--verify",
            "--html",
            str(embed_out),
            "--embed-clips",
        ],
    )
    assert res_cli.exit_code == 0, res_cli.output
    assert "SHA-256 Ledger Chain: VALID" in res_cli.output
    embed_html = embed_out.read_text(encoding="utf-8")
    assert "data:video/webm;base64," in embed_html
    assert "Obsidian Ring of the Zodiac" in embed_html
    assert "Short Sword" in embed_html

