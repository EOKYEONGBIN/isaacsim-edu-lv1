"""Route several pipes at once on a shared lattice with negotiated congestion
(PathFinder, McMurchie & Ebeling 1995 - the standard FPGA / chip router idea).

Routing pipes one by one makes the result depend on the order: an early pipe may take the
only good corridor and block a later one. Here every pipe is routed first as if alone,
then the pipes that collide are routed again with a price on the space they share:

  edge cost = step + bend ... + history[e] + present_factor * (pipes whose keep-out covers e)

`present_factor` grows every round, so overlapping becomes more and more expensive;
`history` remembers places that were fought over, so the pipe with the cheapest detour
gives way instead of two pipes swapping places forever. A pipe's keep-out for pipe j is
its polyline grown by r_i + r_j + clearance (only r_i + r_j near j's own markers, the same
rule as for equipment). Pipes still colliding after the last round are routed one by one
with the others as hard obstacles, so no colliding pipes are ever returned.

Search window: a pipe first searches only the part of the lattice around its two markers
(WINDOW_MARGINS); only if there is no path there does it retry with a wider part, and finally
the whole lattice. Setting up a search (its heuristic) costs time in proportion to the nodes it
covers, so this matters most for short pipes in a large scene.

Fixed pipes: route_negotiated(fixed=...) keeps given routes as they are (e.g. stored routes that
are still clear, see routecache.py); the other pipes must stay out of their keep-out entirely.

Pure Python + numpy (no USD).
"""
import math
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from .astar import RouteError, simplify
from .lattice import (Lattice, LatticeSearch, axis_lines, block_masks, grow_keepout, inflate, path_edges,
                      rasterize, region_slices, relax, segment_boxes)
from .ports import dir_index

Vec3 = Tuple[float, float, float]

# Search windows tried in turn, as (margin in cost units = grid size, margin as a fraction of the
# marker-to-marker span); the larger of the two is added around the markers' bounding box (not
# along the vertical axis: a pipe may always go over or under things). After these: whole lattice.
WINDOW_MARGINS = ((15.0, 0.25), (50.0, 1.0))


@dataclass
class PipeSpec:
    start: Vec3
    end: Vec3
    radius: float  # collision radius (flange radius)
    min_run: float = 0.0  # shortest run between two bends
    min_end: float = 0.0  # shortest first / last run
    name: str = ""
    # outward axis of the nozzle at each end (unit vector, e.g. (0, 0, 1)); None = any direction.
    # The pipe leaves the start / enters the end along this axis (see ports.py).
    start_dir: Optional[Vec3] = None
    end_dir: Optional[Vec3] = None
    # space only this pipe may not enter: ((lo xyz), (hi xyz)) boxes in stage units, e.g. the room
    # above a raised floor for a pipe that must stay under it (see zones.py). Unlike obstacles they
    # are not relaxed at the markers and get no clearance; the pipe body stays out of them.
    keepout: Tuple[Tuple[Vec3, Vec3], ...] = ()


@dataclass
class LatticeConfig:
    unit: float  # length of one "cell" for costs (the grid size): bend_cost is in units
    clearance: float
    bend_cost: float = 5.0
    vertical_axis: int = 2
    vertical_cost: float = 1.0
    pad: float = 0.5
    max_gap: Optional[float] = None  # widest gap between lattice lines (default 2.5 units)
    min_gap: Optional[float] = None  # closer lines are merged (default unit / 2)
    max_height: Optional[float] = None


@dataclass
class PipeRoute:
    spec: PipeSpec
    points: List[Vec3] = field(default_factory=list)
    cells: list = field(default_factory=list)
    cost: float = math.inf
    error: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.points) and not self.error

    @property
    def length(self) -> float:
        return float(sum(np.linalg.norm(np.subtract(b, a)) for a, b in zip(self.points, self.points[1:])))

    @property
    def bends(self) -> int:
        return max(len(self.points) - 2, 0)


