"""Submission pipeline: package -> validate -> board, with versioning/tamper checks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import dait
from dait.ledger import LedgerStore
from dait.submission.board import write_board
from dait.submission.harness import compute_harness_sha256
from dait.submission.package import PackageError, package_submission
from dait.submission.spec import HarnessRelease, load_protocol
from dait.submission.validate import validate_submission

H = "a" * 64
MPQ, ENG, INI = "b" * 64, "c" * 64, "d" * 64


def _spec(**over):
    spec = load_protocol("v1")
    spec.scoring.required_attempts = 3
    spec.scoring.required_attempts_by_track = {}
    spec.allowed_harness_releases = {dait.__version__: HarnessRelease(harness_sha256=compute_harness_sha256())}
    spec.allowed_diabdat_mpq_sha256 = [MPQ]
    spec.allowed_engine_binary_sha256 = [ENG]
    spec.allowed_config_ini_sha256 = [INI]
    for k, v in over.items():
        setattr(spec, k, v)
    return spec


def _ledger(tmp_path: Path, depths=(3, 5, 4), mode="official") -> Path:
    db = tmp_path / "l.sqlite"
    store = LedgerStore(db)
    for i, depth in enumerate(depths):
        rec = store.commit_run_start(
            agent_id="bot", agent_version="1.0", hero_class="Rogue", mode=mode,
            engine_binary_sha256=ENG, diabdat_mpq_sha256=MPQ, config_ini_sha256=INI,
        )
        tel = tmp_path / f"t{i}.jsonl"
        tel.write_text(
            json.dumps({"tick": 1, "depth": depth, "event_type": "FLOOR_ENTERED"}) + "\n"
            + json.dumps({"tick": 9, "depth": depth, "event_type": "RUN_TERMINATED"}) + "\n"
        )
        store.finalize_run(
            run_id=rec.run_id, status="DEATH", max_depth=depth, final_xp=100 * depth,
            ironman_clear=False, telemetry_path=tel,
        )
    return db


def _package(tmp_path: Path, spec, **kw) -> Path:
    return package_submission(
        ledger_path=_ledger(tmp_path, **kw), out_root=tmp_path / "submissions", spec=spec,
        team="acme", agent_id="bot", hero_class="rogue", model="m", today="2026-12-16",
    )


def test_package_validate_and_board_roundtrip(tmp_path: Path) -> None:
    spec = _spec()
    out = _package(tmp_path, spec)
    assert out.parent.name == "2026-12-16" and out.name.startswith("acme__bot__")
    rep = validate_submission(out, spec, layout_root=tmp_path / "submissions")
    assert rep.ok, rep.errors
    assert rep.trust == "pinned"  # allowlists set; seed policy is random
    assert rep.summary.best_depth == 5 and rep.summary.mean_depth == 4.0

    data = write_board(tmp_path / "submissions", spec, tmp_path / "site")
    assert [e["best_depth"] for e in data["entries"]] == [5] and not data["rejected"]
    assert "self-reported" in (tmp_path / "site" / "index.html").read_text()


def test_simulator_runs_are_never_packaged_or_scored(tmp_path: Path) -> None:
    with pytest.raises(PackageError):
        _package(tmp_path, _spec(), mode="simulator")


def test_tampering_and_cherry_picking_are_rejected(tmp_path: Path) -> None:
    spec = _spec()
    out = _package(tmp_path, spec)
    rp = out / "receipts.json"
    good = json.loads(rp.read_text())

    bad = json.loads(json.dumps(good))
    bad[0]["max_depth"] = 40  # inflate score
    rp.write_text(json.dumps(bad))
    assert any("tampered" in e or "receipt_sha256" in e for e in validate_submission(out, spec).errors)

    rp.write_text(json.dumps(good[:2]))  # drop a failed attempt
    assert any("attempts" in e for e in validate_submission(out, spec).errors)

    rp.write_text(json.dumps([good[0], good[2], good[1]]))  # reorder
    assert not validate_submission(out, spec).ok


def test_version_and_hash_pinning(tmp_path: Path) -> None:
    spec = _spec()
    out = _package(tmp_path, spec)
    m = json.loads((out / "manifest.json").read_text())

    wrong = _spec(); wrong.allowed_harness_releases[dait.__version__] = HarnessRelease(harness_sha256=H)
    assert any("modified harness" in e for e in validate_submission(out, wrong).errors)

    other_mpq = _spec(); other_mpq.allowed_diabdat_mpq_sha256 = [H]
    assert any("diabdat_mpq_sha256" in e for e in validate_submission(out, other_mpq).errors)

    final_unpinned = _spec(status="final"); final_unpinned.allowed_engine_binary_sha256 = []
    assert not validate_submission(out, final_unpinned).ok  # final protocol requires allowlists

    m["protocol_version"] = "v2"
    (out / "manifest.json").write_text(json.dumps(m))
    assert any("protocol_version" in e for e in validate_submission(out, spec).errors)


def test_telemetry_hash_and_layout_enforced(tmp_path: Path) -> None:
    spec = _spec()
    out = _package(tmp_path, spec)
    tel = next((out / "telemetry").iterdir())
    import gzip
    tel.write_bytes(gzip.compress(b'{"event_type":"RUN_TERMINATED"}\n'))
    assert any("telemetry SHA-256" in e for e in validate_submission(out, spec).errors)

    moved = tmp_path / "submissions" / "v1" / "2026-01-01" / out.name
    moved.parent.mkdir(parents=True)
    out.rename(moved)
    assert any("folder date" in e for e in validate_submission(moved, spec, layout_root=tmp_path / "submissions").errors)


def test_harness_hash_is_deterministic_and_excludes_simulator() -> None:
    assert compute_harness_sha256() == compute_harness_sha256()
    from dait.submission.harness import harness_files
    assert not any("simulator" in p.parts or "submission" in p.parts for p in harness_files())


def test_protocol_pins_the_official_ini_hash() -> None:
    import hashlib
    ini = Path(__file__).resolve().parents[1] / "docker" / "official_diablo.ini"
    assert hashlib.sha256(ini.read_bytes()).hexdigest() in load_protocol("v1").allowed_config_ini_sha256


def test_score_is_depth_then_total_xp_and_llm_needs_model(tmp_path: Path) -> None:
    spec = _spec()
    out = _package(tmp_path, spec)
    rep = validate_submission(out, spec)
    assert rep.summary.best_depth == 5 and rep.summary.total_xp == 1200
    m = json.loads((out / "manifest.json").read_text())
    m["track"], m["model"] = "llm", ""
    (out / "manifest.json").write_text(json.dumps(m))
    assert any("name the model" in e for e in validate_submission(out, spec).errors)


def test_board_splits_llm_and_expert_tracks(tmp_path: Path) -> None:
    spec = _spec()
    sub_root = tmp_path / "submissions"

    # Expert submission (depths 3, 5, 4 -> best L5)
    _package(tmp_path, spec)

    # LLM submission in its own ledger (depths 2, 3, 2 -> best L3)
    llm_db = tmp_path / "llm.sqlite"
    store = LedgerStore(llm_db)
    for i, depth in enumerate((2, 3, 2)):
        rec = store.commit_run_start(
            agent_id="llm-agent", agent_version="1.0", hero_class="Warrior", mode="official",
            track="llm", engine_binary_sha256=ENG, diabdat_mpq_sha256=MPQ, config_ini_sha256=INI,
        )
        tel = tmp_path / f"llm_t{i}.jsonl"
        tel.write_text(
            json.dumps({"tick": 1, "depth": depth, "event_type": "FLOOR_ENTERED"}) + "\n"
            + json.dumps({"tick": 9, "depth": depth, "event_type": "RUN_TERMINATED"}) + "\n"
        )
        store.finalize_run(
            run_id=rec.run_id, status="DEATH", max_depth=depth, final_xp=100 * depth,
            ironman_clear=False, telemetry_path=tel,
        )
    package_submission(
        ledger_path=llm_db, out_root=sub_root, spec=spec,
        team="lab", agent_id="llm-agent", hero_class="warrior",
        track="llm", model="frontier-llm-1", today="2026-12-16",
    )

    data = write_board(sub_root, spec, tmp_path / "site")
    assert len(data["tracks"]["llm"]) == 1 and data["tracks"]["llm"][0]["rank"] == 1
    assert len(data["tracks"]["expert"]) == 1 and data["tracks"]["expert"][0]["rank"] == 1
    page = (tmp_path / "site" / "index.html").read_text()
    assert "Track A — AI Agents (Direct LLM)" in page
    assert "Track B — Expert Systems" in page
    assert "frontier-llm-1" in page


def test_per_track_attempts_and_wall_time_limits() -> None:
    spec = load_protocol("v1")
    assert spec.required_attempts_for("llm") == 3
    assert spec.required_attempts_for("expert") == 5
    assert spec.max_run_wall_seconds_for("llm") == 180000.0
    assert spec.max_run_wall_seconds_for("expert") == 14400.0
    assert "0.1.0" in spec.allowed_harness_releases
    assert dait.__version__ in spec.allowed_harness_releases


