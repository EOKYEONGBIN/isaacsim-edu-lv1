"""Stored routes: reuse an earlier result while the scene still allows it.

After a multi-pipe solve the extension stores, per marker pair, the route polyline and what it was
computed for (marker positions, nozzle axes, pipe size, routing settings) as prims under a cache
root. Placing the suggested routes again reuses a stored route when
  - its ends, nozzle axes, pipe size and settings are unchanged (CachedRoute.matches), and
  - it is still clear (route_clear): checked against the current obstacle boxes with the router's
    own rules, and against the other reused routes.
Only the others are routed again, around the reused ones (scene.solve_cached).

route_clear() is pure numpy; read() / write() use USD (pxr is imported there).
"""
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from .lattice import grow_keepout

Vec3 = Tuple[float, float, float]
_BIG = 1e12


# ----------------------------------------------------------------------------- clearance check
def _inside(a, b, k, lo, hi, eps) -> Optional[Tuple[float, float]]:
    """Part of the segment a-b (along axis k) strictly inside the open box (lo, hi), as an
    interval of the k coordinate, or None. Touching a face is allowed, as in the lattice."""
    for i in range(3):
        if i != k and not (lo[i] + eps < a[i] < hi[i] - eps):
            return None
    s0, s1 = min(a[k], b[k]), max(a[k], b[k])
    if s1 - s0 <= eps:
        return (s0, s0) if lo[k] + eps < s0 < hi[k] - eps else None
    t0, t1 = max(s0, lo[k]), min(s1, hi[k])
    return (t0, t1) if t1 - t0 > eps else None


def _covered(iv, allowed, eps) -> bool:
    """True if the closed interval iv lies inside the union of the `allowed` intervals."""
    t0, t1 = iv
    cur, touched = t0, False
    for a, b in sorted(allowed):
        if a > cur + eps:
            break
        if b >= cur - eps:
            cur, touched = max(cur, b), True
            if cur >= t1 - eps:
                return True
    return touched and cur >= t1 - eps


def _hits(a, b, k, lo, hi, allowed, eps) -> bool:
    """Does the segment enter any of the boxes (arrays lo, hi of shape (n, 3)) outside `allowed`?"""
    if not len(lo):
        return False
    smin, smax = np.minimum(a, b), np.maximum(a, b)
    near = np.all((lo < smax + eps) & (hi > smin - eps), axis=1)
    for i in np.flatnonzero(near):
        iv = _inside(a, b, k, lo[i], hi[i], eps)
        if iv is not None and not _covered(iv, allowed, eps):
            return True
    return False


def route_clear(points: Sequence[Vec3], spec, boxes, cfg, others: Sequence = ()) -> bool:
    """Would the router still accept this polyline for `spec` (negotiate.PipeSpec)?

    Same rules as the lattice search (negotiate.LatticeProblem):
      - obstacle boxes grown by radius + clearance, only by the radius within `reach` of the
        pipe's own markers, and the first / last run may leave its marker straight through
        anything for `reach` (the nozzle and its equipment)
      - nothing above cfg.max_height - radius
      - nothing in the pipe's own keep-out zones (spec.keepout, see lattice.grow_keepout)
      - others: [(points, radius)] of other pipes, keep-out r_i + r + clearance
        (r_i + r near this pipe's markers).
    cfg: negotiate.LatticeConfig.
    """
    pts = [np.asarray(p, dtype=float) for p in points]
    if len(pts) < 2:
        return False
    r, c = float(spec.radius), float(cfg.clearance)
    reach = r + c + float(cfg.unit)
    s, e = np.asarray(spec.start, dtype=float), np.asarray(spec.end, dtype=float)
    scale = max(1.0, float(np.max(np.abs(np.concatenate(pts)))))
    eps = 1e-6 * scale
    if np.max(np.abs(pts[0] - s)) > 1e3 * eps or np.max(np.abs(pts[-1] - e)) > 1e3 * eps:
        return False

    blo = np.array([b[0] for b in boxes], dtype=float).reshape(-1, 3)
    bhi = np.array([b[1] for b in boxes], dtype=float).reshape(-1, 3)
    hard = [blo - r, bhi + r]
    soft = [blo - r - c, bhi + r + c]
    if cfg.max_height is not None:
        top_lo = np.full((1, 3), -_BIG)
        top_lo[0, cfg.vertical_axis] = cfg.max_height - r
        top_hi = np.full((1, 3), _BIG)
        hard = [np.vstack([hard[0], top_lo]), np.vstack([hard[1], top_hi])]
        soft = [np.vstack([soft[0], top_lo]), np.vstack([soft[1], top_hi])]
    zones = grow_keepout(getattr(spec, "keepout", ()), r, cfg.vertical_axis)
    if zones:
        z_lo = np.array([z[0] for z in zones]).reshape(-1, 3)
        z_hi = np.array([z[1] for z in zones]).reshape(-1, 3)
        hard = [np.vstack([hard[0], z_lo]), np.vstack([hard[1], z_hi])]
        soft = [np.vstack([soft[0], z_lo]), np.vstack([soft[1], z_hi])]
    pipes_soft, pipes_hard = [], []
    for o_pts, o_r in others:
        o = [np.asarray(p, dtype=float) for p in o_pts]
        for p, q in zip(o, o[1:]):
            lo, hi = np.minimum(p, q), np.maximum(p, q)
            pipes_soft.append((lo - o_r - r - c, hi + o_r + r + c))
            pipes_hard.append((lo - o_r - r, hi + o_r + r))
    as_arrays = lambda bs: (np.array([b[0] for b in bs]).reshape(-1, 3),  # noqa: E731
                            np.array([b[1] for b in bs]).reshape(-1, 3))
    pipes_soft, pipes_hard = as_arrays(pipes_soft), as_arrays(pipes_hard)

    last = len(pts) - 2
    for n, (a, b) in enumerate(zip(pts, pts[1:])):
        k = int(np.argmax(np.abs(b - a)))
        # parts of this segment near a marker: [m_k - reach, m_k + reach] if it passes that close
        regions = [(m[k] - reach, m[k] + reach) for m in (s, e)
                   if all(abs(a[i] - m[i]) <= reach + eps for i in range(3) if i != k)]
        escape = ([(s[k] - reach, s[k] + reach)] if n == 0 else []) + \
                 ([(e[k] - reach, e[k] + reach)] if n == last else [])
        if _hits(a, b, k, *hard, escape, eps) or _hits(a, b, k, *soft, escape + regions, eps):
            return False
        if _hits(a, b, k, *pipes_hard, [], eps) or _hits(a, b, k, *pipes_soft, regions, eps):
            return False
    return True


