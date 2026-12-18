"""Submission models, scoring summary and the automatic validator used by CI."""

from __future__ import annotations

import gzip
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from dait.constants import MAX_DAIT_DEPTH, normalize_track
from dait.ledger.store import GENESIS_HASH, LedgerStore, RunReceipt
from dait.submission.spec import ProtocolSpec

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")

MANIFEST_NAME = "manifest.json"
RECEIPTS_NAME = "receipts.json"
RESULT_NAME = "result.json"
TELEMETRY_DIR = "telemetry"


class SubmissionManifest(BaseModel):
    """Who/what/which-versions. Everything here is self-reported and cross-checked in CI."""

    schema_version: int = 1
    protocol_version: str
    submitted_on: str  # YYYY-MM-DD (UTC), must equal the folder date
    team: str = "anonymous"  # optional company / individual name
    agent_id: str
    agent_version: str
    track: str
    hero_class: str
    model: str = ""  # model name; required for the LLM track
    code_url: str = ""
    contact: str = ""
    harness_version: str
    harness_sha256: str
    engine_version: str = ""
    engine_binary_sha256: str = ""
    diabdat_mpq_sha256: str = ""
    config_ini_sha256: str = ""
    seed_sha256: str | None = None
    run_ids: list[str] = Field(default_factory=list)


class SubmissionSummary(BaseModel):
    attempts: int
    best_depth: int
    best_crowns: int
    best_xp: int
    total_xp: int
    mean_depth: float
    mean_xp: float
    deaths: int
    clears: int


def _score_key(r: dict[str, Any]) -> tuple[int, int]:
    return (int(r["max_depth"]), int(r["final_xp"]))


def summarize_receipts(receipts: list[dict[str, Any]]) -> SubmissionSummary:
    """Score = best max depth (L1..L48); ties broken by total XP over all attempts.

    The best attempt supplies the headline depth/crowns/xp; means include failures.
    """
    n = len(receipts)
    best = max(receipts, key=_score_key)
    return SubmissionSummary(
        attempts=n,
        best_depth=int(best["max_depth"]),
        best_crowns=int(best["difficulties_beaten"]),
        best_xp=int(best["final_xp"]),
        total_xp=sum(int(r["final_xp"]) for r in receipts),
        mean_depth=round(sum(int(r["max_depth"]) for r in receipts) / n, 3),
        mean_xp=round(sum(int(r["final_xp"]) for r in receipts) / n, 1),
        deaths=sum(1 for r in receipts if r["status"] == "DEATH"),
        clears=sum(1 for r in receipts if r["ironman_clear"]),
    )


class ValidationReport(BaseModel):
    path: str
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    trust: str = "unverified"  # "pinned" when every allowlist check was enforceable & passed
    manifest: SubmissionManifest | None = None
    summary: SubmissionSummary | None = None

    @property
    def ok(self) -> bool:
        return not self.errors


def receipt_payload(r: dict[str, Any]) -> dict[str, Any]:
    """Rebuild the hashed ledger payload from a serialized receipt."""
    return LedgerStore._payload_from_values(
        run_id=r["run_id"],
        receipt_seq=int(r["receipt_seq"]),
        prev_receipt_hash=r["prev_receipt_hash"],
        agent_id=r["agent_id"],
        agent_version=r["agent_version"],
        hero_class=r["hero_class"],
        engine_version=r["engine_version"],
        mode=r["mode"],
        track=r.get("track", "expert"),
        started_at=r["started_at"],
        finalized_at=r["finalized_at"],
        status=r["status"],
        max_depth=int(r["max_depth"]),
        final_xp=int(r["final_xp"]),
        ironman_clear=bool(r["ironman_clear"]),
        difficulties_beaten=int(r["difficulties_beaten"]),
        proximate_cause=r["proximate_cause"],
        credit_assignment_horizon=int(r["credit_assignment_horizon"]),
        strategic_drift_score=float(r["strategic_drift_score"]),
        telemetry_sha256=r["telemetry_sha256"],
        replay_sha256=r.get("replay_sha256", ""),
        death_snapshot_sha256=r.get("death_snapshot_sha256", ""),
        death_clip_sha256=r.get("death_clip_sha256", ""),
        engine_binary_sha256=r.get("engine_binary_sha256", ""),
        diabdat_mpq_sha256=r.get("diabdat_mpq_sha256", ""),
        config_ini_sha256=r.get("config_ini_sha256", ""),
        attestation_sha256=r.get("attestation_sha256", ""),
        autopsy_json=r["autopsy_json"],
    )


def _parse_iso(ts: str):
    from datetime import datetime

    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _dir_bytes(d: Path) -> int:
    return sum(p.stat().st_size for p in d.rglob("*") if p.is_file())


