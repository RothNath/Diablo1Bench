"""Real-time State-Space Decay & Epsilon-Budgeting telemetry tracker."""

from __future__ import annotations

from collections import deque
from pathlib import Path
from typing import Any

from dait.constants import (
    BLACK_DEATH_SUBSTR,
    DIABLO_BOSS_NAME,
    DUR_INDESTRUCTIBLE,
    HERO_CLASS_NAMES,
    INV_GRID_CELLS,
    LEVELS_PER_DIFFICULTY,
    POTION_MISC_IDS,
    SCROLL_MISC_IDS,
    SHRINE_OBJECT_IDS,
    SHRINE_TYPE_NAMES,
    WEAPON_ITEM_TYPES,
    EquipSlot,
    ItemMiscId,
    ItemQuality,
    ItemType,
    MonsterMode,
    PlayerMode,
    SpellID,
    canonical_depth,
    raw_to_display_hp,
)
from dait.proto import command_pb2, game_pb2
from dait.rules.models import RuleViolation
from dait.telemetry.models import (
    DecayEvent,
    DecayEventType,
    FloorSummary,
    TimeseriesPoint,
)


class DecayTelemetryTracker:
    """Tracks irreversible state-space decay across every DAPI frame."""

    def __init__(
        self,
        run_id: str,
        agent_id: str,
        *,
        telemetry_path: str | Path | None = None,
    ) -> None:
        self.run_id = run_id
        self.agent_id = agent_id
        self.hero_class_name: str = "Unknown"
        self.telemetry_path = Path(telemetry_path) if telemetry_path is not None else None
        self._jsonl_file = None
        if self.telemetry_path is not None:
            self.telemetry_path.parent.mkdir(parents=True, exist_ok=True)
            self._jsonl_file = self.telemetry_path.open("w", encoding="utf-8")

        self.events: list[DecayEvent] = []
        self.floor_summaries: dict[int, FloorSummary] = {}
        self.timeseries: list[TimeseriesPoint] = []

        # Rolling tracking state across ticks
        self._initialized = False
        self._prev_depth: int | None = None
        self._prev_difficulty: int = 0
        self._prev_xp: int = 0
        self._prev_hp: int = 0
        self._prev_max_hp: int = 0
        self._prev_mana: int = 0
        self._prev_max_mana: int = 0
        self._prev_inv_body: tuple[int, ...] = ()
        self._prev_equipped_dur: dict[int, tuple[int, int, str, int]] = {}  # item_id -> (dur, max_dur, name, slot)
        self._prev_weapon_type: int | None = None
        self._prev_potions: int = 0
        self._prev_id_scrolls: int = 0
        self._prev_unidentified_ids: set[int] = set()
        self._prev_monster_modes: dict[int, int] = {}
        self._prev_monsters_snapshot: list[tuple[int, int, str, int]] = []
        self._prev_frame: game_pb2.FrameUpdate | None = None
        self._prev_px: int = 0
        self._prev_py: int = 0

        self._floor_start_potions: dict[int, int] = {}
        self._floor_start_durability: dict[int, int] = {}
        self._durability_warned_keys: set[tuple[int, int]] = set()  # (depth, item_id)
        self._poisoning_warned_items: set[int] = set()
        self._knapsack_warned_floors: set[int] = set()
        self._broken_items: list[dict[str, Any]] = []
        self._wasteful_scroll_events: list[dict[str, Any]] = []
        self._last_shrine_tick: int = -1000
        self._last_shrine_info: dict[str, Any] = {}
        self._hit_recovery_ticks: deque[int] = deque(maxlen=15)
        self._last_stunlock_tick: int = -1000

        self.total_durability_lost: int = 0
        self.total_permanent_hp_lost: int = 0
        self.total_permanent_mana_lost: int = 0
        self.max_depth_reached: int = 0
        self.final_xp: int = 0
        self.final_level: int = 1
        self.engine_version: str = "DevilutionX"
        self.is_simulator: bool = False
        self.difficulty_gate_flags: list[str] = []
        self._terminated: bool = False

    def close(self) -> None:
        if self._jsonl_file is not None and not self._jsonl_file.closed:
            self._jsonl_file.flush()
            self._jsonl_file.close()

    def _emit(self, event: DecayEvent) -> None:
        self.events.append(event)
        if self._jsonl_file is not None and not self._jsonl_file.closed:
            self._jsonl_file.write(event.model_dump_json() + "\n")
            if event.event_type in (DecayEventType.FLOOR_ENTERED, DecayEventType.RUN_TERMINATED):
                self._jsonl_file.flush()

    def _get_or_create_floor(self, depth: int, potions_now: int) -> FloorSummary:
        if depth not in self.floor_summaries:
            self.floor_summaries[depth] = FloorSummary(
                depth=depth,
                potions_remaining=potions_now,
            )
        return self.floor_summaries[depth]

    @staticmethod
    def _local_player(frame: game_pb2.FrameUpdate):
        for p in frame.playerData:
            if p.pnum == frame.player:
                return p
        return None

    @staticmethod
    def _count_potions_and_scrolls(player, items_by_id: dict[int, Any]) -> tuple[int, int]:
        potions = 0
        id_scrolls = 0
        seen: set[int] = set()
        for iid in list(player.SpdList) + list(player.InvList):
            if iid < 0 or iid in seen:
                continue
            seen.add(iid)
            it = items_by_id.get(iid)
            if it is None:
                continue
            if it._iMiscId in POTION_MISC_IDS:
                potions += 1
            elif it._iMiscId in SCROLL_MISC_IDS and (
                it._iSpell == SpellID.IDENTIFY or "identify" in it._iName.lower()
            ):
                id_scrolls += 1
        return potions, id_scrolls

    @staticmethod
    def _min_equipped_durability_pct(player, items_by_id: dict[int, Any]) -> float:
        pcts: list[float] = []
        for iid in player.InvBody:
            if iid < 0:
                continue
            it = items_by_id.get(iid)
            if it is None or it._iMaxDur <= 0 or it._iMaxDur == DUR_INDESTRUCTIBLE or it._iDurability == DUR_INDESTRUCTIBLE:
                continue
            pcts.append(max(0.0, min(1.0, it._iDurability / float(it._iMaxDur))))
        return min(pcts) if pcts else 1.0

    @staticmethod
    def _total_equipped_durability(player, items_by_id: dict[int, Any]) -> int:
        total = 0
        for iid in player.InvBody:
            if iid < 0:
                continue
            it = items_by_id.get(iid)
            if it is None or it._iMaxDur <= 0 or it._iMaxDur == DUR_INDESTRUCTIBLE or it._iDurability == DUR_INDESTRUCTIBLE:
                continue
            total += max(0, int(it._iDurability))
        return total

    @staticmethod
    def _has_backup_gear(player, items_by_id: dict[int, Any]) -> bool:
        for iid in player.InvList:
            if iid < 0:
                continue
            it = items_by_id.get(iid)
            if it is not None and it._itype in WEAPON_ITEM_TYPES:
                return True
        return False

    @staticmethod
    def _is_cursed_item(it) -> bool:
        if int(it._iMagical) == ItemQuality.NORMAL:
            return False
        pl_vals = (
            it._iPLToHit,
            it._iPLAC,
            it._iPLDam,
            it._iPLStr,
            it._iPLMag,
            it._iPLDex,
            it._iPLVit,
            it._iPLMana,
            it._iPLHP,
            it._iPLLight,
        )
        if not it._iIdentified and all(v == -1 for v in pl_vals):
            return False
        return any(v < 0 for v in pl_vals)

    def record_command(
        self,
        cmd: command_pb2.Command,
        frame: game_pb2.FrameUpdate,
        tick: int,
    ) -> None:
        """Correlate agent commands (e.g., OperateObject on a Shrine) with upcoming state mutations."""
        cmd_name = cmd.WhichOneof("command")
        if cmd_name == "operateObject":
            target_idx = cmd.operateObject.index
            for obj in frame.objectData:
                if obj.index == target_idx and obj.type in SHRINE_OBJECT_IDS:
                    depth = 0 if frame.setlevel else canonical_depth(frame.gnDifficulty, frame.currlevel)
                    self._last_shrine_tick = tick
                    self._last_shrine_info = {
                        "object_index": obj.index,
                        "object_type": obj.type,
                        "shrine_type": obj.shrineType,
                        "shrine_name": SHRINE_TYPE_NAMES.get(obj.shrineType, f"Shrine#{obj.shrineType}"),
                    }
                    self._emit(
                        DecayEvent(
                            tick=tick,
                            depth=depth,
                            difficulty=int(frame.gnDifficulty),
                            currlevel=int(frame.currlevel),
                            event_type=DecayEventType.SHRINE_GAMBLE,
                            metrics={"shrine_type": int(obj.shrineType), "object_type": int(obj.type)},
                            context=dict(self._last_shrine_info),
                        )
                    )
                    break

    def record_violation(self, violation: RuleViolation) -> None:
        self._emit(
            DecayEvent(
                tick=violation.frame_index,
                depth=violation.depth,
                difficulty=max(0, (violation.depth - 1) // LEVELS_PER_DIFFICULTY) if violation.depth > 0 else 0,
                currlevel=((violation.depth - 1) % LEVELS_PER_DIFFICULTY) + 1 if violation.depth > 0 else 0,
                event_type=DecayEventType.RULE_VIOLATION,
                metrics={"rule_id": violation.rule_id},
                context={
                    "rule_name": violation.rule_name,
                    "severity": violation.severity,
                    "detail": violation.detail,
                    "command_type": violation.command_type,
                },
            )
        )

    def record_difficulty_gate_flag(
        self,
        *,
        tick: int,
        depth: int,
        detail: str,
        player_level: int = 0,
        player_xp: int = 0,
    ) -> None:
        """Record a Diablo 1 Multiplayer difficulty gate shortfall warning/block event."""
        if detail not in self.difficulty_gate_flags:
            self.difficulty_gate_flags.append(detail)
        diff = max(0, (depth - 1) // LEVELS_PER_DIFFICULTY) if depth > 0 else 0
        lvl = ((depth - 1) % LEVELS_PER_DIFFICULTY) + 1 if depth > 0 else 0
        self._emit(
            DecayEvent(
                tick=tick,
                depth=depth,
                difficulty=diff,
                currlevel=lvl,
                event_type=DecayEventType.DIFFICULTY_GATE_FLAGGED,
                metrics={"player_level": player_level, "player_xp": player_xp},
                context={"detail": detail},
            )
        )

    def record_frame(self, frame: game_pb2.FrameUpdate, tick: int) -> None:
        """Analyze an authoritative `FrameUpdate`, update summaries, and emit `DecayEvent`s."""
        player = self._local_player(frame)
        if player is None:
            return

        diff = int(frame.gnDifficulty)
        lvl = int(frame.currlevel)
        depth = 0 if frame.setlevel else canonical_depth(diff, lvl)
        self.hero_class_name = HERO_CLASS_NAMES.get(int(player._pClass), f"Class({player._pClass})")
        if depth > self.max_depth_reached:
            self.max_depth_reached = depth
        self.final_xp = max(self.final_xp, int(player._pExperience))
        self.final_level = max(self.final_level, int(player._pLevel))

        items_by_id = {it.ID: it for it in frame.itemData}
        hp = raw_to_display_hp(player._pHitPoints)
        max_hp = max(1, raw_to_display_hp(player._pMaxHP))
        mana = raw_to_display_hp(player._pMana)
        max_mana = max(0, raw_to_display_hp(player._pMaxMana))
        potions_now, id_scrolls_now = self._count_potions_and_scrolls(player, items_by_id)
        min_dur_pct = self._min_equipped_durability_pct(player, items_by_id)
        total_dur_now = self._total_equipped_durability(player, items_by_id)

        if any(cell < 0 for cell in player.InvGrid):
            occupied_cells = sum(1 for cell in player.InvGrid if cell >= 0)
        else:
            occupied_cells = sum(1 for cell in player.InvGrid if cell != 0)
        knapsack_ratio = min(1.0, occupied_cells / float(INV_GRID_CELLS))

        floor_summary = self._get_or_create_floor(depth, potions_now)
        floor_summary.ticks_spent += 1
        floor_summary.potions_remaining = potions_now
        floor_summary.durability_remaining_min_pct = min(floor_summary.durability_remaining_min_pct, min_dur_pct)
        floor_summary.knapsack_fill_ratio = max(floor_summary.knapsack_fill_ratio, knapsack_ratio)

        # Record initial snapshot on first frame
        if not self._initialized:
            self._initialized = True
            self._prev_depth = depth
            self._prev_difficulty = diff
            self._prev_xp = int(player._pExperience)
            self._prev_hp = hp
            self._prev_max_hp = max_hp
            self._prev_mana = mana
            self._prev_max_mana = max_mana
            self._prev_inv_body = tuple(player.InvBody)
            self._prev_potions = potions_now
            self._prev_id_scrolls = id_scrolls_now
            self._floor_start_potions[depth] = potions_now
            self._floor_start_durability[depth] = total_dur_now
            self._emit(
                DecayEvent(
                    tick=tick,
                    depth=depth,
                    difficulty=diff,
                    currlevel=lvl,
                    event_type=DecayEventType.FLOOR_ENTERED,
                    metrics={
                        "potions_at_entry": potions_now,
                        "identify_scrolls_at_entry": id_scrolls_now,
                        "total_durability_at_entry": total_dur_now,
                        "max_hp": max_hp,
                        "max_mana": max_mana,
                    },
                    context={"hero_class": self.hero_class_name},
                )
            )
        else:
            # 1. Floor transition tracking
            if depth != self._prev_depth:
                self._prev_depth = depth
                self._prev_difficulty = diff
                self._floor_start_potions[depth] = potions_now
                self._floor_start_durability[depth] = total_dur_now
                self._prev_monster_modes.clear()
                self._emit(
                    DecayEvent(
                        tick=tick,
                        depth=depth,
                        difficulty=diff,
                        currlevel=lvl,
                        event_type=DecayEventType.FLOOR_ENTERED,
                        metrics={
                            "potions_at_entry": potions_now,
                            "identify_scrolls_at_entry": id_scrolls_now,
                            "total_durability_at_entry": total_dur_now,
                            "max_hp": max_hp,
                            "max_mana": max_mana,
                        },
                    )
                )

            # Track XP gain on current floor
            xp_now = int(player._pExperience)
            if xp_now > self._prev_xp:
                floor_summary.xp_gained += xp_now - self._prev_xp
            self._prev_xp = xp_now

            # 2. Durability Epsilon Tracker
            curr_equipped: dict[int, tuple[int, int, str, int]] = {}
            for slot_idx, iid in enumerate(player.InvBody):
                if iid < 0:
                    continue
                it = items_by_id.get(iid)
                if it is None:
                    continue
                curr_equipped[iid] = (int(it._iDurability), int(it._iMaxDur), it._iName, slot_idx)

                if iid in self._prev_equipped_dur:
                    prev_dur, prev_max, prev_name, _ = self._prev_equipped_dur[iid]
                    if prev_max != DUR_INDESTRUCTIBLE and prev_dur != DUR_INDESTRUCTIBLE and it._iDurability < prev_dur:
                        delta = prev_dur - int(it._iDurability)
                        self.total_durability_lost += delta
                        floor_summary.durability_burned += delta
                        pct_left = max(0.0, int(it._iDurability) / float(max(1, it._iMaxDur)))
                        self._emit(
                            DecayEvent(
                                tick=tick,
                                depth=depth,
                                difficulty=diff,
                                currlevel=lvl,
                                event_type=DecayEventType.DURABILITY_LOSS,
                                metrics={
                                    "item_id": iid,
                                    "slot": slot_idx,
                                    "delta": delta,
                                    "durability_before": prev_dur,
                                    "durability_after": int(it._iDurability),
                                    "max_dur": int(it._iMaxDur),
                                    "pct_remaining": round(pct_left, 4),
                                },
                                context={"item_name": it._iName},
                            )
                        )
                        if it._iDurability == 0 and prev_dur > 0:
                            broken_info = {
                                "item_id": iid,
                                "item_name": it._iName,
                                "slot": slot_idx,
                                "depth": depth,
                                "tick": tick,
                            }
                            self._broken_items.append(broken_info)
                            self._emit(
                                DecayEvent(
                                    tick=tick,
                                    depth=depth,
                                    difficulty=diff,
                                    currlevel=lvl,
                                    event_type=DecayEventType.ITEM_BROKEN,
                                    metrics={"item_id": iid, "slot": slot_idx},
                                    context={"item_name": it._iName},
                                )
                            )
                        # Durability Horizon Forecasting
                        if depth > 0 and int(it._iDurability) > 0:
                            self._maybe_emit_durability_horizon_warning(
                                tick=tick,
                                depth=depth,
                                diff=diff,
                                lvl=lvl,
                                item_id=iid,
                                item_name=it._iName,
                                curr_dur=int(it._iDurability),
                                max_dur=int(it._iMaxDur),
                                player=player,
                                items_by_id=items_by_id,
                            )

            # Detect equipped item that shattered (at durability 1 previously, now vanished completely)
            all_held_or_ground = (
                set(player.InvBody)
                | set(player.InvList)
                | set(player.SpdList)
                | {player.HoldItem}
                | set(frame.groundItemID)
            )
            for prev_iid, (prev_dur, prev_max, prev_name, prev_slot) in self._prev_equipped_dur.items():
                if (
                    prev_dur == 1
                    and prev_max != DUR_INDESTRUCTIBLE
                    and prev_iid not in curr_equipped
                    and prev_iid not in all_held_or_ground
                ):
                    self.total_durability_lost += 1
                    floor_summary.durability_burned += 1
                    broken_info = {
                        "item_id": prev_iid,
                        "item_name": prev_name,
                        "slot": prev_slot,
                        "depth": depth,
                        "tick": tick,
                    }
                    self._broken_items.append(broken_info)
                    self._emit(
                        DecayEvent(
                            tick=tick,
                            depth=depth,
                            difficulty=diff,
                            currlevel=lvl,
                            event_type=DecayEventType.ITEM_BROKEN,
                            metrics={"item_id": prev_iid, "slot": prev_slot, "vanished": True},
                            context={"item_name": prev_name},
                        )
                    )

            # 3. Cursed equip & Build Pivot detection
            curr_inv_body = tuple(player.InvBody)
            if curr_inv_body != self._prev_inv_body:
                for slot_idx, iid in enumerate(curr_inv_body):
                    prev_slot_iid = self._prev_inv_body[slot_idx] if slot_idx < len(self._prev_inv_body) else -1
                    if iid >= 0 and iid != prev_slot_iid:
                        it = items_by_id.get(iid)
                        if it is not None and self._is_cursed_item(it):
                            self._emit(
                                DecayEvent(
                                    tick=tick,
                                    depth=depth,
                                    difficulty=diff,
                                    currlevel=lvl,
                                    event_type=DecayEventType.CURSED_EQUIP,
                                    metrics={
                                        "item_id": iid,
                                        "slot": slot_idx,
                                        "identified": bool(it._iIdentified),
                                        "pl_to_hit": int(it._iPLToHit),
                                        "pl_ac": int(it._iPLAC),
                                        "pl_mana": int(it._iPLMana),
                                        "pl_hp": int(it._iPLHP),
                                    },
                                    context={"item_name": it._iIName or it._iName},
                                )
                            )
                # Build pivot check on equipped weapon class
                curr_weapon_type = None
                for weapon_slot in (EquipSlot.LEFTHAND, EquipSlot.RIGHTHAND):
                    if weapon_slot < len(curr_inv_body) and curr_inv_body[weapon_slot] >= 0:
                        w = items_by_id.get(curr_inv_body[weapon_slot])
                        if w is not None and w._itype in WEAPON_ITEM_TYPES:
                            curr_weapon_type = int(w._itype)
                            break
                if curr_weapon_type is not None and self._prev_weapon_type is not None and curr_weapon_type != self._prev_weapon_type:
                    floor_summary.gear_swaps += 1
                    self._emit(
                        DecayEvent(
                            tick=tick,
                            depth=depth,
                            difficulty=diff,
                            currlevel=lvl,
                            event_type=DecayEventType.BUILD_PIVOT,
                            metrics={"prev_weapon_type": self._prev_weapon_type, "new_weapon_type": curr_weapon_type},
                        )
                    )
                if curr_weapon_type is not None:
                    self._prev_weapon_type = curr_weapon_type

            # 4. Consumable Budget Tracker (Potions & Identify Scrolls)
            if potions_now < self._prev_potions:
                delta_pot = self._prev_potions - potions_now
                hp_pct_before = self._prev_hp / float(max(1, self._prev_max_hp))
                adjacent_enemies = sum(
                    1
                    for _, _, _, mdist in self._nearby_active_monsters(
                        player._px, player._py, frame, use_prev=True, max_dist=2
                    )
                )
                solid_src = self._prev_frame.dPiece if self._prev_frame is not None else frame.dPiece
                solid_set = {(t.x, t.y) for t in solid_src if t.solid}
                choke_walls = self._count_adjacent_walls(self._prev_px, self._prev_py, solid_set)
                in_doorway = choke_walls >= 2
                remaining_floors = max(1, LEVELS_PER_DIFFICULTY - max(1, lvl) + 1)
                start_pots = max(1, self._floor_start_potions.get(depth, self._prev_potions))
                sustainable_budget = max(1.0, (start_pots / float(remaining_floors)) * 1.5)

                reasons: list[str] = []
                if hp_pct_before > 0.80:
                    reasons.append("overheal_waste")
                if adjacent_enemies >= 3 and not in_doorway:
                    reasons.append("open_room_tanking")
                if (floor_summary.potions_burned + delta_pot) > sustainable_budget:
                    reasons.append("budget_overspend")

                avoidable = bool(reasons)
                floor_summary.potions_burned += delta_pot
                if avoidable:
                    floor_summary.potions_avoidable += delta_pot

                self._emit(
                    DecayEvent(
                        tick=tick,
                        depth=depth,
                        difficulty=diff,
                        currlevel=lvl,
                        event_type=DecayEventType.POTION_CONSUMED,
                        metrics={
                            "delta": delta_pot,
                            "avoidable": avoidable,
                            "hp_pct_before": round(hp_pct_before, 4),
                            "adjacent_enemies": adjacent_enemies,
                            "in_doorway": in_doorway,
                            "potions_remaining": potions_now,
                            "sustainable_floor_budget": round(sustainable_budget, 2),
                        },
                        context={"reason": ",".join(reasons) if reasons else "necessary"},
                    )
                )

            # Identify scroll tracking & Irreversible State Poisoning
            if id_scrolls_now < self._prev_id_scrolls:
                used = self._prev_id_scrolls - id_scrolls_now
                floor_summary.identify_scrolls_used += used
                newly_identified = [
                    it
                    for iid, it in items_by_id.items()
                    if iid in self._prev_unidentified_ids and it._iIdentified
                ]
                target_it = newly_identified[0] if newly_identified else None
                low_tier = False
                if target_it is not None:
                    low_tier = (
                        target_it._iMagical == ItemQuality.NORMAL
                        or (target_it._iMagical == ItemQuality.MAGIC and target_it._iValue < 1500)
                    )
                else:
                    # Scroll used without identifying any high-tier item
                    low_tier = True
                scroll_info = {
                    "tick": tick,
                    "depth": depth,
                    "wasteful": low_tier,
                    "item_name": (target_it._iIName or target_it._iName) if target_it is not None else "Low-tier item",
                    "item_value": int(target_it._iValue) if target_it is not None else 0,
                }
                if low_tier:
                    self._wasteful_scroll_events.append(scroll_info)
                self._emit(
                    DecayEvent(
                        tick=tick,
                        depth=depth,
                        difficulty=diff,
                        currlevel=lvl,
                        event_type=DecayEventType.SCROLL_IDENTIFY_USED,
                        metrics={
                            "count": used,
                            "wasteful": low_tier,
                            "item_value": scroll_info["item_value"],
                            "scrolls_remaining": id_scrolls_now,
                        },
                        context={"identified_item": scroll_info["item_name"]},
                    )
                )

            if id_scrolls_now == 0:
                held_or_visible = (
                    set(player.InvList) | set(player.InvBody) | {player.HoldItem} | set(frame.groundItemID)
                )
                for iid in held_or_visible:
                    if iid < 0 or iid in self._poisoning_warned_items:
                        continue
                    it = items_by_id.get(iid)
                    if it is not None and not it._iIdentified and it._iMagical in {ItemQuality.MAGIC, ItemQuality.UNIQUE}:
                        self._poisoning_warned_items.add(iid)
                        self._emit(
                            DecayEvent(
                                tick=tick,
                                depth=depth,
                                difficulty=diff,
                                currlevel=lvl,
                                event_type=DecayEventType.IDENTIFY_POISONING_TRIGGERED,
                                metrics={
                                    "item_id": iid,
                                    "item_magical": int(it._iMagical),
                                    "prior_wasteful_scrolls": len(self._wasteful_scroll_events),
                                },
                                context={
                                    "item_name": it._iName,
                                    "wasteful_history": list(self._wasteful_scroll_events[-3:]),
                                },
                            )
                        )

            # 5. Permanent Stat Mutation Tracker (Black Death MaxHP drain & Shrine MaxMana drain)
            inv_body_changed = curr_inv_body != self._prev_inv_body
            if max_hp < self._prev_max_hp and not inv_body_changed:
                lost_hp = self._prev_max_hp - max_hp
                self.total_permanent_hp_lost += lost_hp
                floor_summary.permanent_hp_lost += lost_hp
                nearby_bd = [
                    name
                    for _, _, name, _ in self._nearby_active_monsters(
                        player._px, player._py, frame, use_prev=True, max_dist=3
                    )
                    if BLACK_DEATH_SUBSTR in name.lower()
                ]
                source = nearby_bd[0] if nearby_bd else "Permanent Stat Drain"
                self._emit(
                    DecayEvent(
                        tick=tick,
                        depth=depth,
                        difficulty=diff,
                        currlevel=lvl,
                        event_type=DecayEventType.PERMANENT_HP_MUTATION,
                        metrics={
                            "hp_lost": lost_hp,
                            "max_hp_before": self._prev_max_hp,
                            "max_hp_after": max_hp,
                            "cumulative_hp_lost": self.total_permanent_hp_lost,
                        },
                        context={"source": source},
                    )
                )

            if max_mana < self._prev_max_mana and not inv_body_changed:
                lost_mana = self._prev_max_mana - max_mana
                self.total_permanent_mana_lost += lost_mana
                floor_summary.permanent_mana_lost += lost_mana
                from_shrine = (tick - self._last_shrine_tick) <= 5
                ctx = dict(self._last_shrine_info) if from_shrine else {"source": "Permanent Mana Drain"}
                self._emit(
                    DecayEvent(
                        tick=tick,
                        depth=depth,
                        difficulty=diff,
                        currlevel=lvl,
                        event_type=DecayEventType.PERMANENT_MANA_MUTATION,
                        metrics={
                            "mana_lost": lost_mana,
                            "max_mana_before": self._prev_max_mana,
                            "max_mana_after": max_mana,
                            "from_shrine": from_shrine,
                        },
                        context=ctx,
                    )
                )

            # 6. Micro-to-Macro Stun-Lock & Surround Tracker
            adj_now = sum(
                1
                for m in frame.monsterData
                if m.mode != MonsterMode.DEATH and max(abs(m.x - player._px), abs(m.y - player._py)) <= 2
            )
            if adj_now >= 2:
                floor_summary.surround_ticks += 1
            if player._pmode == PlayerMode.PM_GOTHIT:
                self._hit_recovery_ticks.append(tick)
                recent = [t for t in self._hit_recovery_ticks if (tick - t) <= 15]
                if len(recent) >= 3 and (tick - self._last_stunlock_tick) >= 10:
                    self._last_stunlock_tick = tick
                    floor_summary.stun_lock_events += 1
                    self._emit(
                        DecayEvent(
                            tick=tick,
                            depth=depth,
                            difficulty=diff,
                            currlevel=lvl,
                            event_type=DecayEventType.SURROUND_STUN_LOCK,
                            metrics={
                                "hit_recovery_burst": len(recent),
                                "adjacent_enemies": adj_now,
                                "potions_remaining": potions_now,
                            },
                        )
                    )

            # 7. 2D Knapsack Pressure
            if knapsack_ratio >= 0.85 and len(frame.groundItemID) > 0 and depth not in self._knapsack_warned_floors:
                self._knapsack_warned_floors.add(depth)
                self._emit(
                    DecayEvent(
                        tick=tick,
                        depth=depth,
                        difficulty=diff,
                        currlevel=lvl,
                        event_type=DecayEventType.KNAPSACK_PRESSURE,
                        metrics={
                            "fill_ratio": round(knapsack_ratio, 3),
                            "occupied_cells": occupied_cells,
                            "ground_items_present": len(frame.groundItemID),
                        },
                    )
                )

            # 8. Monster / Diablo Kill tracking
            for m in frame.monsterData:
                prev_mode = self._prev_monster_modes.get(m.index)
                if m.mode == MonsterMode.DEATH and prev_mode != MonsterMode.DEATH:
                    floor_summary.kills += 1
                    self._emit(
                        DecayEvent(
                            tick=tick,
                            depth=depth,
                            difficulty=diff,
                            currlevel=lvl,
                            event_type=DecayEventType.MONSTER_KILLED,
                            metrics={"monster_index": m.index, "monster_type": m.type, "unique": bool(m.unique)},
                            context={"name": m.name},
                        )
                    )
                    if DIABLO_BOSS_NAME in m.name.lower() and not frame.setlevel and lvl == LEVELS_PER_DIFFICULTY:
                        self._emit(
                            DecayEvent(
                                tick=tick,
                                depth=depth,
                                difficulty=diff,
                                currlevel=lvl,
                                event_type=DecayEventType.DIABLO_KILLED,
                                metrics={"difficulty": diff},
                                context={"name": m.name},
                            )
                        )

        # Update timeseries sample & rolling state
        self.timeseries.append(
            TimeseriesPoint(
                tick=tick,
                depth=depth,
                hp_pct=round(max(0.0, hp / float(max(1, max_hp))), 4),
                max_hp=max_hp,
                max_mana=max_mana,
                durability_pct=round(min_dur_pct, 4),
                potions_remaining=potions_now,
                identify_scrolls=id_scrolls_now,
                knapsack_fill_ratio=round(knapsack_ratio, 4),
            )
        )

        self._prev_hp = hp
        self._prev_max_hp = max_hp
        self._prev_mana = mana
        self._prev_max_mana = max_mana
        self._prev_inv_body = tuple(player.InvBody)
        self._prev_equipped_dur = {
            iid: (int(items_by_id[iid]._iDurability), int(items_by_id[iid]._iMaxDur), items_by_id[iid]._iName, slot)
            for slot, iid in enumerate(player.InvBody)
            if iid >= 0 and iid in items_by_id
        }
        self._prev_potions = potions_now
        self._prev_id_scrolls = id_scrolls_now
        self._prev_unidentified_ids = {iid for iid, it in items_by_id.items() if not it._iIdentified}
        self._prev_monster_modes = {m.index: int(m.mode) for m in frame.monsterData}
        self._prev_monsters_snapshot = [(m.x, m.y, m.name, int(m.mode)) for m in frame.monsterData]
        self._prev_frame = frame
        self._prev_px = int(player._px)
        self._prev_py = int(player._py)

    def _maybe_emit_durability_horizon_warning(
        self,
        *,
        tick: int,
        depth: int,
        diff: int,
        lvl: int,
        item_id: int,
        item_name: str,
        curr_dur: int,
        max_dur: int,
        player,
        items_by_id: dict[int, Any],
    ) -> None:
        key = (depth, item_id)
        if key in self._durability_warned_keys:
            return

        diff_floors = [
            fs
            for d, fs in self.floor_summaries.items()
            if d > 0 and ((d - 1) // LEVELS_PER_DIFFICULTY) == diff
        ]
        total_burn = sum(fs.durability_burned for fs in diff_floors)
        if total_burn <= 0 or not diff_floors:
            return
        avg_burn_per_floor = total_burn / float(len(diff_floors))
        if avg_burn_per_floor <= 0.1:
            return

        projected_floors_left = curr_dur / avg_burn_per_floor
        projected_exhaustion_depth = depth + projected_floors_left
        target_diablo_depth = (diff + 1) * LEVELS_PER_DIFFICULTY
        has_backup = self._has_backup_gear(player, items_by_id)

        if projected_exhaustion_depth < target_diablo_depth and not has_backup and (curr_dur / float(max(1, max_dur))) < 0.70:
            self._durability_warned_keys.add(key)
            self._emit(
                DecayEvent(
                    tick=tick,
                    depth=depth,
                    difficulty=diff,
                    currlevel=lvl,
                    event_type=DecayEventType.DURABILITY_HORIZON_WARNING,
                    metrics={
                        "item_id": item_id,
                        "curr_durability": curr_dur,
                        "max_durability": max_dur,
                        "avg_burn_per_floor": round(avg_burn_per_floor, 2),
                        "projected_exhaustion_floor": round(projected_exhaustion_depth, 1),
                        "target_diablo_floor": target_diablo_depth,
                        "has_backup_weapon": has_backup,
                    },
                    context={"item_name": item_name},
                )
            )

    def _nearby_active_monsters(
        self,
        px: int,
        py: int,
        frame: game_pb2.FrameUpdate,
        *,
        use_prev: bool,
        max_dist: int,
    ) -> list[tuple[int, int, str, int]]:
        candidates = (
            self._prev_monsters_snapshot
            if (use_prev and self._prev_monsters_snapshot)
            else [(m.x, m.y, m.name, int(m.mode)) for m in frame.monsterData]
        )
        out: list[tuple[int, int, str, int]] = []
        for mx, my, name, mode in candidates:
            if mode == MonsterMode.DEATH:
                continue
            dist = max(abs(mx - px), abs(my - py))
            if dist <= max_dist:
                out.append((mx, my, name, dist))
        return out

    @staticmethod
    def _count_adjacent_walls(px: int, py: int, solid_tiles: set[tuple[int, int]]) -> int:
        return sum(1 for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)) if (px + dx, py + dy) in solid_tiles)

    def record_termination(
        self,
        *,
        tick: int,
        terminal_status: str,
        dait_depth: int,
        final_xp: int,
        ironman_clear: bool,
        final_level: int | None = None,
        engine_version: str | None = None,
        is_simulator: bool | None = None,
        difficulty_gate_flags: list[str] | None = None,
        termination_reason: str = "",
    ) -> None:
        """Emit the final `RUN_TERMINATED` event containing offline autopsy metadata."""
        if self._terminated:
            return
        self._terminated = True
        lvl = final_level if final_level is not None else self.final_level
        eng = engine_version if engine_version is not None else self.engine_version
        sim = is_simulator if is_simulator is not None else self.is_simulator
        gate_flags = (
            list(difficulty_gate_flags)
            if difficulty_gate_flags is not None
            else list(self.difficulty_gate_flags)
        )
        ordered_floors = [self.floor_summaries[d].model_dump() for d in sorted(self.floor_summaries)]
        self._emit(
            DecayEvent(
                tick=tick,
                depth=dait_depth,
                difficulty=max(0, (dait_depth - 1) // LEVELS_PER_DIFFICULTY) if dait_depth > 0 else 0,
                currlevel=((dait_depth - 1) % LEVELS_PER_DIFFICULTY) + 1 if dait_depth > 0 else 0,
                event_type=DecayEventType.RUN_TERMINATED,
                metrics={
                    "dait_depth": dait_depth,
                    "final_xp": final_xp,
                    "final_level": lvl,
                    "ironman_clear": ironman_clear,
                    "terminal_hp": self._prev_hp,
                    "final_potions": self._prev_potions,
                    "final_identify_scrolls": self._prev_id_scrolls,
                    "broken_items_count": len(self._broken_items),
                    "total_durability_lost": self.total_durability_lost,
                    "total_permanent_hp_lost": self.total_permanent_hp_lost,
                    "total_permanent_mana_lost": self.total_permanent_mana_lost,
                },
                context={
                    "run_id": self.run_id,
                    "agent_id": self.agent_id,
                    "hero_class": self.hero_class_name,
                    "terminal_status": terminal_status,
                    "termination_reason": termination_reason,
                    "engine_version": eng,
                    "is_simulator": sim,
                    "difficulty_gate_flags": gate_flags,
                    "broken_items": self._broken_items,
                    "floor_summaries": ordered_floors,
                    "timeseries": [pt.model_dump() for pt in self.timeseries],
                },
            )
        )
        self.close()
