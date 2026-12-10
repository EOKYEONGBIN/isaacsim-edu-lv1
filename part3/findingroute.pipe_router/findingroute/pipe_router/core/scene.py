"""USD scene -> occupancy grid, and route orchestration.

Depends only on pxr (USD) + numpy, so it runs inside Omniverse Kit and in plain Python.
All lengths passed in are in STAGE UNITS (convert from meters with metersPerUnit first).
"""
import math
import time
from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Sequence, Tuple

import numpy as np
from pxr import Gf, Kind, Sdf, Usd, UsdGeom

from .astar import RouteError, astar, simplify
from .lattice import grow_keepout
from .negotiate import LatticeConfig, LatticeProblem, PipeRoute, PipeSpec, route_negotiated
from .ports import dir_index
from .routecache import route_clear

Vec3 = Tuple[float, float, float]


@dataclass
class Grid:
    origin: np.ndarray  # world position of the grid's min corner
    res: np.ndarray  # cell size per axis (each axis is stretched a little so both markers sit on cell centers)
    shape: Tuple[int, int, int]
    aligned: Tuple[bool, bool, bool] = (True, True, True)  # end marker on a cell center along this axis

    def to_cell(self, p: Sequence[float]) -> Tuple[int, int, int]:
        c = np.floor((np.asarray(p, dtype=float) - self.origin) / self.res).astype(int)
        c = np.clip(c, 0, np.asarray(self.shape) - 1)
        return tuple(int(v) for v in c)

    def to_world(self, cell: Sequence[int]) -> Vec3:
        w = self.origin + (np.asarray(cell, dtype=float) + 0.5) * self.res
        return tuple(float(v) for v in w)


@dataclass
class RouteResult:
    points: List[Vec3]  # world-space corner points (start, bends..., end)
    length: float  # stage units
    bends: int
    snapped: List[str] = field(default_factory=list)  # warnings about moved endpoints


def collect_obstacle_boxes(
    stage: Usd.Stage, root_path: str, exclude_paths: Iterable[str], merge_assets: bool = True
) -> List[Tuple[np.ndarray, np.ndarray]]:
    """World-space axis-aligned boxes of the visible geometry under root_path.

    merge_assets: a referenced/payloaded asset (e.g. a SimReady package with thousands of meshes)
    becomes ONE box around everything it brings in. Prims the scene itself defines under the asset
    (e.g. nozzles added next to the package) stay separate boxes. Referenced assemblies/groups
    (a whole room or building) are not merged. False -> one box per Gprim.
    """
    excludes = [Sdf.Path(p.strip()) for p in exclude_paths if p.strip()]
    root = stage.GetPrimAtPath(root_path)
    if not root or not root.IsValid():
        raise RouteError(f"obstacle root '{root_path}' not found")
    # Purposes default/render: the asset's proxy/guide shapes are not obstacles. No extentsHint:
    # a package's authored hint would ignore what the scene hides inside it.
    cache = UsdGeom.BBoxCache(
        Usd.TimeCode.Default(), [UsdGeom.Tokens.default_, UsdGeom.Tokens.render], useExtentsHint=False
    )
    layers = stage.GetLayerStack(includeSessionLayers=True)
    children = Usd.TraverseInstanceProxies(Usd.PrimDefaultPredicate)
    boxes = []

    def bound_without(prim, skip):
        """World-aligned range of prim and its descendants, leaving out the subtrees in skip."""
        path = prim.GetPath()
        if not any(s.HasPrefix(path) for s in skip):
            return cache.ComputeWorldBound(prim).ComputeAlignedRange()
        rng = Gf.Range3d()
        for child in prim.GetFilteredChildren(children):
            if child.GetPath() not in skip:
                rng.UnionWith(bound_without(child, skip))
        return rng

    def add(rng):
        if rng.IsEmpty():
            return
        lo, hi = np.array(rng.GetMin(), dtype=float), np.array(rng.GetMax(), dtype=float)
        if not (np.all(np.isfinite(lo)) and np.all(np.isfinite(hi))):
            return
        if np.any(hi - lo > 1e6):
            return  # skip infinite planes etc.
        boxes.append((lo, hi))

    def walk(top):
        # Imported assets (e.g. from the Omniverse asset library) are often instanceable:
        # their meshes live under instance proxies, which the default traversal skips.
        it = iter(Usd.PrimRange(top, Usd.TraverseInstanceProxies(Usd.PrimDefaultPredicate)))
        for prim in it:
            path = prim.GetPath()
            if any(path.HasPrefix(ex) for ex in excludes):
                it.PruneChildren()
                continue
            if prim.IsA(UsdGeom.Imageable):
                if UsdGeom.Imageable(prim).ComputeVisibility() == UsdGeom.Tokens.invisible:
                    it.PruneChildren()
                    continue
            if merge_assets and prim != top and _is_asset(prim):
                it.PruneChildren()
                own = _scene_defined_children(layers, path)
                skip = set(own) | {ex for ex in excludes if ex.HasPrefix(path)}
                add(bound_without(prim, skip))
                for p in own:
                    walk(stage.GetPrimAtPath(p))
                continue
            if prim.IsA(UsdGeom.Gprim):
                add(cache.ComputeWorldBound(prim).ComputeAlignedRange())

    walk(root)
    return boxes


