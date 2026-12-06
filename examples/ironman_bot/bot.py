"""Hierarchical Ironman Example Bot (`IronmanExampleBot`).

Strictly consumes only `FrameUpdate` observations via `dait.sdk` / `dait.constants`
and emits at most 1 `Command` per game tick. Zero core evaluator imports.
"""

from __future__ import annotations

from dait.constants import MonsterMode, PlayerMode
from dait.proto import command_pb2, game_pb2
from dait.sdk import (
    cmd_cancel_qtext,
    cmd_move,
    cmd_operate_object,
)
from examples.ironman_bot.combat import TacticalCombatController
from examples.ironman_bot.config import BotConfig
from examples.ironman_bot.inventory import KnapsackManager
from examples.ironman_bot.mapper import FogOfWarMapper
from examples.ironman_bot.resources import EpsilonResourceManager
from examples.ironman_bot.town import TownWindowController


class IronmanExampleBot:
    """Moderately competitive standalone Diablo 1 Ironman example agent."""

    def __init__(self, config: BotConfig | None = None) -> None:
        self.config = config or BotConfig.for_profile("disciplined")
        self.mapper = FogOfWarMapper()
        self.resources = EpsilonResourceManager()
        self.combat = TacticalCombatController()
        self.knapsack = KnapsackManager()
        self.town = TownWindowController()
        self._last_pos: tuple[int, int] | None = None
        self._last_goal: tuple[int, int] | None = None
        self._stalled_ticks: int = 0

    def decide(self, frame: game_pb2.FrameUpdate) -> list[command_pb2.Command]:
        """Choose 0 or 1 DAPI `Command` for the current frame."""
        p = next((pl for pl in frame.playerData if pl.pnum == frame.player), None)
        if p is None or p._pmode == PlayerMode.PM_DEATH:
            return []

        mem = self.mapper.update(frame)
        cur_pos = (int(p._px), int(p._py))
        if cur_pos == self._last_pos:
            self._stalled_ticks += 1
        else:
            self._stalled_ticks = 0
        self._last_pos = cur_pos

        if self._stalled_ticks >= 4 and self._last_goal is not None and self._last_goal != cur_pos:
            self.mapper.blacklisted_targets[self._last_goal] = 12
            self._stalled_ticks = 0

        # 1. Drain multi-tick action sequences (e.g., cursor weapon swaps)
        if self.resources.pending_actions:
            return [self.resources.pending_actions.popleft()]

        # 2. Clear blocking NPC dialogue text
        if frame.qtextflag:
            return [cmd_cancel_qtext()]

        # 3. Emergency potion / mana epsilon management
        pot_cmd = self.resources.maybe_drink_potion(frame, self.config)
        if pot_cmd is not None:
            return [pot_cmd]

        # 4. Town window handler (strictly currlevel == 0)
        if frame.currlevel == 0:
            town_cmd = self.town.decide_town(frame, self.mapper, mem, self.config)
            return [town_cmd] if town_cmd is not None else []

        # 5. Stat allocation on level-up
        stat_cmd = self.knapsack.maybe_allocate_stat(frame)
        if stat_cmd is not None:
            return [stat_cmd]

        # 6. Equipment durability rotation / Warrior SkillRepair / Identify scrolls
        eq_cmd = self.resources.maybe_maintain_equipment(frame, self.config)
        if eq_cmd is not None:
            return [eq_cmd]

        id_cmd = self.resources.maybe_use_identify_scroll(frame, self.config)
        if id_cmd is not None:
            return [id_cmd]

        # 7. Combat & doorway kiting (with Black Death discipline)
        combat_cmd = self.combat.decide_combat(frame, self.mapper, mem, self.config)
        if combat_cmd is not None:
            return [combat_cmd]

        # 8. Safe shrine gamble & high-value loot pickup
        monster_positions = {(int(m.x), int(m.y)) for m in frame.monsterData if m.mode != MonsterMode.DEATH}
        for spos, (oidx, otype, stype) in list(mem.shrines.items()):
            if spos in mem.visited_shrines or spos in self.mapper.blacklisted_targets:
                continue
            if self.resources.should_use_shrine(otype, stype, frame, self.config):
                if max(abs(spos[0] - cur_pos[0]), abs(spos[1] - cur_pos[1])) <= 2:
                    mem.visited_shrines.add(spos)
                    return [cmd_operate_object(oidx)]
                path = self.mapper.astar_path(mem, cur_pos, spos, monster_positions=monster_positions)
                if path is not None and len(path) >= 2:
                    self._last_goal = spos
                    return [cmd_move(path[1][0], path[1][1])]

        loot_cmd = self.knapsack.maybe_pickup_loot(frame, self.mapper, mem, self.config)
        if loot_cmd is not None:
            if loot_cmd.WhichOneof("command") == "getItem":
                it_match = next((it for it in frame.itemData if it.ID == loot_cmd.getItem.ID), None)
                if it_match is not None:
                    self._last_goal = (int(it_match._ix), int(it_match._iy))
            elif loot_cmd.WhichOneof("command") == "move":
                self._last_goal = (int(loot_cmd.move.targetX), int(loot_cmd.move.targetY))
            return [loot_cmd]

        # 9. Controlled descent onto down-stairs (when frontier cleared or floor tick budget reached)
        frontier, door_idx = self.mapper.find_exploration_frontier(mem, cur_pos[0], cur_pos[1], monster_positions)
        should_descend = (
            mem.down_stairs is not None
            and (frontier is None or mem.ticks_on_floor >= self.config.max_ticks_per_floor)
        )
        if should_descend and mem.down_stairs is not None:
            path = self.mapper.astar_path(
                mem,
                cur_pos,
                mem.down_stairs,
                monster_positions=monster_positions,
                allow_closed_doors=True,
            )
            if path is not None and len(path) >= 2:
                nxt = path[1]
                door = mem.doors.get(nxt)
                if door is not None and door[1] == 0:
                    return [cmd_operate_object(door[0])]
                self._last_goal = mem.down_stairs
                # If stepping next to a forbidden trigger, target down_stairs directly so Move stays legal
                if any(max(abs(nxt[0] - fx), abs(nxt[1] - fy)) <= 1 for fx, fy in mem.forbidden_tiles):
                    return [cmd_move(mem.down_stairs[0], mem.down_stairs[1])]
                return [cmd_move(nxt[0], nxt[1])]

        # 10. Explore unseen frontier or open blocking door
        if frontier is not None:
            if door_idx is not None:
                if max(abs(frontier[0] - cur_pos[0]), abs(frontier[1] - cur_pos[1])) <= 2:
                    return [cmd_operate_object(door_idx)]
                path = self.mapper.astar_path(
                    mem, cur_pos, frontier, monster_positions=monster_positions, allow_closed_doors=True
                )
                if path is not None and len(path) >= 2:
                    self._last_goal = frontier
                    return [cmd_move(path[1][0], path[1][1])]
            path = self.mapper.astar_path(mem, cur_pos, frontier, monster_positions=monster_positions)
            if path is not None and len(path) >= 2:
                self._last_goal = frontier
                return [cmd_move(path[1][0], path[1][1])]

        # Fallback: move toward down stairs if known even if path had a closed door
        if mem.down_stairs is not None:
            path = self.mapper.astar_path(
                mem, cur_pos, mem.down_stairs, monster_positions=monster_positions, allow_closed_doors=True
            )
            if path is not None and len(path) >= 2:
                nxt = path[1]
                door = mem.doors.get(nxt)
                if door is not None and door[1] == 0:
                    return [cmd_operate_object(door[0])]
                return [cmd_move(nxt[0], nxt[1])]

        return []
