"""Versioned protocol specification (``protocols/<version>.json``) for submissions."""

from __future__ import annotations

import json
from importlib import resources
from pathlib import Path

from pydantic import BaseModel, Field


class ScoringSpec(BaseModel):
    mode: str = "official"
    required_attempts: int = 5
    required_attempts_by_track: dict[str, int] = Field(default_factory=dict)
    rank_by: list[str] = Field(default_factory=lambda: ["best_depth", "total_xp"])
    also_report: list[str] = Field(default_factory=lambda: ["mean_depth", "mean_xp"])
    allowed_statuses: list[str] = Field(default_factory=list)


class SeedSpec(BaseModel):
    policy: str = "random"  # "random": engine hardware-random seed, not enforced | "pinned"
    expected_seed_sha256: str | None = None


class HarnessRelease(BaseModel):
    harness_sha256: str


class LimitsSpec(BaseModel):
    max_submission_bytes: int = 50 * 1024 * 1024
    max_run_wall_seconds: float = 14400.0
    max_run_wall_seconds_by_track: dict[str, float] = Field(default_factory=dict)
    require_telemetry: bool = True


class ProtocolSpec(BaseModel):
    protocol_version: str
    status: str = "draft"  # "draft": unpinned allowlists only warn; "final": they reject.
    description: str = ""
    scoring: ScoringSpec = Field(default_factory=ScoringSpec)
    classes: list[str] = Field(default_factory=lambda: ["warrior", "rogue", "sorcerer"])
    tracks: list[str] = Field(default_factory=lambda: ["llm", "expert"])
    seed: SeedSpec = Field(default_factory=SeedSpec)
    allowed_harness_releases: dict[str, HarnessRelease] = Field(default_factory=dict)
    allowed_diabdat_mpq_sha256: list[str] = Field(default_factory=list)
    allowed_engine_binary_sha256: list[str] = Field(default_factory=list)
    allowed_config_ini_sha256: list[str] = Field(default_factory=list)
    limits: LimitsSpec = Field(default_factory=LimitsSpec)

    def required_attempts_for(self, track: str) -> int:
        return int(self.scoring.required_attempts_by_track.get(track, self.scoring.required_attempts))

    def max_run_wall_seconds_for(self, track: str) -> float:
        return float(self.limits.max_run_wall_seconds_by_track.get(track, self.limits.max_run_wall_seconds))


def protocol_path(version: str) -> Path:
    """Filesystem path of the bundled protocol file for ``version``."""
    return Path(str(resources.files("dait.submission").joinpath("protocols", f"{version}.json")))


def load_protocol(version_or_path: str | Path = "v1") -> ProtocolSpec:
    """Load a protocol spec by version name (bundled) or explicit JSON path."""
    p = Path(str(version_or_path))
    if not (p.suffix == ".json" and p.exists()):
        p = protocol_path(str(version_or_path))
    if not p.exists():
        raise FileNotFoundError(f"Unknown protocol version/path: {version_or_path}")
    return ProtocolSpec.model_validate(json.loads(p.read_text(encoding="utf-8")))


def save_protocol(spec: ProtocolSpec, path: Path) -> None:
    path.write_text(json.dumps(spec.model_dump(mode="json"), indent=2) + "\n", encoding="utf-8")
