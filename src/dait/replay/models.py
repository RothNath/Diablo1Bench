"""Pydantic data models for DAIT Match Replays & Verification Reports."""

from __future__ import annotations

from pydantic import BaseModel, Field

from dait.constants import CompetitionTrack, Difficulty

REPLAY_FORMAT_VERSION = "dait-replay-v1"

# Heuristic floor for human replay audit (flags unusually low-level Diablo kills)
MIN_PLAUSIBLE_DIABLO_CLEAR_LEVEL: dict[int, int] = {
    Difficulty.NORMAL: 15,
    Difficulty.NIGHTMARE: 22,
    Difficulty.HELL: 30,
}


class ReplayHeader(BaseModel):
    format_version: str = REPLAY_FORMAT_VERSION
    run_id: str
    agent_id: str
    agent_version: str = "0.1.0"
    engine_name: str
    mode: str
    track: str = CompetitionTrack.EXPERT.value
    is_simulator: bool = False
    started_at: str
    engine_binary_sha256: str = ""
    diabdat_mpq_sha256: str = ""
    config_ini_sha256: str = ""
    attestation_sha256: str = ""
    max_town_window_ticks: int | None = None


class ReplayFooter(BaseModel):
    terminal_status: str
    max_depth: int
    difficulties_beaten: int = 0
    final_level: int = 1
    final_xp: int = 0
    ironman_clear: bool = False
    difficulty_gate_flags: list[str] = Field(default_factory=list)
    total_ticks: int = 0
    engine_name: str = "DevilutionX"
    is_simulator: bool = False
    proximate_cause: str = ""
    termination_reason: str = ""


class ReplayKeyMoment(BaseModel):
    tick: int
    depth: int
    difficulty: int
    currlevel: int
    kind: str
    summary: str


class ReplayVerificationReport(BaseModel):
    replay_path: str
    replay_sha256: str
    verified: bool
    ledger_checked: bool = False
    ledger_match: bool | None = None
    run_id: str
    agent_id: str
    hero_class: str
    engine_name: str
    is_simulator: bool
    mode: str
    total_ticks: int
    replayed_status: str
    replayed_depth: int
    replayed_level: int
    replayed_xp: int
    difficulties_beaten: int
    ironman_clear: bool
    proximate_cause: str
    difficulty_gate_flags: list[str] = Field(default_factory=list)
    anomalies: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    key_moments: list[ReplayKeyMoment] = Field(default_factory=list)
