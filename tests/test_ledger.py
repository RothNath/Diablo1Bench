"""Tests for Committed-Run Ledger, SHA-256 tamper detection, and Rule #9 Leaderboard."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from dait.ledger import GENESIS_HASH, LedgerStore
from dait.telemetry import AutopsyReport


def _dummy_autopsy(run_id: str, agent_id: str, depth: int, xp: int, clear: bool, status: str) -> AutopsyReport:
    return AutopsyReport(
        run_id=run_id,
        agent_id=agent_id,
        hero_class="Warrior",
        terminal_status=status,
        dait_depth=depth,
        final_xp=xp,
        ironman_clear=clear,
        proximate_cause="VICTORY_IRONMAN_CLEAR" if clear else "STUN_LOCK_EMPTY_BELT",
        credit_assignment_horizon=0 if clear else max(0, depth - 3),
        strategic_drift_score=0.12 if clear else 0.45,
    )


def test_committed_run_precommit_hash_chain_and_tamper_detection(tmp_path: Path) -> None:
    db = tmp_path / "ledger.sqlite"
    store = LedgerStore(db)

    # Pre-commit run 1 (before Frame 0)
    r1 = store.commit_run_start(agent_id="agent-alpha", hero_class="Warrior", mode="official")
    assert r1.status == "IN_PROGRESS"
    assert store.get_run(r1.run_id).status == "IN_PROGRESS"

    rec1 = store.finalize_run(
        run_id=r1.run_id,
        status="DEATH",
        max_depth=14,
        final_xp=11000,
        ironman_clear=False,
        autopsy_report=_dummy_autopsy(r1.run_id, "agent-alpha", 14, 11000, False, "DEATH"),
    )
    assert rec1.prev_receipt_hash == GENESIS_HASH
    assert rec1.receipt_seq == 1

    # Commit run 2 for alpha (aborted at L2 -> still counts toward Rule #9!)
    r2 = store.commit_run_start(agent_id="agent-alpha", hero_class="Warrior", mode="official")
    rec2 = store.finalize_run(
        run_id=r2.run_id,
        status="ABORTED",
        max_depth=2,
        final_xp=400,
        ironman_clear=False,
        autopsy_report=_dummy_autopsy(r2.run_id, "agent-alpha", 2, 400, False, "ABORTED"),
    )
    assert rec2.prev_receipt_hash == rec1.receipt_sha256
    assert rec2.receipt_seq == 2

    # Agent beta gets depth 16 total with HIGHER XP tiebreaker than a tied competitor
    r3 = store.commit_run_start(agent_id="agent-beta", hero_class="Sorcerer", mode="official")
    store.finalize_run(
        run_id=r3.run_id,
        status="DEATH",
        max_depth=16,
        final_xp=25000,
        ironman_clear=False,
        autopsy_report=_dummy_autopsy(r3.run_id, "agent-beta", 16, 25000, False, "DEATH"),
    )

    ok, errs = store.verify_chain()
    assert ok and errs == []

    # Rule #9 cumulative depth: beta (16, 25000 XP) beats alpha (14 + 2 = 16, 11400 XP) via Rule #6 XP tiebreaker!
    lb = store.get_leaderboard(mode="official")
    assert [e.agent_id for e in lb] == ["agent-beta", "agent-alpha"]
    assert lb[0].cumulative_depth == 16 and lb[0].cumulative_xp == 25000
    assert lb[1].cumulative_depth == 16 and lb[1].aborted_runs == 1

    # Simulate direct SQLite tampering on max_depth -> verify_chain() MUST catch it
    with sqlite3.connect(str(db)) as conn:
        conn.execute("UPDATE runs SET max_depth = 48 WHERE run_id = ?", (r1.run_id,))
    ok_after, errs_after = store.verify_chain()
    assert not ok_after
    assert len(errs_after) >= 1 and "tamper detected" in errs_after[0].lower()
