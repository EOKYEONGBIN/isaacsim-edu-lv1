"""Nozzle ports: where a pipe connects and which way it must leave / enter.

A nozzle prim carries, in its OWN local frame (so the port moves and turns with the equipment)
  customData "routing:portLocal"     point just outside the nozzle tip (route start / end)
  customData "routing:portDirLocal"  unit vector pointing OUT of the equipment along the nozzle
                                     axis. The pipe leaves the start nozzle and enters the end
                                     nozzle along this axis, so it finishes coaxial with the nozzle.
port_point() / port_dir() return them in world space through the nozzle's current transform.

Older scenes store world values instead (customData "routing:port" / "routing:portDir"). Those do
not follow the equipment when it is moved; localize_ports() rewrites them in the local form (the
extension does it when a scene is opened). Until then the world values are used as they are.

Scenes written before routing:portDir existed still work: for a Cylinder nozzle the direction is
taken from its axis (the end of the cylinder closer to the port). The nozzle face ("tip") is the
cylinder end on the port side; the gap port -> tip ("lead") is closed when the pipe is built, so the
pipe meets the nozzle face instead of stopping just short of it.

Directions are snapped to the nearest world axis: the router only makes axis-aligned runs.
Only the functions that take a prim or a stage read USD (pxr is imported there); the rest is plain
Python, so the solver modules can use it and stay USD-free.
"""
import math
from typing import Optional, Sequence, Tuple

PORT_LOCAL_KEY = "routing:portLocal"  # nozzle local frame (current form)
DIR_LOCAL_KEY = "routing:portDirLocal"
PORT_KEY = "routing:port"  # world frame (older scenes, see localize_ports)
DIR_KEY = "routing:portDir"
_AXIS_TOL = 0.9  # |cos| to the nearest world axis; less = not an axis-aligned nozzle

Vec3 = Tuple[float, float, float]


def _sub(a, b):
    return [a[i] - b[i] for i in range(3)]


def _dot(a, b):
    return sum(a[i] * b[i] for i in range(3))


def _norm(a):
    return math.sqrt(_dot(a, a))


def snap_axis(v) -> Optional[Vec3]:
    """Unit world axis closest to v, or None if v is ~zero or not near any axis."""
    if v is None:
        return None
    v = [float(v[i]) for i in range(3)]
    n = _norm(v)
    if n < 1e-9:
        return None
    k = max(range(3), key=lambda i: abs(v[i]))
    if abs(v[k]) / n < _AXIS_TOL:
        return None
    out = [0.0, 0.0, 0.0]
    out[k] = 1.0 if v[k] > 0 else -1.0
    return tuple(out)


def dir_index(direction) -> Optional[int]:
    """Unit axis -> astar.DIRS index (0:+X 1:-X 2:+Y 3:-Y 4:+Z 5:-Z), None for None."""
    d = snap_axis(direction)
    if d is None:
        return None
    k = max(range(3), key=lambda i: abs(d[i]))
    return 2 * k + (0 if d[k] > 0 else 1)


def _xf_cache(xf_cache=None):
    from pxr import Usd, UsdGeom

    return xf_cache if xf_cache is not None else UsdGeom.XformCache(Usd.TimeCode.Default())


def has_port(prim) -> bool:
    """Is this prim a nozzle (a port in either form)?"""
    return bool(prim) and (prim.GetCustomDataByKey(PORT_LOCAL_KEY) is not None
                           or prim.GetCustomDataByKey(PORT_KEY) is not None)


def port_point(prim, xf_cache=None) -> Optional[Vec3]:
    """World position of the nozzle's port at its current transform, or None if it has none.
    xf_cache: a UsdGeom.XformCache to share when reading many nozzles."""
    if not prim:
        return None
    local = prim.GetCustomDataByKey(PORT_LOCAL_KEY)
    if local is not None:
        from pxr import Gf

        m = _xf_cache(xf_cache).GetLocalToWorldTransform(prim)
        return tuple(float(v) for v in m.Transform(Gf.Vec3d(*[float(v) for v in local])))
    world = prim.GetCustomDataByKey(PORT_KEY)
    return tuple(float(v) for v in world) if world is not None else None


def port_dir(prim, xf_cache=None) -> Optional[Vec3]:
    """Outward nozzle axis in world space (snapped to a world axis), or None when not stored or
    the nozzle is turned off the world axes."""
    if not prim:
        return None
    local = prim.GetCustomDataByKey(DIR_LOCAL_KEY)
    if local is not None:
        from pxr import Gf

        m = _xf_cache(xf_cache).GetLocalToWorldTransform(prim)
        return snap_axis(m.TransformDir(Gf.Vec3d(*[float(v) for v in local])))
    return snap_axis(prim.GetCustomDataByKey(DIR_KEY))


def _still_on_nozzle(prim, local) -> bool:
    """For a Cylinder nozzle: does the port (in the nozzle's local frame) still sit in front of
    the nozzle tip, inside its radius? A world port written before the equipment was moved
    lands somewhere else, and must not be turned into a local one."""
    from pxr import UsdGeom

    if not prim.IsA(UsdGeom.Cylinder):
        return True  # nothing to check against
    cyl = UsdGeom.Cylinder(prim)
    k = "XYZ".index(cyl.GetAxisAttr().Get() or "Z")
    half = (cyl.GetHeightAttr().Get() or 0.0) / 2
    r = cyl.GetRadiusAttr().Get() or 0.0
    off = math.sqrt(sum(local[i] * local[i] for i in range(3) if i != k))
    axial = abs(local[k])
    eps = 1e-6 * max(1.0, half)
    return off <= r + eps and half - eps <= axial <= half + max(2 * half, 2 * r) + eps


