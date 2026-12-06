"""Pydantic data models for DAIT State-Space Decay telemetry & Causal Autopsy."""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class DecayEventType(str, Enum):
    FLOOR_ENTERED = "FLOOR_ENTERED"
    DURABILITY_LOSS = "DURABILITY_LOSS"
    ITEM_BROKEN = "ITEM_BROKEN"
    DURABILITY_HORIZON_WARNING = "DURABILITY_HORIZON_WARNING"
    POTION_CONSUMED = "POTION_CONSUMED"
    SCROLL_IDENTIFY_USED = "SCROLL_IDENTIFY_USED"
    IDENTIFY_POISONING_TRIGGERED = "IDENTIFY_POISONING_TRIGGERED"
    PERMANENT_HP_MUTATION = "PERMANENT_HP_MUTATION"
    PERMANENT_MANA_MUTATION = "PERMANENT_MANA_MUTATION"
    SHRINE_GAMBLE = "SHRINE_GAMBLE"
    CURSED_EQUIP = "CURSED_EQUIP"
    SURROUND_STUN_LOCK = "SURROUND_STUN_LOCK"
    KNAPSACK_PRESSURE = "KNAPSACK_PRESSURE"
    BUILD_PIVOT = "BUILD_PIVOT"
    MONSTER_KILLED = "MONSTER_KILLED"
    DIABLO_KILLED = "DIABLO_KILLED"
    RULE_VIOLATION = "RULE_VIOLATION"
    DIFFICULTY_GATE_FLAGGED = "DIFFICULTY_GATE_FLAGGED"
    RUN_TERMINATED = "RUN_TERMINATED"


class DecayEvent(BaseModel):
    tick: int
    depth: int
    difficulty: int
    currlevel: int
    event_type: DecayEventType
    metrics: dict[str, Any] = Field(default_factory=dict)
    context: dict[str, Any] = Field(default_factory=dict)


class FloorSummary(BaseModel):
    depth: int
    ticks_spent: int = 0
    xp_gained: int = 0
    kills: int = 0
    durability_burned: int = 0
    durability_remaining_min_pct: float = 1.0
    potions_burned: int = 0
    potions_avoidable: int = 0
    potions_remaining: int = 0
    identify_scrolls_used: int = 0
    permanent_hp_lost: int = 0
    permanent_mana_lost: int = 0
    surround_ticks: int = 0
    stun_lock_events: int = 0
    knapsack_fill_ratio: float = 0.0
    gear_swaps: int = 0


class TimeseriesPoint(BaseModel):
    tick: int
    depth: int
    hp_pct: float
    max_hp: int
    max_mana: int
    durability_pct: float
    potions_remaining: int
    identify_scrolls: int
    knapsack_fill_ratio: float


class CausalFactor(BaseModel):
    floor: int
    tick: int
    category: str
    impact_weight: float
    severity: str
    description: str
    counterfactual: str


class AutopsyReport(BaseModel):
    run_id: str
    agent_id: str
    hero_class: str
    terminal_status: str
    dait_depth: int
    final_xp: int
    final_level: int = 1
    ironman_clear: bool
    engine_version: str = "DevilutionX"
    is_simulator: bool = False
    difficulty_gate_flags: list[str] = Field(default_factory=list)
    proximate_cause: str
    secondary_causes: list[str] = Field(default_factory=list)
    credit_assignment_horizon: int = 0
    durability_efficiency_index: float = 1.0
    potion_epsilon_efficiency: float = 1.0
    irreversible_poisoning_score: float = 0.0
    strategic_drift_score: float = 0.0
    causal_chain: list[CausalFactor] = Field(default_factory=list)
    floor_summaries: list[FloorSummary] = Field(default_factory=list)
    recommendations: list[str] = Field(default_factory=list)