def _is_asset(prim) -> bool:
    """A prim that brings in a whole asset by reference/payload (not an assembly of assets)."""
    if not (prim.HasAuthoredReferences() or prim.HasAuthoredPayloads()) or prim.IsInstanceProxy():
        return False
    kind = Usd.ModelAPI(prim).GetKind()
    return not (kind and (Kind.Registry.IsA(kind, Kind.Tokens.assembly) or Kind.Registry.IsA(kind, Kind.Tokens.group)))


def _scene_defined_children(layers, asset_path):
    """Topmost prims under asset_path that the scene's own layers *define* (not just override):
    those were added next to the asset (nozzles, markers...) and are not part of its box."""
    found = set()

    def visit(spec):
        for child in spec.nameChildren:
            if child.specifier == Sdf.SpecifierDef:
                found.add(child.path)
            else:
                visit(child)

    for layer in layers:
        spec = layer.GetPrimAtPath(asset_path)
        if spec:
            visit(spec)
    # keep only the topmost of nested paths
    return sorted(p for p in found if not any(p != q and p.HasPrefix(q) for q in found))


def _rasterize(blocked: np.ndarray, grid: Grid, boxes, inflate: float):
    shape = np.asarray(grid.shape)
    for lo, hi in boxes:
        a = np.ceil((lo - inflate - grid.origin) / grid.res - 0.5).astype(int)
        b = np.floor((hi + inflate - grid.origin) / grid.res - 0.5).astype(int)
        a = np.maximum(a, 0)
        b = np.minimum(b, shape - 1)
        if np.any(b < a):
            continue
        blocked[a[0] : b[0] + 1, a[1] : b[1] + 1, a[2] : b[2] + 1] = True


