#!/usr/bin/env python3
"""Quiet live DevilutionX + DAPI verification runner (writes logs to file, prints 1 summary line)."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BIN = Path(os.environ.get("DEVILUTIONX_BIN", "/home/antigravity/engines/devilutionX/build/devilutionx"))
DEFAULT_MPQ = Path(os.environ.get("DIABDAT_MPQ", "/home/antigravity/.local/share/diasurgical/devilution/diabdat.mpq"))
OFFICIAL_INI = REPO_ROOT / "docker" / "official_diablo.ini"


def _free_x_display(start: int = 86) -> str:
    for d in range(start, 99):
        if not Path(f"/tmp/.X11-unix/X{d}").exists() and not Path(f"/tmp/.X{d}-lock").exists():
            return f":{d}"
    return ":86"


def _udp_1024_listening() -> bool:
    for path in ("/proc/net/udp", "/proc/net/udp6"):
        try:
            text = Path(path).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for line in text.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 4 and parts[1].endswith(":0400"):
                return True
    return False


def _xdotool(display: str, *keys: str, delay: float = 0.35) -> None:
    env = dict(os.environ, DISPLAY=display)
    for k in keys:
        subprocess.run(["xdotool", "key", k], env=env, check=True)
        time.sleep(delay)


def _xdotool_type(display: str, text: str, delay: float = 0.25) -> None:
    env = dict(os.environ, DISPLAY=display)
    subprocess.run(["xdotool", "type", "--delay", "40", text], env=env, check=True)
    time.sleep(delay)


CLASS_KEY_STEPS: dict[str, list[str]] = {
    "warrior": ["Return"],
    "rogue": ["Down", "Return"],
    "sorcerer": ["Down", "Down", "Return"],
}


def _navigate_to_loopback_tristram(display: str, hero_class: str = "warrior") -> bool:
    time.sleep(1.5)
    _xdotool(display, "Down", "Return", delay=0.55)
    _xdotool(display, "Down", "Down", "Return", delay=0.55)
    # Empty save_dir skips Hero List directly to Choose Class.
    _xdotool(display, *CLASS_KEY_STEPS[hero_class], delay=0.45)
    _xdotool_type(display, "Runner", delay=0.25)
    _xdotool(display, "Return", delay=0.55)
    _xdotool(display, "Return", delay=0.45)
    _xdotool(display, "Return", delay=0.5)
    deadline = time.time() + 12.0
    while time.time() < deadline:
        if _udp_1024_listening():
            return True
        time.sleep(0.15)
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Quiet live DevilutionX + DAPI scratch run.")
    parser.add_argument("--hero-class", choices=["warrior", "rogue", "sorcerer"], default="warrior")
    parser.add_argument("--max-ticks", type=int, default=60000)
    parser.add_argument("--server-tps", type=int, default=255)
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--out-dir", default="/tmp/dait_dx_quiet")
    parser.add_argument("--agent-id", default="example-bot-quiet")
    ns = parser.parse_args()

    out_root = Path(ns.out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    log_path = out_root / "dx_last.log"

    if _udp_1024_listening():
        print("FAIL: UDP port 1024 already in use (run ./scripts/ensure_dev.sh --clean)")
        sys.exit(1)

    run_tmp = Path(tempfile.mkdtemp(prefix="dx_run_", dir=str(out_root)))
    cfg_dir = run_tmp / "config"
    save_dir = run_tmp / "save"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    save_dir.mkdir(parents=True, exist_ok=True)
    ro_ini = cfg_dir / "diablo.ini"
    shutil.copyfile(OFFICIAL_INI, ro_ini)
    ro_ini.chmod(0o444)

    display = _free_x_display(86)
    xvfb_proc = None
    dx_proc = None
    try:
        xvfb_proc = subprocess.Popen(
            ["Xvfb", display, "-screen", "0", "640x480x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.6)
        dx_log = (run_tmp / "devilutionx.log").open("w", encoding="utf-8")
        dx_proc = subprocess.Popen(
            [
                str(DEFAULT_BIN),
                "--diablo",
                "--data-dir",
                str(DEFAULT_MPQ.parent),
                "--config-dir",
                str(cfg_dir),
                "--save-dir",
                str(save_dir),
                "-n",
            ],
            env=dict(os.environ, DISPLAY=display, SDL_AUDIODRIVER="dummy"),
            stdout=dx_log,
            stderr=subprocess.STDOUT,
        )

        if not _navigate_to_loopback_tristram(display, ns.hero_class):
            print(f"FAIL: DevilutionX failed to reach Tristram (log: {run_tmp / 'devilutionx.log'})")
            sys.exit(1)

        cmd = [
            sys.executable,
            "-m",
            "dait.cli",
            "play-expert",
            "--backend",
            "devilutionx",
            "--bot",
            "examples.ironman_bot.run_bot:run_bot_async",
            "--engine-host",
            "127.0.0.1",
            "--engine-port",
            "0",
            "--engine-binary",
            str(DEFAULT_BIN),
            "--diabdat-mpq",
            str(DEFAULT_MPQ),
            "--config-ini",
            str(OFFICIAL_INI),
            "--server-tps",
            str(ns.server_tps),
            "--tick-stride",
            "1",
            "--max-ticks",
            str(ns.max_ticks),
            "--ledger",
            str(out_root / "dx_ledger.sqlite"),
            "--out",
            str(out_root / "dx_runs"),
            "--agent-id",
            ns.agent_id,
        ]
        with log_path.open("w", encoding="utf-8") as lf:
            res = subprocess.run(cmd, cwd=str(REPO_ROOT), stdout=lf, stderr=subprocess.STDOUT, timeout=ns.timeout)
        lines = [ln.strip() for ln in log_path.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
        if res.returncode == 0:
            summary = next((ln for ln in reversed(lines) if "finished:" in ln), lines[-1] if lines else "done")
            print(f"OK: {summary} (log: {log_path})")
        else:
            print(f"FAIL (rc={res.returncode}, log: {log_path}):")
            for ln in lines[-25:]:
                print(f"  {ln}")
        sys.exit(res.returncode)
    finally:
        for proc in (dx_proc, xvfb_proc):
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()


if __name__ == "__main__":
    main()
