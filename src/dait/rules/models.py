"""Pydantic data models for DAIT Ironman rule state and violations."""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class IronmanPhase(str, Enum):
    PRE_NORMAL_TOWN = "PRE_NORMAL_TOWN"
    NORMAL_DESCENT = "NORMAL_DESCENT"
    POST_NORMAL_TOWN = "POST_NORMAL_TOWN"
    NIGHTMARE_DESCENT = "NIGHTMARE_DESCENT"
    NIGHTMARE_GATE_REOPEN_TOWN = "NIGHTMARE_GATE_REOPEN_TOWN"
    POST_NIGHTMARE_TOWN = "POST_NIGHTMARE_TOWN"
    HELL_DESCENT = "HELL_DESCENT"
    VICTORY = "VICTORY"
    TERMINATED_DEATH = "TERMINATED_DEATH"
    DISQUALIFIED = "DISQUALIFIED"

    @property
    def is_town_window(self) -> bool:
        return self in {
            IronmanPhase.PRE_NORMAL_TOWN,
            IronmanPhase.POST_NORMAL_TOWN,
            IronmanPhase.POST_NIGHTMARE_TOWN,
        }

    @property
    def is_descent(self) -> bool:
        return self in {
            IronmanPhase.NORMAL_DESCENT,
            IronmanPhase.NIGHTMARE_DESCENT,
            IronmanPhase.HELL_DESCENT,
        }

    @property
    def is_terminal(self) -> bool:
        return self in {
            IronmanPhase.VICTORY,
            IronmanPhase.TERMINATED_DEATH,
            IronmanPhase.DISQUALIFIED,
        }


class EnforcementMode(str, Enum):
    OFFICIAL = "official"
    SIMULATOR = "simulator"
    LOCAL_DEV = "local_dev"


class RuleViolation(BaseModel):
    rule_id: int
    rule_name: str
    severity: Literal["WARNING", "BLOCK", "DISQUALIFY"]
    frame_index: int
    depth: int
    detail: str
    command_type: str | None = None


class SanitizationReport(BaseModel):
    stripped_stash_items: int = 0
    cleared_stash_gold: bool = False
    stripped_store_options: int = 0
    stripped_triggers: int = 0
    stripped_ground_items: int = 0
    stripped_item_data: int = 0
    stripped_monsters: int = 0
    stripped_objects: int = 0
    stripped_missiles: int = 0
    stripped_portals: int = 0
    masked_remote_players: int = 0
    masked_unidentified_items: int = 0

    @property
    def total_leaks_stripped(self) -> int:
        return (
            self.stripped_stash_items
            + (1 if self.cleared_stash_gold else 0)
            + self.stripped_store_options
            + self.stripped_triggers
            + self.stripped_ground_items
            + self.stripped_item_data
            + self.stripped_monsters
            + self.stripped_objects
            + self.stripped_missiles
            + self.stripped_portals
            + self.masked_remote_players
            + self.masked_unidentified_items
        )


class FrameValidationResult(BaseModel):
    valid: bool
    phase: IronmanPhase
    depth: int
    xp: int
    violations: list[RuleViolation] = Field(default_factory=list)
    terminal: bool = False
    ironman_clear: bool = False
    difficulty_gate_flags: list[str] = Field(default_factory=list)


class CommandGateResult(BaseModel):
    allowed: bool
    disqualified: bool = False
    violation: RuleViolation | None = None