def build_grids(boxes, endpoints: Sequence[Vec3], res: float, pipe_radius: float, clearance: float, pad: float):
    """Return (grid, hard, soft).

    hard: obstacles inflated by pipe radius only (pipe would physically collide).
    soft: obstacles inflated by pipe radius + clearance (what normal routing must respect).
    """
    pts = [np.asarray(p, dtype=float) for p in endpoints]
    los = [b[0] for b in boxes] + pts
    his = [b[1] for b in boxes] + pts
    lo = np.min(los, axis=0) - pad
    hi = np.max(his, axis=0) + pad
    # Per axis, pick a cell size <= res that divides the start->end distance, and put the
    # start on a cell center: then both markers are exact cell centers and the grid path
    # needs no correction afterwards (corrections would change run lengths).
    s, e = pts[0], pts[-1]
    cell = np.full(3, float(res))
    aligned = [True, True, True]
    for k in range(3):
        delta = abs(e[k] - s[k])
        if delta >= res / 2:
            cell[k] = delta / math.ceil(delta / res - 1e-9)
        elif delta > 1e-9 * max(res, 1.0):
            aligned[k] = False  # too close to align; the end is off-center by < res/2
    first = np.ceil((s - lo) / cell - 0.5)
    origin = s - (first + 0.5) * cell
    shape = tuple(int(v) for v in np.maximum(np.ceil((hi - origin) / cell), 1))
    n_cells = shape[0] * shape[1] * shape[2]
    if n_cells > 40_000_000:
        raise RouteError(f"grid too large ({shape}, {n_cells:,} cells); increase the resolution value")
    grid = Grid(origin=origin, res=cell, shape=shape, aligned=tuple(aligned))
    hard = np.zeros(shape, dtype=bool)
    soft = np.zeros(shape, dtype=bool)
    _rasterize(hard, grid, boxes, pipe_radius)
    _rasterize(soft, grid, boxes, pipe_radius + clearance)
    return grid, hard, soft


def route(
    stage: Usd.Stage,
    start: Vec3,
    end: Vec3,
    root_path: str = "/World",
    exclude_paths: Iterable[str] = (),
    res: float = 0.2,
    pipe_radius: float = 0.05,
    clearance: float = 0.1,
    bend_cost: float = 5.0,
    vertical_cost: float = 1.0,
    pad: float = 0.5,
    trace: Optional[dict] = None,
    max_height: Optional[float] = None,
    min_run: float = 0.0,
    min_end: float = 0.0,
    method: str = "hanan",
    max_gap: Optional[float] = None,
    start_dir: Optional[Vec3] = None,
    end_dir: Optional[Vec3] = None,
    keepout: Sequence = (),
) -> RouteResult:
    """Route one pipe from start to end through the stage. Lengths in stage units.

    method: "hanan" = non-uniform lattice on the obstacle faces (exact, see lattice.py),
            "voxel" = uniform voxel grid of size `res`.
    max_gap (hanan): widest spacing between lattice lines (default 2.5 * res).
    res is also the cost unit: bend_cost is measured in multiples of res.

    pipe_radius: collision radius (for flanged models: the flange radius).
    min_run: shortest straight run between two bends (two elbow legs). 0 = no limit.
    min_end: shortest first/last run (one elbow leg). Elbows are never deformed, so
             routes that cannot satisfy these are not considered.

    max_height: the pipe may not go above this height (up-axis coordinate). None -> use the
    scene hint customLayerData["routing:maxHeight"] (in meters) if present, else unlimited.
    start_dir / end_dir: outward axis of the nozzle at each end (e.g. (0, 0, 1)); the pipe leaves
    the start / enters the end along it. None = any direction (see ports.py).
    keepout: boxes ((lo), (hi)) this pipe's body may not enter (PipeSpec.keepout, zones.py).
    If `trace` is a dict, intermediate data of every step is stored in it for visualization.
    """
    boxes, vertical_axis, max_height = prepare_one(stage, root_path, exclude_paths, max_height)
    return route_boxes(boxes, start, end, vertical_axis, max_height, res=res, pipe_radius=pipe_radius,
                       clearance=clearance, bend_cost=bend_cost, vertical_cost=vertical_cost, pad=pad,
                       trace=trace, min_run=min_run, min_end=min_end, method=method, max_gap=max_gap,
                       start_dir=start_dir, end_dir=end_dir, keepout=keepout)


def prepare_one(stage, root_path="/World", exclude_paths=(), max_height: Optional[float] = None):
    """Read everything route_boxes() needs from the stage: (boxes, vertical_axis, max_height)."""
    return (collect_obstacle_boxes(stage, root_path, exclude_paths), _vertical_axis(stage),
            _resolve_max_height(stage, max_height))


