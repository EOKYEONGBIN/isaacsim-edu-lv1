"""Loop, service colour and water held in each routed pipe (pure USD, no omni).

A routed pipe is matched to the nozzles at its two ends (prims with a port, core/ports.py, at
the marker positions; ports are read at the nozzles' current place). The nozzles' port:loop /
port:role (written by tools/asset_properties.py) give the pipe its loop, e.g. CHW supply, and its colour (builder.SERVICE_COLORS); its water is
the Sch40 bore x route:length.

  pipe prim     pipe:route, pipe:nominalSize, pipe:insideDiameter_mm, pipe:system, pipe:loop, pipe:role,
                pipe:loopCheck, rel pipe:from / pipe:to, hydro:loops, hydro:<loop>:waterVolume_L
                (named loops only), hydro:waterVolume_L

Pipes whose ends are not nozzles (hand-placed markers) get loop "-" (미지정). No system totals
are written (older scenes may still have them on the pipes root: clear_totals removes them).
"""
import math

from pxr import Gf, Sdf, Usd, UsdGeom

from .builder import set_service_color
from .ports import port_point

# KS D 3562 (= JIS G 3454) Sch40: nominal size [A] -> (outside diameter, wall) [mm]
KS_PIPE = {
    15: (21.7, 2.8), 20: (27.2, 2.9), 25: (34.0, 3.4), 32: (42.7, 3.6), 40: (48.6, 3.7), 50: (60.5, 3.9),
    65: (76.3, 5.2), 80: (89.1, 5.5), 100: (114.3, 6.0), 125: (139.8, 6.6), 150: (165.2, 7.1),
    200: (216.3, 8.2), 250: (267.4, 9.3), 300: (318.5, 10.3), 350: (355.6, 11.1), 400: (406.4, 12.7),
    500: (508.0, 15.1),
}
LOOP_NAMES = {"HW": "온수", "HTG": "난방수 (2차)", "CHW": "냉수", "CW": "냉각수", "TCS": "기술냉각수",
              "MU": "보급수", "-": "미지정"}
GROUP = "8. 배관 계통 (공급/환수)"
PORT_TOL_M = 0.02  # marker within 2 cm of a nozzle port = that nozzle


def inside_diameter_mm(size_a):
    od, wall = KS_PIPE[int(size_a)]
    return od - 2 * wall


def pipe_water_l(size_a, length_m):
    """Water in a Sch40 pipe of `size_a` and `length_m` [L]."""
    d = inside_diameter_mm(size_a) / 1000
    return math.pi * d * d / 4 * length_m * 1000


def nominal_size(od_mm):
    """Nearest KS nominal size [A] for an outside diameter [mm]."""
    return min(KS_PIPE, key=lambda a: abs(KS_PIPE[a][0] - od_mm))


def _set(prim, name, value, label):
    vtype = (Sdf.ValueTypeNames.Double if isinstance(value, float) else
             Sdf.ValueTypeNames.Int if isinstance(value, int) else Sdf.ValueTypeNames.String)
    attr = prim.CreateAttribute(name, vtype, custom=True)
    attr.Set(value)
    attr.SetDisplayName(label)
    attr.SetDisplayGroup(GROUP)


def _ports(stage):
    """[(prim, port position)] of every nozzle in the scene."""
    out = []
    cache = UsdGeom.XformCache(Usd.TimeCode.Default())
    for p in stage.Traverse():
        port = port_point(p, cache)
        if port is not None:
            out.append((p, Gf.Vec3d(*port)))
    return out


def _nearest(ports, pos, tol):
    if pos is None:
        return None
    pos = Gf.Vec3d(*pos)
    best = min(ports, key=lambda pp: (pp[1] - pos).GetLength(), default=None)
    return best[0] if best and (best[1] - pos).GetLength() <= tol else None


def _port(prim, name):
    attr = prim.GetAttribute(name) if prim else None
    return attr.Get() if attr and attr.HasValue() else None


