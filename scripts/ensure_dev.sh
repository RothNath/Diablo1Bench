#!/usr/bin/env bash
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG="/tmp/dev_boot.log"
: > "$LOG"

CLEAN=0
if [[ "${1:-}" == "--clean" ]]; then
    CLEAN=1
fi

fail() {
    echo "NOT READY (see $LOG):"
    tail -n 25 "$LOG"
    exit 1
}

{
    echo "[ensure_dev] checking repo at $REPO_ROOT"
    [[ -f "$REPO_ROOT/pyproject.toml" && -f "$REPO_ROOT/docker/official_diablo.ini" ]] || {
        echo "Missing pyproject.toml or docker/official_diablo.ini in $REPO_ROOT"
        exit 1
    }

    PYTHONPATH="$REPO_ROOT:${PYTHONPATH:-}" python3 -c "import dait, examples.ironman_bot.bot"
    pytest --version

    if [[ "$CLEAN" -eq 1 ]]; then
        pkill -x devilutionx 2>/dev/null || true
        pkill -x ffmpeg 2>/dev/null || true
        sleep 0.3
    fi

    if pgrep -x devilutionx >/dev/null 2>&1 || pgrep -x ffmpeg >/dev/null 2>&1; then
        echo "Active devilutionx or ffmpeg processes detected (re-run with --clean to terminate):"
        pgrep -a 'devilutionx|ffmpeg' || true
        exit 1
    fi

    if grep -q ':0400 ' /proc/net/udp /proc/net/udp6 2>/dev/null; then
        echo "UDP port 1024 already in use"
        exit 1
    fi

    DEVILUTIONX_BIN="${DEVILUTIONX_BIN:-/home/antigravity/engines/devilutionX/build/devilutionx}"
    DIABDAT_MPQ="${DIABDAT_MPQ:-/home/antigravity/.local/share/diasurgical/devilution/diabdat.mpq}"
    if [[ -x "$DEVILUTIONX_BIN" && -f "$DIABDAT_MPQ" ]] && command -v Xvfb >/dev/null 2>&1 && command -v xdotool >/dev/null 2>&1; then
        echo "DevilutionX binary, DIABDAT.MPQ, Xvfb, xdotool OK"
        MODE="sim+dx"
    else
        echo "Live DevilutionX assets/tools missing; simulator mode available"
        MODE="sim-only"
    fi
} >>"$LOG" 2>&1 || fail

echo "READY ($MODE)"