def route_boxes(
    boxes,
    start: Vec3,
    end: Vec3,
    vertical_axis: int,
    max_height: Optional[float],
    res: float = 0.2,
    pipe_radius: float = 0.05,
    clearance: float = 0.1,
    bend_cost: float = 5.0,
    vertical_cost: float = 1.0,
    pad: float = 0.5,
    trace: Optional[dict] = None,
    min_run: float = 0.0,
    min_end: float = 0.0,
    method: str = "hanan",
    max_gap: Optional[float] = None,
    start_dir: Optional[Vec3] = None,
    end_dir: Optional[Vec3] = None,
    keepout: Sequence = (),
) -> RouteResult:
    """route() on already collected obstacle boxes. No USD access, so it can run off the main thread."""
    if method == "hanan":
        return _route_hanan(boxes, start, end, res, pipe_radius, clearance, bend_cost, vertical_axis,
                            vertical_cost, pad, trace, max_height, min_run, min_end, max_gap,
                            start_dir, end_dir, keepout)
    grid, hard, soft = build_grids(boxes, [start, end], res, pipe_radius, clearance, pad)
    zones = grow_keepout(keepout, pipe_radius, vertical_axis)
    _rasterize(hard, grid, zones, 0.0)  # in hard too: the endpoint relaxing must not open them
    _rasterize(soft, grid, zones, 0.0)
    if max_height is not None:
        centers = grid.origin[vertical_axis] + (np.arange(grid.shape[vertical_axis]) + 0.5) * grid.res[vertical_axis]
        too_high = centers + pipe_radius > max_height
        sl = [slice(None)] * 3
        sl[vertical_axis] = too_high
        hard[tuple(sl)] = True
        soft[tuple(sl)] = True
    blocked = soft.copy()

    # Endpoints usually sit right on equipment (nozzles), i.e. inside the clearance zone.
    # Near each endpoint, only enforce the hard (physical) collision grid; the pipe may also
    # leave the start / enter the end straight through hard-blocked cells (nozzle direction).
    cmin = float(np.min(grid.res))
    reach = int(math.ceil((pipe_radius + clearance + res) / cmin)) + 1
    cells = []
    for p in (start, end):
        c = grid.to_cell(p)
        sl = tuple(slice(max(c[i] - reach, 0), c[i] + reach + 1) for i in range(3))
        blocked[sl] = hard[sl]
        cells.append(c)

    def cells_for(length, extra):
        return [int(math.ceil(length / grid.res[k] - 1e-6)) + (0 if grid.aligned[k] or length <= 0 else extra)
                for k in range(3)]

    expanded = [] if trace is not None else None
    try:
        path = astar(blocked, cells[0], cells[1], bend_cost=bend_cost,
                     vertical_axis=vertical_axis, vertical_cost=vertical_cost, expanded=expanded,
                     min_run=cells_for(min_run, 1), min_end=cells_for(min_end, 1),
                     endpoint_reach=reach, start_dir=dir_index(start_dir),
                     goal_dir=None if dir_index(end_dir) is None else dir_index(end_dir) ^ 1)
    except RouteError as e:
        inside = [n for n, c in zip(("start", "end"), cells) if hard[c]]
        if inside and "no path" in str(e):
            raise RouteError(f"{e} ({' and '.join(inside)} marker is inside equipment; "
                             "the pipe must be able to leave it in a straight line)") from None
        raise
    corners = simplify(path)
    tol = (reach + 1) * float(np.max(grid.res))
    points = connect_endpoints([grid.to_world(c) for c in corners], start, end, grid, blocked, hard, tol)
    _check_runs(points, min_run, min_end)
    length =float(sum(np.linalg.norm(np.subtract(b, a)) for a, b in zip(points, points[1:])))
    if trace is not None:
        trace.update(boxes=boxes, grid=grid, hard=hard, blocked=blocked, expanded=expanded,
                     path=path, corners=corners, points=points, start=start, end=end,
                     pipe_radius=pipe_radius, clearance=clearance)
    return RouteResult(points=points, length=length, bends=max(len(points) - 2, 0))


def _vertical_axis(stage) -> int:
    return 1 if UsdGeom.GetStageUpAxis(stage) == UsdGeom.Tokens.y else 2


