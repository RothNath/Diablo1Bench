"""Configuration parameters for the standalone DAIT Example Ironman Bot."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BotConfig:
    """Policy thresholds for the standalone DAIT Example Ironman Bot."""

    hp_drink_threshold: float = 0.58
    rejuv_emergency_threshold: float = 0.30
    mana_drink_threshold: float = 0.12
    durability_swap_pct: float = 0.25
    durability_swap_abs: int = 6
    use_doorway_kiting: bool = True
    avoid_black_death_melee: bool = True
    gate_identify_scrolls: bool = True
    avoid_blind_cursed_equip: bool = True
    avoid_risky_shrines: bool = True
    use_town_services: bool = True
    skip_gold_knapsack_ratio: float = 0.75
    max_ticks_per_floor: int = 140
    proactive_repair_pct: float = 0.20
    identify_min_value: int = 1500
    town_target_potions: int = 12
    hold_doorway_choke: bool = True
    conserve_divine_shrines: bool = True

    @classmethod
    def default(cls) -> BotConfig:
        return cls()
