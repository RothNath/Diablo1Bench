"""Fog-of-War Mapper, A* Pathfinder, and Doorway Choke Detector.

Builds persistent per-floor map memory strictly from visible `FrameUpdate.dPiece`
tiles, objects, and triggers — compliant with DAIT Rule #8 (No Maphacks) and
Rule #4/#5 (strictly avoids ascending stairs, town shortcuts, and portals).
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field

from dait.constants import DOOR_OBJECT_IDS, SHRINE_OBJECT_IDS, TriggerType
from dait.proto import game_pb2

FORBIDDEN_TRIGGER_TYPES: frozenset[int] = frozenset(
    {
        TriggerType.WM_DIABPREVLVL,
        TriggerType.WM_DIABWARPLVL,
        TriggerType.WM_DIABTOWNWARP,
        TriggerType.WM_DIABTWARPUP,
        TriggerType.WM_DIABRETOWN,
    }
)


@dataclass
class FloorMemory:
    seen: set[tuple[int, int]] = field(default_factory=set)
    walkable: set[tuple[int, int]] = field(default_factory=set)
    solid: set[tuple[int, int]] = field(default_factory=set)
    stop_missile: set[tuple[int, int]] = field(default_factory=set)
    doors: dict[tuple[int, int], tuple[int, int]] = field(default_factory=dict)  # (x,y)->(index, state)
    shrines: dict[tuple[int, int], tuple[int, int, int]] = field(default_factory=dict)  # (x,y)->(index, otype, shrine_type)
    visited_shrines: set[tuple[int, int]] = field(default_factory=set)
    down_stairs: tuple[int, int] | None = None
    forbidden_tiles: set[tuple[int, int]] = field(default_factory=set)
    ticks_on_floor: int = 0


class FogOfWarMapper:
    """Maintains strictly observed tile & trigger memory across floors."""

    def __init__(self) -> None:
        self.floors: dict[tuple[int, int], FloorMemory] = {}
        self.blacklisted_targets: dict[tuple[int, int], int] = {}

    def floor(self, difficulty: int, currlevel: int) -> FloorMemory:
        key = (difficulty, currlevel)
        if key not in self.floors:
            self.floors[key] = FloorMemory()
        return self.floors[key]

    def update(self, frame: game_pb2.FrameUpdate) -> FloorMemory:
        mem = self.floor(int(frame.gnDifficulty), int(frame.currlevel))
        mem.ticks_on_floor += 1

        # Decay temporary navigation blacklists
        expired = [pos for pos, rem in self.blacklisted_targets.items() if rem <= 1]
        for pos in expired:
            self.blacklisted_targets.pop(pos, None)
        for pos in list(self.blacklisted_targets):
            self.blacklisted_targets[pos] -= 1

        for td in frame.dPiece:
            pos = (int(td.x), int(td.y))
            mem.seen.add(pos)
            if td.solid:
                mem.solid.add(pos)
                mem.walkable.discard(pos)
            else:
                mem.walkable.add(pos)
                mem.solid.discard(pos)
            if td.stopMissile:
                mem.stop_missile.add(pos)

        for obj in frame.objectData:
            pos = (int(obj.x), int(obj.y))
            if obj.type in DOOR_OBJECT_IDS:
                mem.doors[pos] = (int(obj.index), int(obj.doorState))
            elif obj.type in SHRINE_OBJECT_IDS:
                mem.shrines[pos] = (int(obj.index), int(obj.type), int(obj.shrineType))
                if not obj.selectable:
                    mem.visited_shrines.add(pos)

        for trig in frame.triggerData:
            pos = (int(trig.x), int(trig.y))
            if trig.type == TriggerType.WM_DIABNEXTLVL:
                mem.down_stairs = pos
            elif trig.type in FORBIDDEN_TRIGGER_TYPES:
                mem.forbidden_tiles.add(pos)

        if frame.currlevel > 0:
            for pt in frame.portalData:
                mem.forbidden_tiles.add((int(pt.x), int(pt.y)))

        return mem

    def is_safe_walkable(self, mem: FloorMemory, pos: tuple[int, int]) -> bool:
        if pos not in mem.walkable:
            return False
        for fx, fy in mem.forbidden_tiles:
            if max(abs(pos[0] - fx), abs(pos[1] - fy)) <= 1:
                return False
        door = mem.doors.get(pos)
        if door is not None and door[1] == 0:
            # Closed door blocks walking until opened
            return False
        return True

    def is_doorway_choke(self, mem: FloorMemory, px: int, py: int) -> bool:
        """True if standing at (px, py) benefits from a 1-tile doorway or wall choke."""
        if (px, py) not in mem.seen:
            return False
        left_solid = (px - 1, py) in mem.solid
        right_solid = (px + 1, py) in mem.solid
        up_solid = (px, py - 1) in mem.solid
        down_solid = (px, py + 1) in mem.solid
        if (left_solid and right_solid) or (up_solid and down_solid):
            return True
        return (int(left_solid) + int(right_solid) + int(up_solid) + int(down_solid)) >= 2

    def astar_path(
        self,
        mem: FloorMemory,
        start: tuple[int, int],
        goal: tuple[int, int],
        *,
        monster_positions: set[tuple[int, int]] = frozenset(),  # type: ignore[assignment]
        allow_closed_doors: bool = False,
    ) -> list[tuple[int, int]] | None:
        if start == goal:
            return [start]

        def passable(pos: tuple[int, int]) -> bool:
            if pos == goal:
                return pos in mem.walkable and pos not in mem.forbidden_tiles
            if pos in monster_positions:
                return False
            if pos in mem.forbidden_tiles:
                return False
            if pos not in mem.walkable:
                return False
            if not allow_closed_doors:
                door = mem.doors.get(pos)
                if door is not None and door[1] == 0:
                    return False
            return True

        pq: list[tuple[int, int, tuple[int, int]]] = [(max(abs(goal[0] - start[0]), abs(goal[1] - start[1])), 0, start)]
        best_g: dict[tuple[int, int], int] = {start: 0}
        parent: dict[tuple[int, int], tuple[int, int] | None] = {start: None}

        while pq:
            _, g, cur = heapq.heappop(pq)
            if cur == goal:
                path: list[tuple[int, int]] = []
                node: tuple[int, int] | None = cur
                while node is not None:
                    path.append(node)
                    node = parent[node]
                path.reverse()
                return path
            if g > best_g.get(cur, 10**9):
                continue
            cx, cy = cur
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                nxt = (cx + dx, cy + dy)
                if not passable(nxt):
                    continue
                step_cost = 1
                if nxt != goal and any(max(abs(nxt[0] - fx), abs(nxt[1] - fy)) <= 1 for fx, fy in mem.forbidden_tiles):
                    step_cost = 25
                ng = g + step_cost
                if ng < best_g.get(nxt, 10**9):
                    best_g[nxt] = ng
                    parent[nxt] = cur
                    h = max(abs(goal[0] - nxt[0]), abs(goal[1] - nxt[1]))
                    heapq.heappush(pq, (ng + h, ng, nxt))
        return None

    def find_nearest_doorway_choke(
        self,
        mem: FloorMemory,
        px: int,
        py: int,
        monster_positions: set[tuple[int, int]],
    ) -> tuple[int, int] | None:
        """Find best nearby doorway choke tile to funnel monsters and prevent surround."""
        best_score = -1e9
        best_tile: tuple[int, int] | None = None
        for pos in mem.walkable:
            cx, cy = pos
            if max(abs(cx - px), abs(cy - py)) > 10:
                continue
            if pos in monster_positions or not self.is_safe_walkable(mem, pos):
                continue
            if not self.is_doorway_choke(mem, cx, cy):
                continue
            adj_monsters = sum(1 for mx, my in monster_positions if max(abs(mx - cx), abs(my - cy)) <= 1)
            dist = max(abs(cx - px), abs(cy - py))
            path = self.astar_path(mem, (px, py), pos, monster_positions=monster_positions)
            if path is None:
                continue
            # Prefer close doorway chokes that limit adjacent monsters to <= 1
            score = 20.0 - len(path) * 1.5 - max(0, adj_monsters - 1) * 12.0 - dist * 0.2
            if score > best_score:
                best_score = score
                best_tile = pos
        return best_tile

    def find_exploration_frontier(
        self,
        mem: FloorMemory,
        px: int,
        py: int,
        monster_positions: set[tuple[int, int]],
    ) -> tuple[tuple[int, int] | None, int | None]:
        """Return `(target_tile, closed_door_object_index)` to advance floor exploration."""
        # 1. Look for closed doors adjacent to explored space
        best_door: tuple[int, tuple[int, int], int] | None = None
        for dpos, (didx, dstate) in mem.doors.items():
            if dstate == 0 and dpos not in self.blacklisted_targets:
                dist = max(abs(dpos[0] - px), abs(dpos[1] - py))
                if best_door is None or dist < best_door[0]:
                    best_door = (dist, dpos, didx)

        # 2. Look for nearest walkable frontier bordering unseen tiles
        frontier_candidates: list[tuple[int, tuple[int, int]]] = []
        for pos in mem.walkable:
            if pos == (px, py) or pos in self.blacklisted_targets or not self.is_safe_walkable(mem, pos):
                continue
            x, y = pos
            if any((x + dx, y + dy) not in mem.seen for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))):
                frontier_candidates.append((max(abs(x - px), abs(y - py)), pos))
        frontier_candidates.sort(key=lambda pair: pair[0])

        for _, cand in frontier_candidates[:12]:
            path = self.astar_path(mem, (px, py), cand, monster_positions=monster_positions)
            if path is not None:
                return cand, None

        if best_door is not None:
            return best_door[1], best_door[2]
        return None, None