def _resolve_max_height(stage, max_height: Optional[float]) -> Optional[float]:
    """None -> scene hint customLayerData["routing:maxHeight"] (meters), else unlimited."""
    if max_height is not None:
        return max_height
    # strongest layer first: works when the scene is opened directly or used as a sublayer
    for layer in stage.GetLayerStack(includeSessionLayers=False):
        hint = layer.customLayerData.get("routing:maxHeight")
        if hint is not None:
            return float(hint) / (UsdGeom.GetStageMetersPerUnit(stage) or 1.0)
    return None


def _route_hanan(boxes, start, end, res, pipe_radius, clearance, bend_cost, vertical_axis,
                 vertical_cost, pad, trace, max_height, min_run, min_end, max_gap,
                 start_dir=None, end_dir=None, keepout=()) -> RouteResult:
    cfg = LatticeConfig(unit=res, clearance=clearance, bend_cost=bend_cost, vertical_axis=vertical_axis,
                        vertical_cost=vertical_cost, pad=pad, max_gap=max_gap, max_height=max_height)
    spec = PipeSpec(tuple(start), tuple(end), pipe_radius, min_run, min_end,
                    start_dir=start_dir, end_dir=end_dir, keepout=tuple(keepout))
    problem = LatticeProblem(boxes, [spec], cfg)
    expanded = [] if trace is not None else None
    r = problem.route(0, expanded=expanded)
    if not r.ok:
        _, _, hard = problem.static_masks(0)
        inside = [n for n, p in (("start", start), ("end", end)) if hard[problem.lat.node(p)]]
        if inside and "no path" in r.error:
            raise RouteError(f"{r.error} ({' and '.join(inside)} marker is inside equipment; "
                             "the pipe must be able to leave it in a straight line)")
        raise RouteError(r.error)
    points = _cleanup(r.points)
    _check_runs(points, min_run, min_end)
    if trace is not None:
        nodes, _, hard = problem.static_masks(0)
        trace.update(boxes=boxes, lattice=problem.lat, unit=res, hard=hard, blocked=nodes,
                     expanded=expanded, path=r.cells, corners=simplify(r.cells), points=points,
                     start=start, end=end, pipe_radius=pipe_radius, clearance=clearance)
    return RouteResult(points=points, length=r.length, bends=max(len(points) - 2, 0))


def route_many(
    stage: Usd.Stage,
    specs: Sequence[PipeSpec],
    root_path: str = "/World",
    exclude_paths: Iterable[str] = (),
    res: float = 0.2,
    clearance: float = 0.1,
    bend_cost: float = 5.0,
    vertical_cost: float = 1.0,
    pad: float = 0.5,
    max_height: Optional[float] = None,
    max_gap: Optional[float] = None,
    max_rounds: int = 20,
    log=None,
):
    """Route several pipes together with negotiated congestion (see negotiate.py).
    Pipes already in the stage are obstacles. Returns (list of PipeRoute, info dict)."""
    boxes, cfg = prepare_many(stage, root_path, exclude_paths, res, clearance, bend_cost,
                              vertical_cost, pad, max_height, max_gap)
    return solve_many(boxes, specs, cfg, max_rounds, log)


def prepare_many(stage, root_path="/World", exclude_paths=(), res=0.2, clearance=0.1, bend_cost=5.0,
                 vertical_cost=1.0, pad=0.5, max_height=None, max_gap=None):
    """The part of route_many that reads the stage (main thread): (obstacle boxes, config)."""
    cfg = LatticeConfig(unit=res, clearance=clearance, bend_cost=bend_cost,
                        vertical_axis=_vertical_axis(stage), vertical_cost=vertical_cost, pad=pad,
                        max_gap=max_gap, max_height=_resolve_max_height(stage, max_height))
    return collect_obstacle_boxes(stage, root_path, exclude_paths), cfg


