"""Fog-of-War Mapper, A* Pathfinder, and Doorway Choke Detector.

Builds persistent per-floor map memory strictly from visible `FrameUpdate.dPiece`
tiles, objects, and triggers — compliant with DAIT Rule #8 (No Maphacks) and
Rule #4/#5 (strictly avoids ascending stairs, town shortcuts, and portals).
"""

from __future__ import annotations

from collections import deque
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
    forbidden_adjacent: set[tuple[int, int]] = field(default_factory=set)
    frontier_candidates: set[tuple[int, int]] = field(default_factory=set)
    choke_cache: dict[tuple[int, int], bool] = field(default_factory=dict)
    true_doorway_cache: dict[tuple[int, int], bool] = field(default_factory=dict)
    cached_path_goal: tuple[int, int] | None = None
    cached_path: list[tuple[int, int]] = field(default_factory=list)
    last_dpiece_key: tuple[int, int, bool] | None = None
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

        lp = next((p for p in frame.playerData if p.pnum == frame.player), None)
        dpiece_key = (int(lp._px), int(lp._py), bool(frame.chrflag)) if lp is not None else None
        if dpiece_key is None or dpiece_key != mem.last_dpiece_key:
            seen = mem.seen
            walkable = mem.walkable
            solid = mem.solid
            stop_missile = mem.stop_missile
            new_seen: list[tuple[int, int]] = []
            for td in frame.dPiece:
                pos = (int(td.x), int(td.y))
                if pos in seen:
                    continue
                seen.add(pos)
                new_seen.append(pos)
                if td.solid:
                    solid.add(pos)
                    walkable.discard(pos)
                    mem.frontier_candidates.discard(pos)
                else:
                    walkable.add(pos)
                    solid.discard(pos)
                if td.stopMissile:
                    stop_missile.add(pos)
            if new_seen:
                mem.choke_cache.clear()
                mem.true_doorway_cache.clear()
                fc = mem.frontier_candidates
                for pos in new_seen:
                    if pos in walkable:
                        px0, py0 = pos
                        if (
                            (px0 + 1, py0) not in seen
                            or (px0 - 1, py0) not in seen
                            or (px0, py0 + 1) not in seen
                            or (px0, py0 - 1) not in seen
                        ):
                            fc.add(pos)
                for pos in new_seen:
                    px0, py0 = pos
                    for npos in ((px0 + 1, py0), (px0 - 1, py0), (px0, py0 + 1), (px0, py0 - 1)):
                        if npos in fc:
                            nx0, ny0 = npos
                            if (
                                (nx0 + 1, ny0) in seen
                                and (nx0 - 1, ny0) in seen
                                and (nx0, ny0 + 1) in seen
                                and (nx0, ny0 - 1) in seen
                            ):
                                fc.discard(npos)
            mem.last_dpiece_key = dpiece_key

        for obj in frame.objectData:
            pos = (int(obj.x), int(obj.y))
            if obj.type in DOOR_OBJECT_IDS:
                mem.doors[pos] = (int(obj.index), int(obj.doorState))
            elif obj.type in SHRINE_OBJECT_IDS:
                mem.shrines[pos] = (int(obj.index), int(obj.type), int(obj.shrineType))
                if not obj.selectable:
                    mem.visited_shrines.add(pos)

        def _mark_forbidden(fpos: tuple[int, int]) -> None:
            if fpos not in mem.forbidden_tiles:
                mem.forbidden_tiles.add(fpos)
                fx, fy = fpos
                for ddx in (-1, 0, 1):
                    for ddy in (-1, 0, 1):
                        mem.forbidden_adjacent.add((fx + ddx, fy + ddy))

        for trig in frame.triggerData:
            pos = (int(trig.x), int(trig.y))
            if trig.type == TriggerType.WM_DIABNEXTLVL:
                mem.down_stairs = pos
            elif trig.type in FORBIDDEN_TRIGGER_TYPES:
                _mark_forbidden(pos)

        if frame.currlevel > 0:
            for pt in frame.portalData:
                _mark_forbidden((int(pt.x), int(pt.y)))

        return mem

    def is_safe_walkable(self, mem: FloorMemory, pos: tuple[int, int]) -> bool:
        if pos not in mem.walkable or pos in mem.forbidden_adjacent:
            return False
        door = mem.doors.get(pos)
        if door is not None and door[1] == 0:
            # Closed door blocks walking until opened
            return False
        return True

    def is_true_doorway(self, mem: FloorMemory, px: int, py: int) -> bool:
        """True if standing between two opposing walls (true 1-tile funnel doorway)."""
        key = (px, py)
        cached = mem.true_doorway_cache.get(key)
        if cached is not None:
            return cached
        if key not in mem.seen:
            return False
        res = ((px - 1, py) in mem.solid and (px + 1, py) in mem.solid) or (
            (px, py - 1) in mem.solid and (px, py + 1) in mem.solid
        )
        mem.true_doorway_cache[key] = res
        return res

    def is_doorway_choke(self, mem: FloorMemory, px: int, py: int) -> bool:
        """True if standing at (px, py) benefits from a 1-tile doorway or wall choke."""
        key = (px, py)
        cached = mem.choke_cache.get(key)
        if cached is not None:
            return cached
        if key not in mem.seen:
            return False
        left_solid = (px - 1, py) in mem.solid
        right_solid = (px + 1, py) in mem.solid
        up_solid = (px, py - 1) in mem.solid
        down_solid = (px, py + 1) in mem.solid
        res = (left_solid and right_solid) or (up_solid and down_solid) or (
            int(left_solid) + int(right_solid) + int(up_solid) + int(down_solid) >= 2
        )
        mem.choke_cache[key] = res
        return res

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

        walkable = mem.walkable
        forbidden = mem.forbidden_tiles
        if (
            max(abs(goal[0] - start[0]), abs(goal[1] - start[1])) == 1
            and goal in walkable
            and goal not in forbidden
        ):
            return [start, goal]

        forbidden_adj = mem.forbidden_adjacent
        doors = mem.doors

        def passable(pos: tuple[int, int]) -> bool:
            if pos == goal:
                return pos in walkable and pos not in forbidden
            if pos in monster_positions or pos in forbidden or pos not in walkable:
                return False
            if not allow_closed_doors:
                door = doors.get(pos)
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
                step_cost = 25 if (nxt != goal and nxt in forbidden_adj) else 1
                ng = g + step_cost
                if ng < best_g.get(nxt, 10**9):
                    best_g[nxt] = ng
                    parent[nxt] = cur
                    h = max(abs(goal[0] - nxt[0]), abs(goal[1] - nxt[1]))
                    heapq.heappush(pq, (ng + h, ng, nxt))
        return None

    def next_step_cached(
        self,
        mem: FloorMemory,
        start: tuple[int, int],
        goal: tuple[int, int],
        *,
        monster_positions: set[tuple[int, int]] = frozenset(),  # type: ignore[assignment]
        allow_closed_doors: bool = False,
    ) -> tuple[int, int] | None:
        if start == goal:
            return None
        if (
            max(abs(goal[0] - start[0]), abs(goal[1] - start[1])) == 1
            and goal in mem.walkable
            and goal not in mem.forbidden_tiles
        ):
            mem.cached_path_goal = goal
            mem.cached_path = []
            return goal

        if mem.cached_path_goal == goal and mem.cached_path:
            if mem.cached_path[0] == start:
                mem.cached_path.pop(0)
            if mem.cached_path:
                nxt = mem.cached_path[0]
                if (
                    max(abs(nxt[0] - start[0]), abs(nxt[1] - start[1])) == 1
                    and nxt in mem.walkable
                    and nxt not in mem.forbidden_tiles
                    and (nxt == goal or (nxt not in monster_positions and nxt not in mem.forbidden_adjacent))
                ):
                    door = mem.doors.get(nxt)
                    if allow_closed_doors or door is None or door[1] != 0:
                        return nxt

        path = self.astar_path(
            mem,
            start,
            goal,
            monster_positions=monster_positions,
            allow_closed_doors=allow_closed_doors,
        )
        if path is not None and len(path) >= 2:
            mem.cached_path_goal = goal
            mem.cached_path = path[1:]
            return path[1]
        mem.cached_path_goal = None
        mem.cached_path = []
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
            min_enemy_dist = min((max(abs(mx - cx), abs(my - cy)) for mx, my in monster_positions), default=5)
            dist = max(abs(cx - px), abs(cy - py))
            path = self.astar_path(mem, (px, py), pos, monster_positions=monster_positions)
            if path is None:
                continue
            doorway_bonus = 10.0 if self.is_true_doorway(mem, cx, cy) else 0.0
            # Strongly prefer true opposite-wall doorways close to player and away from multi-enemy flanks
            score = (
                20.0
                + doorway_bonus
                + min(4, min_enemy_dist) * 0.8
                - len(path) * 1.4
                - max(0, adj_monsters - 1) * 14.0
                - dist * 0.15
            )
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

        # 2. BFS wave from (px, py) picking highest information-gain frontier candidate in closest wave
        start = (px, py)
        walkable = mem.walkable
        frontier_candidates = mem.frontier_candidates
        if frontier_candidates and start in walkable:
            seen = mem.seen
            doors = mem.doors
            forbidden = mem.forbidden_tiles
            forbidden_adj = mem.forbidden_adjacent
            blacklisted = self.blacklisted_targets
            q: deque[tuple[tuple[int, int], int]] = deque([(start, 0)])
            visited: set[tuple[int, int]] = {start}
            found_dist: int | None = None
            best_tile: tuple[int, int] | None = None
            best_gain = -1
            while q:
                cur, dist = q.popleft()
                if found_dist is not None and dist > found_dist:
                    break
                if cur != start and cur in frontier_candidates and cur not in blacklisted and cur not in forbidden_adj:
                    door = doors.get(cur)
                    if door is None or door[1] != 0:
                        cx, cy = cur
                        gain = sum(
                            1
                            for ox, oy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1))
                            if (cx + ox, cy + oy) not in seen
                        )
                        found_dist = dist
                        if gain > best_gain:
                            best_gain = gain
                            best_tile = cur
                if found_dist is not None:
                    continue
                cx, cy = cur
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                    nxt = (cx + dx, cy + dy)
                    if nxt in visited or nxt in monster_positions or nxt in forbidden or nxt not in walkable:
                        continue
                    door = doors.get(nxt)
                    if door is not None and door[1] == 0:
                        continue
                    visited.add(nxt)
                    q.append((nxt, dist + 1))
            if best_tile is not None:
                return best_tile, None

        if best_door is not None:
            return best_door[1], best_door[2]
        return None, None
