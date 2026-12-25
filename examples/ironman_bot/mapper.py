"""Fog-of-War Mapper, A* Pathfinder, and Doorway Choke Detector.

Builds persistent per-floor map memory strictly from visible `FrameUpdate.dPiece`
tiles, objects, and triggers — compliant with DAIT Rule #8 (No Maphacks) and
Rule #4/#5 (strictly avoids ascending stairs, town shortcuts, and portals).
"""

from __future__ import annotations

from collections import deque
import heapq
from dataclasses import dataclass, field

from dait.constants import (
    BOOK_OBJECT_IDS,
    DOOR_OBJECT_IDS,
    FOUNTAIN_OBJECT_IDS,
    LEVER_OBJECT_IDS,
    LOOT_CONTAINER_OBJECT_IDS,
    ObjectId,
    SHRINE_OBJECT_IDS,
    TRAPPABLE_CONTAINER_OBJECT_IDS,
    TriggerType,
)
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
    solid_objects: set[tuple[int, int]] = field(default_factory=set)
    shrines: dict[tuple[int, int], tuple[int, int, int]] = field(default_factory=dict)  # (x,y)->(index, otype, shrine_type)
    visited_shrines: set[tuple[int, int]] = field(default_factory=set)
    fountains: dict[tuple[int, int], tuple[int, int]] = field(default_factory=dict)  # (x,y)->(index, otype)
    visited_fountains: set[tuple[int, int]] = field(default_factory=set)
    containers: dict[tuple[int, int], tuple[int, int]] = field(default_factory=dict)  # (x,y)->(index, otype)
    opened_containers: set[tuple[int, int]] = field(default_factory=set)
    levers: dict[tuple[int, int], tuple[int, int]] = field(default_factory=dict)  # (x,y)->(index, otype)
    pulled_levers: set[tuple[int, int]] = field(default_factory=set)
    down_stairs: tuple[int, int] | None = None
    up_stairs: tuple[int, int] | None = None
    forbidden_tiles: set[tuple[int, int]] = field(default_factory=set)
    forbidden_adjacent: set[tuple[int, int]] = field(default_factory=set)
    frontier_candidates: set[tuple[int, int]] = field(default_factory=set)
    choke_cache: dict[tuple[int, int], bool] = field(default_factory=dict)
    true_doorway_cache: dict[tuple[int, int], bool] = field(default_factory=dict)
    open8_cache: dict[tuple[int, int], int] = field(default_factory=dict)
    cached_path_goal: tuple[int, int] | None = None
    cached_path: list[tuple[int, int]] = field(default_factory=list)
    last_dpiece_key: tuple[int, int, bool] | None = None
    ticks_on_floor: int = 0
    visited_tiles: set[tuple[int, int]] = field(default_factory=set)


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

        def _mark_forbidden(fpos: tuple[int, int]) -> None:
            if fpos not in mem.forbidden_tiles:
                mem.forbidden_tiles.add(fpos)
                mem.frontier_candidates.discard(fpos)
                fx, fy = fpos
                for ddx in (-1, 0, 1):
                    for ddy in (-1, 0, 1):
                        adj = (fx + ddx, fy + ddy)
                        mem.forbidden_adjacent.add(adj)
                        mem.frontier_candidates.discard(adj)

        for trig in frame.triggerData:
            pos = (int(trig.x), int(trig.y))
            if trig.type == TriggerType.WM_DIABNEXTLVL:
                mem.down_stairs = pos
                mem.solid_objects.discard(pos)
            elif trig.type in FORBIDDEN_TRIGGER_TYPES:
                _mark_forbidden(pos)

        if frame.currlevel > 0:
            for pt in frame.portalData:
                _mark_forbidden((int(pt.x), int(pt.y)))

        lp = next((p for p in frame.playerData if p.pnum == frame.player), None)
        if lp is not None:
            lpos = (int(lp._px), int(lp._py))
            mem.visited_tiles.add(lpos)
            if frame.currlevel > 0 and mem.up_stairs is None:
                mem.up_stairs = lpos
        door_sig = tuple(
            (int(o.x), int(o.y), int(o.doorState), bool(o.selectable))
            for o in frame.objectData
            if o.type in DOOR_OBJECT_IDS or o.type in LEVER_OBJECT_IDS
        )
        dpiece_key = (
            (int(lp._px), int(lp._py), bool(frame.chrflag) ^ bool(frame.invflag), door_sig)
            if lp is not None
            else None
        )
        if dpiece_key is None or dpiece_key != mem.last_dpiece_key:
            seen = mem.seen
            walkable = mem.walkable
            solid = mem.solid
            stop_missile = mem.stop_missile
            changed_tiles: list[tuple[int, int]] = []
            solid_flipped = False
            for td in frame.dPiece:
                pos = (int(td.x), int(td.y))
                if pos in seen:
                    if td.solid and pos not in solid:
                        solid.add(pos)
                        walkable.discard(pos)
                        mem.frontier_candidates.discard(pos)
                        changed_tiles.append(pos)
                        solid_flipped = True
                    elif (not td.solid) and pos not in walkable:
                        walkable.add(pos)
                        solid.discard(pos)
                        changed_tiles.append(pos)
                        solid_flipped = True
                else:
                    seen.add(pos)
                    changed_tiles.append(pos)
                    if td.solid:
                        solid.add(pos)
                        walkable.discard(pos)
                        mem.frontier_candidates.discard(pos)
                    else:
                        walkable.add(pos)
                        solid.discard(pos)
                if td.stopMissile:
                    stop_missile.add(pos)
                else:
                    stop_missile.discard(pos)

            if changed_tiles:
                mem.choke_cache.clear()
                mem.true_doorway_cache.clear()
                mem.open8_cache.clear()
                if solid_flipped:
                    mem.cached_path_goal = None
                    mem.cached_path = []
                fc = mem.frontier_candidates
                for pos in changed_tiles:
                    if (
                        pos in walkable
                        and pos not in mem.forbidden_adjacent
                        and pos not in mem.solid_objects
                    ):
                        px0, py0 = pos
                        if (
                            (px0 + 1, py0) not in seen
                            or (px0 - 1, py0) not in seen
                            or (px0, py0 + 1) not in seen
                            or (px0, py0 - 1) not in seen
                        ):
                            fc.add(pos)
                for pos in changed_tiles:
                    px0, py0 = pos
                    for npos in ((px0 + 1, py0), (px0 - 1, py0), (px0, py0 + 1), (px0, py0 - 1)):
                        if npos in fc:
                            nx0, ny0 = npos
                            if (
                                npos not in walkable
                                or npos in mem.forbidden_adjacent
                                or npos in mem.solid_objects
                                or (
                                    (nx0 + 1, ny0) in seen
                                    and (nx0 - 1, ny0) in seen
                                    and (nx0, ny0 + 1) in seen
                                    and (nx0, ny0 - 1) in seen
                                )
                            ):
                                fc.discard(npos)
            mem.last_dpiece_key = dpiece_key

        for obj in frame.objectData:
            pos = (int(obj.x), int(obj.y))
            if obj.type in DOOR_OBJECT_IDS:
                mem.doors[pos] = (int(obj.index), int(obj.doorState))
                mem.solid_objects.discard(pos)
            else:
                if obj.type in SHRINE_OBJECT_IDS:
                    mem.shrines[pos] = (int(obj.index), int(obj.type), int(obj.shrineType))
                    if not obj.selectable:
                        mem.visited_shrines.add(pos)
                elif obj.type in FOUNTAIN_OBJECT_IDS:
                    if obj.selectable and pos not in mem.visited_fountains:
                        mem.fountains[pos] = (int(obj.index), int(obj.type))
                    else:
                        mem.visited_fountains.add(pos)
                        mem.fountains.pop(pos, None)
                elif obj.type in LEVER_OBJECT_IDS or (
                    int(frame.currlevel) == 16
                    and obj.type not in SHRINE_OBJECT_IDS
                    and obj.type not in LOOT_CONTAINER_OBJECT_IDS
                    and obj.type not in BOOK_OBJECT_IDS
                    and obj.selectable
                ):
                    if obj.selectable and pos not in mem.pulled_levers:
                        mem.levers[pos] = (int(obj.index), int(obj.type))
                    else:
                        mem.pulled_levers.add(pos)
                        mem.levers.pop(pos, None)
                elif obj.type in LOOT_CONTAINER_OBJECT_IDS or obj.type in BOOK_OBJECT_IDS or obj.type in TRAPPABLE_CONTAINER_OBJECT_IDS:
                    if obj.selectable and pos not in mem.opened_containers:
                        mem.containers[pos] = (int(obj.index), int(obj.type))
                    else:
                        mem.opened_containers.add(pos)
                        mem.containers.pop(pos, None)
                if obj.solid and pos != mem.down_stairs:
                    mem.solid_objects.add(pos)
                    mem.frontier_candidates.discard(pos)
                else:
                    mem.solid_objects.discard(pos)

        return mem

    def has_missile_los(
        self,
        mem: FloorMemory,
        start: tuple[int, int],
        goal: tuple[int, int],
    ) -> bool:
        """True if projectiles can travel from `start` to `goal` (allows grated walls where stopMissile is False)."""
        x0, y0 = start
        x1, y1 = goal
        dx = abs(x1 - x0)
        dy = abs(y1 - y0)
        sx = 1 if x0 < x1 else -1
        sy = 1 if y0 < y1 else -1
        err = dx - dy
        cx, cy = x0, y0
        while (cx, cy) != (x1, y1):
            if (cx, cy) != start and (cx, cy) != goal:
                if (cx, cy) in mem.stop_missile:
                    return False
                door = mem.doors.get((cx, cy))
                if door is not None and door[1] == 0:
                    return False
            e2 = 2 * err
            if e2 > -dy:
                err -= dy
                cx += sx
            if e2 < dx:
                err += dx
                cy += sy
        return True

    def is_near_fog(self, mem: FloorMemory, pos: tuple[int, int], radius: int = 2) -> bool:
        """True if any tile within `radius` of `pos` has not yet been seen."""
        px0, py0 = pos
        seen = mem.seen
        for dx in range(-radius, radius + 1):
            for dy in range(-radius, radius + 1):
                if (px0 + dx, py0 + dy) not in seen:
                    return True
        return False

    def is_safe_walkable(self, mem: FloorMemory, pos: tuple[int, int]) -> bool:
        if pos not in mem.walkable or pos in mem.forbidden_adjacent or pos in mem.solid_objects:
            return False
        door = mem.doors.get(pos)
        if door is not None and door[1] == 0:
            # Closed door prevents walking until opened (doorState 1=OPEN, 2=BLOCKED are open)
            return False
        return True

    def is_diag_clear(
        self,
        mem: FloorMemory,
        cx: int,
        cy: int,
        dx: int,
        dy: int,
        monster_positions: set[tuple[int, int]] = frozenset(),  # type: ignore[assignment]
    ) -> bool:
        """True if moving from `(cx, cy)` by `(dx, dy)` does not clip solid walls or wall+monster corners."""
        if dx == 0 or dy == 0:
            return True
        c1 = (cx + dx, cy)
        c2 = (cx, cy + dy)
        c1_solid = (
            c1 not in mem.walkable
            or c1 in mem.solid_objects
            or (c1 in mem.doors and mem.doors[c1][1] == 0)
        )
        c2_solid = (
            c2 not in mem.walkable
            or c2 in mem.solid_objects
            or (c2 in mem.doors and mem.doors[c2][1] == 0)
        )
        if c1_solid or c2_solid:
            return False
        if monster_positions and (c1 in monster_positions and c2 in monster_positions):
            return False
        return True

    def open_neighbor_count(self, mem: FloorMemory, px: int, py: int) -> int:
        """Count non-solid neighbors in the 8 surrounding tiles (lower = tighter funnel)."""
        key = (px, py)
        cached = mem.open8_cache.get(key)
        if cached is not None:
            return cached
        solid = mem.solid
        solid_objs = mem.solid_objects
        res = sum(
            1
            for ox, oy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1))
            if (px + ox, py + oy) not in solid and (px + ox, py + oy) not in solid_objs
        )
        mem.open8_cache[key] = res
        return res

    def is_true_doorway(self, mem: FloorMemory, px: int, py: int) -> bool:
        """True if standing in an actual 1-tile doorway funnel (<= 3 open 8-neighbors)."""
        key = (px, py)
        cached = mem.true_doorway_cache.get(key)
        if cached is not None:
            return cached
        if key not in mem.seen:
            return False
        opposite_walls = ((px - 1, py) in mem.solid and (px + 1, py) in mem.solid) or (
            (px, py - 1) in mem.solid and (px, py + 1) in mem.solid
        )
        res = opposite_walls and self.open_neighbor_count(mem, px, py) <= 3
        mem.true_doorway_cache[key] = res
        return res

    def is_doorway_choke(self, mem: FloorMemory, px: int, py: int) -> bool:
        """True if standing at (px, py) provides genuine corner/doorway surround protection."""
        key = (px, py)
        cached = mem.choke_cache.get(key)
        if cached is not None:
            return cached
        if key not in mem.seen:
            return False
        if self.open_neighbor_count(mem, px, py) > 4:
            mem.choke_cache[key] = False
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

    def is_behind_doorway_funnel(
        self,
        mem: FloorMemory,
        px: int,
        py: int,
        monster_positions: set[tuple[int, int]],
    ) -> bool:
        """True if standing 1 tile behind a 1-tile-thick doorway gap facing nearby monsters.

        A room tile adjacent to a doorway has open8 up to 6, so is_doorway_choke rejects it,
        yet all monsters on the far side of the wall can only engage 1-at-a-time through the gap.
        """
        if not monster_positions or (px, py) not in mem.seen:
            return False
        nearby = [
            (mx, my)
            for mx, my in monster_positions
            if max(abs(mx - px), abs(my - py)) <= 7
        ]
        if not nearby:
            return False
        solid = mem.solid
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            gx, gy = px + dx, py + dy
            if (gx, gy) not in mem.walkable:
                continue
            door_info = mem.doors.get((gx, gy))
            if door_info is not None and door_info[1] == 0:
                continue
            if dx != 0:
                if not ((gx, gy - 1) in solid and (gx, gy + 1) in solid):
                    continue
            else:
                if not ((gx - 1, gy) in solid and (gx + 1, gy) in solid):
                    continue
            if all((mx - px) * dx + (my - py) * dy >= 1 for mx, my in nearby):
                return True
        return False

    def bounded_bfs_distances(
        self,
        mem: FloorMemory,
        start: tuple[int, int],
        *,
        max_dist: int = 10,
        monster_positions: set[tuple[int, int]] = frozenset(),  # type: ignore[assignment]
        record_monster_hits: bool = False,
    ) -> dict[tuple[int, int], int]:
        """Single-pass bounded BFS ('Dijkstra map') returning exact shortest-path steps from `start`.

        Replaces repeated per-monster / per-container A* calls with one O(area) deque sweep.
        """
        walkable = mem.walkable
        forbidden = mem.forbidden_tiles
        solid_objects = mem.solid_objects
        closed_doors = {pos for pos, d in mem.doors.items() if d[1] == 0}
        dists: dict[tuple[int, int], int] = {start: 0}
        q: deque[tuple[int, int, int]] = deque([(start[0], start[1], 0)])
        popleft = q.popleft
        append = q.append
        offsets = ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1))
        while q:
            cx, cy, d = popleft()
            if d >= max_dist:
                continue
            nd = d + 1
            for dx, dy in offsets:
                nx = cx + dx
                ny = cy + dy
                nxt = (nx, ny)
                if nxt in dists:
                    continue
                if nxt in forbidden or nxt in solid_objects or nxt in closed_doors or nxt not in walkable:
                    continue
                if dx != 0 and dy != 0:
                    c1 = (cx + dx, cy)
                    c2 = (cx, cy + dy)
                    if (
                        (c1 not in walkable or c1 in solid_objects or c1 in closed_doors)
                        and (c2 not in walkable or c2 in solid_objects or c2 in closed_doors)
                    ):
                        continue
                if nxt in monster_positions:
                    if record_monster_hits:
                        dists[nxt] = nd
                    continue
                dists[nxt] = nd
                append((nx, ny, nd))
        return dists

    def astar_path(
        self,
        mem: FloorMemory,
        start: tuple[int, int],
        goal: tuple[int, int],
        *,
        monster_positions: set[tuple[int, int]] = frozenset(),  # type: ignore[assignment]
        allow_closed_doors: bool = False,
        max_expansions: int = 2400,
        wide_corners: bool = False,
    ) -> list[tuple[int, int]] | None:
        if start == goal:
            return [start]

        walkable = mem.walkable
        solid = mem.solid
        forbidden = mem.forbidden_tiles
        forbidden_adj = mem.forbidden_adjacent
        solid_objects = mem.solid_objects
        doors = mem.doors
        closed_doors = frozenset() if allow_closed_doors else {pos for pos, d in doors.items() if d[1] == 0}

        if goal in forbidden:
            return None
        if goal not in walkable:
            gdoor = doors.get(goal)
            if not (allow_closed_doors and gdoor is not None and gdoor[1] == 0):
                return None

        gx, gy = goal
        sx, sy = start
        dx0 = gx - sx
        if dx0 < 0:
            dx0 = -dx0
        dy0 = gy - sy
        if dy0 < 0:
            dy0 = -dy0
        h0 = dx0 if dx0 >= dy0 else dy0
        if h0 == 1:
            return [start, goal]

        heappush = heapq.heappush
        heappop = heapq.heappop
        pq: list[tuple[int, int, tuple[int, int]]] = [(h0, 0, start)]
        best_g: dict[tuple[int, int], int] = {start: 0}
        parent: dict[tuple[int, int], tuple[int, int] | None] = {start: None}
        offsets = ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1))
        expansions = 0

        while pq:
            _, g, cur = heappop(pq)
            if cur == goal:
                path: list[tuple[int, int]] = []
                node: tuple[int, int] | None = cur
                while node is not None:
                    path.append(node)
                    node = parent[node]
                path.reverse()
                return path
            if g > best_g[cur]:
                continue
            expansions += 1
            if expansions > max_expansions:
                return None
            cx, cy = cur
            for dx, dy in offsets:
                nx = cx + dx
                ny = cy + dy
                nxt = (nx, ny)
                if nxt != goal:
                    if (
                        nxt in monster_positions
                        or nxt in forbidden
                        or nxt in solid_objects
                        or (closed_doors and nxt in closed_doors)
                        or (nxt not in walkable and not (allow_closed_doors and nxt in doors and doors[nxt][1] == 0))
                    ):
                        continue
                if dx != 0 and dy != 0:
                    c1 = (cx + dx, cy)
                    c2 = (cx, cy + dy)
                    if (
                        (c1 not in walkable or c1 in solid_objects or (closed_doors and c1 in closed_doors))
                        and (c2 not in walkable or c2 in solid_objects or (closed_doors and c2 in closed_doors))
                    ):
                        continue
                step_cost = 25 if (nxt != goal and nxt in forbidden_adj) else 1
                if wide_corners and nxt != goal and step_cost == 1:
                    if (
                        (nx + 1, ny) in solid
                        or (nx - 1, ny) in solid
                        or (nx, ny + 1) in solid
                        or (nx, ny - 1) in solid
                    ):
                        open8 = self.open_neighbor_count(mem, nx, ny)
                        if open8 >= 4:
                            if self.is_near_fog(mem, nxt, radius=2):
                                step_cost = 4
                            elif open8 >= 5:
                                step_cost = 2
                ng = g + step_cost
                prev_g = best_g.get(nxt)
                if prev_g is None or ng < prev_g:
                    best_g[nxt] = ng
                    parent[nxt] = cur
                    hdx = gx - nx
                    if hdx < 0:
                        hdx = -hdx
                    hdy = gy - ny
                    if hdy < 0:
                        hdy = -hdy
                    h = hdx if hdx >= hdy else hdy
                    heappush(pq, (ng + h, ng, nxt))
        return None

    def astar_path_cached(
        self,
        mem: FloorMemory,
        start: tuple[int, int],
        goal: tuple[int, int],
        *,
        monster_positions: set[tuple[int, int]] = frozenset(),  # type: ignore[assignment]
        allow_closed_doors: bool = False,
        wide_corners: bool = False,
    ) -> list[tuple[int, int]] | None:
        if start == goal:
            return [start]

        if mem.cached_path_goal == goal and mem.cached_path and start in mem.cached_path:
            idx = mem.cached_path.index(start)
            subpath = mem.cached_path[idx:]
            if len(subpath) >= 2:
                ok = True
                for s_idx, step in enumerate(subpath[1:], start=1):
                    if step in mem.forbidden_tiles:
                        ok = False
                        break
                    if s_idx == 1 and max(abs(step[0] - start[0]), abs(step[1] - start[1])) != 1:
                        ok = False
                        break
                    if step != goal and (step in monster_positions or step in mem.solid_objects):
                        ok = False
                        break
                    door = mem.doors.get(step)
                    if door is not None:
                        if door[1] == 0:
                            if not allow_closed_doors:
                                ok = False
                                break
                        elif step not in mem.walkable:
                            ok = False
                            break
                    elif step not in mem.walkable:
                        ok = False
                        break
                if ok:
                    mem.cached_path = subpath
                    return subpath

        path = self.astar_path(
            mem,
            start,
            goal,
            monster_positions=monster_positions,
            allow_closed_doors=allow_closed_doors,
            wide_corners=wide_corners,
        )
        if path is not None and len(path) >= 2:
            mem.cached_path_goal = goal
            mem.cached_path = list(path)
            return path
        mem.cached_path_goal = None
        mem.cached_path = []
        return None

    def pick_move_target(
        self,
        mem: FloorMemory,
        path: list[tuple[int, int]] | None,
        *,
        max_stride: int = 1,
        monster_positions: set[tuple[int, int]] = frozenset(),  # type: ignore[assignment]
    ) -> tuple[int, int] | None:
        """Select safe move waypoint up to `max_stride` steps ahead, escaping forbidden_adjacent."""
        if path is None or len(path) < 2:
            return None
        first = path[1]
        first_door = mem.doors.get(first)
        if first_door is not None and first_door[1] == 0:
            return first

        stride = max(1, int(max_stride))
        chosen: tuple[int, int] | None = None
        max_idx = min(len(path) - 1, stride)
        for idx in range(1, max_idx + 1):
            step = path[idx]
            door = mem.doors.get(step)
            if door is not None and door[1] == 0:
                break
            if step in monster_positions or step in mem.forbidden_tiles:
                break
            if step in mem.forbidden_adjacent and step != mem.down_stairs:
                continue
            if idx == len(path) - 1 and step in mem.solid_objects and chosen is not None:
                break
            chosen = step

        if chosen is not None:
            return chosen

        # If immediate steps are inside forbidden_adjacent (e.g., spawned next to up-stairs),
        # advance along the remainder of `path` to the first safe step outside forbidden_adjacent.
        for idx in range(max_idx + 1, len(path)):
            step = path[idx]
            door = mem.doors.get(step)
            if door is not None and door[1] == 0:
                break
            if step in monster_positions or step in mem.forbidden_tiles:
                break
            if step not in mem.forbidden_adjacent or step == mem.down_stairs:
                if idx == len(path) - 1 and step in mem.solid_objects and idx > 1:
                    prev = path[idx - 1]
                    if prev not in mem.forbidden_adjacent:
                        return prev
                return step

        return None

    def next_step_cached(
        self,
        mem: FloorMemory,
        start: tuple[int, int],
        goal: tuple[int, int],
        *,
        monster_positions: set[tuple[int, int]] = frozenset(),  # type: ignore[assignment]
        allow_closed_doors: bool = False,
        max_stride: int = 1,
        wide_corners: bool = False,
    ) -> tuple[int, int] | None:
        if start == goal:
            return None
        path = self.astar_path_cached(
            mem,
            start,
            goal,
            monster_positions=monster_positions,
            allow_closed_doors=allow_closed_doors,
            wide_corners=wide_corners,
        )
        return self.pick_move_target(
            mem,
            path,
            max_stride=max_stride,
            monster_positions=monster_positions,
        )

    def find_nearest_doorway_choke(
        self,
        mem: FloorMemory,
        px: int,
        py: int,
        monster_positions: set[tuple[int, int]],
        *,
        allow_behind_funnel: bool = False,
    ) -> tuple[int, int] | None:
        """Find nearby genuine doorway/corner choke tile strictly safer than current exposure."""
        cur_open8 = self.open_neighbor_count(mem, px, py)
        cur_adj = sum(1 for mx, my in monster_positions if max(abs(mx - px), abs(my - py)) <= 1)
        if monster_positions:
            cx_e = sum(mx for mx, _ in monster_positions) / float(len(monster_positions))
            cy_e = sum(my for _, my in monster_positions) / float(len(monster_positions))
        else:
            cx_e, cy_e = float(px), float(py)
        cur_centroid_dist = max(abs(px - cx_e), abs(py - cy_e))

        if mem.up_stairs is not None:
            ux, uy = mem.up_stairs
            cur_up_dist = max(abs(px - ux), abs(py - uy))
        else:
            ux, uy = 0, 0
            cur_up_dist = 0

        best_score = -1e9
        best_tile: tuple[int, int] | None = None
        for pos in mem.walkable:
            cx, cy = pos
            if max(abs(cx - px), abs(cy - py)) > 12:
                continue
            if pos in monster_positions or not self.is_safe_walkable(mem, pos):
                continue
            is_behind_funnel = allow_behind_funnel and self.is_behind_doorway_funnel(
                mem, cx, cy, monster_positions
            )
            if not self.is_doorway_choke(mem, cx, cy) and not is_behind_funnel:
                continue
            cand_open8 = self.open_neighbor_count(mem, cx, cy)
            eff_open8 = 2 if is_behind_funnel else cand_open8
            if len(monster_positions) >= 2 and not is_behind_funnel and cand_open8 > 4:
                continue
            adj_monsters = sum(1 for mx, my in monster_positions if max(abs(mx - cx), abs(my - cy)) <= 1)
            if eff_open8 >= cur_open8 and adj_monsters >= cur_adj:
                continue
            min_enemy_dist = min((max(abs(mx - cx), abs(my - cy)) for mx, my in monster_positions), default=5)
            dist = max(abs(cx - px), abs(cy - py))
            path = self.astar_path(mem, (px, py), pos, monster_positions=monster_positions)
            if path is None or len(path) < 2 or len(path) > 12:
                continue
            unvisited_closed_alcove = (
                pos not in mem.visited_tiles
                and len(path) >= 4
                and any(
                    mem.doors.get((cx + ox, cy + oy), (0, 1))[1] == 0
                    for ox, oy in ((1, 0), (-1, 0), (0, 1), (0, -1))
                )
            )
            if cur_adj >= 1 and unvisited_closed_alcove:
                continue
            step1 = path[1]
            step1_adj = sum(
                1 for mx, my in monster_positions if max(abs(mx - step1[0]), abs(my - step1[1])) <= 1
            )
            if step1_adj > max(1, cur_adj):
                continue
            doorway_bonus = (
                28.0
                if is_behind_funnel
                else (30.0 if cand_open8 <= 2 else (18.0 if self.is_true_doorway(mem, cx, cy) else 0.0))
            )
            near_fog_cand = self.is_near_fog(mem, pos, radius=2)
            visited_bonus = (
                18.0
                if pos in mem.visited_tiles
                else (-28.0 if near_fog_cand else -14.0)
            )
            stairs_bonus = 0.0
            if mem.up_stairs is not None:
                cand_up_dist = max(abs(cx - ux), abs(cy - uy))
                stairs_bonus = max(-8.0, min(14.0, (cur_up_dist - cand_up_dist) * 2.5))
            away_bonus = min(
                4.0,
                (max(abs(cx - cx_e), abs(cy - cy_e)) - cur_centroid_dist) * 1.5,
            )
            score = (
                25.0
                + doorway_bonus
                + visited_bonus
                + stairs_bonus
                + away_bonus
                - (20.0 if unvisited_closed_alcove else 0.0)
                - eff_open8 * 6.0
                + min(4, min_enemy_dist) * 1.0
                - len(path) * 1.5
                - max(0, adj_monsters - 1) * 16.0
                - dist * 0.15
            )
            if score > best_score:
                best_score = score
                best_tile = pos
        return best_tile

    def find_nearest_container(
        self,
        mem: FloorMemory,
        px: int,
        py: int,
        monster_positions: set[tuple[int, int]],
        *,
        max_dist: int = 8,
        include_trapped: bool = False,
    ) -> tuple[tuple[int, int], int] | None:
        """Find nearest reachable safe loot container (chests/racks/sarcophagi/barrels/books)."""
        if not mem.containers:
            return None
        trapped_only = {
            ObjectId.OBJ_TCHEST1,
            ObjectId.OBJ_TCHEST2,
            ObjectId.OBJ_TCHEST3,
            ObjectId.OBJ_BARRELEX,
        }
        high_prio = {
            ObjectId.OBJ_CHEST1,
            ObjectId.OBJ_CHEST2,
            ObjectId.OBJ_CHEST3,
            ObjectId.OBJ_TCHEST1,
            ObjectId.OBJ_TCHEST2,
            ObjectId.OBJ_TCHEST3,
            ObjectId.OBJ_ARMORSTAND,
            ObjectId.OBJ_WEAPONRACK,
            ObjectId.OBJ_WEAPRACK,
            ObjectId.OBJ_BOOK2L,
            ObjectId.OBJ_BOOK2R,
            ObjectId.OBJ_BOOKSHELF,
            ObjectId.OBJ_SKELBOOK,
            ObjectId.OBJ_BOOKCASEL,
            ObjectId.OBJ_BOOKCASER,
            ObjectId.OBJ_BOOKSTAND,
            ObjectId.OBJ_BOOKCANDLE,
            ObjectId.OBJ_STORYBOOK,
            ObjectId.OBJ_STEELTOME,
            ObjectId.OBJ_BOOKSHELFR,
            ObjectId.OBJ_L5BOOKS,
        }
        candidates: list[tuple[int, int, tuple[int, int], int]] = []
        for pos, (oidx, otype) in mem.containers.items():
            if not include_trapped and otype in trapped_only:
                continue
            if pos in mem.opened_containers or pos in self.blacklisted_targets or pos in mem.forbidden_adjacent:
                continue
            dist = max(abs(pos[0] - px), abs(pos[1] - py))
            if dist > max_dist:
                continue
            prio = 0 if otype in high_prio else (1 if otype == ObjectId.OBJ_SARC else 2)
            candidates.append((prio, dist, pos, oidx))
        candidates.sort()
        if not candidates:
            return None
        bfs_dists: dict[tuple[int, int], int] | None = None
        for _, dist, pos, oidx in candidates:
            if dist <= 2:
                return pos, oidx
            # Route to a safe walkable tile adjacent to the container using a single bounded BFS
            if bfs_dists is None:
                bfs_dists = self.bounded_bfs_distances(
                    mem, (px, py), max_dist=max_dist + 4, monster_positions=monster_positions
                )
            cx, cy = pos
            for ox, oy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                adj = (cx + ox, cy + oy)
                if adj in bfs_dists and adj not in mem.forbidden_adjacent:
                    return pos, oidx
        return None

    def find_exploration_frontier(
        self,
        mem: FloorMemory,
        px: int,
        py: int,
        monster_positions: set[tuple[int, int]],
    ) -> tuple[tuple[int, int] | None, int | None]:
        """Return `(target_tile, closed_door_object_index)` to advance floor exploration."""
        # 1. BFS wave from (px, py) picking highest information-gain frontier candidate in closest wave
        start = (px, py)
        walkable = mem.walkable
        frontier_candidates = mem.frontier_candidates
        if frontier_candidates and start in walkable:
            seen = mem.seen
            doors = mem.doors
            forbidden = mem.forbidden_tiles
            forbidden_adj = mem.forbidden_adjacent
            solid_objects = mem.solid_objects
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
                if (
                    cur != start
                    and cur in frontier_candidates
                    and cur not in blacklisted
                    and cur not in forbidden_adj
                    and cur not in solid_objects
                ):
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
                    if (
                        nxt in visited
                        or nxt in monster_positions
                        or nxt in forbidden
                        or nxt in solid_objects
                        or nxt not in walkable
                    ):
                        continue
                    door = doors.get(nxt)
                    if door is not None and door[1] == 0:
                        continue
                    if dx != 0 and dy != 0:
                        c1 = (cx + dx, cy)
                        c2 = (cx, cy + dy)
                        c1_blk = c1 not in walkable or c1 in solid_objects or (doors.get(c1) is not None and doors[c1][1] == 0)
                        c2_blk = c2 not in walkable or c2 in solid_objects or (doors.get(c2) is not None and doors[c2][1] == 0)
                        if c1_blk and c2_blk:
                            continue
                    visited.add(nxt)
                    q.append((nxt, dist + 1))
            if best_tile is not None:
                return best_tile, None

        # 2. Path-verified selection of nearest reachable closed door when open frontier is exhausted
        door_cands = [
            (max(abs(dpos[0] - px), abs(dpos[1] - py)), dpos, didx)
            for dpos, (didx, dstate) in mem.doors.items()
            if dstate == 0 and dpos not in self.blacklisted_targets and dpos not in mem.forbidden_adjacent
        ]
        door_cands.sort()
        best_door: tuple[int, tuple[int, int], int] | None = None
        for _, dpos, didx in door_cands[:12]:
            p_door = self.astar_path(
                mem,
                start,
                dpos,
                monster_positions=monster_positions,
                allow_closed_doors=True,
            )
            if p_door is not None:
                plen = len(p_door)
                if best_door is None or plen < best_door[0]:
                    best_door = (plen, dpos, didx)
        if best_door is not None:
            return best_door[1], best_door[2]
        return None, None

    def find_directed_frontier(
        self,
        mem: FloorMemory,
        start: tuple[int, int],
        target: tuple[int, int],
        monster_positions: set[tuple[int, int]] = frozenset(),  # type: ignore[assignment]
    ) -> tuple[int, int] | None:
        """Find best reachable frontier tile (or walkable fallback) heading toward `target`."""
        walkable = mem.walkable
        if start not in walkable:
            return None
        forbidden = mem.forbidden_tiles
        forbidden_adj = mem.forbidden_adjacent
        solid_objects = mem.solid_objects
        doors = mem.doors
        blacklisted = self.blacklisted_targets
        frontier_candidates = mem.frontier_candidates

        q: deque[tuple[tuple[int, int], int]] = deque([(start, 0)])
        visited: set[tuple[int, int]] = {start}
        best_frontier: tuple[float, int, tuple[int, int]] | None = None
        best_fallback: tuple[int, int, tuple[int, int]] | None = None

        while q:
            cur, bfs_dist = q.popleft()
            if (
                cur != start
                and cur not in blacklisted
                and cur not in forbidden_adj
                and cur not in solid_objects
            ):
                tdist = max(abs(cur[0] - target[0]), abs(cur[1] - target[1]))
                if cur in frontier_candidates:
                    score = tdist + 0.25 * bfs_dist
                    cand_f = (score, bfs_dist, cur)
                    if best_frontier is None or cand_f < best_frontier:
                        best_frontier = cand_f
                cand_fb = (tdist, bfs_dist, cur)
                if best_fallback is None or cand_fb < best_fallback:
                    best_fallback = cand_fb

            cx, cy = cur
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                nxt = (cx + dx, cy + dy)
                if (
                    nxt in visited
                    or nxt in monster_positions
                    or nxt in forbidden
                    or nxt in solid_objects
                    or nxt not in walkable
                ):
                    continue
                door = doors.get(nxt)
                if door is not None and door[1] == 0:
                    continue
                visited.add(nxt)
                q.append((nxt, bfs_dist + 1))

        if best_frontier is not None:
            return best_frontier[2]
        if best_fallback is not None:
            return best_fallback[2]
        return None
