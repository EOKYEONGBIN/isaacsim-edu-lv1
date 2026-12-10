"""3D grid A* with bend (elbow) penalty for orthogonal pipe routing.

Pure Python + numpy. No Omniverse / USD dependency so it can be tested standalone.
Grid indexing: blocked[x, y, z] (C-order). Cell coordinates are integer tuples.
"""
import heapq
from array import array
from collections import deque
from typing import List, Optional, Sequence, Tuple

import numpy as np

Cell = Tuple[int, int, int]

# Six orthogonal directions. Opposite direction of d is d ^ 1.
DIRS = ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1))
_NO_DIR = 6


class RouteError(Exception):
    pass


def nearest_free(blocked: np.ndarray, cell: Cell, max_steps: int = 50) -> Optional[Cell]:
    """BFS from `cell` to the closest free cell (6-connectivity). None if not found."""
    nx, ny, nz = blocked.shape
    if not blocked[cell]:
        return cell
    seen = {cell}
    q = deque([(cell, 0)])
    while q:
        (x, y, z), dist = q.popleft()
        if dist >= max_steps:
            continue
        for dx, dy, dz in DIRS:
            n = (x + dx, y + dy, z + dz)
            if n in seen or not (0 <= n[0] < nx and 0 <= n[1] < ny and 0 <= n[2] < nz):
                continue
            if not blocked[n]:
                return n
            seen.add(n)
            q.append((n, dist + 1))
    return None


def cost_to_go(free: np.ndarray, goal: Cell, axis_costs: Sequence[float], bend_cost: float,
               goal_dir: Optional[int] = None, start_dir: Optional[int] = None) -> np.ndarray:
    """Exact cost from every (direction, cell) to `goal` for a relaxed problem: same moves,
    step costs and bend cost, but no minimum run length and endpoints treated as free.

    H[d][c] = cost to finish from cell c when the pipe arrived there moving in direction d.
    Used as the A* heuristic: admissible and consistent, and it sees obstacles AND bends,
    so A* goes almost straight to the answer. inf = goal unreachable.

    G[d][c] = cost when the next move from c is in direction d. Computed by sweeping each
    direction against its own motion, mixing in bends between sweeps, until nothing changes.
    goal_dir / start_dir: the goal only counts when entered moving goal_dir; the first move
    goes start_dir (None = any).
    """
    shape = free.shape
    inf = np.inf
    block = np.where(free, 0.0, inf)
    at_goal = np.zeros(shape, dtype=bool)
    at_goal[goal] = True
    no_goal = np.zeros(shape, dtype=bool)
    goal_for = [at_goal if goal_dir is None or d == goal_dir else no_goal for d in range(6)]
    G = np.full((6,) + shape, inf)

    def perp_min(d):
        axis = d >> 1
        others = [k for k in range(6) if (k >> 1) != axis]
        return np.minimum.reduce([G[k] for k in others]) + bend_cost

    for _ in range(1000):
        before = G.copy()
        P = [perp_min(d) for d in range(6)]
        for d in range(6):
            axis, step = d >> 1, float(axis_costs[d >> 1])
            Gm = np.moveaxis(G[d], axis, 0)
            Pm = np.moveaxis(P[d], axis, 0)
            Bm = np.moveaxis(block, axis, 0)
            Am = np.moveaxis(goal_for[d], axis, 0)
            n = Gm.shape[0]
            order = range(n - 2, -1, -1) if d % 2 == 0 else range(1, n)
            nb = 1 if d % 2 == 0 else -1
            for i in order:
                j = i + nb  # the cell this move enters
                h_next = np.where(Am[j], 0.0, np.minimum(Gm[j], Pm[j]) + Bm[j])
                np.minimum(Gm[i], h_next + step, out=Gm[i])
        if np.array_equal(before, G):
            break
    H = np.empty_like(G)
    for d in range(6):
        H[d] = np.where(goal_for[d], 0.0, np.minimum(G[d], perp_min(d)) + block)
    # first move: no bend in any direction (or only the start nozzle direction)
    start_h = G.min(axis=0) if start_dir is None else G[start_dir].copy()
    return H, start_h