def tag_pipes(stage, pipes, mpu=1.0):
    """pipes: [(pipe path, size A, route name, start, end)] with start / end in stage units.
    Writes the loop and water volume on each pipe."""
    ports = _ports(stage)
    tol = PORT_TOL_M / mpu
    for path, size_a, name, start, end in pipes:
        prim = stage.GetPrimAtPath(path)
        if not prim:
            continue
        length_m = (prim.GetAttribute("route:length").Get() or 0.0) * mpu
        a, z = _nearest(ports, start, tol), _nearest(ports, end, tol)
        loops = [_port(p, "port:loop") for p in (a, z) if _port(p, "port:loop")]
        roles = [_port(p, "port:role") for p in (a, z) if _port(p, "port:role")]
        loop = loops[0] if loops else "-"
        vol = round(pipe_water_l(size_a, length_m), 1)
        _set(prim, "pipe:route", name or prim.GetName(), "경로명")
        _set(prim, "pipe:nominalSize", f"{int(size_a)}A", "호칭경")
        _set(prim, "pipe:insideDiameter_mm", round(inside_diameter_mm(size_a), 1), "안지름 (mm, Sch40)")
        _set(prim, "pipe:system", _port(a, "port:system") or _port(z, "port:system") or "미지정 (노즐 아님)", "계통")
        _set(prim, "pipe:loop", loop, "계통 코드")
        _set(prim, "pipe:role", roles[0] if roles else "-", "공급/환수 구분")
        set_service_color(stage, path, loop, roles[0] if roles else "-")
        check = "일치" if len(set(loops)) == 1 and len(set(roles)) == 1 and len(loops) == 2 else (
            "불일치: " + " / ".join(f"{l} {r}" for l, r in zip(loops, roles)) if len(loops) == 2 else "확인 불가 (노즐 아님)")
        _set(prim, "pipe:loopCheck", check, "양끝 계통 확인")
        _set(prim, "hydro:loops", f"{LOOP_NAMES.get(loop, loop)} ({loop})", "연결 계통")
        if Sdf.Path.IsValidNamespacedIdentifier(f"hydro:{loop}:waterVolume_L"):  # not for "-"
            _set(prim, f"hydro:{loop}:waterVolume_L", vol, f"{LOOP_NAMES.get(loop, loop)} 보유수량 (L)")
        _set(prim, "hydro:waterVolume_L", vol, "배관 보유수량 (L)")
        for rel_name, end_prim, label in (("pipe:from", a, "시작 노즐"), ("pipe:to", z, "끝 노즐")):
            if end_prim:
                rel = prim.CreateRelationship(rel_name, custom=True)
                rel.SetTargets([end_prim.GetPath()])
                rel.SetDisplayName(label)
                rel.SetDisplayGroup(GROUP)


ROLE_ORDER = ("supply", "return", "makeup", "drain", "vent", "-")


def pipe_group(prim):
    """(sort key, system label) of a tagged pipe, for tables grouped by system."""
    def get(name, default):
        attr = prim.GetAttribute(name)
        return attr.Get() if attr and attr.HasValue() else default
    loop, role = get("pipe:loop", "-"), get("pipe:role", "-")
    loops = list(LOOP_NAMES)
    key = (loops.index(loop) if loop in loops else len(loops),
           ROLE_ORDER.index(role) if role in ROLE_ORDER else len(ROLE_ORDER), get("pipe:system", ""))
    return key, get("pipe:system", "미지정")


def clear_totals(stage, pipes_root):
    """Remove the system water totals older versions wrote on the pipes root prim."""
    prim = stage.GetPrimAtPath(pipes_root)
    if not prim:
        return
    for attr in prim.GetAuthoredAttributes():
        name = attr.GetName()
        if name.startswith("hydro:") and name.endswith(("equipmentVolume_L", "pipeVolume_L", "systemVolume_L")):
            prim.RemoveProperty(name)