class LatticeProblem:
    """Lattice shared by a set of pipes, plus each pipe's static search data."""

    def __init__(self, boxes, specs: Sequence[PipeSpec], cfg: LatticeConfig):
        self.boxes = [(np.asarray(lo, dtype=float), np.asarray(hi, dtype=float)) for lo, hi in boxes]
        self.specs = list(specs)
        self.cfg = cfg
        pts = [np.asarray(p, dtype=float) for s in specs for p in (s.start, s.end)]
        lo = np.min([b[0] for b in self.boxes] + pts, axis=0) - cfg.pad
        hi = np.max([b[1] for b in self.boxes] + pts, axis=0) + cfg.pad
        self.domain = (lo, hi)
        eps = 1e-7 * max(float(np.max(hi - lo)), 1.0)
        unit = float(cfg.unit)
        max_gap = float(cfg.max_gap or 2.5 * unit)
        min_gap = float(cfg.min_gap or unit / 2)
        self.reach = [s.radius + cfg.clearance + unit for s in specs]

        cand = [[], [], []]
        forced = [[], [], []]
        soft_d = sorted({s.radius + cfg.clearance for s in specs})
        for blo, bhi in self.boxes:
            for d in soft_d:
                for k in range(3):
                    cand[k] += [blo[k] - d, bhi[k] + d]
        for s, reach in zip(specs, self.reach):
            for p in (s.start, s.end):
                for k in range(3):
                    forced[k].append(p[k])
                    cand[k] += [p[k] - reach, p[k] + reach, p[k] - s.min_end, p[k] + s.min_end]
                # equipment right at the marker: its physical (hard) faces matter there
                rlo, rhi = np.asarray(p) - reach, np.asarray(p) + reach
                for blo, bhi in inflate(self.boxes, s.radius):
                    if np.all(blo < rhi) and np.all(bhi > rlo):
                        for k in range(3):
                            cand[k] += [blo[k], bhi[k]]
            if cfg.max_height is not None:
                cand[cfg.vertical_axis].append(cfg.max_height - s.radius)
            # keep-out faces: the pipe can then run right along them (e.g. just under the floor)
            for zlo, zhi in grow_keepout(s.keepout, s.radius, cfg.vertical_axis):
                for k in range(3):
                    cand[k].append(zlo[k])
                    if k != cfg.vertical_axis:
                        cand[k].append(zhi[k])
        coords = tuple(axis_lines(cand[k], forced[k], lo[k], hi[k], min_gap, max_gap, eps) for k in range(3))
        self.lat = Lattice(coords=coords, eps=eps)
        n = self.lat.n_nodes
        if n > 12_000_000:
            raise RouteError(f"lattice too large ({self.lat.shape}, {n:,} nodes); "
                             "increase the grid size / max gap")
        self._search: dict = {}
        self._static: dict = {}
        self._level: dict = {}  # pipe -> index into WINDOW_MARGINS (len = whole lattice)

    # ------------------------------------------------------------------ per pipe data
    def _height_box(self, radius: float):
        if self.cfg.max_height is None:
            return []
        lo, hi = self.domain
        blo, bhi = lo - 1.0, hi + 1.0
        blo = blo.copy()
        blo[self.cfg.vertical_axis] = self.cfg.max_height - radius
        bhi = bhi.copy()
        bhi[self.cfg.vertical_axis] = max(bhi[self.cfg.vertical_axis], self.cfg.max_height + 1.0)
        return [(blo, bhi)]

    def regions(self, j: int):
        s = self.specs[j]
        return [region_slices(self.lat, p, self.reach[j]) for p in (s.start, s.end)]

    def static_masks(self, j: int):
        """(blocked nodes, blocked edges, hard nodes) for pipe j: soft (clearance) masks,
        relaxed to the hard masks around its markers. The height limit and the pipe's keep-out
        zones are in both, so the relaxing never opens them."""
        if j not in self._static:
            s = self.specs[j]
            extra = self._height_box(s.radius) + grow_keepout(s.keepout, s.radius, self.cfg.vertical_axis)
            nodes, edges = block_masks(self.lat, inflate(self.boxes, s.radius + self.cfg.clearance) + extra)
            hnodes, hedges = block_masks(self.lat, inflate(self.boxes, s.radius) + extra)
            relax(nodes, edges, hnodes, hedges, self.regions(j))
            self._static[j] = (nodes, edges, hnodes)
        return self._static[j]

    def window(self, j: int, level: int):
        """Node index range per axis for search window `level` of pipe j (None = whole lattice)."""
        if level >= len(WINDOW_MARGINS):
            return None
        s = self.specs[j]
        a, b = np.asarray(s.start, dtype=float), np.asarray(s.end, dtype=float)
        units, frac = WINDOW_MARGINS[level]
        margin = max(units * self.cfg.unit, frac * float(np.max(np.abs(b - a))), self.reach[j])
        lo, hi = np.minimum(a, b) - margin, np.maximum(a, b) + margin
        out = []
        for k in range(3):
            c = self.lat.coords[k]
            if k == self.cfg.vertical_axis:
                out.append((0, len(c)))
                continue
            out.append((int(np.searchsorted(c, lo[k], "left")), int(np.searchsorted(c, hi[k], "right"))))
        if all(r == (0, len(c)) for r, c in zip(out, self.lat.coords)):
            return None
        return out

    def search(self, j: int) -> LatticeSearch:
        if j not in self._search:
            s, cfg = self.specs[j], self.cfg
            nodes, edges, _ = self.static_masks(j)
            weights = [1.0, 1.0, 1.0]
            weights[cfg.vertical_axis] = cfg.vertical_cost
            level = self._level.setdefault(j, 0)
            win = self.window(j, level)
            if win is None:  # the window already covers everything: no wider retry
                self._level[j] = len(WINDOW_MARGINS)
            self._search[j] = LatticeSearch(
                self.lat, nodes, edges, self.lat.node(s.start), self.lat.node(s.end), cfg.unit,
                cfg.bend_cost, weights, [s.min_run] * 3, [s.min_end] * 3, self.reach[j],
                start_dir=dir_index(s.start_dir), goal_dir=_into(s.end_dir), window=win)
        return self._search[j]

    def route(self, j: int, penalty=None, expanded=None) -> PipeRoute:
        r = PipeRoute(self.specs[j])
        while True:
            try:
                cells, cost = self.search(j).run(penalty=penalty, expanded=expanded)
                break
            except RouteError as e:
                if "no path" in str(e) and self._level.get(j, 0) < len(WINDOW_MARGINS):
                    # nothing inside this window: widen it (kept for the later rounds too)
                    self._level[j] += 1
                    del self._search[j]
                    if expanded is not None:
                        expanded.clear()
                    continue
                r.error = str(e)
                return r
        r.cells, r.cost = cells, cost
        r.points = [self.lat.world(c) for c in simplify(cells)]
        return r

    def keepout(self, j: int, others: Sequence[Tuple[int, PipeRoute]]):
        """Per-axis edge counts: how many of `others` (pipe index, route) pipe j would hit."""
        s = self.specs[j]
        counts = [np.zeros(self.lat.shape, dtype=np.int16) for _ in range(3)]
        if not others:
            return counts
        regions = self.regions(j)
        for i, r in others:
            if not r.ok:
                continue
            ri = self.specs[i].radius
            soft = [np.zeros(self.lat.shape, dtype=bool) for _ in range(3)]
            hard = [np.zeros(self.lat.shape, dtype=bool) for _ in range(3)]
            rasterize(self.lat, segment_boxes(r.points, ri + s.radius + self.cfg.clearance), edges=soft)
            rasterize(self.lat, segment_boxes(r.points, ri + s.radius), edges=hard)
            relax(None, soft, None, hard, regions)
            for k in range(3):
                counts[k] += soft[k]
        return counts


