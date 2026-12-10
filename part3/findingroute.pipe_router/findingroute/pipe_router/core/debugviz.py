"""Write the routing process into USD as a timeline animation.

Each step is a prim under <root> whose visibility is time-sampled, so pressing Play
(or scrubbing the timeline) shows the steps one after another:

  1 영역 수집   obstacle bounding boxes (cyan wire boxes)
  2 격자화       blocked voxels (lattice nodes): red = pipe would hit, orange = clearance zone only;
                 wire boxes of both zones (red = obstacle + pipe radius, orange = + clearance)
  3 경로 탐색    cells the search visited, in visiting order (blue -> yellow)
  4 격자 경로     cheapest path through cell centers (yellow line)
  5 경로 확정    corners kept after removing straight cells (white balls)
  6 배관화       corners moved onto the markers -> real pipe geometry
"""
from typing import List, Optional, Tuple

import numpy as np
from pxr import Gf, Sdf, Usd, UsdGeom, Vt

FPS = 24
EXPLORE_BATCHES = 60
EXPLORE_FRAMES_PER_BATCH = 2

# (key, title, start frame); end of a step = start of the next
STEPS = [
    ("obstacles", "1 영역 수집", 0),
    ("voxels", "2 격자화", 48),
    ("explore", "3 경로 탐색", 96),
    ("path", "4 격자 경로", 96 + EXPLORE_BATCHES * EXPLORE_FRAMES_PER_BATCH),
    ("corners", "5 경로 확정", 96 + EXPLORE_BATCHES * EXPLORE_FRAMES_PER_BATCH + 48),
    ("pipe", "6 배관화", 96 + EXPLORE_BATCHES * EXPLORE_FRAMES_PER_BATCH + 96),
]
END_FRAME = STEPS[-1][2] + 48
_START = {k: f for k, _, f in STEPS}

CYAN = (0.1, 0.9, 1.0)
RED = (0.9, 0.15, 0.1)
ORANGE = (1.0, 0.6, 0.1)


def _visible_between(prim: Usd.Prim, first: int, last: Optional[int]):
    """Visible in frames [first, last); invisible otherwise. last=None -> stays visible."""
    attr = UsdGeom.Imageable(prim).CreateVisibilityAttr()
    attr.Clear()
    if first > 0:
        attr.Set(UsdGeom.Tokens.invisible, Usd.TimeCode(0))
    attr.Set(UsdGeom.Tokens.inherited, Usd.TimeCode(first))
    if last is not None:
        attr.Set(UsdGeom.Tokens.invisible, Usd.TimeCode(last))


def _color(prim_schema, rgb):
    prim_schema.CreateDisplayColorAttr(Vt.Vec3fArray([Gf.Vec3f(*rgb)]))


def _vec3f(arr) -> Vt.Vec3fArray:
    return Vt.Vec3fArray.FromNumpy(np.ascontiguousarray(arr, dtype=np.float32))


# corner i of a box = (x, y, z) picked by bits (i>>2, i>>1, i) from (lo, hi); the 12 edges
# join corners that differ in exactly one axis
_CORNER_BITS = np.array([[(i >> 2) & 1, (i >> 1) & 1, i & 1] for i in range(8)], dtype=float)
_EDGE_IDX = np.array([(i, j) for i in range(8) for j in range(i + 1, 8) if bin(i ^ j).count("1") == 1]).ravel()


def _box_edges(boxes, grow: float = 0.0) -> np.ndarray:
    """Line segment end points (2 per edge, 12 edges per box) of the boxes grown by `grow`."""
    if not len(boxes):
        return np.zeros((0, 3))
    lo = np.array([b[0] for b in boxes], dtype=float) - grow
    hi = np.array([b[1] for b in boxes], dtype=float) + grow
    corners = lo[:, None, :] + _CORNER_BITS[None] * (hi - lo)[:, None, :]  # (N, 8, 3)
    return corners[:, _EDGE_IDX].reshape(-1, 3)


