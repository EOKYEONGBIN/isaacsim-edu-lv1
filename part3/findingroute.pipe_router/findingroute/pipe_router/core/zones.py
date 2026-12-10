"""Per-pipe keep-out zones read from the scene: equipment whose pipes may only run under a raised floor.

Mark the equipment (e.g. a CRAH) with
  customData "routing:underfloor" = path of the raised-floor prim, e.g. "/World/ServerRoom/RaisedFloor"
Every pipe with an end on one of its nozzles (a prim under it with a port, core/ports.py; markers are
matched to the ports by position, read at the nozzles' current place) gets that floor's zone as
PipeSpec.keepout: the floor's horizontal footprint, from the underside of the floor slab upward. The pipe can only reach such a nozzle from
the plenum under the floor (through partition openings that lead into it); outside the footprint,
in other rooms, it is free.

Floor slab = the Gprims under the floor prim whose top reaches the floor's top (the tiles); lower
parts (pedestals in the plenum) do not count. A raised floor modelled as one mesh with its
pedestals would put the slab underside on the ground, so model the tiles as their own prims.

Lengths are in stage units. USD is only imported here; the solver modules stay USD-free.
"""
from typing import Dict, List, Sequence, Tuple

from .astar import RouteError
from .ports import port_point

UNDERFLOOR_KEY = "routing:underfloor"
ZONE_TOP = 1e9  # zones are open upward (a finite number keeps the box arithmetic NaN-free)

Vec3 = Tuple[float, float, float]
Zone = Tuple[Vec3, Vec3]


def floor_zone(stage, floor_path: str) -> Zone:
    """Keep-out box above the slab of the raised-floor prim at floor_path."""
    from pxr import Usd, UsdGeom

    prim = stage.GetPrimAtPath(floor_path)
    if not prim or not prim.IsValid():
        raise RouteError(f'{UNDERFLOOR_KEY}: floor "{floor_path}" not found')
    v = 1 if UsdGeom.GetStageUpAxis(stage) == UsdGeom.Tokens.y else 2
    cache = UsdGeom.BBoxCache(
        Usd.TimeCode.Default(), [UsdGeom.Tokens.default_, UsdGeom.Tokens.render], useExtentsHint=False)
    parts = []
    it = iter(Usd.PrimRange(prim, Usd.TraverseInstanceProxies(Usd.PrimDefaultPredicate)))
    for p in it:
        if p.IsA(UsdGeom.Imageable) and UsdGeom.Imageable(p).ComputeVisibility() == UsdGeom.Tokens.invisible:
            it.PruneChildren()
            continue
        if p.IsA(UsdGeom.Gprim):
            rng = cache.ComputeWorldBound(p).ComputeAlignedRange()
            if not rng.IsEmpty():
                parts.append((list(rng.GetMin()), list(rng.GetMax())))
    if not parts:
        raise RouteError(f'{UNDERFLOOR_KEY}: floor "{floor_path}" has no visible geometry')
    top = max(hi[v] for _, hi in parts)
    height = top - min(lo[v] for lo, _ in parts)
    slab = [(lo, hi) for lo, hi in parts if hi[v] >= top - 1e-4 * max(height, 1e-9)]
    lo = [min(b[0][k] for b in slab) for k in range(3)]
    hi = [max(b[1][k] for b in slab) for k in range(3)]
    hi[v] = ZONE_TOP
    return tuple(lo), tuple(hi)


def underfloor_ports(stage) -> List[Tuple[Vec3, Zone, str]]:
    """[(port, zone, equipment path)] for every nozzle of the equipment marked routing:underfloor."""
    from pxr import Usd, UsdGeom

    cache = UsdGeom.XformCache(Usd.TimeCode.Default())
    zones: Dict[str, Zone] = {}
    out = []
    for prim in stage.Traverse():
        floor = prim.GetCustomDataByKey(UNDERFLOOR_KEY)
        if not floor:
            continue
        floor = str(floor)
        if floor not in zones:
            zones[floor] = floor_zone(stage, floor)
        for p in Usd.PrimRange(prim):
            port = port_point(p, cache)
            if port is not None:
                out.append((port, zones[floor], str(prim.GetPath())))
    return out


def keepout_for(ports: Sequence[Tuple[Vec3, Zone, str]], ends: Sequence[Vec3], tol: float) -> Tuple[Zone, ...]:
    """Zones of the marked nozzles that one of `ends` (route start / end) sits on (within tol)."""
    found = []
    for port, zone, _ in ports:
        if zone not in found and any(max(abs(port[i] - e[i]) for i in range(3)) <= tol for e in ends):
            found.append(zone)
    return tuple(found)


__all__ = ["UNDERFLOOR_KEY", "floor_zone", "keepout_for", "underfloor_ports"]
