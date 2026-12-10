"""Non-uniform rectilinear lattice ("Hanan grid") and orthogonal A* on it.

Instead of slicing space into equal voxels, the lattice lines are put where they matter:
  - the faces of every obstacle box, pushed out by (pipe radius + clearance): a pipe
    centerline on such a line touches the clearance zone exactly, so routes hug equipment
    and pass narrow openings without any rounding to a cell size
  - the start / end markers (they are exact lattice nodes, no snapping afterwards)
  - the borders of the zone around each marker where only the physical collision counts
Empty space between lines is filled so that no gap is wider than `max_gap`, and lines
closer than `min_gap` are merged so the node count stays bounded in cluttered scenes.

Collision tests are exact for boxes: a node is blocked if it lies strictly inside an
(inflated) box, an edge is blocked if its open segment passes through the open box.
Touching a box face is allowed. This is correct whatever the line spacing is.

Pure Python + numpy, no USD dependency.
"""
import bisect
import heapq
import math
from array import array
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

import numpy as np

from .astar import _NO_DIR, RouteError, simplify

Cell = Tuple[int, int, int]
Vec3 = Tuple[float, float, float]
Box = Tuple[np.ndarray, np.ndarray]


@dataclass
class Lattice:
    coords: Tuple[np.ndarray, np.ndarray, np.ndarray]  # sorted line positions per axis
    eps: float  # geometric tolerance (stage units)

    @property
    def shape(self) -> Tuple[int, int, int]:
        return tuple(len(c) for c in self.coords)

    @property
    def n_nodes(self) -> int:
        nx, ny, nz = self.shape
        return nx * ny * nz

    def node(self, p: Sequence[float]) -> Cell:
        """Index of the lattice node at p (p must be one of the forced points)."""
        out = []
        for k in range(3):
            c = self.coords[k]
            i = int(np.clip(np.searchsorted(c, p[k]), 0, len(c) - 1))
            if i > 0 and abs(c[i - 1] - p[k]) < abs(c[i] - p[k]):
                i -= 1
            if abs(c[i] - p[k]) > 1e3 * self.eps:
                raise RouteError(f"point {tuple(p)} is not on the lattice")
            out.append(i)
        return tuple(out)

    def world(self, cell: Sequence[int]) -> Vec3:
        return tuple(float(self.coords[k][cell[k]]) for k in range(3))

    def world_many(self, cells: np.ndarray) -> np.ndarray:
        cells = np.asarray(cells, dtype=np.int64).reshape(-1, 3)
        return np.stack([self.coords[k][cells[:, k]] for k in range(3)], axis=1)


# ----------------------------------------------------------------------------- building
def axis_lines(candidates, forced, lo: float, hi: float, min_gap: float, max_gap: float,
               eps: float) -> np.ndarray:
    """Line positions on one axis.

    forced: always kept (markers, domain bounds). candidates: kept unless a line already
    kept is closer than min_gap. Gaps wider than max_gap are split evenly.
    """
    kept: List[float] = []
    for v in sorted(float(np.clip(v, lo, hi)) for v in list(forced) + [lo, hi]):
        if not kept or v - kept[-1] > eps:
            kept.append(v)
    for v in sorted(set(float(v) for v in candidates if lo - eps <= v <= hi + eps)):
        i = bisect.bisect_left(kept, v)
        near = min(abs(v - kept[i]) if i < len(kept) else math.inf,
                   abs(v - kept[i - 1]) if i > 0 else math.inf)
        if near >= min_gap:
            kept.insert(i, v)
    out = [kept[0]]
    for a, b in zip(kept, kept[1:]):
        n = int(math.ceil((b - a) / max_gap - 1e-9))
        if n > 1:
            out.extend(a + (b - a) * t / n for t in range(1, n))
        out.append(b)
    return np.asarray(out, dtype=float)


def inflate(boxes: Sequence[Box], d: float) -> List[Box]:
    return [(np.asarray(lo, dtype=float) - d, np.asarray(hi, dtype=float) + d) for lo, hi in boxes]


def grow_keepout(zones: Sequence[Box], radius: float, vertical_axis: int) -> List[Box]:
    """Per-pipe keep-out zones (PipeSpec.keepout: space the pipe body may not enter) as boxes for
    the pipe CENTERLINE: only the bottom face is lowered by the pipe radius, so the pipe body stays
    below the zone. The sides are not grown: a zone edge is a room footprint, and growing it would
    also close the strip just outside it (that is the wall's job, with its own clearance)."""
    out = []
    for lo, hi in zones:
        lo = np.array(lo, dtype=float)
        lo[vertical_axis] -= radius
        out.append((lo, np.array(hi, dtype=float)))
    return out