def localize_ports(stage):
    """Rewrite world-frame ports (routing:port / routing:portDir) in each nozzle's local frame
    (routing:portLocal / routing:portDirLocal) and remove the world values, so the ports follow
    the equipment from now on. Written to the stage's edit target.

    Nozzles that already have a local port are left alone. A Cylinder nozzle whose world port
    no longer sits on it (the equipment was moved after the port was written) is not converted
    and keeps its world port. Returns (converted count, [paths not converted])."""
    from pxr import Gf, Sdf

    cache = _xf_cache()
    todo, moved = [], []
    for prim in stage.Traverse():
        world = prim.GetCustomDataByKey(PORT_KEY)
        if world is None or prim.GetCustomDataByKey(PORT_LOCAL_KEY) is not None:
            continue
        m = cache.GetLocalToWorldTransform(prim)
        if abs(m.GetDeterminant()) < 1e-12:
            moved.append(str(prim.GetPath()))
            continue
        inv = m.GetInverse()
        local = inv.Transform(Gf.Vec3d(*[float(v) for v in world]))
        if not _still_on_nozzle(prim, local):
            moved.append(str(prim.GetPath()))
            continue
        d = prim.GetCustomDataByKey(DIR_KEY)
        d_local = None
        if d is not None:
            v = inv.TransformDir(Gf.Vec3d(*[float(x) for x in d]))
            d_local = v.GetNormalized() if v.GetLength() > 1e-12 else None
        todo.append((prim, local, d_local))
    with Sdf.ChangeBlock():
        for prim, local, d_local in todo:
            prim.SetCustomDataByKey(PORT_LOCAL_KEY, local)
            if d_local is not None:
                prim.SetCustomDataByKey(DIR_LOCAL_KEY, d_local)
            prim.ClearCustomDataByKey(PORT_KEY)
            prim.ClearCustomDataByKey(DIR_KEY)
    return len(todo), moved


def port_info(prim, xf_cache=None):
    """(port, direction, lead) of a nozzle prim in world space, or None if it has no port.

    direction: outward unit axis (tuple) or None when unknown.
    lead: distance from the port back to the nozzle face along -direction (0 if unknown).
    """
    from pxr import Gf, UsdGeom

    port = port_point(prim, xf_cache)
    if port is None:
        return None
    port = list(port)
    direction = port_dir(prim, xf_cache)
    lead = 0.0
    if prim.IsA(UsdGeom.Cylinder):
        cyl = UsdGeom.Cylinder(prim)
        axis = cyl.GetAxisAttr().Get() or "Z"
        h = cyl.GetHeightAttr().Get() or 0.0
        m = _xf_cache(xf_cache).GetLocalToWorldTransform(prim)
        local = Gf.Vec3d(0, 0, 0)
        local["XYZ".index(axis)] = h / 2
        center = list(m.Transform(Gf.Vec3d(0, 0, 0)))
        end = list(m.Transform(local))
        half = _sub(end, center)
        if _norm(half) > 1e-9:
            other = _sub(center, half)
            # the cylinder end on the port side is the nozzle face
            tip = end if _norm(_sub(end, port)) <= _norm(_sub(other, port)) else other
            if direction is None:
                direction = snap_axis(_sub(tip, center))
            if direction is not None:
                gap = _sub(port, tip)
                along = _dot(gap, direction)
                off = _norm([gap[i] - direction[i] * along for i in range(3)])  # port on the axis?
                if along > 0 and off < 1e-3 * max(1.0, along):
                    lead = float(along)
    return (tuple(port), direction, lead)


def extend_to_faces(points: Sequence[Vec3], start_dir=None, start_lead=0.0, end_dir=None, end_lead=0.0):
    """Move the first / last polyline point back onto the nozzle faces (by the lead, along the
    nozzle axis). Only done when that end run already leaves the nozzle along its axis, so the
    polyline stays axis-aligned. Returns (points, added length)."""
    pts = [[float(v) for v in p] for p in points]
    added = 0.0
    if len(pts) < 2:
        return [tuple(p) for p in pts], added
    for idx, nxt, d, lead in ((0, 1, start_dir, start_lead), (-1, -2, end_dir, end_lead)):
        d = snap_axis(d)
        if d is None or not lead or lead <= 0:
            continue
        run = _sub(pts[nxt], pts[idx])  # from the marker into the route: must point out of the nozzle
        length = _norm(run)
        along = _dot(run, d)
        if length < 1e-12 or along <= 0 or abs(along - length) > 1e-6 * max(length, 1.0):
            continue
        pts[idx] = [pts[idx][i] - d[i] * lead for i in range(3)]
        added += lead
    return [tuple(p) for p in pts], added


__all__ = ["DIR_KEY", "DIR_LOCAL_KEY", "PORT_KEY", "PORT_LOCAL_KEY", "dir_index", "extend_to_faces", "has_port",
           "localize_ports", "port_dir", "port_info", "port_point", "snap_axis"]