def _wire(stage, path, boxes, grow, width, rgb):
    """Wire boxes (one prim), or None when there are no boxes."""
    edges = _box_edges(boxes, grow)
    if not len(edges):
        return None
    return _lines(stage, path, edges, width, rgb, [2] * (len(edges) // 2))


def _surface(b: np.ndarray) -> np.ndarray:
    """Blocked cells that touch a free cell (interior voxels are hidden anyway)."""
    free = ~b
    touch = np.zeros_like(b)
    touch[1:] |= free[:-1]
    touch[:-1] |= free[1:]
    touch[:, 1:] |= free[:, :-1]
    touch[:, :-1] |= free[:, 1:]
    touch[:, :, 1:] |= free[:, :, :-1]
    touch[:, :, :-1] |= free[:, :, 1:]
    return b & touch


def _lines(stage, path, pts, width, rgb, counts=None):
    c = UsdGeom.BasisCurves.Define(stage, path)
    c.CreateTypeAttr(UsdGeom.Tokens.linear)
    c.CreatePointsAttr(_vec3f(pts))
    c.CreateCurveVertexCountsAttr(Vt.IntArray(counts if counts is not None else [len(pts)]))
    c.CreateWidthsAttr(Vt.FloatArray([width]))
    c.SetWidthsInterpolation(UsdGeom.Tokens.constant)
    _color(c, rgb)
    return c.GetPrim()


def _points(stage, path, pts, width, colors):
    p = UsdGeom.Points.Define(stage, path)
    p.CreatePointsAttr(_vec3f(pts))
    p.CreateWidthsAttr(Vt.FloatArray([width]))
    p.SetWidthsInterpolation(UsdGeom.Tokens.constant)
    colors = np.asarray(colors, dtype=np.float32)
    if colors.ndim == 1:
        p.CreateDisplayColorAttr(Vt.Vec3fArray([Gf.Vec3f(*colors.tolist())]))
    else:
        p.CreateDisplayColorPrimvar(UsdGeom.Tokens.vertex).Set(_vec3f(colors))
    return p.GetPrim()


def _gradient(t: np.ndarray) -> np.ndarray:
    """0 -> blue, 0.5 -> magenta, 1 -> yellow."""
    stops = np.array([[0.15, 0.35, 1.0], [0.85, 0.2, 0.75], [1.0, 0.9, 0.1]])
    x = np.clip(t, 0, 1) * 2
    i = np.minimum(x.astype(int), 1)
    f = (x - i)[:, None]
    return stops[i] * (1 - f) + stops[i + 1] * f


def _geometry(trace: dict):
    """(grid shape, cells -> world points, size for markers) for a voxel grid or a lattice."""
    lat = trace.get("lattice")
    if lat is not None:
        return lat.shape, lat.world_many, float(trace["unit"])
    grid = trace["grid"]
    return grid.shape, (lambda cells: grid.origin + (np.asarray(cells) + 0.5) * grid.res), float(np.min(grid.res))


def write_debug(stage: Usd.Stage, root: str, trace: dict, pipe_path: Optional[str] = None,
                fps: int = FPS) -> List[Tuple[str, int]]:
    """Author the step-by-step visualization. Returns [(title, start_frame), ...]."""
    if stage.GetPrimAtPath(root):
        stage.RemovePrim(root)
    UsdGeom.Xform.Define(stage, root)
    shape, to_world, res = _geometry(trace)  # res: marker / line sizes
    cube_size = res * (0.45 if "lattice" in trace else 0.9)  # lattice nodes are points, keep them small
    line_w = res * 0.12

    # 1. obstacle boxes
    prim = _wire(stage, f"{root}/S1_Obstacles", trace["boxes"], 0.0, line_w, CYAN)
    if prim:
        _visible_between(prim, _START["obstacles"], _START["voxels"])

    # 2a. the zones the cubes sample, as wire boxes: obstacle grown by the pipe radius
    #     (red, physical collision) and by radius + clearance (orange, clearance zone).
    #     The lattice rarely has nodes inside the thin band between the two, so the cubes
    #     alone mostly show red; these boxes show where the band really is.
    r = trace.get("pipe_radius")
    if r is not None:
        for name, grow, rgb in (("S2_HardZone", r, RED), ("S2_ClearanceZone", r + trace.get("clearance", 0.0), ORANGE)):
            prim = _wire(stage, f"{root}/{name}", trace["boxes"], grow, line_w * 0.6, rgb)
            if prim:
                _visible_between(prim, _START["voxels"], _START["path"])

    # 2. voxels (shown through exploration so walls stay readable)
    blocked, hard = trace["blocked"], trace["hard"]
    surf = _surface(blocked)
    # Hide layers that are almost fully blocked (floor / ceiling slabs): they would cover
    # the whole room in red and hide everything else. They are still obstacles for routing.
    up = 1 if UsdGeom.GetStageUpAxis(stage) == UsdGeom.Tokens.y else 2
    other = tuple(a for a in range(3) if a != up)
    slab = blocked.mean(axis=other) > 0.9
    sl = [slice(None)] * 3
    sl[up] = slab
    surf[tuple(sl)] = False
    idx = np.argwhere(surf)
    centers = to_world(idx)
    is_hard = hard[surf]
    inst = UsdGeom.PointInstancer.Define(stage, f"{root}/S2_Voxels")
    protos = []
    for name, rgb in (("Hard", RED), ("Clearance", ORANGE)):
        cube = UsdGeom.Cube.Define(stage, f"{root}/S2_Voxels/Prototypes/{name}")
        cube.CreateSizeAttr(cube_size)
        cube.CreateExtentAttr([Gf.Vec3f(-cube_size / 2), Gf.Vec3f(cube_size / 2)])
        _color(cube, rgb)
        protos.append(cube.GetPath())
    inst.CreatePrototypesRel().SetTargets(protos)
    inst.CreatePositionsAttr(_vec3f(centers))
    inst.CreateProtoIndicesAttr(Vt.IntArray.FromNumpy(np.where(is_hard, 0, 1).astype(np.int32)))
    _visible_between(inst.GetPrim(), _START["voxels"], _START["path"])

    # 3. search exploration, in visiting order, split into batches that appear one by one
    flat = np.asarray(trace["expanded"], dtype=np.int64)
    _, first = np.unique(flat, return_index=True)
    order = flat[np.sort(first)]  # unique cells, first-visit order
    cells = np.stack(np.unravel_index(order, shape), axis=1)
    pts = to_world(cells) if len(cells) else np.zeros((0, 3))
    colors = _gradient(np.linspace(0, 1, len(pts)) if len(pts) > 1 else np.zeros(1))
    UsdGeom.Xform.Define(stage, f"{root}/S3_Explore")
    for b, sl in enumerate(np.array_split(np.arange(len(pts)), EXPLORE_BATCHES)):
        if len(sl) == 0:
            continue
        p = _points(stage, f"{root}/S3_Explore/Batch_{b:03d}", pts[sl], res * 0.35, colors[sl])
        _visible_between(p, _START["explore"] + b * EXPLORE_FRAMES_PER_BATCH, _START["corners"])

    # 4. raw grid path through cell centers
    raw = to_world(np.array(trace["path"]))
    prim = _lines(stage, f"{root}/S4_GridPath", raw, res * 0.3, (1.0, 0.9, 0.1))
    _visible_between(prim, _START["path"], _START["pipe"])

    # 5. corners after simplification (still on the grid)
    corner_pts = to_world(np.array(trace["corners"]))
    prim = _points(stage, f"{root}/S5_Corners", corner_pts, res * 0.9, (1.0, 1.0, 1.0))
    _visible_between(prim, _START["corners"], _START["pipe"])

    # 6. the real pipe (corners moved onto the markers) appears
    if pipe_path and stage.GetPrimAtPath(pipe_path):
        _visible_between(stage.GetPrimAtPath(pipe_path), _START["pipe"], None)

    stage.SetStartTimeCode(0)
    stage.SetEndTimeCode(END_FRAME)
    stage.SetTimeCodesPerSecond(fps)
    return [(title, f) for _, title, f in STEPS]


def stats(trace: dict) -> str:
    shape, _, _ = _geometry(trace)
    kind = "하난 격자" if "lattice" in trace else "격자"
    n_cells = shape[0] * shape[1] * shape[2]
    n_visit = len(set(trace["expanded"]))
    return (f"장애물 {len(trace['boxes'])}개 | {kind} {shape[0]}x{shape[1]}x{shape[2]} "
            f"({n_cells:,}칸, 막힘 {int(trace['blocked'].sum()):,}칸) | "
            f"탐색 {n_visit:,}칸 ({100 * n_visit / max(n_cells, 1):.1f}%) | "
            f"격자 경로 {len(trace['path'])}칸 → 꺾임점 포함 {len(trace['corners'])}점")


def clear_debug(stage: Usd.Stage, root: str, pipes_root: str):
    """Remove the visualization and make every routed pipe permanently visible again."""
    if stage.GetPrimAtPath(root):
        stage.RemovePrim(root)
    pipes = stage.GetPrimAtPath(pipes_root)
    if pipes:
        for p in pipes.GetChildren():
            attr = UsdGeom.Imageable(p).GetVisibilityAttr()
            if attr and attr.GetNumTimeSamples():
                attr.Clear()
