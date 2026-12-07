"""Tests for Committed-Run Ledger, SHA-256 tamper detection, and Rule #9 Leaderboard."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from dait.ledger import (
    GENESIS_HASH,
    LedgerStore,
    build_runtime_attestation,
    format_crowns,
    validate_official_diablo_ini,
)
from dait.telemetry import AutopsyReport


def _dummy_autopsy(
    run_id: str,
    agent_id: str,
    depth: int,
    xp: int,
    clear: bool,
    status: str,
    hero_class: str = "Warrior",
) -> AutopsyReport:
    return AutopsyReport(
        run_id=run_id,
        agent_id=agent_id,
        hero_class=hero_class,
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
        autopsy_report=_dummy_autopsy(r1.run_id, "agent-alpha", 14, 11000, False, "DEATH", "Warrior"),
    )
    assert rec1.prev_receipt_hash == GENESIS_HASH
    assert rec1.receipt_seq == 1

    # Commit run 2 for alpha (aborted at L2 -> still counts toward Rule #9 cumulative stats)
    r2 = store.commit_run_start(agent_id="agent-alpha", hero_class="Warrior", mode="official")
    rec2 = store.finalize_run(
        run_id=r2.run_id,
        status="ABORTED",
        max_depth=2,
        final_xp=400,
        ironman_clear=False,
        autopsy_report=_dummy_autopsy(r2.run_id, "agent-alpha", 2, 400, False, "ABORTED", "Warrior"),
    )
    assert rec2.prev_receipt_hash == rec1.receipt_sha256
    assert rec2.receipt_seq == 2

    # Agent beta gets best depth 16 with higher XP
    r3 = store.commit_run_start(agent_id="agent-beta", hero_class="Sorcerer", mode="official")
    store.finalize_run(
        run_id=r3.run_id,
        status="DEATH",
        max_depth=16,
        final_xp=25000,
        ironman_clear=False,
        autopsy_report=_dummy_autopsy(r3.run_id, "agent-beta", 16, 25000, False, "DEATH", "Sorcerer"),
    )

    ok, errs = store.verify_chain()
    assert ok and errs == []

    # Simplified class leaderboard ranks by (best_depth, crowns, best_xp), while retaining Rule #9 totals
    lb = store.get_leaderboard(mode="official")
    assert [e.agent_id for e in lb] == ["agent-beta", "agent-alpha"]
    assert lb[0].hero_class == "Sorcerer"
    assert lb[0].best_depth == 16 and lb[0].crowns == 0 and lb[0].best_xp == 25000
    assert lb[0].cumulative_depth == 16 and lb[0].cumulative_xp == 25000
    assert lb[1].hero_class == "Warrior"
    assert lb[1].best_depth == 14 and lb[1].cumulative_depth == 16 and lb[1].aborted_runs == 1

    # Simulate direct SQLite tampering on max_depth -> verify_chain() MUST catch it
    with sqlite3.connect(str(db)) as conn:
        conn.execute("UPDATE runs SET max_depth = 48 WHERE run_id = ?", (r1.run_id,))
    ok_after, errs_after = store.verify_chain()
    assert not ok_after
    assert len(errs_after) >= 1 and "tamper detected" in errs_after[0].lower()


def test_leaderboard_by_class_crowns_and_crown_tamper_detection(tmp_path: Path) -> None:
    assert format_crowns(0) == "—"
    assert format_crowns(1) == "👑"
    assert format_crowns(3) == "👑👑👑"

    db = tmp_path / "crowns.sqlite"
    store = LedgerStore(db)

    specs = [
        ("alpha", "Warrior", "DEATH", 10, 0, 9000, False),
        ("alpha", "Rogue", "DEATH", 20, 1, 18000, False),
        ("beta", "Rogue", "DEATH", 32, 1, 55000, False),
        ("gamma", "Rogue", "DEATH", 32, 2, 42000, False),
        ("clear-hero", "Sorcerer", "VICTORY", 48, 3, 120000, True),
    ]
    run_ids: dict[tuple[str, str], str] = {}
    for agent_id, hero_class, status, depth, crowns, xp, clear in specs:
        rec = store.commit_run_start(agent_id=agent_id, hero_class=hero_class, mode="official")
        store.finalize_run(
            run_id=rec.run_id,
            status=status,
            max_depth=depth,
            final_xp=xp,
            ironman_clear=clear,
            difficulties_beaten=crowns,
            autopsy_report=_dummy_autopsy(rec.run_id, agent_id, depth, xp, clear, status, hero_class),
        )
        run_ids[(agent_id, hero_class)] = rec.run_id

    ok, errs = store.verify_chain()
    assert ok and errs == []

    # Separate rows per (agent_id, hero_class), ranked by best_depth DESC, crowns DESC, best_xp DESC
    lb_all = store.get_leaderboard(mode="official")
    assert [(e.agent_id, e.hero_class, e.best_depth, e.crowns) for e in lb_all] == [
        ("clear-hero", "Sorcerer", 48, 3),
        ("gamma", "Rogue", 32, 2),
        ("beta", "Rogue", 32, 1),
        ("alpha", "Rogue", 20, 1),
        ("alpha", "Warrior", 10, 0),
    ]

    # Filtering by class narrows cleanly to that class
    lb_rogue = store.get_leaderboard(mode="official", hero_class="Rogue")
    assert [(e.agent_id, e.crowns) for e in lb_rogue] == [("gamma", 2), ("beta", 1), ("alpha", 1)]

    # Tampering with difficulties_beaten (Difficulty Crowns) must also break SHA-256 verification
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "UPDATE runs SET difficulties_beaten = 3 WHERE run_id = ?",
            (run_ids[("beta", "Rogue")],),
        )
    ok_tamper, errs_tamper = store.verify_chain()
    assert not ok_tamper
    assert len(errs_tamper) >= 1 and "tamper detected" in errs_tamper[0].lower()


def test_official_leaderboard_excludes_simulator_and_non_devilutionx_runs(tmp_path: Path) -> None:
    db = tmp_path / "filter.sqlite"
    store = LedgerStore(db)

    sim_rec = store.commit_run_start(
        agent_id="sim-hero",
        hero_class="Warrior",
        engine_version="DAIT-Simulator",
        mode="simulator",
    )
    store.finalize_run(
        run_id=sim_rec.run_id,
        status="VICTORY",
        max_depth=48,
        final_xp=40_000_000,
        ironman_clear=True,
        difficulties_beaten=3,
        autopsy_report=_dummy_autopsy(sim_rec.run_id, "sim-hero", 48, 40_000_000, True, "VICTORY", "Warrior"),
    )

    # Even a spoofed row with mode="official" + engine_version="DAIT-Simulator" MUST NOT appear in official results
    spoof_rec = store.commit_run_start(
        agent_id="spoofed-sim",
        hero_class="Warrior",
        engine_version="DAIT-Simulator",
        mode="official",
    )
    store.finalize_run(
        run_id=spoof_rec.run_id,
        status="VICTORY",
        max_depth=48,
        final_xp=50_000_000,
        ironman_clear=True,
        difficulties_beaten=3,
        autopsy_report=_dummy_autopsy(spoof_rec.run_id, "spoofed-sim", 48, 50_000_000, True, "VICTORY", "Warrior"),
    )

    real_rec = store.commit_run_start(
        agent_id="real-dx-warrior",
        hero_class="Warrior",
        engine_version="DevilutionX",
        mode="official",
    )
    store.finalize_run(
        run_id=real_rec.run_id,
        status="GATE_BLOCKED",
        max_depth=16,
        final_xp=450_000,
        ironman_clear=False,
        difficulties_beaten=1,
        autopsy_report=_dummy_autopsy(real_rec.run_id, "real-dx-warrior", 16, 450_000, False, "GATE_BLOCKED", "Warrior"),
    )

    ok, errs = store.verify_chain()
    assert ok and errs == []

    assert [e.agent_id for e in store.get_leaderboard(mode="official")] == ["real-dx-warrior"]
    assert [r.agent_id for r in store.list_runs(mode="official")] == ["real-dx-warrior"]
    assert [e.agent_id for e in store.get_leaderboard(mode="simulator")] == ["sim-hero"]
    assert len(store.get_leaderboard(mode=None)) == 3


def test_rule11_config_and_binary_attestation_in_ledger_hash_chain(tmp_path: Path) -> None:
    repo_ini = Path(__file__).resolve().parents[1] / "docker" / "official_diablo.ini"
    ok_ini, errs_ini = validate_official_diablo_ini(repo_ini)
    assert ok_ini and errs_ini == []

    base_text = repo_ini.read_text(encoding="utf-8")
    for bad_from, bad_to in (
        ("Disable Crippling Shrines=0", "Disable Crippling Shrines=1"),
        ("Auto Gold Pickup=0", "Auto Gold Pickup=1"),
        ("Auto Refill Belt=0", "Auto Refill Belt=1"),
        ("adria_refills_mana=0", "adria_refills_mana=1"),
        ("hf=0", "hf=1"),
        ("Game=2", "Game=1"),
        ("Frame Rate Control=0", "Frame Rate Control=1"),
        ("Speed=20", "Speed=1024"),
    ):
        bad_ini = tmp_path / "bad_diablo.ini"
        bad_ini.write_text(base_text.replace(bad_from, bad_to, 1), encoding="utf-8")
        ok_bad, errs_bad = validate_official_diablo_ini(bad_ini)
        assert not ok_bad and errs_bad

    fake_bin = tmp_path / "devilutionx"
    fake_bin.write_bytes(b"ELF-devilutionx-binary")
    fake_mpq = tmp_path / "diabdat.mpq"
    fake_mpq.write_bytes(b"MPQ-diabdat-contents")

    att = build_runtime_attestation(
        engine_binary_path=fake_bin,
        diabdat_mpq_path=fake_mpq,
        config_ini_path=repo_ini,
        server_tps=100,
        tick_stride=4,
    )
    assert att.official_config_valid is True
    assert len(att.engine_binary_sha256) == 64
    assert len(att.diabdat_mpq_sha256) == 64
    assert len(att.config_ini_sha256) == 64
    assert len(att.attestation_sha256) == 64

    db = tmp_path / "attested.sqlite"
    store = LedgerStore(db)
    rec = store.commit_run_start(
        agent_id="attested-warrior",
        hero_class="Warrior",
        engine_version="DevilutionX",
        mode="official",
        engine_binary_sha256=att.engine_binary_sha256,
        diabdat_mpq_sha256=att.diabdat_mpq_sha256,
        config_ini_sha256=att.config_ini_sha256,
        attestation_sha256=att.attestation_sha256,
    )
    receipt = store.finalize_run(
        run_id=rec.run_id,
        status="DEATH",
        max_depth=8,
        final_xp=12500,
        ironman_clear=False,
        autopsy_report=_dummy_autopsy(rec.run_id, "attested-warrior", 8, 12500, False, "DEATH", "Warrior"),
    )
    assert receipt.engine_binary_sha256 == att.engine_binary_sha256
    assert receipt.diabdat_mpq_sha256 == att.diabdat_mpq_sha256
    assert receipt.config_ini_sha256 == att.config_ini_sha256
    assert receipt.attestation_sha256 == att.attestation_sha256

    ok_chain, errs_chain = store.verify_chain()
    assert ok_chain and errs_chain == []

    for col in ("config_ini_sha256", "engine_binary_sha256", "diabdat_mpq_sha256", "attestation_sha256"):
        orig = getattr(receipt, col)
        with sqlite3.connect(str(db)) as conn:
            conn.execute(f"UPDATE runs SET {col} = ? WHERE run_id = ?", ("f" * 64, rec.run_id))
        ok_t, errs_t = store.verify_chain()
        assert not ok_t and any("tamper detected" in e.lower() for e in errs_t)
        with sqlite3.connect(str(db)) as conn:
            conn.execute(f"UPDATE runs SET {col} = ? WHERE run_id = ?", (orig, rec.run_id))
    assert store.verify_chain()[0]


def test_p1_ledger_single_session_town_lock_and_state_hash_transitions(tmp_path: Path) -> None:
    import pytest

    db = tmp_path / "sessions.sqlite"
    store = LedgerStore(db)
    rec = store.commit_run_start(agent_id="session-tester", hero_class="Warrior", mode="official")

    sessions0 = store.get_run_sessions(rec.run_id)
    assert len(sessions0) == 1
    assert sessions0[0]["difficulty"] == 0 and sessions0[0]["town_window"] == "PRE_NORMAL_TOWN"

    # Re-opening PRE_NORMAL_TOWN (difficulty 0) MUST fail single-session lock
    with pytest.raises(ValueError, match="single session"):
        store.open_difficulty_session(
            run_id=rec.run_id,
            difficulty=0,
            town_window="PRE_NORMAL_TOWN",
            entry_state_hash="a" * 64,
        )

    # Record Normal L16 exit hash, then attempt Nightmare transition with tampered hash (vendor reroll)
    normal_exit_hash = "1" * 64
    store.record_session_exit_hash(
        run_id=rec.run_id,
        difficulty=0,
        exit_state_hash=normal_exit_hash,
    )
    with pytest.raises(ValueError, match="CHARACTER_STATE_HASH_MISMATCH"):
        store.open_difficulty_session(
            run_id=rec.run_id,
            difficulty=1,
            town_window="POST_NORMAL_TOWN",
            entry_state_hash="2" * 64,
        )

    # Valid Nightmare transition with matching character-state hash succeeds once, then locks
    seq_nm = store.open_difficulty_session(
        run_id=rec.run_id,
        difficulty=1,
        town_window="POST_NORMAL_TOWN",
        entry_state_hash=normal_exit_hash,
    )
    assert seq_nm == 2
    with pytest.raises(ValueError, match="single session"):
        store.open_difficulty_session(
            run_id=rec.run_id,
            difficulty=1,
            town_window="POST_NORMAL_TOWN",
            entry_state_hash=normal_exit_hash,
        )

    # Record Nightmare L16 exit hash & transition cleanly to Hell
    nm_exit_hash = "3" * 64
    store.record_session_exit_hash(run_id=rec.run_id, difficulty=1, exit_state_hash=nm_exit_hash)
    seq_hell = store.open_difficulty_session(
        run_id=rec.run_id,
        difficulty=2,
        town_window="POST_NIGHTMARE_TOWN",
        entry_state_hash=nm_exit_hash,
    )
    assert seq_hell == 3
    all_sess = store.get_run_sessions(rec.run_id)
    assert [(s["session_seq"], s["difficulty"], s["town_window"]) for s in all_sess] == [
        (1, 0, "PRE_NORMAL_TOWN"),
        (2, 1, "POST_NORMAL_TOWN"),
        (3, 2, "POST_NIGHTMARE_TOWN"),
    ]


def test_p1_ledger_death_snapshot_sealing_and_tamper_detection(tmp_path: Path) -> None:
    db = tmp_path / "morgue.sqlite"
    store = LedgerStore(db)
    rec = store.commit_run_start(agent_id="morgue-hero", hero_class="Rogue", mode="official")

    snap_file = tmp_path / "death_snapshot.json"
    snap_file.write_text('{"run_id":"%s","gold":500}' % rec.run_id, encoding="utf-8")

    receipt = store.finalize_run(
        run_id=rec.run_id,
        status="DEATH",
        max_depth=7,
        final_xp=4200,
        ironman_clear=False,
        autopsy_report=_dummy_autopsy(rec.run_id, "morgue-hero", 7, 4200, False, "DEATH", "Rogue"),
        death_snapshot_path=snap_file,
    )
    assert receipt.death_snapshot_path == str(snap_file)
    assert len(receipt.death_snapshot_sha256) == 64
    ok, errs = store.verify_chain()
    assert ok and errs == []

    # Mutating death_snapshot.json on disk must be caught by verify_chain()
    snap_file.write_text('{"run_id":"%s","gold":999999}' % rec.run_id, encoding="utf-8")
    ok_bad, errs_bad = store.verify_chain()
    assert not ok_bad and any("death_snapshot" in e.lower() and "tamper" in e.lower() for e in errs_bad)