def endpoint_rays(blocked: np.ndarray, cell: Cell, toward: bool, max_steps: int,
                  ray: Optional[int] = None) -> set:
    """Moves that may pass through blocked cells right at an endpoint (a nozzle on equipment).

    For each of the 6 directions, walk away from `cell` while the cells are blocked (up to
    max_steps). toward=False (start): moving away from the start along that ray is allowed.
    toward=True (goal): moving along that ray toward the goal is allowed.
    ray: only this direction (the nozzle outward axis); None = all six.
    Returns {(flat cell index entered, direction index)}.
    """
    nx, ny, nz = blocked.shape
    sx, sy = ny * nz, nz
    allowed = set()
    for d, (dx, dy, dz) in enumerate(DIRS):
        if ray is not None and d != ray:
            continue
        x, y, z = cell
        prev = x * sx + y * sy + z
        for _ in range(max_steps):
            x, y, z = x + dx, y + dy, z + dz
            if not (0 <= x < nx and 0 <= y < ny and 0 <= z < nz):
                break
            idx = x * sx + y * sy + z
            if toward:
                allowed.add((prev, d ^ 1))  # step from (x,y,z) back into prev, toward the goal
            else:
                allowed.add((idx, d))
            if not blocked[x, y, z]:
                break
            prev = idx
    return allowed