def segment_boxes(points: Sequence[Vec3], d: float) -> List[Box]:
    """Each straight segment of a polyline as a box grown by d (the keep-out of a pipe)."""
    out = []
    for a, b in zip(points, points[1:]):
        a, b = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
        out.append((np.minimum(a, b) - d, np.maximum(a, b) + d))
    return out


def _node_range(c: np.ndarray, lo: float, hi: float, eps: float):
    """Indices i with lo < c[i] < hi."""
    return int(np.searchsorted(c, lo + eps, "right")), int(np.searchsorted(c, hi - eps, "left"))


def _edge_range(c: np.ndarray, lo: float, hi: float, eps: float):
    """Edges i = (c[i], c[i+1]) whose open interval overlaps (lo, hi)."""
    a = max(int(np.searchsorted(c, lo + eps, "right")) - 1, 0)
    b = min(int(np.searchsorted(c, hi - eps, "left")), len(c) - 1)
    return a, b


def rasterize(lat: Lattice, boxes: Sequence[Box], nodes: Optional[np.ndarray] = None,
              edges: Optional[List[np.ndarray]] = None):
    """Mark nodes strictly inside, and edges passing through, any of the open boxes.

    edges[k] has the full lattice shape; edges[k][..i..] is the edge from node i to i+1
    along axis k (the last slice along k is unused).
    """
    c, eps = lat.coords, lat.eps
    for lo, hi in boxes:
        nr = [_node_range(c[k], lo[k], hi[k], eps) for k in range(3)]
        if nodes is not None and all(a < b for a, b in nr):
            nodes[nr[0][0]:nr[0][1], nr[1][0]:nr[1][1], nr[2][0]:nr[2][1]] = True
        if edges is None:
            continue
        for k in range(3):
            er = _edge_range(c[k], lo[k], hi[k], eps)
            rng = [er if j == k else nr[j] for j in range(3)]
            if all(a < b for a, b in rng):
                edges[k][rng[0][0]:rng[0][1], rng[1][0]:rng[1][1], rng[2][0]:rng[2][1]] = True


def block_masks(lat: Lattice, boxes: Sequence[Box]):
    nodes = np.zeros(lat.shape, dtype=bool)
    edges = [np.zeros(lat.shape, dtype=bool) for _ in range(3)]
    rasterize(lat, boxes, nodes, edges)
    return nodes, edges


def region_slices(lat: Lattice, center: Sequence[float], half: float):
    """Node index range [a, b) per axis of the closed box center +- half."""
    out = []
    for k in range(3):
        c = lat.coords[k]
        a = int(np.searchsorted(c, center[k] - half - lat.eps, "left"))
        b = int(np.searchsorted(c, center[k] + half + lat.eps, "right"))
        out.append((a, b))
    return out


def relax(soft_nodes, soft_edges, hard_nodes, hard_edges, regions):
    """Inside each region use the hard (physical) masks instead of the soft ones. In place."""
    for (ax, bx), (ay, by), (az, bz) in regions:
        if soft_nodes is not None:
            soft_nodes[ax:bx, ay:by, az:bz] = hard_nodes[ax:bx, ay:by, az:bz]
        rng = ((ax, bx), (ay, by), (az, bz))
        for k in range(3):
            # edges whose both ends lie in the region
            sl = tuple(slice(a, b - 1) if j == k else slice(a, b) for j, (a, b) in enumerate(rng))
            soft_edges[k][sl] = hard_edges[k][sl]


def endpoint_passes(lat: Lattice, nodes: np.ndarray, cell: Cell, toward: bool, reach: float,
                    ray: Optional[int] = None) -> set:
    """Moves that may go straight through blocked lattice parts right at a marker (nozzle).

    Walks from `cell` along each of the 6 directions (only `ray` if given: the nozzle's outward
    direction) while the nodes are blocked, at most `reach` far. toward=False (start): moving
    away along the ray is allowed; toward=True (goal): moving back along the ray toward the goal
    is allowed.
    Returns {(flat node index entered, direction index)}.
    """
    nx, ny, nz = lat.shape
    sx, sy = ny * nz, nz
    allowed = set()
    for d in (range(6) if ray is None else (ray,)):
        axis, sgn = d >> 1, (1 if d % 2 == 0 else -1)
        cur = list(cell)
        prev = cur[0] * sx + cur[1] * sy + cur[2]
        origin = lat.coords[axis][cell[axis]]
        while True:
            cur[axis] += sgn
            if not 0 <= cur[axis] < lat.shape[axis]:
                break
            if abs(lat.coords[axis][cur[axis]] - origin) > reach + lat.eps:
                break
            idx = cur[0] * sx + cur[1] * sy + cur[2]
            allowed.add((prev, d ^ 1) if toward else (idx, d))
            if not nodes[tuple(cur)]:
                break
            prev = idx
    return allowed