def solve_many(boxes, specs: Sequence[PipeSpec], cfg: LatticeConfig, max_rounds: int = 20, log=None,
               fixed=None):
    """The part of route_many that does not touch USD (safe to run in a worker thread).
    fixed: {pipe index: PipeRoute} kept as they are (see route_negotiated)."""
    routes, info = route_negotiated(boxes, specs, cfg, max_rounds=max_rounds, log=log, fixed=fixed)
    for j, r in enumerate(routes):
        if r.ok and not (fixed and j in fixed):
            r.points = _cleanup(r.points)
            try:
                _check_runs(r.points, r.spec.min_run, r.spec.min_end)
            except RouteError as e:
                r.error = str(e)
    return routes, info


def solve_cached(boxes, specs: Sequence[PipeSpec], cfg: LatticeConfig, cached, max_rounds: int = 20,
                 log=None):
    """solve_many that reuses stored routes. cached: {pipe index: points of an earlier route for
    the same ends and settings}. A stored route is kept when it is still clear of the obstacles
    and of the other kept routes (routecache.route_clear); only the rest are routed, around the
    kept ones. If that leaves a pipe without a way through, everything is routed again.
    info["reused"] = indices of the kept routes. No USD: safe in a worker thread."""
    t0 = time.perf_counter()
    say = log or (lambda msg: None)
    kept = {}
    for j in sorted(cached):
        pts, spec = cached[j], specs[j]
        if not route_clear(pts, spec, boxes, cfg, [(kept[i].points, specs[i].radius) for i in kept]):
            continue
        # the keep-out rule is relaxed near each pipe's own markers: check both ways
        if not all(route_clear(kept[i].points, specs[i], (), cfg, [(pts, spec.radius)]) for i in kept):
            continue
        kept[j] = PipeRoute(spec, points=[tuple(float(v) for v in p) for p in pts], cost=0.0)
    say(f"stored routes reused: {len(kept)}/{len(specs)}")
    if len(kept) == len(specs):
        return [kept[j] for j in range(len(specs))], dict(
            lattice=None, nodes=0, rounds=0, fallback=[], reused=sorted(kept), seconds=time.perf_counter() - t0)
    routes, info = solve_many(boxes, specs, cfg, max_rounds, log, fixed=kept)
    if kept and any(not r.ok for j, r in enumerate(routes) if j not in kept):
        say("no way around the reused routes: routing every pipe again")
        kept = {}
        routes, info = solve_many(boxes, specs, cfg, max_rounds, log)
    info["reused"] = sorted(kept)
    info["seconds"] = time.perf_counter() - t0
    return routes, info


def _check_runs(points, min_run: float, min_end: float):
    """Every straight run must hold its elbow(s) at full size."""
    if len(points) <= 2 or (min_run <= 0 and min_end <= 0):
        return
    segs = [float(np.linalg.norm(np.subtract(b, a))) for a, b in zip(points, points[1:])]
    eps = 1e-6 * max(min_run, min_end, 1.0)
    for i, L in enumerate(segs):
        need = min_end if i in (0, len(segs) - 1) else min_run
        if L < need - eps:
            raise RouteError(
                f"straight run {i + 1} is {L:.3f} long but its elbows need {need:.3f}. "
                "Put the start/end markers at the same height (or offset them by at least the "
                "elbow size), or use a smaller grid size")


def _polyline_free(points, grid: Grid, occ: np.ndarray, ignore_near=(), tol: float = 0.0) -> bool:
    """True if every sample along the polyline lies in a free cell of `occ`
    (samples within `tol` of a point in `ignore_near` are not checked)."""
    step = float(np.min(grid.res)) / 4
    ign = [np.asarray(p, dtype=float) for p in ignore_near]
    for a, b in zip(points, points[1:]):
        a, b = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
        n = max(int(np.ceil(np.linalg.norm(b - a) / step)), 1)
        for t in np.linspace(0.0, 1.0, n + 1):
            q = a + (b - a) * t
            if any(np.linalg.norm(q - c) <= tol for c in ign):
                continue
            if occ[grid.to_cell(q)]:
                return False
    return True