def _into(end_dir) -> Optional[int]:
    """Direction index of the move INTO a nozzle whose outward axis is end_dir."""
    d = dir_index(end_dir)
    return None if d is None else d ^ 1


def _conflicted(problem: LatticeProblem, routes: List[PipeRoute], skip=()) -> List[int]:
    bad = []
    for j, r in enumerate(routes):
        if not r.ok or j in skip:
            continue
        counts = problem.keepout(j, [(i, q) for i, q in enumerate(routes) if i != j])
        if any(counts[k].flat[e] for k, e in path_edges(problem.lat, r.cells)):
            bad.append(j)
    return bad


def route_negotiated(boxes, specs: Sequence[PipeSpec], cfg: LatticeConfig, max_rounds: int = 20,
                     present0: Optional[float] = None, present_growth: float = 1.6,
                     history_step: Optional[float] = None,
                     log: Optional[Callable[[str], None]] = None,
                     fixed: Optional[Dict[int, PipeRoute]] = None) -> Tuple[List[PipeRoute], dict]:
    """Route all pipes together. Returns (routes, info). Failed pipes have route.error set;
    routes without error never collide with each other or with the obstacles.

    fixed: {pipe index: route} kept unchanged; the other pipes may not enter their keep-out."""
    t0 = time.perf_counter()
    say = log or (lambda msg: None)
    problem = LatticeProblem(boxes, specs, cfg)
    lat = problem.lat
    say(f"lattice {lat.shape[0]}x{lat.shape[1]}x{lat.shape[2]} = {lat.n_nodes:,} nodes")
    n = len(specs)
    fixed = dict(fixed or {})
    pinned = sorted(fixed.items())
    movable = [j for j in range(n) if j not in fixed]
    present = float(present0 if present0 is not None else cfg.bend_cost)
    hist_step = float(history_step if history_step is not None else cfg.bend_cost)
    history = [np.zeros(lat.shape) for _ in range(3)]
    walls = {}  # pipe -> per-axis edge masks inside a fixed pipe's keep-out (bool: small)

    def wall(j):
        if j not in walls:
            walls[j] = [c > 0 for c in problem.keepout(j, pinned)] if pinned else None
        return walls[j]

    def with_wall(j, penalty):
        w = wall(j)
        if w is None:
            return penalty
        base = penalty or [0.0, 0.0, 0.0]
        return [np.where(w[k], np.inf, base[k]) for k in range(3)]

    # round 0: every pipe alone (longest first: they have the fewest alternatives)
    order = sorted(movable, key=lambda j: -float(np.abs(np.subtract(specs[j].end, specs[j].start)).sum()))
    routes: List[PipeRoute] = [fixed.get(j) for j in range(n)]
    for j in order:
        routes[j] = problem.route(j, penalty=with_wall(j, None))
    bad = _conflicted(problem, routes, skip=fixed)
    say(f"round 0: {sum(routes[j].ok for j in movable)}/{len(movable)} routed"
        f"{f' ({len(fixed)} fixed)' if fixed else ''}, {len(bad)} in conflict")
    rounds = 0
    while bad and rounds < max_rounds:
        rounds += 1
        for j in bad:  # remember where pipes fought
            counts = problem.keepout(j, [(i, q) for i, q in enumerate(routes) if i != j])
            for k, e in path_edges(lat, routes[j].cells):
                if counts[k].flat[e]:
                    history[k].flat[e] += hist_step
        for j in bad:
            counts = problem.keepout(j, [(i, q) for i, q in enumerate(routes) if i != j])
            penalty = [history[k] + present * counts[k] for k in range(3)]
            r = problem.route(j, penalty=with_wall(j, penalty))
            if r.ok:
                routes[j] = r
        present *= present_growth
        bad = _conflicted(problem, routes, skip=fixed)
        say(f"round {rounds}: {len(bad)} in conflict")

    fallback = []
    if bad:
        # give up negotiating: keep the conflict-free pipes, place the rest one at a time
        # with every placed pipe as a hard obstacle (cheapest first)
        bad_set = set(bad)
        placed = [(i, r) for i, r in enumerate(routes) if i not in bad_set and r.ok]
        for j in sorted(bad, key=lambda j: routes[j].cost):
            counts = problem.keepout(j, placed)
            penalty = [np.where(counts[k] > 0, np.inf, 0.0) for k in range(3)]
            r = problem.route(j, penalty=penalty)
            if not r.ok:
                r.error = f"no conflict-free path ({r.error})"
            routes[j] = r
            if r.ok:
                placed.append((j, r))
            fallback.append(j)
        say(f"sequential fallback for {len(fallback)} pipe(s)")
    info = dict(lattice=lat.shape, nodes=lat.n_nodes, rounds=rounds, fallback=fallback,
                seconds=time.perf_counter() - t0)
    return routes, info