# ----------------------------------------------------------------------------- heuristic
def cost_to_go(lat: Lattice, free: np.ndarray, efree: Sequence[np.ndarray], goal: Cell,
               step_cost: Sequence[np.ndarray], bend_cost: float, goal_dir: Optional[int] = None,
               start_dir: Optional[int] = None):
    """Exact cost-to-go on the lattice for the relaxed problem (no minimum run lengths,
    no congestion). Same idea as astar.cost_to_go, with per-edge step costs and edge blocks.

    step_cost[k][i]: cost of the edge i -> i+1 along axis k.
    goal_dir: the goal only counts when reached moving in this direction (None = any).
    start_dir: the first move must go in this direction (None = any).
    Returns H (6, *shape): cost to finish when arriving at a node moving in direction d,
    and start_h (*shape): cost from a node with no incoming direction.
    """
    shape = free.shape
    inf = np.float32(np.inf)
    f32 = np.float32
    block = np.where(free, f32(0), inf).astype(f32)
    eblock = [np.where(e, f32(0), inf).astype(f32) for e in efree]
    at_goal = np.zeros(shape, dtype=bool)
    at_goal[goal] = True
    no_goal = np.zeros(shape, dtype=bool)
    goal_for = [at_goal if goal_dir is None or d == goal_dir else no_goal for d in range(6)]
    G = np.full((6,) + shape, inf, dtype=f32)
    bend = f32(bend_cost)

    def perp_min(d):
        axis = d >> 1
        others = [k for k in range(6) if (k >> 1) != axis]
        return np.minimum.reduce([G[k] for k in others]) + bend

    for _ in range(1000):
        before = G.copy()
        P = [perp_min(d) for d in range(6)]
        for d in range(6):
            axis = d >> 1
            sc = [f32(v) for v in step_cost[axis]]
            Gm = np.moveaxis(G[d], axis, 0)
            Pm = np.moveaxis(P[d], axis, 0)
            Bm = np.moveaxis(block, axis, 0)
            Am = np.moveaxis(goal_for[d], axis, 0)
            Em = np.moveaxis(eblock[axis], axis, 0)
            n = Gm.shape[0]
            if d % 2 == 0:
                pairs = ((i, i + 1, i) for i in range(n - 2, -1, -1))
            else:
                pairs = ((i, i - 1, i - 1) for i in range(1, n))
            for i, j, e in pairs:  # move i -> j over edge e, then go on from j
                h_next = np.minimum(Gm[j], Pm[j])
                h_next += Bm[j]
                h_next[Am[j]] = 0
                h_next += sc[e]
                h_next += Em[e]
                np.minimum(Gm[i], h_next, out=Gm[i])
        if np.array_equal(before, G):
            break
    H = np.empty_like(G)
    for d in range(6):
        H[d] = np.where(goal_for[d], f32(0), np.minimum(G[d], perp_min(d)) + block)
    # float32 rounding: shave a hair off so the heuristic never overestimates
    H *= f32(1 - 1e-6)
    start_h = G.min(axis=0) if start_dir is None else G[start_dir].copy()
    return H, start_h * f32(1 - 1e-6)