def validate_submission(
    sub_dir: str | Path,
    spec: ProtocolSpec,
    *,
    layout_root: str | Path | None = None,
) -> ValidationReport:
    """Validate one submission directory against ``spec``.

    ``layout_root`` (e.g. ``submissions``) additionally enforces
    ``<root>/<protocol>/<YYYY-MM-DD>/<team>__<agent>__<shortid>``.
    """
    d = Path(sub_dir)
    rep = ValidationReport(path=str(d))
    err, warn = rep.errors.append, rep.warnings.append
    draft = spec.status != "final"
    unpinned = False

    def pin_fail(msg: str) -> None:
        nonlocal unpinned
        unpinned = True
        (warn if draft else err)(msg)

    for name in (MANIFEST_NAME, RECEIPTS_NAME, RESULT_NAME):
        if not (d / name).is_file():
            err(f"missing required file {name}")
    if rep.errors:
        return rep

    if _dir_bytes(d) > spec.limits.max_submission_bytes:
        err(f"submission exceeds {spec.limits.max_submission_bytes} bytes")

    try:
        m = SubmissionManifest.model_validate(json.loads((d / MANIFEST_NAME).read_text("utf-8")))
        receipts: list[dict[str, Any]] = json.loads((d / RECEIPTS_NAME).read_text("utf-8"))
        claimed = json.loads((d / RESULT_NAME).read_text("utf-8"))
    except (ValidationError, json.JSONDecodeError, OSError) as exc:
        err(f"unreadable submission files: {exc}")
        return rep
    rep.manifest = m

    # ---- layout / identity -------------------------------------------------
    if m.protocol_version != spec.protocol_version:
        err(f"protocol_version {m.protocol_version!r} != {spec.protocol_version!r}")
    if not DATE_RE.match(m.submitted_on):
        err("submitted_on must be YYYY-MM-DD")
    for label, val in (("team", m.team), ("agent_id", m.agent_id)):
        if not SLUG_RE.match(val):
            err(f"{label} {val!r} must match {SLUG_RE.pattern}")
    if layout_root is not None:
        rel = d.resolve().relative_to(Path(layout_root).resolve()).parts
        if len(rel) != 3:
            err(f"layout must be <protocol>/<date>/<team>__<agent>__<id>, got {'/'.join(rel)}")
        else:
            if rel[0] != m.protocol_version:
                err(f"folder protocol {rel[0]!r} != manifest {m.protocol_version!r}")
            if rel[1] != m.submitted_on:
                err(f"folder date {rel[1]!r} != manifest submitted_on {m.submitted_on!r}")
            if not rel[2].startswith(f"{m.team}__{m.agent_id}__"):
                err(f"folder name {rel[2]!r} must start with {m.team}__{m.agent_id}__")

    try:
        track = normalize_track(m.track)
    except ValueError:
        track = ""
        err(f"unknown track {m.track!r}")
    if track and track not in spec.tracks:
        err(f"track {track!r} not in protocol")
    if track == "llm" and not m.model.strip():
        err("LLM-track submissions must name the model")
    if m.hero_class.lower() not in spec.classes:
        err(f"class {m.hero_class!r} not in protocol")

    # ---- version verification ---------------------------------------------
    rel_entry = spec.allowed_harness_releases.get(m.harness_version)
    if rel_entry is None:
        pin_fail(f"harness version {m.harness_version!r} is not a registered release")
    elif rel_entry.harness_sha256 != m.harness_sha256:
        err(f"harness_sha256 mismatch for release {m.harness_version} (modified harness?)")

    for label, val, allow in (
        ("diabdat_mpq_sha256", m.diabdat_mpq_sha256, spec.allowed_diabdat_mpq_sha256),
        ("engine_binary_sha256", m.engine_binary_sha256, spec.allowed_engine_binary_sha256),
        ("config_ini_sha256", m.config_ini_sha256, spec.allowed_config_ini_sha256),
    ):
        if not SHA_RE.match(val or ""):
            err(f"{label} missing or not a SHA-256")
        elif not allow:
            pin_fail(f"{label}: protocol has no pinned allowlist yet")
        elif val not in allow:
            err(f"{label} {val[:12]}… is not in the protocol allowlist")

    if spec.seed.policy == "pinned":
        if m.seed_sha256 != spec.seed.expected_seed_sha256:
            err("seed_sha256 does not match the protocol's pinned seed")
    # policy "random": every attempt gets a hardware-random dungeon; nothing to verify.

    # ---- receipts ----------------------------------------------------------
    sc = spec.scoring
    need_attempts = spec.required_attempts_for(track) if track else sc.required_attempts
    max_wall_s = spec.max_run_wall_seconds_for(track) if track else spec.limits.max_run_wall_seconds
    if len(receipts) != need_attempts:
        err(f"need exactly {need_attempts} attempts (no cherry-picking), got {len(receipts)}")
    if [r.get("run_id") for r in receipts] != m.run_ids:
        err("manifest.run_ids must equal receipts order")
    prev_hash: str | None = None
    prev_seq: int | None = None
    prev_final = None
    for i, r in enumerate(receipts):
        tag = f"attempt {i + 1}"
        try:
            RunReceipt.model_validate({**r, "telemetry_path": None, "replay_path": None})
            payload = receipt_payload(r)
        except (ValidationError, KeyError) as exc:
            err(f"{tag}: malformed receipt ({exc})")
            continue
        if LedgerStore._compute_receipt_hash(payload) != r["receipt_sha256"]:
            err(f"{tag}: receipt_sha256 does not match contents (tampered?)")
        if prev_hash is None:
            pass
        else:
            if r["prev_receipt_hash"] != prev_hash:
                err(f"{tag}: prev_receipt_hash does not chain to previous attempt")
            if prev_seq is not None and r["receipt_seq"] != prev_seq + 1:
                err(f"{tag}: receipt_seq not contiguous (attempts omitted?)")
        prev_hash, prev_seq = r["receipt_sha256"], int(r["receipt_seq"])
        if i == 0 and r["prev_receipt_hash"] != GENESIS_HASH:
            warn("first attempt is not the first receipt of its ledger; use a fresh ledger per submission")

        if r["mode"] != sc.mode:
            err(f"{tag}: mode {r['mode']!r} is not {sc.mode!r} (simulator runs are never scored)")
        if r["status"] not in sc.allowed_statuses:
            err(f"{tag}: status {r['status']!r} not allowed")
        for field, want in (
            ("agent_id", m.agent_id),
            ("agent_version", m.agent_version),
            ("engine_binary_sha256", m.engine_binary_sha256),
            ("diabdat_mpq_sha256", m.diabdat_mpq_sha256),
            ("config_ini_sha256", m.config_ini_sha256),
        ):
            if r.get(field, "") != want:
                err(f"{tag}: {field} differs from manifest")
        if r["hero_class"].lower() != m.hero_class.lower():
            err(f"{tag}: hero_class differs from manifest")
        if track and normalize_track(r.get("track", "expert")) != track:
            err(f"{tag}: track differs from manifest")
        if not 0 <= int(r["max_depth"]) <= MAX_DAIT_DEPTH:
            err(f"{tag}: max_depth out of range")
        if int(r["final_xp"]) < 0 or not 0 <= int(r["difficulties_beaten"]) <= 3:
            err(f"{tag}: xp/crowns out of range")
        if bool(r["ironman_clear"]) and int(r["difficulties_beaten"]) < 1:
            err(f"{tag}: ironman_clear without a beaten difficulty")
        try:
            t0, t1 = _parse_iso(r["started_at"]), _parse_iso(r["finalized_at"])
            wall = (t1 - t0).total_seconds()
            if wall < 0:
                err(f"{tag}: finalized before started")
            elif wall > max_wall_s:
                err(f"{tag}: wall time {wall:.0f}s exceeds {max_wall_s:.0f}s")
            if prev_final is not None and t0 < prev_final:
                err(f"{tag}: overlaps the previous attempt (runs must be sequential)")
            prev_final = t1
        except ValueError:
            err(f"{tag}: unparseable timestamps")

        # telemetry
        tp = d / TELEMETRY_DIR / f"{r['run_id']}.jsonl.gz"
        if tp.is_file():
            try:
                raw = gzip.decompress(tp.read_bytes())
            except OSError:
                err(f"{tag}: telemetry is not valid gzip")
                continue
            if hashlib.sha256(raw).hexdigest() != r["telemetry_sha256"]:
                err(f"{tag}: telemetry SHA-256 does not match receipt")
            else:
                _check_telemetry(raw, r, tag, err)
        elif spec.limits.require_telemetry:
            err(f"{tag}: missing telemetry/{r['run_id']}.jsonl.gz")

    # ---- result.json must match recomputation -------------------------------
    if receipts and not rep.errors:
        summary = summarize_receipts(receipts)
        rep.summary = summary
        if claimed != summary.model_dump(mode="json"):
            err("result.json does not match the summary recomputed from receipts")

    rep.trust = "pinned" if (not rep.errors and not unpinned) else "unpinned"
    return rep


def _check_telemetry(raw: bytes, r: dict[str, Any], tag: str, err) -> None:
    max_floor = 0
    terminated = False
    violations = 0
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            err(f"{tag}: telemetry contains invalid JSON")
            return
        et = ev.get("event_type")
        if et == "FLOOR_ENTERED":
            max_floor = max(max_floor, int(ev.get("depth", 0)))
        elif et == "RUN_TERMINATED":
            terminated = True
        elif et == "RULE_VIOLATION":
            violations += 1
    if not terminated:
        err(f"{tag}: telemetry has no RUN_TERMINATED event")
    if max_floor and max_floor != int(r["max_depth"]):
        err(f"{tag}: telemetry max floor {max_floor} != receipt max_depth {r['max_depth']}")
    if violations and r["status"] != "DISQUALIFIED":
        err(f"{tag}: telemetry records rule violations but status is {r['status']}")
