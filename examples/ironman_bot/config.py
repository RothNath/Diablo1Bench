"""Configuration profiles for the standalone DAIT Example Ironman Bot."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class BotConfig:
    """Tunable policy parameters contrasting disciplined Ironman play vs greedy baseline."""

    profile: Literal["disciplined", "greedy_baseline"] = "disciplined"
    hp_drink_threshold: float = 0.58
    rejuv_emergency_threshold: float = 0.30
    mana_drink_threshold: float = 0.25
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

    @classmethod
    def for_profile(
        cls,
        profile: Literal["disciplined", "greedy_baseline"] = "disciplined",
    ) -> BotConfig:
        if profile == "disciplined":
            return cls(profile="disciplined")
        if profile == "greedy_baseline":
            return cls(
                profile="greedy_baseline",
                hp_drink_threshold=0.88,          # overheal waste (>80%)
                rejuv_emergency_threshold=0.80,   # burns Full Rejuv early
                mana_drink_threshold=0.70,
                durability_swap_pct=0.0,          # lets weapon shatter at 0
                durability_swap_abs=0,
                use_doorway_kiting=False,         # tanks packs in open rooms
                avoid_black_death_melee=False,    # trades hits with Black Death
                gate_identify_scrolls=False,      # burns Identify scrolls on junk
                avoid_blind_cursed_equip=False,   # blind-equips unidentified drops
                avoid_risky_shrines=False,        # triggers blind Goat Shrines
                use_town_services=False,          # skips Griswold repairs / Cain / Pepin
                skip_gold_knapsack_ratio=1.0,
                max_ticks_per_floor=180,
            )
        raise ValueError(f"Unknown bot profile '{profile}'")