# ----------------------------------------------------------------------------- search
class LatticeSearch:
    """Static data of one pipe on one lattice: blocked nodes/edges, marker passes and the
    heuristic. `run()` can be called many times with different congestion penalties."""

    def __init__(self, lat: Lattice, nodes: np.ndarray, edges: Sequence[np.ndarray], start: Cell,
                 goal: Cell, unit: float, bend_cost: float, axis_weights: Sequence[float],
                 min_run: Sequence[float], min_end: Sequence[float], reach: float,
                 start_dir: Optional[int] = None, goal_dir: Optional[int] = None,
                 window: Optional[Sequence[Tuple[int, int]]] = None):
        """start_dir: direction index of the first move (the start nozzle's outward axis).
        goal_dir: direction index of the last move (INTO the end nozzle = its outward axis ^ 1).
        None = free.
        window: node index range [a, b) per axis the search may use (must contain start and goal);
        None = the whole lattice. The heuristic is only computed inside it, which is most of the
        set-up time, so a pipe between two nearby nozzles does not pay for the whole scene."""
        self.lat = lat
        self.start, self.goal = start, goal
        self.start_dir, self.goal_dir = start_dir, goal_dir
        self.bend_cost = float(bend_cost)
        self.min_run = [float(v) for v in min_run]
        self.min_end = [float(v) for v in min_end]
        nx, ny, nz = lat.shape
        self.sx, self.sy = ny * nz, nz
        # cost of one edge = length / unit * axis weight  (so bend_cost stays in "cells")
        self.steps = [np.diff(lat.coords[k]) / unit * float(axis_weights[k]) for k in range(3)]
        self.passes = (endpoint_passes(lat, nodes, start, False, reach, start_dir)
                       | endpoint_passes(lat, nodes, goal, True, reach,
                                         None if goal_dir is None else goal_dir ^ 1)) if reach > 0 else set()
        self.occ = np.ascontiguousarray(nodes, dtype=np.uint8).tobytes()
        self.eocc = [np.ascontiguousarray(e, dtype=np.uint8).tobytes() for e in edges]

        free = ~np.asarray(nodes, dtype=bool)
        efree = [~np.asarray(e, dtype=bool) for e in edges]
        for nidx, d in self.passes:
            free.flat[nidx] = True
            axis, offs = d >> 1, (self.sx, self.sy, 1)[d >> 1]
            efree[axis].flat[nidx - offs if d % 2 == 0 else nidx] = True
        free[start] = free[goal] = True
        if window is None:
            H, start_h = cost_to_go(lat, free, efree, goal, self.steps, self.bend_cost, goal_dir, start_dir)
            self.h0 = float(start_h[start])
        else:
            # outside the window the heuristic stays inf, so the search never enters it
            sl = tuple(slice(a, b) for a, b in window)
            sub = [(self.steps[k][window[k][0]:window[k][1] - 1]) for k in range(3)]
            local = lambda c: tuple(c[k] - window[k][0] for k in range(3))  # noqa: E731
            Hs, start_hs = cost_to_go(lat, free[sl], [e[sl] for e in efree], local(goal), sub,
                                      self.bend_cost, goal_dir, start_dir)
            H = np.full((6,) + lat.shape, np.inf, dtype=np.float32)
            H[(slice(None),) + sl] = Hs
            self.h0 = float(start_hs[local(start)])
        self.hf = H.ravel()  # float32, kept compact; widened per run

    def run(self, penalty: Optional[Sequence[np.ndarray]] = None, h_weight: float = 1.0,
            max_expansions: int = 3_000_000, expanded: Optional[list] = None):
        """Cheapest path (list of cells) and its cost.

        penalty[k]: extra cost of using edge i -> i+1 along axis k (full lattice shape,
        np.inf = forbidden). Penalties only add cost, so the heuristic stays admissible.
        """
        lat = self.lat
        if self.h0 == math.inf:
            raise RouteError("no path exists between start and goal")
        nx, ny, nz = lat.shape
        n_nodes = nx * ny * nz
        sx, sy = self.sx, self.sy
        offs = (sx, sy, 1)
        bounds = (nx, ny, nz)
        cl = [c.tolist() for c in lat.coords]
        sp = [s.tolist() for s in self.steps]
        occ, eocc, passes = self.occ, self.eocc, self.passes
        hf = array("d", (self.hf.astype(np.float64) * float(h_weight)).tobytes())
        pen = None
        if penalty is not None:
            pen = [array("d", np.ascontiguousarray(p, dtype=np.float64).tobytes()) for p in penalty]
        inf = math.inf
        eps = lat.eps
        bend = self.bend_cost
        min_run, min_end = self.min_run, self.min_end
        cap_ax = [max(min_run[k], min_end[k]) for k in range(3)]
        cap = max(cap_ax) > 0
        S = max(bounds)  # run-start sentinel: "already long enough"
        R = S + 1 if cap else 1

        def pack(idx, d, rk, first):
            return ((idx * 7 + d) * R + rk) * 2 + first

        start, goal = self.start, self.goal
        start_dir, goal_dir = self.start_dir, self.goal_dir
        start_idx = start[0] * sx + start[1] * sy + start[2]
        goal_idx = goal[0] * sx + goal[1] * sy + goal[2]
        start_state = pack(start_idx, _NO_DIR, 0, 1)
        g = {start_state: 0.0}
        parent = {start_state: -1}
        counter = 0
        heap = [(self.h0 * h_weight, 0.0, counter, start_state)]
        done = {}
        expansions = 0
        while heap:
            _, neg_g, _, state = heapq.heappop(heap)
            gc = -neg_g
            if gc > g.get(state, inf):
                continue
            rest, first = divmod(state, 2)
            cd, rk = divmod(rest, R)
            idx, d_in = divmod(cd, 7)
            x, rem = divmod(idx, sx)
            y, z = divmod(rem, sy)
            coord = (x, y, z)
            if d_in != _NO_DIR:
                ax_in = d_in >> 1
                run = inf if (rk == S or not cap) else abs(cl[ax_in][coord[ax_in]] - cl[ax_in][rk])
            else:
                ax_in, run = 0, 0.0
            if cap:
                seen = done.get(cd)
                if seen is None:
                    done[cd] = [(run, first, gc)]
                elif any(r2 >= run and f2 >= first and g2 <= gc for r2, f2, g2 in seen):
                    continue
                else:
                    seen.append((run, first, gc))
            if idx == goal_idx and (goal_dir is None or d_in == goal_dir):
                if first or d_in == _NO_DIR or run >= min_end[ax_in] - eps:
                    return self._reconstruct(state, parent, R), gc
            expansions += 1
            if expanded is not None:
                expanded.append(idx)
            if expansions > max_expansions:
                raise RouteError(f"search limit reached ({max_expansions} expansions)")
            inside = occ[idx] and d_in != _NO_DIR
            for d in range(6):
                if d_in == _NO_DIR and start_dir is not None and d != start_dir:
                    continue  # leave the start nozzle along its axis
                bending = d_in != _NO_DIR and d != d_in
                if bending:
                    if d == (d_in ^ 1) or inside:
                        continue
                    need = min_end[ax_in] if first else min_run[ax_in]
                    if run < need - eps:
                        continue
                axis = d >> 1
                ci = coord[axis]
                if d & 1:
                    if ci == 0:
                        continue
                    nidx = idx - offs[axis]
                    e, nci = nidx, ci - 1
                else:
                    if ci == bounds[axis] - 1:
                        continue
                    nidx = idx + offs[axis]
                    e, nci = idx, ci + 1
                if (occ[nidx] or eocc[axis][e]) and (nidx, d) not in passes:
                    continue
                cost = gc + sp[axis][min(ci, nci)]
                if pen is not None:
                    p = pen[axis][e]
                    if p:
                        if p == inf:
                            continue
                        cost += p
                if bending:
                    cost += bend
                    nrk, nfirst = ci, 0
                elif d_in == _NO_DIR:
                    nrk, nfirst = ci, 1
                else:
                    nrk, nfirst = rk, first
                if not cap:
                    nrk = 0
                elif nrk != S and abs(cl[axis][nci] - cl[axis][nrk]) >= cap_ax[axis] - eps:
                    nrk = S
                nstate = pack(nidx, d, nrk, nfirst)
                if cost < g.get(nstate, inf):
                    hv = hf[d * n_nodes + nidx]
                    if hv == inf:
                        continue
                    g[nstate] = cost
                    parent[nstate] = state
                    counter += 1
                    heapq.heappush(heap, (cost + hv, -cost, counter, nstate))
        raise RouteError("no path exists between start and goal")

    def _reconstruct(self, state, parent, R) -> List[Cell]:
        cells = []
        while state != -1:
            idx = state // (2 * R * 7)
            x, rem = divmod(idx, self.sx)
            y, z = divmod(rem, self.sy)
            cells.append((x, y, z))
            state = parent[state]
        cells.reverse()
        return cells


def path_edges(lat: Lattice, cells: Sequence[Cell]):
    """(axis, flat edge index) of every lattice edge a cell path uses."""
    nx, ny, nz = lat.shape
    sx, sy = ny * nz, nz
    out = []
    for a, b in zip(cells, cells[1:]):
        k = next(i for i in range(3) if a[i] != b[i])
        lo = a if a[k] < b[k] else b
        out.append((k, lo[0] * sx + lo[1] * sy + lo[2]))
    return out


__all__ = ["Lattice", "LatticeSearch", "axis_lines", "block_masks", "grow_keepout", "inflate", "path_edges",
           "rasterize", "region_slices", "relax", "segment_boxes", "simplify"]
