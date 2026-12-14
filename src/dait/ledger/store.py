"""SQLite append-only Committed-Run Ledger with SHA-256 hash chaining & Class Crown Leaderboard."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from dait.constants import CompetitionTrack, normalize_track
from dait.telemetry.models import AutopsyReport

GENESIS_HASH = "0" * 64


def format_crowns(crowns: int) -> str:
    """Format difficulty crowns (1 crown per difficulty beaten: Normal, Nightmare, Hell)."""
    n = max(0, min(3, int(crowns)))
    return "👑" * n if n > 0 else "—"


class RunRecord(BaseModel):
    run_id: str
    agent_id: str
    agent_version: str
    hero_class: str
    engine_version: str
    mode: str
    track: str = CompetitionTrack.EXPERT.value
    started_at: str
    status: str
    max_depth: int = 0
    final_xp: int = 0
    ironman_clear: bool = False
    difficulties_beaten: int = 0
    engine_binary_sha256: str = ""
    diabdat_mpq_sha256: str = ""
    config_ini_sha256: str = ""
    attestation_sha256: str = ""


class RunReceipt(RunRecord):
    receipt_seq: int
    finalized_at: str
    proximate_cause: str
    credit_assignment_horizon: int
    strategic_drift_score: float
    telemetry_path: str | None = None
    telemetry_sha256: str = ""
    replay_path: str | None = None
    replay_sha256: str = ""
    death_snapshot_path: str | None = None
    death_snapshot_sha256: str = ""
    death_clip_path: str | None = None
    death_clip_sha256: str = ""
    autopsy_json: str = "{}"
    prev_receipt_hash: str
    receipt_sha256: str


class LeaderboardEntry(BaseModel):
    rank: int
    agent_id: str
    agent_version: str
    hero_class: str
    track: str = CompetitionTrack.EXPERT.value
    best_depth: int
    crowns: int
    best_xp: int
    total_runs: int
    cumulative_depth: int
    cumulative_xp: int
    clears: int
    disqualifications: int
    aborted_runs: int


class LedgerStore:
    """Tamper-evident committed-run ledger with class-based depth & crown rankings."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT UNIQUE NOT NULL,
                    agent_id TEXT NOT NULL,
                    agent_version TEXT NOT NULL,
                    hero_class TEXT NOT NULL,
                    engine_version TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    track TEXT NOT NULL DEFAULT 'expert',
                    seed_attestation TEXT,
                    started_at TEXT NOT NULL,
                    finalized_at TEXT,
                    status TEXT NOT NULL,
                    max_depth INTEGER NOT NULL DEFAULT 0,
                    final_xp INTEGER NOT NULL DEFAULT 0,
                    ironman_clear INTEGER NOT NULL DEFAULT 0,
                    difficulties_beaten INTEGER NOT NULL DEFAULT 0,
                    proximate_cause TEXT NOT NULL DEFAULT '',
                    credit_assignment_horizon INTEGER NOT NULL DEFAULT 0,
                    strategic_drift_score REAL NOT NULL DEFAULT 0.0,
                    telemetry_path TEXT,
                    telemetry_sha256 TEXT NOT NULL DEFAULT '',
                    replay_path TEXT,
                    replay_sha256 TEXT NOT NULL DEFAULT '',
                    death_snapshot_path TEXT,
                    death_snapshot_sha256 TEXT NOT NULL DEFAULT '',
                    death_clip_path TEXT,
                    death_clip_sha256 TEXT NOT NULL DEFAULT '',
                    engine_binary_sha256 TEXT NOT NULL DEFAULT '',
                    diabdat_mpq_sha256 TEXT NOT NULL DEFAULT '',
                    config_ini_sha256 TEXT NOT NULL DEFAULT '',
                    attestation_sha256 TEXT NOT NULL DEFAULT '',
                    autopsy_json TEXT NOT NULL DEFAULT '{}',
                    receipt_seq INTEGER,
                    prev_receipt_hash TEXT,
                    receipt_sha256 TEXT
                );

                CREATE TABLE IF NOT EXISTS run_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    session_seq INTEGER NOT NULL,
                    difficulty INTEGER NOT NULL DEFAULT 0,
                    town_window TEXT NOT NULL DEFAULT '',
                    entry_state_hash TEXT NOT NULL DEFAULT '',
                    exit_state_hash TEXT NOT NULL DEFAULT '',
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    end_reason TEXT,
                    FOREIGN KEY (run_id) REFERENCES runs(run_id)
                );
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
            if "track" not in cols:
                conn.execute("ALTER TABLE runs ADD COLUMN track TEXT NOT NULL DEFAULT 'expert'")
            if "difficulties_beaten" not in cols:
                conn.execute("ALTER TABLE runs ADD COLUMN difficulties_beaten INTEGER NOT NULL DEFAULT 0")
            if "replay_path" not in cols:
                conn.execute("ALTER TABLE runs ADD COLUMN replay_path TEXT")
            if "replay_sha256" not in cols:
                conn.execute("ALTER TABLE runs ADD COLUMN replay_sha256 TEXT NOT NULL DEFAULT ''")
            if "death_snapshot_path" not in cols:
                conn.execute("ALTER TABLE runs ADD COLUMN death_snapshot_path TEXT")
            if "death_snapshot_sha256" not in cols:
                conn.execute("ALTER TABLE runs ADD COLUMN death_snapshot_sha256 TEXT NOT NULL DEFAULT ''")
            if "death_clip_path" not in cols:
                conn.execute("ALTER TABLE runs ADD COLUMN death_clip_path TEXT")
            if "death_clip_sha256" not in cols:
                conn.execute("ALTER TABLE runs ADD COLUMN death_clip_sha256 TEXT NOT NULL DEFAULT ''")
            for col in (
                "engine_binary_sha256",
                "diabdat_mpq_sha256",
                "config_ini_sha256",
                "attestation_sha256",
            ):
                if col not in cols:
                    conn.execute(f"ALTER TABLE runs ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")

            sess_cols = {r["name"] for r in conn.execute("PRAGMA table_info(run_sessions)").fetchall()}
            for scol in ("town_window", "entry_state_hash", "exit_state_hash"):
                if scol not in sess_cols:
                    conn.execute(f"ALTER TABLE run_sessions ADD COLUMN {scol} TEXT NOT NULL DEFAULT ''")

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(UTC).isoformat()

    @staticmethod
    def _file_sha256(path: str | Path | None) -> str:
        if path is None:
            return ""
        p = Path(path)
        if not p.exists() or not p.is_file():
            return ""
        h = hashlib.sha256()
        with p.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()

    @staticmethod
    def _compute_receipt_hash(payload: dict) -> str:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _payload_from_values(
        *,
        run_id: str,
        receipt_seq: int,
        prev_receipt_hash: str,
        agent_id: str,
        agent_version: str,
        hero_class: str,
        engine_version: str,
        mode: str,
        track: str = CompetitionTrack.EXPERT.value,
        started_at: str,
        finalized_at: str,
        status: str,
        max_depth: int,
        final_xp: int,
        ironman_clear: bool,
        difficulties_beaten: int,
        proximate_cause: str,
        credit_assignment_horizon: int,
        strategic_drift_score: float,
        telemetry_sha256: str,
        autopsy_json: str,
        replay_sha256: str = "",
        death_snapshot_sha256: str = "",
        death_clip_sha256: str = "",
        engine_binary_sha256: str = "",
        diabdat_mpq_sha256: str = "",
        config_ini_sha256: str = "",
        attestation_sha256: str = "",
    ) -> dict:
        payload = {
            "agent_id": agent_id,
            "agent_version": agent_version,
            "autopsy_json": autopsy_json,
            "credit_assignment_horizon": int(credit_assignment_horizon),
            "difficulties_beaten": int(difficulties_beaten),
            "engine_version": engine_version,
            "final_xp": int(final_xp),
            "finalized_at": finalized_at,
            "hero_class": hero_class,
            "ironman_clear": bool(ironman_clear),
            "max_depth": int(max_depth),
            "mode": mode,
            "prev_receipt_hash": prev_receipt_hash,
            "proximate_cause": proximate_cause,
            "receipt_seq": int(receipt_seq),
            "run_id": run_id,
            "started_at": started_at,
            "status": status,
            "strategic_drift_score": round(float(strategic_drift_score), 6),
            "telemetry_sha256": telemetry_sha256,
        }
        if replay_sha256:
            payload["replay_sha256"] = replay_sha256
        if death_snapshot_sha256:
            payload["death_snapshot_sha256"] = death_snapshot_sha256
        if death_clip_sha256:
            payload["death_clip_sha256"] = death_clip_sha256
        if engine_binary_sha256:
            payload["engine_binary_sha256"] = engine_binary_sha256
        if diabdat_mpq_sha256:
            payload["diabdat_mpq_sha256"] = diabdat_mpq_sha256
        if config_ini_sha256:
            payload["config_ini_sha256"] = config_ini_sha256
        if attestation_sha256:
            payload["attestation_sha256"] = attestation_sha256
        norm_track = normalize_track(track)
        if norm_track != CompetitionTrack.EXPERT.value:
            payload["track"] = norm_track
        return payload

    def commit_run_start(
        self,
        *,
        agent_id: str,
        agent_version: str = "0.1.0",
        hero_class: str = "Warrior",
        engine_version: str = "DevilutionX-DAPI",
        mode: str = "official",
        track: str = CompetitionTrack.EXPERT.value,
        seed_attestation: str | None = None,
        run_id: str | None = None,
        engine_binary_sha256: str = "",
        diabdat_mpq_sha256: str = "",
        config_ini_sha256: str = "",
        attestation_sha256: str = "",
    ) -> RunRecord:
        """Commit a run BEFORE Frame 0 is delivered to prevent seed cherry-picking."""
        rid = run_id or f"run-{uuid.uuid4().hex[:12]}"
        norm_track = normalize_track(track)
        started_at = self._now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, agent_id, agent_version, hero_class, engine_version,
                    mode, track, seed_attestation, started_at, status, max_depth, final_xp,
                    ironman_clear, difficulties_beaten,
                    engine_binary_sha256, diabdat_mpq_sha256, config_ini_sha256, attestation_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'IN_PROGRESS', 0, 0, 0, 0, ?, ?, ?, ?)
                """,
                (
                    rid,
                    agent_id,
                    agent_version,
                    hero_class,
                    engine_version,
                    mode,
                    norm_track,
                    seed_attestation,
                    started_at,
                    engine_binary_sha256,
                    diabdat_mpq_sha256,
                    config_ini_sha256,
                    attestation_sha256,
                ),
            )
            conn.execute(
                """
                INSERT INTO run_sessions (run_id, session_seq, difficulty, town_window, started_at)
                VALUES (?, 1, 0, 'PRE_NORMAL_TOWN', ?)
                """,
                (rid, started_at),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        return RunRecord(
            run_id=rid,
            agent_id=agent_id,
            agent_version=agent_version,
            hero_class=hero_class,
            engine_version=engine_version,
            mode=mode,
            track=norm_track,
            started_at=started_at,
            status="IN_PROGRESS",
            max_depth=0,
            final_xp=0,
            ironman_clear=False,
            difficulties_beaten=0,
            engine_binary_sha256=engine_binary_sha256,
            diabdat_mpq_sha256=diabdat_mpq_sha256,
            config_ini_sha256=config_ini_sha256,
            attestation_sha256=attestation_sha256,
        )

    def record_session_exit_hash(
        self,
        *,
        run_id: str,
        difficulty: int,
        exit_state_hash: str,
        end_reason: str = "DIFFICULTY_COMPLETED",
    ) -> None:
        """Persist authoritative character-state hash at the end of a difficulty leg."""
        now_iso = self._now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT id FROM run_sessions WHERE run_id = ? AND difficulty = ? ORDER BY session_seq DESC LIMIT 1",
                (run_id, int(difficulty)),
            ).fetchone()
            if row is None:
                raise KeyError(f"No session found for run_id={run_id} difficulty={difficulty}")
            conn.execute(
                """
                UPDATE run_sessions
                SET exit_state_hash = ?,
                    ended_at = COALESCE(ended_at, ?),
                    end_reason = COALESCE(end_reason, ?)
                WHERE id = ?
                """,
                (exit_state_hash, now_iso, end_reason, row["id"]),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def open_difficulty_session(
        self,
        *,
        run_id: str,
        difficulty: int,
        town_window: str,
        entry_state_hash: str = "",
    ) -> int:
        """Open a single legal town-window session for a difficulty, verifying prior state hash."""
        diff_i = int(difficulty)
        now_iso = self._now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT id, session_seq, town_window FROM run_sessions WHERE run_id = ? AND difficulty = ?",
                (run_id, diff_i),
            ).fetchone()
            if existing is not None:
                raise ValueError(
                    f"Town window '{town_window}' (difficulty={diff_i}) is locked to a single session "
                    f"for run {run_id} (already opened as seq={existing['session_seq']})"
                )

            if diff_i > 0:
                prev_row = conn.execute(
                    "SELECT id, exit_state_hash, ended_at FROM run_sessions WHERE run_id = ? AND difficulty = ? ORDER BY session_seq DESC LIMIT 1",
                    (run_id, diff_i - 1),
                ).fetchone()
                if prev_row is not None and prev_row["exit_state_hash"]:
                    if not entry_state_hash or entry_state_hash != prev_row["exit_state_hash"]:
                        raise ValueError(
                            f"CHARACTER_STATE_HASH_MISMATCH on transition to {town_window} "
                            f"(expected {str(prev_row['exit_state_hash'])[:12]}, "
                            f"got {str(entry_state_hash)[:12]})"
                        )
                if prev_row is not None and prev_row["ended_at"] is None:
                    conn.execute(
                        "UPDATE run_sessions SET ended_at = ?, end_reason = ? WHERE id = ?",
                        (now_iso, f"TRANSITION_TO_{town_window}", prev_row["id"]),
                    )

            seq_row = conn.execute(
                "SELECT COALESCE(MAX(session_seq), 0) AS max_seq FROM run_sessions WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            next_seq = int(seq_row["max_seq"]) + 1
            conn.execute(
                """
                INSERT INTO run_sessions (
                    run_id, session_seq, difficulty, town_window, entry_state_hash, started_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (run_id, next_seq, diff_i, town_window, entry_state_hash, now_iso),
            )
            conn.execute("COMMIT")
            return next_seq
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_run_sessions(self, run_id: str) -> list[dict[str, Any]]:
        """Return ordered town/difficulty sessions recorded for `run_id`."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM run_sessions WHERE run_id = ? ORDER BY session_seq ASC",
                (run_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def finalize_run(
        self,
        *,
        run_id: str,
        status: str,
        max_depth: int,
        final_xp: int,
        ironman_clear: bool,
        difficulties_beaten: int = 0,
        autopsy_report: AutopsyReport | None = None,
        telemetry_path: str | Path | None = None,
        replay_path: str | Path | None = None,
        death_snapshot_path: str | Path | None = None,
        death_clip_path: str | Path | None = None,
        hero_class: str | None = None,
    ) -> RunReceipt:
        """Finalize a committed run and seal its hash-chained cryptographic receipt."""
        finalized_at = self._now_iso()
        proximate = autopsy_report.proximate_cause if autopsy_report else status
        cah = autopsy_report.credit_assignment_horizon if autopsy_report else 0
        drift = autopsy_report.strategic_drift_score if autopsy_report else 0.0
        autopsy_json = (
            json.dumps(autopsy_report.model_dump(), sort_keys=True, separators=(",", ":"))
            if autopsy_report is not None
            else "{}"
        )
        tpath_str = str(telemetry_path) if telemetry_path is not None else None
        t_sha = self._file_sha256(telemetry_path)
        rpath_str = str(replay_path) if replay_path is not None else None
        r_sha = self._file_sha256(replay_path)
        dspath_str = str(death_snapshot_path) if death_snapshot_path is not None else None
        ds_sha = self._file_sha256(death_snapshot_path)
        dcpath_str = str(death_clip_path) if death_clip_path is not None else None
        dc_sha = self._file_sha256(death_clip_path)

        effective_crowns = max(
            int(difficulties_beaten),
            3 if ironman_clear else (2 if max_depth > 32 else (1 if max_depth > 16 else 0)),
        )

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown run_id={run_id}")
            if row["receipt_sha256"]:
                raise ValueError(f"Run {run_id} is already finalized")

            prev_row = conn.execute(
                "SELECT receipt_seq, receipt_sha256 FROM runs WHERE receipt_seq IS NOT NULL ORDER BY receipt_seq DESC LIMIT 1"
            ).fetchone()
            receipt_seq = (int(prev_row["receipt_seq"]) + 1) if prev_row is not None else 1
            prev_hash = str(prev_row["receipt_sha256"]) if prev_row is not None else GENESIS_HASH

            eb_sha = str(row["engine_binary_sha256"] or "")
            mpq_sha = str(row["diabdat_mpq_sha256"] or "")
            ini_sha = str(row["config_ini_sha256"] or "")
            att_sha = str(row["attestation_sha256"] or "")

            row_track = str(row["track"] or CompetitionTrack.EXPERT.value) if "track" in row.keys() else CompetitionTrack.EXPERT.value
            resolved_hero_class = hero_class or (autopsy_report.hero_class if autopsy_report else row["hero_class"])
            payload = self._payload_from_values(
                run_id=run_id,
                receipt_seq=receipt_seq,
                prev_receipt_hash=prev_hash,
                agent_id=row["agent_id"],
                agent_version=row["agent_version"],
                hero_class=resolved_hero_class,
                engine_version=row["engine_version"],
                mode=row["mode"],
                track=row_track,
                started_at=row["started_at"],
                finalized_at=finalized_at,
                status=status,
                max_depth=max_depth,
                final_xp=final_xp,
                ironman_clear=ironman_clear,
                difficulties_beaten=effective_crowns,
                proximate_cause=proximate,
                credit_assignment_horizon=cah,
                strategic_drift_score=drift,
                telemetry_sha256=t_sha,
                replay_sha256=r_sha,
                death_snapshot_sha256=ds_sha,
                death_clip_sha256=dc_sha,
                engine_binary_sha256=eb_sha,
                diabdat_mpq_sha256=mpq_sha,
                config_ini_sha256=ini_sha,
                attestation_sha256=att_sha,
                autopsy_json=autopsy_json,
            )
            receipt_hash = self._compute_receipt_hash(payload)

            conn.execute(
                """
                UPDATE runs
                SET hero_class = ?,
                    finalized_at = ?,
                    status = ?,
                    max_depth = ?,
                    final_xp = ?,
                    ironman_clear = ?,
                    difficulties_beaten = ?,
                    proximate_cause = ?,
                    credit_assignment_horizon = ?,
                    strategic_drift_score = ?,
                    telemetry_path = ?,
                    telemetry_sha256 = ?,
                    replay_path = ?,
                    replay_sha256 = ?,
                    death_snapshot_path = ?,
                    death_snapshot_sha256 = ?,
                    death_clip_path = ?,
                    death_clip_sha256 = ?,
                    autopsy_json = ?,
                    receipt_seq = ?,
                    prev_receipt_hash = ?,
                    receipt_sha256 = ?
                WHERE run_id = ?
                """,
                (
                    resolved_hero_class,
                    finalized_at,
                    status,
                    int(max_depth),
                    int(final_xp),
                    1 if ironman_clear else 0,
                    effective_crowns,
                    proximate,
                    int(cah),
                    round(float(drift), 6),
                    tpath_str,
                    t_sha,
                    rpath_str,
                    r_sha,
                    dspath_str,
                    ds_sha,
                    dcpath_str,
                    dc_sha,
                    autopsy_json,
                    receipt_seq,
                    prev_hash,
                    receipt_hash,
                    run_id,
                ),
            )
            conn.execute(
                """
                UPDATE run_sessions
                SET ended_at = ?, end_reason = ?
                WHERE run_id = ? AND ended_at IS NULL
                """,
                (finalized_at, status, run_id),
            )
            conn.execute("COMMIT")

            return RunReceipt(
                run_id=run_id,
                agent_id=row["agent_id"],
                agent_version=row["agent_version"],
                hero_class=resolved_hero_class,
                engine_version=row["engine_version"],
                mode=row["mode"],
                track=row_track,
                started_at=row["started_at"],
                finalized_at=finalized_at,
                status=status,
                max_depth=int(max_depth),
                final_xp=int(final_xp),
                ironman_clear=ironman_clear,
                difficulties_beaten=effective_crowns,
                engine_binary_sha256=eb_sha,
                diabdat_mpq_sha256=mpq_sha,
                config_ini_sha256=ini_sha,
                attestation_sha256=att_sha,
                proximate_cause=proximate,
                credit_assignment_horizon=int(cah),
                strategic_drift_score=round(float(drift), 6),
                telemetry_path=tpath_str,
                telemetry_sha256=t_sha,
                replay_path=rpath_str,
                replay_sha256=r_sha,
                death_snapshot_path=dspath_str,
                death_snapshot_sha256=ds_sha,
                death_clip_path=dcpath_str,
                death_clip_sha256=dc_sha,
                autopsy_json=autopsy_json,
                receipt_seq=receipt_seq,
                prev_receipt_hash=prev_hash,
                receipt_sha256=receipt_hash,
            )
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def verify_chain(self) -> tuple[bool, list[str]]:
        """Verify SHA-256 hash chain across all finalized run receipts."""
        errors: list[str] = []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE receipt_seq IS NOT NULL ORDER BY receipt_seq ASC"
            ).fetchall()

        expected_seq = 1
        expected_prev = GENESIS_HASH
        for row in rows:
            rid = row["run_id"]
            if int(row["receipt_seq"]) != expected_seq:
                errors.append(
                    f"Run {rid}: expected receipt_seq={expected_seq}, found {row['receipt_seq']}"
                )
            if row["prev_receipt_hash"] != expected_prev:
                errors.append(
                    f"Run {rid}: prev_receipt_hash mismatch (expected {expected_prev[:12]}, got {str(row['prev_receipt_hash'])[:12]})"
                )
            r_sha = str(row["replay_sha256"] or "")
            ds_sha = str(row["death_snapshot_sha256"] or "") if "death_snapshot_sha256" in row.keys() else ""
            dc_sha = str(row["death_clip_sha256"] or "") if "death_clip_sha256" in row.keys() else ""
            eb_sha = str(row["engine_binary_sha256"] or "")
            mpq_sha = str(row["diabdat_mpq_sha256"] or "")
            ini_sha = str(row["config_ini_sha256"] or "")
            att_sha = str(row["attestation_sha256"] or "")
            row_track = str(row["track"] or CompetitionTrack.EXPERT.value) if "track" in row.keys() else CompetitionTrack.EXPERT.value
            payload = self._payload_from_values(
                run_id=rid,
                receipt_seq=int(row["receipt_seq"]),
                prev_receipt_hash=str(row["prev_receipt_hash"]),
                agent_id=row["agent_id"],
                agent_version=row["agent_version"],
                hero_class=row["hero_class"],
                engine_version=row["engine_version"],
                mode=row["mode"],
                track=row_track,
                started_at=row["started_at"],
                finalized_at=row["finalized_at"],
                status=row["status"],
                max_depth=int(row["max_depth"]),
                final_xp=int(row["final_xp"]),
                ironman_clear=bool(row["ironman_clear"]),
                difficulties_beaten=int(row["difficulties_beaten"]),
                proximate_cause=row["proximate_cause"],
                credit_assignment_horizon=int(row["credit_assignment_horizon"]),
                strategic_drift_score=float(row["strategic_drift_score"]),
                telemetry_sha256=row["telemetry_sha256"],
                replay_sha256=r_sha,
                death_snapshot_sha256=ds_sha,
                death_clip_sha256=dc_sha,
                engine_binary_sha256=eb_sha,
                diabdat_mpq_sha256=mpq_sha,
                config_ini_sha256=ini_sha,
                attestation_sha256=att_sha,
                autopsy_json=row["autopsy_json"],
            )
            recomputed = self._compute_receipt_hash(payload)
            if recomputed != row["receipt_sha256"]:
                errors.append(
                    f"Run {rid}: receipt_sha256 tamper detected (expected {recomputed[:12]}, stored {str(row['receipt_sha256'])[:12]})"
                )
            tpath = row["telemetry_path"]
            if tpath and row["telemetry_sha256"] and Path(tpath).exists():
                disk_sha = self._file_sha256(tpath)
                if disk_sha != row["telemetry_sha256"]:
                    errors.append(f"Run {rid}: telemetry file {tpath} SHA-256 mismatch")

            rpath = row["replay_path"]
            if r_sha:
                if not rpath or not Path(rpath).exists():
                    errors.append(f"Run {rid}: replay file {rpath} missing on disk (tamper detected)")
                else:
                    disk_r_sha = self._file_sha256(rpath)
                    if disk_r_sha != r_sha:
                        errors.append(f"Run {rid}: replay file {rpath} SHA-256 mismatch (tamper detected)")

            dspath = row["death_snapshot_path"] if "death_snapshot_path" in row.keys() else None
            if ds_sha:
                if not dspath or not Path(dspath).exists():
                    errors.append(f"Run {rid}: death_snapshot file {dspath} missing on disk (tamper detected)")
                else:
                    disk_ds_sha = self._file_sha256(dspath)
                    if disk_ds_sha != ds_sha:
                        errors.append(f"Run {rid}: death_snapshot file {dspath} SHA-256 mismatch (tamper detected)")

            dcpath = row["death_clip_path"] if "death_clip_path" in row.keys() else None
            if dc_sha:
                if not dcpath or not Path(dcpath).exists():
                    errors.append(f"Run {rid}: death_clip file {dcpath} missing on disk (tamper detected)")
                else:
                    disk_dc_sha = self._file_sha256(dcpath)
                    if disk_dc_sha != dc_sha:
                        errors.append(f"Run {rid}: death_clip file {dcpath} SHA-256 mismatch (tamper detected)")

            expected_seq += 1
            expected_prev = str(row["receipt_sha256"])

        return (len(errors) == 0, errors)

    def get_run(self, run_id: str) -> RunRecord | RunReceipt | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        if row["receipt_sha256"]:
            return self._row_to_receipt(row)
        return RunRecord(
            run_id=row["run_id"],
            agent_id=row["agent_id"],
            agent_version=row["agent_version"],
            hero_class=row["hero_class"],
            engine_version=row["engine_version"],
            mode=row["mode"],
            track=str(row["track"] or CompetitionTrack.EXPERT.value) if "track" in row.keys() else CompetitionTrack.EXPERT.value,
            started_at=row["started_at"],
            status=row["status"],
            max_depth=int(row["max_depth"]),
            final_xp=int(row["final_xp"]),
            ironman_clear=bool(row["ironman_clear"]),
            difficulties_beaten=int(row["difficulties_beaten"]),
            engine_binary_sha256=str(row["engine_binary_sha256"] or ""),
            diabdat_mpq_sha256=str(row["diabdat_mpq_sha256"] or ""),
            config_ini_sha256=str(row["config_ini_sha256"] or ""),
            attestation_sha256=str(row["attestation_sha256"] or ""),
        )

    def list_runs(
        self,
        *,
        mode: str | None = None,
        track: str | None = None,
        limit: int = 100,
    ) -> list[RunReceipt]:
        query = "SELECT * FROM runs WHERE receipt_sha256 IS NOT NULL"
        params: list = []
        if mode is not None:
            query += " AND mode = ?"
            params.append(mode)
            if mode == "official":
                query += (
                    " AND LOWER(engine_version) LIKE '%devilutionx%'"
                    " AND LOWER(engine_version) NOT LIKE '%simulator%'"
                )
        if track is not None and str(track).lower() != "all":
            query += " AND track = ?"
            params.append(normalize_track(track))
        query += " ORDER BY receipt_seq DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_receipt(r) for r in rows]

    @staticmethod
    def _row_to_receipt(row: sqlite3.Row) -> RunReceipt:
        return RunReceipt(
            run_id=row["run_id"],
            agent_id=row["agent_id"],
            agent_version=row["agent_version"],
            hero_class=row["hero_class"],
            engine_version=row["engine_version"],
            mode=row["mode"],
            track=str(row["track"] or CompetitionTrack.EXPERT.value) if "track" in row.keys() else CompetitionTrack.EXPERT.value,
            started_at=row["started_at"],
            finalized_at=row["finalized_at"],
            status=row["status"],
            max_depth=int(row["max_depth"]),
            final_xp=int(row["final_xp"]),
            ironman_clear=bool(row["ironman_clear"]),
            difficulties_beaten=int(row["difficulties_beaten"]),
            engine_binary_sha256=str(row["engine_binary_sha256"] or ""),
            diabdat_mpq_sha256=str(row["diabdat_mpq_sha256"] or ""),
            config_ini_sha256=str(row["config_ini_sha256"] or ""),
            attestation_sha256=str(row["attestation_sha256"] or ""),
            proximate_cause=row["proximate_cause"],
            credit_assignment_horizon=int(row["credit_assignment_horizon"]),
            strategic_drift_score=float(row["strategic_drift_score"]),
            telemetry_path=row["telemetry_path"],
            telemetry_sha256=row["telemetry_sha256"],
            replay_path=row["replay_path"],
            replay_sha256=row["replay_sha256"] or "",
            death_snapshot_path=row["death_snapshot_path"] if "death_snapshot_path" in row.keys() else None,
            death_snapshot_sha256=str(row["death_snapshot_sha256"] or "") if "death_snapshot_sha256" in row.keys() else "",
            death_clip_path=row["death_clip_path"] if "death_clip_path" in row.keys() else None,
            death_clip_sha256=str(row["death_clip_sha256"] or "") if "death_clip_sha256" in row.keys() else "",
            autopsy_json=row["autopsy_json"],
            receipt_seq=int(row["receipt_seq"]),
            prev_receipt_hash=row["prev_receipt_hash"],
            receipt_sha256=row["receipt_sha256"],
        )

    def get_leaderboard(
        self,
        *,
        mode: str | None = "official",
        hero_class: str | None = None,
        track: str | None = None,
    ) -> list[LeaderboardEntry]:
        """Rank agents by best depth reached per class & track, with Difficulty Crowns and XP tiebreaker."""
        clauses: list[str] = []
        params: list = []
        if mode is not None:
            clauses.append("mode = ?")
            params.append(mode)
            if mode == "official":
                clauses.append(
                    "LOWER(engine_version) LIKE '%devilutionx%'"
                    " AND LOWER(engine_version) NOT LIKE '%simulator%'"
                )
        if hero_class is not None and hero_class.lower() != "all":
            clauses.append("LOWER(hero_class) = LOWER(?)")
            params.append(hero_class)
        if track is not None and str(track).lower() != "all":
            clauses.append("track = ?")
            params.append(normalize_track(track))

        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        query = f"""
            SELECT
                agent_id,
                MAX(agent_version) AS agent_version,
                hero_class,
                track,
                MAX(max_depth) AS best_depth,
                MAX(difficulties_beaten) AS crowns,
                MAX(final_xp) AS best_xp,
                COUNT(*) AS total_runs,
                SUM(max_depth) AS cumulative_depth,
                SUM(final_xp) AS cumulative_xp,
                SUM(CASE WHEN ironman_clear = 1 THEN 1 ELSE 0 END) AS clears,
                SUM(CASE WHEN status = 'DISQUALIFIED' THEN 1 ELSE 0 END) AS disqualifications,
                SUM(CASE WHEN status IN ('ABORTED', 'IN_PROGRESS') THEN 1 ELSE 0 END) AS aborted_runs
            FROM runs
            {where_sql}
            GROUP BY agent_id, hero_class, track
            ORDER BY best_depth DESC, crowns DESC, best_xp DESC, cumulative_depth DESC, agent_id ASC, hero_class ASC, track ASC
        """
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()

        entries: list[LeaderboardEntry] = []
        for idx, row in enumerate(rows, start=1):
            entries.append(
                LeaderboardEntry(
                    rank=idx,
                    agent_id=row["agent_id"],
                    agent_version=row["agent_version"],
                    hero_class=row["hero_class"],
                    track=str(row["track"] or CompetitionTrack.EXPERT.value),
                    best_depth=int(row["best_depth"] or 0),
                    crowns=int(row["crowns"] or 0),
                    best_xp=int(row["best_xp"] or 0),
                    total_runs=int(row["total_runs"]),
                    cumulative_depth=int(row["cumulative_depth"] or 0),
                    cumulative_xp=int(row["cumulative_xp"] or 0),
                    clears=int(row["clears"] or 0),
                    disqualifications=int(row["disqualifications"] or 0),
                    aborted_runs=int(row["aborted_runs"] or 0),
                )
            )
        return entries
