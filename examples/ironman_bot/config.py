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
    max_ticks_per_floor: int = 28000
    proactive_repair_pct: float = 0.25
    identify_min_value: int = 1500
    town_target_potions: int = 12
    hold_doorway_choke: bool = True
    conserve_divine_shrines: bool = True
    stall_blacklist_ticks: int = 25
    move_step_stride: int = 4
    quick_descend_ticks: int = 6500
    wait_while_busy: bool = True
    use_cursor_skill_protocol: bool = True
    normal_town_pot_cap: int = 4
    restock_belt_from_inventory: bool = True
    open_loot_containers: bool = True
    min_clear_level_buffer: int = 1
    potion_drink_cooldown_ticks: int = 6
    direct_melee_approach_dist: int = 4
    choke_hold_max_ticks: int = 95
    choke_stall_limit: int = 36
    operate_throttle_ticks: int = 8
    melee_stalemate_swings: int = 8
    l1_target_level: int = 3

    @classmethod
    def default(cls) -> BotConfig:
        return cls()

    @classmethod
    def for_devilutionx(cls) -> BotConfig:
        return cls()
