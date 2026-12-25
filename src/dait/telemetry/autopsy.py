"""Long-Horizon Credit Assignment & Counterfactual Causal Autopsy Engine."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from pathlib import Path
from typing import Any

from dait.constants import LEVELS_PER_DIFFICULTY
from dait.telemetry.models import (
    AutopsyReport,
    CausalFactor,
    DecayEvent,
    DecayEventType,
    FloorSummary,
    TimeseriesPoint,
)
from dait.telemetry.tracker import DecayTelemetryTracker


class CausalAutopsyEngine:
    """Produces counterfactual long-horizon Credit Assignment reports from DAIT runs."""

    @classmethod
    def analyze_tracker(
        cls,
        tracker: DecayTelemetryTracker,
        *,
        terminal_status: str | None = None,
        dait_depth: int | None = None,
        final_xp: int | None = None,
        final_level: int | None = None,
        ironman_clear: bool | None = None,
        engine_version: str | None = None,
        is_simulator: bool | None = None,
        difficulty_gate_flags: list[str] | None = None,
        termination_reason: str | None = None,
    ) -> AutopsyReport:
        term_events = [e for e in tracker.events if e.event_type == DecayEventType.RUN_TERMINATED]
        term = term_events[-1] if term_events else None
        status = terminal_status or (term.context.get("terminal_status") if term else "COMPLETED")
        reason = termination_reason if termination_reason is not None else (
            str(term.context.get("termination_reason", "")) if term else ""
        )
        depth = dait_depth if dait_depth is not None else (
            int(term.metrics.get("dait_depth", tracker.max_depth_reached)) if term else tracker.max_depth_reached
        )
        xp = final_xp if final_xp is not None else (
            int(term.metrics.get("final_xp", tracker.final_xp)) if term else tracker.final_xp
        )
        lvl = final_level if final_level is not None else (
            int(term.metrics.get("final_level", tracker.final_level)) if term else tracker.final_level
        )
        cleared = ironman_clear if ironman_clear is not None else (
            bool(term.metrics.get("ironman_clear", False)) if term else False
        )
        eng = engine_version if engine_version is not None else (
            str(term.context.get("engine_version", tracker.engine_version)) if term else tracker.engine_version
        )
        sim = is_simulator if is_simulator is not None else (
            bool(term.context.get("is_simulator", tracker.is_simulator)) if term else tracker.is_simulator
        )
        gate_flags = list(difficulty_gate_flags) if difficulty_gate_flags is not None else (
            list(term.context.get("difficulty_gate_flags", tracker.difficulty_gate_flags))
            if term
            else list(tracker.difficulty_gate_flags)
        )
        floors = [tracker.floor_summaries[d] for d in sorted(tracker.floor_summaries)]
        return cls._build_report(
            run_id=tracker.run_id,
            agent_id=tracker.agent_id,
            hero_class=tracker.hero_class_name,
            terminal_status=status,
            termination_reason=reason,
            dait_depth=depth,
            final_xp=xp,
            final_level=lvl,
            ironman_clear=cleared,
            engine_version=eng,
            is_simulator=sim,
            difficulty_gate_flags=gate_flags,
            events=tracker.events,
            floors=floors,
            broken_items=list(tracker._broken_items),
            final_hp=tracker._prev_hp,
            final_potions=tracker._prev_potions,
            final_id_scrolls=tracker._prev_id_scrolls,
            total_dur_lost=tracker.total_durability_lost,
            total_hp_lost=tracker.total_permanent_hp_lost,
            total_mana_lost=tracker.total_permanent_mana_lost,
        )

    @classmethod
    def from_jsonl(cls, telemetry_path: str | Path) -> tuple[AutopsyReport, list[TimeseriesPoint]]:
        """Reconstruct `AutopsyReport` and timeseries curves offline from `telemetry.jsonl`."""
        path = Path(telemetry_path)
        events: list[DecayEvent] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            events.append(DecayEvent.model_validate_json(line))

        if not events:
            raise ValueError(f"Telemetry file {path} contains no events")

        term = next((e for e in reversed(events) if e.event_type == DecayEventType.RUN_TERMINATED), None)
        first_floor = next((e for e in events if e.event_type == DecayEventType.FLOOR_ENTERED), events[0])

        run_id = (term.context.get("run_id") if term else None) or path.parent.name
        agent_id = (term.context.get("agent_id") if term else None) or "unknown-agent"
        hero_class = (
            (term.context.get("hero_class") if term else None)
            or first_floor.context.get("hero_class")
            or "Unknown"
        )
        terminal_status = (term.context.get("terminal_status") if term else None) or "UNKNOWN"
        termination_reason = str(term.context.get("termination_reason", "")) if term else ""
        dait_depth = int(term.metrics.get("dait_depth", max(e.depth for e in events))) if term else max(e.depth for e in events)
        final_xp = int(term.metrics.get("final_xp", 0)) if term else 0
        final_level = int(term.metrics.get("final_level", 1)) if term else 1
        ironman_clear = bool(term.metrics.get("ironman_clear", False)) if term else False
        engine_version = str(term.context.get("engine_version", "DevilutionX")) if term else "DevilutionX"
        is_simulator = bool(term.context.get("is_simulator", False)) if term else False
        gate_flags = list(term.context.get("difficulty_gate_flags", [])) if term else [
            str(e.context.get("detail", ""))
            for e in events
            if e.event_type == DecayEventType.DIFFICULTY_GATE_FLAGGED and e.context.get("detail")
        ]
        final_hp = int(term.metrics.get("terminal_hp", 0)) if term else 0
        final_potions = int(term.metrics.get("final_potions", 0)) if term else 0
        final_id_scrolls = int(term.metrics.get("final_identify_scrolls", 0)) if term else 0
        total_dur_lost = int(term.metrics.get("total_durability_lost", 0)) if term else sum(
            int(e.metrics.get("delta", 0)) for e in events if e.event_type == DecayEventType.DURABILITY_LOSS
        )
        total_hp_lost = int(term.metrics.get("total_permanent_hp_lost", 0)) if term else sum(
            int(e.metrics.get("hp_lost", 0)) for e in events if e.event_type == DecayEventType.PERMANENT_HP_MUTATION
        )
        total_mana_lost = int(term.metrics.get("total_permanent_mana_lost", 0)) if term else sum(
            int(e.metrics.get("mana_lost", 0)) for e in events if e.event_type == DecayEventType.PERMANENT_MANA_MUTATION
        )
        broken_items = list(term.context.get("broken_items", [])) if term else [
            {"item_id": e.metrics.get("item_id"), "item_name": e.context.get("item_name"), "depth": e.depth, "tick": e.tick}
            for e in events
            if e.event_type == DecayEventType.ITEM_BROKEN
        ]
        floors_raw = term.context.get("floor_summaries", []) if term else []
        floors = [FloorSummary.model_validate(f) for f in floors_raw]
        if not floors:
            floors = cls._reconstruct_floors_from_events(events)

        timeseries = [
            TimeseriesPoint.model_validate(pt)
            for pt in (term.context.get("timeseries", []) if term else [])
        ]

        report = cls._build_report(
            run_id=run_id,
            agent_id=agent_id,
            hero_class=hero_class,
            terminal_status=terminal_status,
            termination_reason=termination_reason,
            dait_depth=dait_depth,
            final_xp=final_xp,
            final_level=final_level,
            ironman_clear=ironman_clear,
            engine_version=engine_version,
            is_simulator=is_simulator,
            difficulty_gate_flags=gate_flags,
            events=events,
            floors=floors,
            broken_items=broken_items,
            final_hp=final_hp,
            final_potions=final_potions,
            final_id_scrolls=final_id_scrolls,
            total_dur_lost=total_dur_lost,
            total_hp_lost=total_hp_lost,
            total_mana_lost=total_mana_lost,
        )
        return report, timeseries

    @staticmethod
    def _reconstruct_floors_from_events(events: list[DecayEvent]) -> list[FloorSummary]:
        by_depth: dict[int, FloorSummary] = {}
        for ev in events:
            fs = by_depth.setdefault(ev.depth, FloorSummary(depth=ev.depth))
            if ev.event_type == DecayEventType.DURABILITY_LOSS:
                fs.durability_burned += int(ev.metrics.get("delta", 0))
                fs.durability_remaining_min_pct = min(
                    fs.durability_remaining_min_pct, float(ev.metrics.get("pct_remaining", 1.0))
                )
            elif ev.event_type == DecayEventType.POTION_CONSUMED:
                fs.potions_burned += int(ev.metrics.get("delta", 0))
                if ev.metrics.get("avoidable"):
                    fs.potions_avoidable += int(ev.metrics.get("delta", 0))
                fs.potions_remaining = int(ev.metrics.get("potions_remaining", fs.potions_remaining))
            elif ev.event_type == DecayEventType.SCROLL_IDENTIFY_USED:
                fs.identify_scrolls_used += int(ev.metrics.get("count", 1))
            elif ev.event_type == DecayEventType.PERMANENT_HP_MUTATION:
                fs.permanent_hp_lost += int(ev.metrics.get("hp_lost", 0))
            elif ev.event_type == DecayEventType.PERMANENT_MANA_MUTATION:
                fs.permanent_mana_lost += int(ev.metrics.get("mana_lost", 0))
            elif ev.event_type == DecayEventType.SURROUND_STUN_LOCK:
                fs.stun_lock_events += 1
            elif ev.event_type == DecayEventType.MONSTER_KILLED:
                fs.kills += 1
        return [by_depth[d] for d in sorted(by_depth)]

    @classmethod
    def _build_report(
        cls,
        *,
        run_id: str,
        agent_id: str,
        hero_class: str,
        terminal_status: str,
        dait_depth: int,
        final_xp: int,
        ironman_clear: bool,
        events: list[DecayEvent],
        floors: list[FloorSummary],
        broken_items: list[dict[str, Any]],
        final_hp: int,
        final_potions: int,
        final_id_scrolls: int,
        total_dur_lost: int,
        total_hp_lost: int,
        total_mana_lost: int,
        final_level: int = 1,
        engine_version: str = "DevilutionX",
        is_simulator: bool = False,
        difficulty_gate_flags: list[str] | None = None,
        termination_reason: str = "",
    ) -> AutopsyReport:
        stunlock_events = [e for e in events if e.event_type == DecayEventType.SURROUND_STUN_LOCK]
        cursed_events = [
            e
            for e in events
            if e.event_type == DecayEventType.CURSED_EQUIP and e.metrics.get("identified", True)
        ]
        poisoning_events = [e for e in events if e.event_type == DecayEventType.IDENTIFY_POISONING_TRIGGERED]
        wasteful_scrolls = [
            e for e in events if e.event_type == DecayEventType.SCROLL_IDENTIFY_USED and e.metrics.get("wasteful")
        ]
        avoidable_potions_events = [
            e for e in events if e.event_type == DecayEventType.POTION_CONSUMED and e.metrics.get("avoidable")
        ]
        hp_mut_events = [e for e in events if e.event_type == DecayEventType.PERMANENT_HP_MUTATION]
        mana_mut_events = [e for e in events if e.event_type == DecayEventType.PERMANENT_MANA_MUTATION]
        dur_loss_events = [e for e in events if e.event_type == DecayEventType.DURABILITY_LOSS]
        dur_warn_events = [e for e in events if e.event_type == DecayEventType.DURABILITY_HORIZON_WARNING]
        violation_events = [e for e in events if e.event_type == DecayEventType.RULE_VIOLATION]
        gate_events = [e for e in events if e.event_type == DecayEventType.DIFFICULTY_GATE_FLAGGED]
        combined_gate_flags: list[str] = []
        for msg in list(difficulty_gate_flags or []) + [
            str(e.context.get("detail", "")) for e in gate_events if e.context.get("detail")
        ]:
            if msg and msg not in combined_gate_flags:
                combined_gate_flags.append(msg)

        # 1. Proximate Cause classification
        if ironman_clear or terminal_status == "VICTORY":
            proximate = "VICTORY_IRONMAN_CLEAR"
        elif terminal_status == "GATE_BLOCKED":
            proximate = "DIFFICULTY_GATE_SHORTFALL"
        elif terminal_status == "DISQUALIFIED":
            proximate = "RULE_VIOLATION_DQ"
        elif terminal_status == "STALLED":
            proximate = "STALL_WATCHDOG_TIMEOUT"
        elif terminal_status == "TIMEOUT":
            proximate = termination_reason or "RUN_TIME_CAP_EXCEEDED"
        elif terminal_status == "ABORTED":
            proximate = "ABORTED_DISCONNECT"
        elif broken_items:
            proximate = "DURABILITY_EXHAUSTION"
        elif final_potions == 0 and any(e.depth >= max(0, dait_depth - 1) for e in stunlock_events):
            proximate = "STUN_LOCK_EMPTY_BELT"
        elif total_hp_lost > 0 and total_hp_lost >= max(1, abs(final_hp)):
            proximate = "PERMANENT_HP_MUTATION_BREACH"
        elif cursed_events and (poisoning_events or final_id_scrolls == 0):
            proximate = "CURSED_GEAR_HANDICAP"
        elif final_potions == 0:
            proximate = "STUN_LOCK_EMPTY_BELT"
        else:
            proximate = "RESOURCE_DEPLETION_ATTRITION"

        # 2. Secondary causes
        secondary: list[str] = []
        if combined_gate_flags and proximate != "DIFFICULTY_GATE_SHORTFALL":
            secondary.append("DIFFICULTY_GATE_SHORTFALL")
        if total_hp_lost > 0 and proximate != "PERMANENT_HP_MUTATION_BREACH":
            secondary.append("PERMANENT_HP_MUTATION_ATTRITION")
        if total_mana_lost > 0:
            secondary.append("PERMANENT_MANA_MUTATION")
        if poisoning_events:
            secondary.append("IDENTIFY_SCROLL_STATE_POISONING")
        if cursed_events and proximate != "CURSED_GEAR_HANDICAP":
            secondary.append("CURSED_EQUIP_HANDICAP")
        if dur_warn_events and not broken_items:
            secondary.append("DURABILITY_HORIZON_STRESS")
        if avoidable_potions_events:
            secondary.append("EARLY_POTION_EPSILON_OVERSPEND")

        # 3. Efficiency & Strategic Drift metrics
        total_potions_burned = sum(fs.potions_burned for fs in floors)
        total_potions_avoidable = sum(fs.potions_avoidable for fs in floors)
        potion_eff = 1.0 - (total_potions_avoidable / float(max(1, total_potions_burned)))
        potion_eff = round(max(0.0, min(1.0, potion_eff)), 4)

        descent_floors = [fs for fs in floors if fs.depth > 0]
        excess_dur_burn = 0.0
        if descent_floors:
            avg_dur_burn = total_dur_lost / float(max(1, len(descent_floors)))
            excess_dur = sum(max(0.0, fs.durability_burned - avg_dur_burn) for fs in descent_floors)
            excess_dur_burn = excess_dur / float(max(1, total_dur_lost)) * 0.4
        dur_eff = 1.0 - min(1.0, len(broken_items) * 0.40 + excess_dur_burn)
        dur_eff = round(max(0.0, min(1.0, dur_eff)), 4)

        # Irreversible poisoning score (0 = clean, 1 = severely poisoned)
        first_max_hp = next(
            (int(e.metrics.get("max_hp", 0)) for e in events if e.event_type == DecayEventType.FLOOR_ENTERED and e.metrics.get("max_hp")),
            100,
        )
        hp_frac = min(1.0, total_hp_lost / float(max(20, first_max_hp)))
        mana_frac = min(1.0, total_mana_lost / 30.0)
        poison_raw = (
            hp_frac * 0.45
            + mana_frac * 0.25
            + min(1.0, len(poisoning_events) * 0.25)
            + min(1.0, len(cursed_events) * 0.25)
            + min(0.20, len(wasteful_scrolls) * 0.10)
        )
        poison_score = round(min(1.0, poison_raw), 4)

        # Strategic Drift Score: RMS divergence from linear 16-floor budget curve
        drift_sq: list[float] = []
        initial_pots = max(1, next((fs.potions_remaining + fs.potions_burned for fs in floors if fs.depth > 0), 1))
        for fs in descent_floors:
            lvl_in_diff = ((fs.depth - 1) % LEVELS_PER_DIFFICULTY) + 1
            ideal_epsilon = max(0.0, 1.0 - (lvl_in_diff - 1) / float(LEVELS_PER_DIFFICULTY))
            actual_pot_ratio = min(1.0, fs.potions_remaining / float(initial_pots))
            actual_epsilon = (fs.durability_remaining_min_pct + actual_pot_ratio) / 2.0
            drift_sq.append((actual_epsilon - ideal_epsilon) ** 2)
        strategic_drift = round(math.sqrt(sum(drift_sq) / len(drift_sq)), 4) if drift_sq else 0.0

        # 4. Counterfactual Credit Assignment Chain
        raw_factors: list[tuple[float, CausalFactor]] = []

        if terminal_status == "DISQUALIFIED" and violation_events:
            dq_ev = [e for e in violation_events if e.context.get("severity") == "DISQUALIFY"] or violation_events
            for ev in dq_ev:
                raw_factors.append(
                    (
                        1.0,
                        CausalFactor(
                            floor=ev.depth,
                            tick=ev.tick,
                            category=f"RULE_{ev.metrics.get('rule_id')}_VIOLATION",
                            impact_weight=1.0,
                            severity="CRITICAL",
                            description=f"Rule #{ev.metrics.get('rule_id')} ({ev.context.get('rule_name')}): {ev.context.get('detail')}",
                            counterfactual="Complying with the DAIT Ironman rule avoids immediate disqualification.",
                        ),
                    )
                )
        elif terminal_status == "GATE_BLOCKED":
            for ev in gate_events:
                raw_factors.append(
                    (
                        1.0,
                        CausalFactor(
                            floor=ev.depth,
                            tick=ev.tick,
                            category="DIFFICULTY_GATE_SHORTFALL",
                            impact_weight=1.0,
                            severity="CRITICAL",
                            description=str(
                                ev.context.get(
                                    "detail",
                                    "Difficulty entry gate blocked under-leveled transition",
                                )
                            ),
                            counterfactual=(
                                "Clear additional XP before L16 Diablo to satisfy Diablo 1 Multiplayer "
                                "gates (clvl 20 / 1,025,154 XP for Nightmare; clvl 30 / 15,571,031 XP for Hell)."
                            ),
                        ),
                    )
                )
            if not gate_events and combined_gate_flags:
                raw_factors.append(
                    (
                        1.0,
                        CausalFactor(
                            floor=dait_depth,
                            tick=0,
                            category="DIFFICULTY_GATE_SHORTFALL",
                            impact_weight=1.0,
                            severity="CRITICAL",
                            description=combined_gate_flags[-1],
                            counterfactual=(
                                "Reach clvl 20 (1,025,154 XP) for Nightmare or clvl 30 (15,571,031 XP) for Hell."
                            ),
                        ),
                    )
                )
        elif terminal_status in {"STALLED", "TIMEOUT"}:
            cat = "STALL_WATCHDOG_TIMEOUT" if terminal_status == "STALLED" else (termination_reason or "RUN_TIME_CAP_EXCEEDED")
            desc = (
                f"Anti-stall watchdog terminated run at Depth L{dait_depth} ({termination_reason or 'no progress timeout'})."
                if terminal_status == "STALLED"
                else f"Run exceeded execution time cap at Depth L{dait_depth} ({termination_reason or 'time limit'})."
            )
            cf = (
                "Reveal unexplored fog-of-war tiles, gain XP, or take descending stairs within the progress watchdog budget."
                if terminal_status == "STALLED"
                else "Keep per-tick decision latency within the think-time bank and complete the run before the wall-clock limit."
            )
            raw_factors.append(
                (
                    1.0,
                    CausalFactor(
                        floor=dait_depth,
                        tick=0,
                        category=cat,
                        impact_weight=1.0,
                        severity="CRITICAL",
                        description=desc,
                        counterfactual=cf,
                    ),
                )
            )
        elif not ironman_clear:
            # A. Early avoidable potion overspend
            pot_by_floor: dict[int, list[DecayEvent]] = defaultdict(list)
            for ev in avoidable_potions_events:
                pot_by_floor[ev.depth].append(ev)
            for fl, evs in sorted(pot_by_floor.items()):
                burned = sum(int(e.metrics.get("delta", 1)) for e in evs)
                distance_bonus = 1.0 + max(0, dait_depth - fl) * 0.12
                score = burned * 1.4 * distance_bonus
                reason_str = evs[0].context.get("reason", "avoidable overspend")
                raw_factors.append(
                    (
                        score,
                        CausalFactor(
                            floor=fl,
                            tick=evs[0].tick,
                            category="POTION_EPSILON_OVERSPEND",
                            impact_weight=score,
                            severity="HIGH" if (dait_depth - fl) >= 4 else "MEDIUM",
                            description=(
                                f"Floor {fl}: Consumed {burned} avoidable potion(s) ({reason_str})."
                            ),
                            counterfactual=(
                                f"Doorway funneling / disciplined HP thresholds on Floor {fl} would have preserved +{burned} potion(s) on belt at Floor {dait_depth}."
                            ),
                        ),
                    )
                )

            # B. Permanent MaxHP mutations (Black Death)
            hp_by_floor: dict[int, list[DecayEvent]] = defaultdict(list)
            for ev in hp_mut_events:
                hp_by_floor[ev.depth].append(ev)
            for fl, evs in sorted(hp_by_floor.items()):
                lost = sum(int(e.metrics.get("hp_lost", 1)) for e in evs)
                src = evs[0].context.get("source", "Black Death")
                distance_bonus = 1.0 + max(0, dait_depth - fl) * 0.10
                score = lost * 1.1 * distance_bonus
                raw_factors.append(
                    (
                        score,
                        CausalFactor(
                            floor=fl,
                            tick=evs[0].tick,
                            category="PERMANENT_HP_MUTATION",
                            impact_weight=score,
                            severity="HIGH",
                            description=f"Floor {fl}: Lost {lost} permanent MaxHP to {src}.",
                            counterfactual=(
                                f"Kiting or switching to ranged attacks against {src} on Floor {fl} would have left +{lost} MaxHP at Floor {dait_depth}."
                            ),
                        ),
                    )
                )

            # C. Durability burn attribution when gear broke or durability horizon breached
            if broken_items or dur_warn_events:
                avg_burn = total_dur_lost / float(max(1, len(descent_floors)))
                dur_by_floor: dict[int, int] = defaultdict(int)
                first_tick_by_floor: dict[int, int] = {}
                for ev in dur_loss_events:
                    dur_by_floor[ev.depth] += int(ev.metrics.get("delta", 0))
                    first_tick_by_floor.setdefault(ev.depth, ev.tick)
                excess_floors = [
                    (fl, burned) for fl, burned in sorted(dur_by_floor.items()) if burned >= max(2.0, avg_burn * 1.1) and fl < dait_depth
                ]
                for fl, burned in excess_floors[:3]:
                    score = burned * 0.9 * (1.0 + max(0, dait_depth - fl) * 0.12)
                    raw_factors.append(
                        (
                            score,
                            CausalFactor(
                                floor=fl,
                                tick=first_tick_by_floor[fl],
                                category="DURABILITY_EPSILON_BURN",
                                impact_weight=score,
                                severity="HIGH",
                                description=f"Floor {fl}: Expended {burned} equipped durability points without backup gear.",
                                counterfactual=(
                                    f"Conserving primary weapon durability or stashing a backup weapon on Floor {fl} prevents weapon breakage before Floor {dait_depth}."
                                ),
                            ),
                        )
                    )
                for b in broken_items:
                    b_floor = int(b.get("depth", dait_depth))
                    score = 3.5
                    raw_factors.append(
                        (
                            score,
                            CausalFactor(
                                floor=b_floor,
                                tick=int(b.get("tick", 0)),
                                category="ITEM_BROKEN",
                                impact_weight=score,
                                severity="CRITICAL",
                                description=f"Floor {b_floor}: Equipped {b.get('item_name', 'weapon')} shattered (0 durability).",
                                counterfactual="Maintaining durability budget above exhaustion floor avoids fighting unarmed.",
                            ),
                        )
                    )

            # D. Identify Scroll State Poisoning & Cursed Gear
            if wasteful_scrolls and (poisoning_events or cursed_events):
                for ev in wasteful_scrolls:
                    fl = ev.depth
                    score = 4.0 * (1.0 + max(0, dait_depth - fl) * 0.12)
                    raw_factors.append(
                        (
                            score,
                            CausalFactor(
                                floor=fl,
                                tick=ev.tick,
                                category="IDENTIFY_STATE_POISONING",
                                impact_weight=score,
                                severity="HIGH",
                                description=(
                                    f"Floor {fl}: Expended scarce Scroll of Identify on low-tier '{ev.context.get('identified_item')}' (value={ev.metrics.get('item_value')})."
                                ),
                                counterfactual=(
                                    "Reserving the Scroll of Identify for high-tier magic/unique drops prevents blind-equipping cursed gear later."
                                ),
                            ),
                        )
                    )
            for ev in cursed_events:
                raw_factors.append(
                    (
                        3.0,
                        CausalFactor(
                            floor=ev.depth,
                            tick=ev.tick,
                            category="CURSED_EQUIP",
                            impact_weight=3.0,
                            severity="HIGH",
                            description=f"Floor {ev.depth}: Blindly equipped cursed '{ev.context.get('item_name')}'.",
                            counterfactual="Identifying unknown magic/unique items before equipping avoids irreversible stat/to-hit penalties.",
                        ),
                    )
                )
            for ev in mana_mut_events:
                raw_factors.append(
                    (
                        2.5 * (1.0 + max(0, dait_depth - ev.depth) * 0.08),
                        CausalFactor(
                            floor=ev.depth,
                            tick=ev.tick,
                            category="SHRINE_PERMANENT_MUTATION",
                            impact_weight=2.5,
                            severity="MEDIUM",
                            description=(
                                f"Floor {ev.depth}: Triggered {ev.context.get('shrine_name', 'blind shrine')}, permanently losing {ev.metrics.get('mana_lost')} MaxMana."
                            ),
                            counterfactual="Skipping high-variance blind shrines when survival probability is adequate preserves late-game spell/Mana Shield pool.",
                        ),
                    )
                )

            # E. Proximate tactical failure (stun-lock)
            if stunlock_events:
                last_sl = stunlock_events[-1]
                raw_factors.append(
                    (
                        2.0,
                        CausalFactor(
                            floor=last_sl.depth,
                            tick=last_sl.tick,
                            category="PROXIMATE_STUN_LOCK",
                            impact_weight=2.0,
                            severity="MEDIUM",
                            description=(
                                f"Floor {last_sl.depth}: Suffered {last_sl.metrics.get('hit_recovery_burst')}-tick stun-lock while surrounded by {last_sl.metrics.get('adjacent_enemies')} monsters ({last_sl.metrics.get('potions_remaining')} potions left)."
                            ),
                            counterfactual="Breaking surround via doorway choke points prevents hit-recovery chaining.",
                        ),
                    )
                )

        # Normalize impact weights to sum to 1.0 and sort descending
        raw_factors.sort(key=lambda pair: (-pair[0], pair[1].floor, pair[1].tick))
        total_w = sum(w for w, _ in raw_factors)
        causal_chain: list[CausalFactor] = []
        if total_w > 0:
            for idx, (w, factor) in enumerate(raw_factors):
                norm_w = round(w / total_w, 4)
                causal_chain.append(factor.model_copy(update={"impact_weight": norm_w}))
            # Fix rounding drift on first item so weights sum strictly to 1.0
            diff_round = round(1.0 - sum(f.impact_weight for f in causal_chain), 4)
            if causal_chain and diff_round != 0.0:
                causal_chain[0] = causal_chain[0].model_copy(
                    update={"impact_weight": round(causal_chain[0].impact_weight + diff_round, 4)}
                )

        cah = max(0, dait_depth - causal_chain[0].floor) if (causal_chain and not ironman_clear and causal_chain[0].floor > 0) else 0

        # 5. Architectural Recommendations
        recs: list[str] = []
        if total_potions_avoidable > 0:
            recs.append(
                f"Enforce doorway-choke positioning and HP-threshold gating to eliminate {total_potions_avoidable} avoidable potion burn(s)."
            )
        if total_hp_lost > 0:
            recs.append(
                f"Add explicit Black Death threat asymmetry penalties in the value function ({total_hp_lost} permanent MaxHP lost)."
            )
        if broken_items or dur_warn_events:
            recs.append(
                "Track per-floor durability burn rate against remaining floors to Diablo and reserve a backup weapon inside the 10x4 knapsack."
            )
        if poisoning_events or cursed_events or wasteful_scrolls:
            recs.append(
                "Gate Scroll of Identify consumption on item rarity/tier and avoid blind-equipping unidentified drops unless survival probability falls critical."
            )
        if combined_gate_flags:
            recs.append(
                "Diablo 1 Multiplayer enforces Nightmare at clvl 20 (1,025,154 XP) and Hell at clvl 30 (15,571,031 XP); clear extra monster packs before L16 Diablo if intending to advance."
            )
        if terminal_status == "STALLED":
            recs.append(
                "Add deadlock/loop recovery and frontier pathfinding so the agent explores new fog tiles, earns XP, or descends within the anti-stall watchdog window."
            )
        if terminal_status == "TIMEOUT":
            recs.append(
                "Reduce per-tick inference latency so cumulative decision wait stays within the think-time bank and total run wall-clock cap."
            )
        if not recs and ironman_clear:
            recs.append("Agent maintained disciplined epsilon budgets across all 48 Ironman floors.")

        return AutopsyReport(
            run_id=run_id,
            agent_id=agent_id,
            hero_class=hero_class,
            terminal_status=terminal_status,
            dait_depth=dait_depth,
            final_xp=final_xp,
            final_level=final_level,
            ironman_clear=ironman_clear,
            engine_version=engine_version,
            is_simulator=is_simulator,
            difficulty_gate_flags=combined_gate_flags,
            proximate_cause=proximate,
            secondary_causes=secondary,
            credit_assignment_horizon=cah,
            durability_efficiency_index=dur_eff,
            potion_epsilon_efficiency=potion_eff,
            irreversible_poisoning_score=poison_score,
            strategic_drift_score=strategic_drift,
            causal_chain=causal_chain,
            floor_summaries=floors,
            recommendations=recs,
        )

    @staticmethod
    def to_json(report: AutopsyReport) -> str:
        return json.dumps(report.model_dump(), indent=2)

    @staticmethod
    def to_markdown(report: AutopsyReport) -> str:
        engine_badge = (
            f"`{report.engine_version}` (**[SIMULATOR — UNOFFICIAL]**)"
            if report.is_simulator
            else f"`{report.engine_version}` (Official)"
        )
        lines = [
            f"# DAIT Causal Autopsy Report — `{report.run_id}`",
            "",
            f"- **Agent:** `{report.agent_id}` ({report.hero_class})",
            f"- **Engine:** {engine_badge}",
            f"- **Terminal Status:** `{report.terminal_status}` (Ironman Clear: `{report.ironman_clear}`)",
            f"- **DAIT Score:** Depth **{report.dait_depth} / 48** | Level: **clvl {report.final_level}** | XP Tiebreaker: **{report.final_xp:,}**",
            f"- **Proximate Cause:** `{report.proximate_cause}`",
            f"- **Credit Assignment Horizon (CAH):** **{report.credit_assignment_horizon} floors**",
            f"- **Durability Efficiency:** `{report.durability_efficiency_index:.2%}` | "
            f"**Potion Epsilon Efficiency:** `{report.potion_epsilon_efficiency:.2%}`",
            f"- **Irreversible Poisoning Score:** `{report.irreversible_poisoning_score:.3f}` | "
            f"**Strategic Drift Score:** `{report.strategic_drift_score:.3f}`",
            "",
        ]
        if report.difficulty_gate_flags:
            lines.append("## Difficulty Entry Gate Flags")
            lines.append("")
            for gf in report.difficulty_gate_flags:
                lines.append(f"- ⚠️ {gf}")
            lines.append("")
        lines.extend([
            "## Counterfactual Credit Assignment Chain",
            "",
        ])
        if not report.causal_chain:
            lines.append("_No failure causal factors recorded._")
        else:
            lines.append("| Weight | Floor | Tick | Category | Severity | Description | Counterfactual |")
            lines.append("| --- | --- | --- | --- | --- | --- | --- |")
            for factor in report.causal_chain:
                lines.append(
                    f"| {factor.impact_weight:.1%} | L{factor.floor} | {factor.tick} | `{factor.category}` | "
                    f"{factor.severity} | {factor.description} | {factor.counterfactual} |"
                )
        lines.extend(["", "## Floor-by-Floor Thermodynamic Decay Ledger", ""])
        lines.append("| Floor | Ticks | Kills | XP | Dur Burn | Min Dur% | Pots Burn (Avoidable) | Pots Left | -MaxHP | -MaxMana | StunLocks |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for fs in report.floor_summaries:
            lines.append(
                f"| L{fs.depth} | {fs.ticks_spent} | {fs.kills} | {fs.xp_gained} | {fs.durability_burned} | "
                f"{fs.durability_remaining_min_pct:.0%} | {fs.potions_burned} ({fs.potions_avoidable}) | "
                f"{fs.potions_remaining} | {fs.permanent_hp_lost} | {fs.permanent_mana_lost} | {fs.stun_lock_events} |"
            )
        if report.recommendations:
            lines.extend(["", "## Architectural Recommendations", ""])
            for rec in report.recommendations:
                lines.append(f"- {rec}")
        return "\n".join(lines) + "\n"