# ----------------------------------------------------------------------------- USD storage
@dataclass
class CachedRoute:
    name: str
    key: str  # routing settings the route was made with
    size_a: int
    start: Vec3
    end: Vec3
    start_dir: Optional[Vec3]
    end_dir: Optional[Vec3]
    points: List[Vec3]
    keepout: str = ""  # keepout_key() of the zones the route was made with

    def matches(self, spec, size_a: int, key: str, tol: float) -> bool:
        """Same ends, nozzle axes, pipe size, keep-out zones and settings as `spec`
        (negotiate.PipeSpec)? A route made before a zone was added or removed is routed again."""
        def same(p, q):
            if p is None or q is None:
                return p is None and q is None
            return max(abs(float(p[i]) - float(q[i])) for i in range(3)) <= tol
        return (self.key == key and self.size_a == int(size_a) and same(self.start, spec.start)
                and same(self.end, spec.end) and same(self.start_dir, spec.start_dir)
                and same(self.end_dir, spec.end_dir)
                and self.keepout == keepout_key(getattr(spec, "keepout", ())))


def keepout_key(zones) -> str:
    """Stable text of a pipe's keep-out zones (stage units, rounded to 0.1 mm at meter scale)."""
    return ";".join(",".join(f"{float(v):.4f}" for corner in z for v in corner) for z in zones)


def settings_key(res_m: float, clearance_m: float, bend: float, vertical: float) -> str:
    """The routing settings a stored route depends on (UI values: meters / plain numbers)."""
    return "res={:g};clearance={:g};bend={:g};vertical={:g}".format(res_m, clearance_m, bend, vertical)


def prim_name(route_name: str) -> str:
    name = re.sub(r"[^A-Za-z0-9_]", "_", route_name) or "Route"
    return "R_" + name if name[0].isdigit() else name


def _vec(v) -> Optional[Vec3]:
    return None if v is None else tuple(float(x) for x in v)


def read(stage, root: str) -> Dict[str, CachedRoute]:
    """{prim name: CachedRoute} of every complete entry under root."""
    prim = stage.GetPrimAtPath(root)
    out = {}
    if not prim:
        return out
    for p in prim.GetChildren():
        def get(name):
            attr = p.GetAttribute(name)
            return attr.Get() if attr and attr.HasValue() else None
        vals = {n: get(f"cache:{n}") for n in ("route", "key", "sizeA", "start", "end", "points",
                                               "startDir", "endDir", "keepout")}
        if any(vals[n] is None for n in ("key", "sizeA", "start", "end", "points")):
            continue
        dirs = [_vec(vals[n]) for n in ("startDir", "endDir")]
        dirs = [None if d is None or max(abs(x) for x in d) < 0.5 else d for d in dirs]
        out[p.GetName()] = CachedRoute(vals["route"] or p.GetName(), vals["key"], int(vals["sizeA"]),
                                       _vec(vals["start"]), _vec(vals["end"]), dirs[0], dirs[1],
                                       [_vec(q) for q in vals["points"]], vals["keepout"] or "")
    return out


def write(stage, root: str, spec, points: Sequence[Vec3], size_a: int, key: str) -> str:
    """Store one route (the solver's polyline, before extend_to_faces) under root."""
    from pxr import Gf, Sdf, UsdGeom, Vt

    UsdGeom.Scope.Define(stage, root)
    path = f"{root}/{prim_name(spec.name)}"
    prim = UsdGeom.Scope.Define(stage, path).GetPrim()
    T = Sdf.ValueTypeNames

    def put(name, vtype, value):
        prim.CreateAttribute(f"cache:{name}", vtype, custom=True).Set(value)

    put("route", T.String, str(spec.name))
    put("key", T.String, key)
    put("sizeA", T.Int, int(size_a))
    put("start", T.Double3, Gf.Vec3d(*spec.start))
    put("end", T.Double3, Gf.Vec3d(*spec.end))
    put("startDir", T.Double3, Gf.Vec3d(*(spec.start_dir or (0, 0, 0))))
    put("endDir", T.Double3, Gf.Vec3d(*(spec.end_dir or (0, 0, 0))))
    put("keepout", T.String, keepout_key(getattr(spec, "keepout", ())))
    put("points", T.Double3Array, Vt.Vec3dArray([Gf.Vec3d(*p) for p in points]))
    return path


__all__ = ["CachedRoute", "keepout_key", "prim_name", "read", "route_clear", "settings_key", "write"]