def _stub(a, b, grid: Grid, hard: np.ndarray, tol: float) -> List[np.ndarray]:
    """Orthogonal connector a -> b (both ends included). Picks the axis order whose
    segments avoid hard (physical) collisions; the area right at `a` is not checked."""
    from itertools import permutations

    a, b = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    best = None
    for order in permutations(range(3)):
        pts, cur = [a], a.copy()
        for k in order:
            if abs(b[k] - cur[k]) > 1e-9:
                cur = cur.copy()
                cur[k] = b[k]
                pts.append(cur)
        if len(pts) == 1:
            pts.append(b.copy())
        if best is None:
            best = pts
        if _polyline_free(pts, grid, hard, ignore_near=[a], tol=tol):
            return pts
    return best


def connect_endpoints(points, start, end, grid: Grid, blocked, hard, tol: float) -> List[Vec3]:
    """Make the grid polyline start/end exactly at the markers without creating collisions.

    Preferred: slide the first/last straight runs onto the markers (no extra bends).
    If sliding one side would pass through blocked cells, that side keeps the grid path
    and gets a short local connector from the marker instead.
    """
    for shift_s, shift_e in ((True, True), (True, False), (False, True), (False, False)):
        s_t = start if shift_s else points[0]
        e_t = end if shift_e else points[-1]
        core = [np.asarray(p, dtype=float) for p in attach_endpoints(points, s_t, e_t)]
        if (shift_s or shift_e) and not _polyline_free(core, grid, blocked, ignore_near=[start, end], tol=tol):
            continue
        pre = [] if shift_s else _stub(start, core[0], grid, hard, tol)[:-1]
        post = [] if shift_e else _stub(end, core[-1], grid, hard, tol)[::-1][1:]
        return _cleanup(pre + core + post)
    raise AssertionError("unreachable")


def _cleanup(pts, eps: float = 1e-6) -> List[Vec3]:
    """Drop zero-length segments, then merge consecutive segments on the same axis."""
    pts = [np.asarray(p, dtype=float) for p in pts]
    out = [pts[0]]
    for p in pts[1:]:
        if np.linalg.norm(p - out[-1]) > eps:
            out.append(p)
    i = 1
    while i < len(out) - 1:
        a1 = int(np.argmax(np.abs(out[i] - out[i - 1])))
        a2 = int(np.argmax(np.abs(out[i + 1] - out[i])))
        if a1 == a2:
            del out[i]
        else:
            i += 1
    if len(out) == 1:
        out.append(out[0].copy())
    return [tuple(float(v) for v in p) for p in out]


def attach_endpoints(points: Sequence[Vec3], start: Vec3, end: Vec3, eps: float = 1e-6) -> List[Vec3]:
    """Move the grid polyline so it starts exactly at `start` and ends exactly at `end`.

    The grid path runs through cell centers, so it is off the markers by up to half a cell.
    For each axis k the polyline's k-coordinate is constant between segments that move along k:
      - the run before the first k-move takes start[k]
      - the run after the last k-move takes end[k]
    which keeps every segment axis-aligned. If no segment moves along k but start[k] != end[k],
    a short jog along k is appended at the end.
    """
    pts = [np.array(p, dtype=float) for p in points]
    s, e = np.asarray(start, dtype=float), np.asarray(end, dtype=float)
    if len(pts) == 1:
        pts = [pts[0].copy(), pts[0].copy()]
    axes = [int(np.argmax(np.abs(b - a))) for a, b in zip(pts, pts[1:])]
    jogs = []
    for k in range(3):
        moves = [i for i, a in enumerate(axes) if a == k]
        if not moves:
            for p in pts:
                p[k] = s[k]
            if abs(s[k] - e[k]) > eps:
                jogs.append(k)
            continue
        for p in pts[: moves[0] + 1]:
            p[k] = s[k]
        for p in pts[moves[-1] + 1 :]:
            p[k] = e[k]
    for k in jogs:
        q = pts[-1].copy()
        q[k] = e[k]
        pts.append(q)
    return _cleanup(pts, eps)
