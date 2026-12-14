#!/usr/bin/env bash
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG="/tmp/pytest_last.log"

PYTHONPATH="$REPO_ROOT/src:$REPO_ROOT:${PYTHONPATH:-}" \
    pytest -q --tb=line "$@" >"$LOG" 2>&1
rc=$?

if [[ "$rc" -eq 0 ]]; then
    summary="$(grep -v '^[[:space:]]*$' "$LOG" | tail -n 1)"
    echo "PASS: ${summary:-0 issues} (log: $LOG)"
    exit 0
fi

echo "FAIL (rc=$rc, log: $LOG):"
grep -E '^(FAILED|ERROR) ' "$LOG" | head -n 15 || true
tail -n 20 "$LOG"
exit "$rc"
