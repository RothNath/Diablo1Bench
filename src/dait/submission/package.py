"""Build a submission folder from a local ledger (real DevilutionX runs only)."""

from __future__ import annotations

import gzip
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import dait
from dait.ledger.store import LedgerStore
from dait.submission.harness import compute_harness_sha256
from dait.submission.spec import ProtocolSpec
from dait.submission.validate import (
    MANIFEST_NAME,
    RECEIPTS_NAME,
    RESULT_NAME,
    TELEMETRY_DIR,
    SubmissionManifest,
    summarize_receipts,
)


class PackageError(RuntimeError):
    pass


def package_submission(
    *,
    ledger_path: str | Path,
    out_root: str | Path,
    spec: ProtocolSpec,
    team: str,
    agent_id: str,
    hero_class: str,
    track: str | None = None,
    model: str = "",
    code_url: str = "",
    contact: str = "",
    seed_sha256: str | None = None,
    today: str | None = None,
) -> Path:
    """Package the *last* ``required_attempts`` official runs of ``agent_id``/``hero_class``.

    All attempts must be consecutive ledger receipts, so failed runs cannot be dropped.
    """
    store = LedgerStore(ledger_path)
    runs = [
        r
        for r in store.list_runs(mode=spec.scoring.mode)
        if r.agent_id == agent_id and r.hero_class.lower() == hero_class.lower()
        and (track is None or r.track == track)
    ]
    receipts = [r for r in runs if hasattr(r, "receipt_seq")]
    receipts.sort(key=lambda r: r.receipt_seq)
    effective_track = track if track is not None else (receipts[-1].track if receipts else "expert")
    need = spec.required_attempts_for(effective_track)
    if len(receipts) < need:
        raise PackageError(f"need {need} finalized official runs for track={effective_track!r}, ledger has {len(receipts)}")
    chosen = receipts[-need:]
    if [r.receipt_seq for r in chosen] != list(range(chosen[0].receipt_seq, chosen[0].receipt_seq + need)):
        raise PackageError(
            "the last attempts are not consecutive ledger receipts; "
            "use a dedicated ledger (one agent+class per submission)"
        )
    first = chosen[0]
    for f in ("engine_binary_sha256", "diabdat_mpq_sha256", "config_ini_sha256", "agent_version", "engine_version", "track"):
        if len({getattr(r, f) for r in chosen}) != 1:
            raise PackageError(f"attempts disagree on {f}; do not mix builds in one submission")

    today = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    short = hashlib.sha256("".join(r.receipt_sha256 for r in chosen).encode()).hexdigest()[:8]
    out = Path(out_root) / spec.protocol_version / today / f"{team}__{agent_id}__{short}"
    if out.exists():
        raise PackageError(f"{out} already exists")
    (out / TELEMETRY_DIR).mkdir(parents=True)

    rows = []
    for r in chosen:
        tp = Path(r.telemetry_path) if r.telemetry_path else None
        if tp is None or not tp.is_file():
            raise PackageError(f"telemetry file for {r.run_id} not found: {r.telemetry_path}")
        raw = tp.read_bytes()
        if hashlib.sha256(raw).hexdigest() != r.telemetry_sha256:
            raise PackageError(f"telemetry for {r.run_id} no longer matches its receipt hash")
        (out / TELEMETRY_DIR / f"{r.run_id}.jsonl.gz").write_bytes(gzip.compress(raw, mtime=0))
        row = r.model_dump(mode="json")
        # Local paths are not part of the hashed receipt payload; drop them.
        for k in ("telemetry_path", "replay_path", "death_snapshot_path", "death_clip_path"):
            row[k] = None
        rows.append(row)

    manifest = SubmissionManifest(
        protocol_version=spec.protocol_version,
        submitted_on=today,
        team=team,
        agent_id=agent_id,
        agent_version=first.agent_version,
        track=first.track,
        hero_class=first.hero_class.lower(),
        model=model,
        code_url=code_url,
        contact=contact,
        harness_version=dait.__version__,
        harness_sha256=compute_harness_sha256(),
        engine_version=first.engine_version,
        engine_binary_sha256=first.engine_binary_sha256,
        diabdat_mpq_sha256=first.diabdat_mpq_sha256,
        config_ini_sha256=first.config_ini_sha256,
        seed_sha256=seed_sha256,
        run_ids=[r.run_id for r in chosen],
    )
    _dump(out / MANIFEST_NAME, manifest.model_dump(mode="json"))
    _dump(out / RECEIPTS_NAME, rows)
    _dump(out / RESULT_NAME, summarize_receipts(rows).model_dump(mode="json"))
    return out


def _dump(path: Path, obj) -> None:
    path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