def astar(
    blocked: np.ndarray,
    start: Cell,
    goal: Cell,
    bend_cost: float = 5.0,
    vertical_axis: int = 2,
    vertical_cost: float = 1.0,
    max_expansions: int = 3_000_000,
    expanded: Optional[list] = None,
    min_run: Sequence[int] = (0, 0, 0),
    min_end: Sequence[int] = (0, 0, 0),
    endpoint_reach: int = 0,
    h_weight: float = 1.0,
    start_dir: Optional[int] = None,
    goal_dir: Optional[int] = None,
) -> List[Cell]:
    """Find the cheapest orthogonal path from start to goal.

    Cost = cells travelled (vertical moves weighted by vertical_cost)
         + bend_cost for every change of direction.
    Search state is (cell, incoming direction, straight run length, still on first run).

    min_run[axis]: a straight run between two bends must be at least this many cells
                   (room for two elbows without deforming them).
    min_end[axis]: the first and the last run (start -> first bend, last bend -> goal)
                   must be at least this many cells (room for one elbow).
    endpoint_reach: start/goal may lie inside blocked cells (nozzles on equipment). The pipe
                   may then leave the start / enter the goal straight through up to this
                   many blocked cells, never turning inside them.
    start_dir: DIRS index the first move must take (start nozzle outward axis), None = any.
    goal_dir: DIRS index the last move must take (INTO the end nozzle), None = any.
    """
    nx, ny, nz = blocked.shape
    for name, c in (("start", start), ("goal", goal)):
        if not (0 <= c[0] < nx and 0 <= c[1] < ny and 0 <= c[2] < nz):
            raise RouteError(f"{name} cell {c} is outside the grid {blocked.shape}")
        if blocked[c] and endpoint_reach <= 0:
            raise RouteError(f"{name} cell {c} is blocked")

    occ = np.ascontiguousarray(blocked, dtype=np.uint8).tobytes()
    sx, sy = ny * nz, nz
    offsets = (sx, -sx, sy, -sy, 1, -1)
    step_costs = [1.0] * 6
    step_costs[vertical_axis * 2] = step_costs[vertical_axis * 2 + 1] = vertical_cost

    min_run = [int(v) for v in min_run]
    min_end = [int(v) for v in min_end]
    cap = max(max(min_run), max(min_end), 0)  # run length is only tracked up to cap
    R = cap + 1
    passes = set()
    if endpoint_reach > 0:
        passes = endpoint_rays(blocked, start, False, endpoint_reach, start_dir) | endpoint_rays(
            blocked, goal, True, endpoint_reach, None if goal_dir is None else goal_dir ^ 1)

    gx, gy, gz = goal
    goal_idx = gx * sx + gy * sy + gz

    free = ~np.asarray(blocked, dtype=bool)
    for cidx, _ in passes:
        free.flat[cidx] = True
    free[start] = free[goal] = True
    axis_costs = [step_costs[0], step_costs[2], step_costs[4]]
    H, start_h = cost_to_go(free, goal, axis_costs, bend_cost, goal_dir, start_dir)
    n_cells = nx * ny * nz
    hf = array("d", (H * float(h_weight)).ravel().tobytes())  # hf[d * n_cells + cell]
    h0 = float(start_h[start]) * float(h_weight)
    del H, start_h
    if h0 == float("inf"):
        raise RouteError("no path exists between start and goal")

    def pack(idx, d, run, first):
        return ((idx * 7 + d) * R + run) * 2 + first

    start_idx = start[0] * sx + start[1] * sy + start[2]
    start_state = pack(start_idx, _NO_DIR, 0, 1)
    g = {start_state: 0.0}
    parent = {start_state: -1}
    counter = 0
    # heap key (f, -g): among equal f, expand the deepest node first (far fewer expansions)
    heap = [(h0, 0.0, counter, start_state)]
    expansions = 0
    # Dominance: at the same cell and direction, a longer straight run (or still being on
    # the first run) can do everything a shorter one can. done[(cell, dir)] holds the
    # (run, first, g) of expanded states; a state no better than one of them is skipped.
    done = {}
    bounds = (nx, ny, nz)

    while heap:
        f, neg_g, _, state = heapq.heappop(heap)
        gc = -neg_g
        if gc > g.get(state, float("inf")):
            continue  # stale entry
        rest, first = divmod(state, 2)
        cd, run = divmod(rest, R)
        idx, d_in = divmod(cd, 7)
        if cap:
            seen = done.get(cd)
            if seen is None:
                done[cd] = [(run, first, gc)]
            elif any(r2 >= run and f2 >= first and g2 <= gc for r2, f2, g2 in seen):
                continue
            else:
                seen.append((run, first, gc))
        if idx == goal_idx and (goal_dir is None or d_in == goal_dir):
            if first or d_in == _NO_DIR or run >= min_end[d_in >> 1]:
                return _reconstruct(state, parent, sx, sy, R)
        expansions += 1
        if expanded is not None:
            expanded.append(idx)  # flat cell index, in the order A* visits them
        if expansions > max_expansions:
            raise RouteError(
                f"search limit reached ({max_expansions} expansions); "
                "try a coarser resolution or check that the goal is reachable"
            )
        x, rem = divmod(idx, sx)
        y, z = divmod(rem, sy)
        coord = (x, y, z)
        inside = occ[idx] and d_in != _NO_DIR  # passing through a blocked endpoint zone
        for d in range(6):
            if d_in == _NO_DIR and start_dir is not None and d != start_dir:
                continue  # leave the start nozzle along its axis
            if d_in != _NO_DIR and d != d_in:
                if d == (d_in ^ 1) or inside:
                    continue  # no U-turns, no bends inside blocked cells
                need = min_end[d_in >> 1] if first else min_run[d_in >> 1]
                if run < need:
                    continue  # run too short for the elbow(s)
            axis = d >> 1
            nc = coord[axis] + (1 if d % 2 == 0 else -1)
            if nc < 0 or nc >= bounds[axis]:
                continue
            nidx = idx + offsets[d]
            if occ[nidx] and (nidx, d) not in passes:
                continue
            cost = gc + step_costs[d]
            if d_in != _NO_DIR and d != d_in:
                cost += bend_cost
                nstate = pack(nidx, d, min(1, cap), 0)
            else:
                nstate = pack(nidx, d, min(run + 1, cap), first)
            if cost < g.get(nstate, float("inf")):
                g[nstate] = cost
                parent[nstate] = state
                hv = hf[d * n_cells + nidx]
                if hv == float("inf"):
                    continue
                counter += 1
                heapq.heappush(heap, (cost + hv, -cost, counter, nstate))

    raise RouteError("no path exists between start and goal")


def _reconstruct(state, parent, sx, sy, R=1) -> List[Cell]:
    cells = []
    while state != -1:
        idx = state // (2 * R * 7)
        x, rem = divmod(idx, sx)
        y, z = divmod(rem, sy)
        cells.append((x, y, z))
        state = parent[state]
    cells.reverse()
    return cells


def simplify(cells: Sequence[Cell]) -> List[Cell]:
    """Keep only the start, the corners (bends) and the end."""
    if len(cells) <= 2:
        return list(cells)
    out = [cells[0]]
    prev_dir = tuple(b - a for a, b in zip(cells[0], cells[1]))
    for i in range(1, len(cells) - 1):
        d = tuple(b - a for a, b in zip(cells[i], cells[i + 1]))
        if d != prev_dir:
            out.append(cells[i])
            prev_dir = d
    out.append(cells[-1])
    return out
