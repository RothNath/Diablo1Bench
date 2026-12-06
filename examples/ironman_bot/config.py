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
    stall_blacklist_ticks: int = 4
    move_step_stride: int = 1
    quick_descend_ticks: int = 95
    wait_while_busy: bool = False
    use_cursor_skill_protocol: bool = False

    @classmethod
    def default(cls) -> BotConfig:
        return cls()

    @classmethod
    def for_devilutionx(cls) -> BotConfig:
        return cls(
            max_ticks_per_floor=4800,
            quick_descend_ticks=2400,
            stall_blacklist_ticks=30,
            move_step_stride=4,
            wait_while_busy=True,
            use_cursor_skill_protocol=True,
        )
