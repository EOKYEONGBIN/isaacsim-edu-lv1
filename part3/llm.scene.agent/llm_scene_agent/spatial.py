"""Spatial helpers for run_python: the LLM decides WHAT goes WHERE, these do the bounding-box math.

LLMs often get "30 cm to the side of the conveyor" wrong: they place the object's pivot (not its edge), forget the
object's own size, or mix stage units. These helpers work on world axis-aligned bounding boxes (6.2
bounds_utils.compute_aabb, children included), take meters regardless of stage units, move prims with
XformPrim.set_world_poses, and return measured results so the LLM can report real numbers.

Sides are world axes: "+x", "-x", "+y", "-y", "+z", "-z", or "above" (on top of = the stage's up axis). On a Z-up
stage the horizontal axes are x/y, on a Y-up stage x/z. The LLM maps words like 오른쪽/앞 to an axis (e.g. from the
camera view) and says which axis it chose.
"""
import numpy as np
from pxr import Gf, Sdf

import isaacsim.core.experimental.utils.bounds as bounds_utils
import isaacsim.core.experimental.utils.stage as stage_utils
from isaacsim.core.experimental.prims import XformPrim

from . import placement_rules

_SIDES = {"+x": (0, 1), "-x": (0, -1), "+y": (1, 1), "-y": (1, -1), "+z": (2, 1), "-z": (2, -1),
          "above": ("up", 1), "top": ("up", 1)}


def _mpu():
    return float(stage_utils.get_stage_units()[0] or 1.0)


def _up():
    return 1 if stage_utils.get_stage_up_axis() == "Y" else 2


def _side(side):
    """(world axis index, sign) for a side name; "above" resolves to the stage's up axis."""
    if side not in _SIDES:
        raise ValueError(f"side must be one of {list(_SIDES)}; map words like 오른쪽/앞 to an axis first")
    axis, sign = _SIDES[side]
    return (_up() if axis == "up" else axis), sign


def _box(path):
    """World AABB in METERS: (min[3], max[3])."""
    b = np.asarray(bounds_utils.compute_aabb(path, include_children=True), dtype=float) * _mpu()
    if not np.all(np.isfinite(b)) or np.any(b[3:] < b[:3]):
        raise ValueError(f"{path}: no geometry bounds (empty Xform or invisible?)")
    return b[:3], b[3:]


def _r(v):
    return [round(float(x), 3) for x in v]


def bbox(path):
    """{'min','max','center','size'} of a prim (with children) in meters, world frame."""
    lo, hi = _box(path)
    return {"min": _r(lo), "max": _r(hi), "center": _r((lo + hi) / 2), "size": _r(hi - lo)}


def _move_by(path, delta_m):
    """Translate a prim in world space by delta (meters), keeping its rotation."""
    xp = XformPrim(path)
    pos = xp.get_world_poses()[0].numpy().reshape(-1, 3)[0]
    new = pos + np.asarray(delta_m, dtype=float) / _mpu()
    try:
        xp.set_world_poses(positions=[new.tolist()])
    except AssertionError:  # non-standard xformOps (e.g. imported asset with a matrix op)
        xp.reset_xform_op_properties()
        xp.set_world_poses(positions=[new.tolist()])


def gap_between(a, b):
    """Clearance between two objects' boxes in meters.

    Returns per-axis gaps (negative = overlapping along that axis), the nearest surface distance
    ('distance', 0 if the boxes touch/overlap) and 'overlap' (True if the boxes intersect).
    """
    alo, ahi = _box(a)
    blo, bhi = _box(b)
    per_axis = np.maximum(blo - ahi, alo - bhi)  # >0: separated along that axis
    sep = np.clip(per_axis, 0, None)
    return {"gap_xyz": _r(per_axis), "distance": round(float(np.linalg.norm(sep)), 3),
            "overlap": bool(np.all(per_axis < 0)),
            "center_distance": round(float(np.linalg.norm((alo + ahi) / 2 - (blo + bhi) / 2)), 3)}


def place_next_to(obj, ref, side="+x", gap=0.0, align="center", on_floor=True):
    """Move `obj` so that its box is `gap` meters from `ref`'s box on `side`.

    side:  world axis "+x" | "-x" | "+y" | "-y" | "+z" | "-z", or "above" (on top of ref, along the up axis)
    align: "center" (centered on ref along the other horizontal axis) | "keep" (keep obj's current value there)
    on_floor: for horizontal sides, put obj's bottom at ref's bottom (same floor); False keeps obj's height.
    Returns the measured result after moving.
    """
    axis, sign = _side(side)
    up = _up()
    olo, ohi = _box(obj)
    rlo, rhi = _box(ref)
    osz = ohi - olo
    target_lo = olo.copy()
    # along the side axis: face to face with the gap
    target_lo[axis] = rhi[axis] + gap if sign > 0 else rlo[axis] - gap - osz[axis]
    for k in range(3):
        if k == axis:
            continue
        if k == up:
            if axis != up and on_floor:
                target_lo[k] = rlo[k]
        elif align == "center":
            target_lo[k] = (rlo[k] + rhi[k]) / 2 - osz[k] / 2
    _move_by(obj, target_lo - olo)
    res = gap_between(obj, ref)
    res.update(obj=obj, ref=ref, side=side, requested_gap=gap, measured_gap=round(
        float(res["gap_xyz"][axis]), 3), obj_bbox=bbox(obj))
    return res


def arrange_in_row(paths, axis="+x", gap=0.1, start=None, align="center", on_floor=True):
    """Line up objects one after another along `axis` with `gap` meters between neighbouring boxes.

    The first object stays where it is (or its box min corner goes to `start` [x,y,z] meters); the others
    follow it, centered on the first one's other horizontal axis. Returns the measured gaps.
    """
    if len(paths) < 2 and start is None:
        raise ValueError("give at least 2 paths")
    if start is not None:
        lo, _ = _box(paths[0])
        _move_by(paths[0], np.asarray(start, dtype=float) - lo)
    for prev, cur in zip(paths, paths[1:]):
        place_next_to(cur, prev, side=axis, gap=gap, align=align, on_floor=on_floor)
    a = _side(axis)[0]
    gaps = [round(float(gap_between(p, c)["gap_xyz"][a]), 3) for p, c in zip(paths, paths[1:])]
    return {"axis": axis, "requested_gap": gap, "measured_gaps": gaps,
            "centers": {p: bbox(p)["center"] for p in paths}}


def find_overlaps(paths, min_gap=0.0):
    """Pairs whose boxes intersect, or are closer than `min_gap` meters (e.g. a required walkway width)."""
    out = []
    for i, a in enumerate(paths):
        for b in paths[i + 1:]:
            g = gap_between(a, b)
            if g["overlap"] or g["distance"] < min_gap:
                out.append({"a": a, "b": b, "distance": g["distance"], "overlap": g["overlap"]})
    return {"checked_pairs": len(paths) * (len(paths) - 1) // 2, "min_gap": min_gap, "violations": out}


def _floor_top(lo, hi):
    """(top_m, floor path) of the floor under a box (raised floor included), or (0.0, None) if none is found."""
    stage = _stage()
    geo = placement_rules._Geo(stage)
    fl = placement_rules.floor_under(geo, lo, hi, placement_rules.find_floors(stage, geo=geo))
    return fl if fl else (0.0, None)


def drop_to_floor(path, floor_z=None):
    """Put the object's bottom on the floor under it.

    floor_z=None: the floor surface found under the object (e.g. the server room's raised floor at 0.9 m, not 0);
    height 0 only if no floor surface is found. A number: that height in meters.
    """
    up = _up()
    lo, hi = _box(path)
    floor_path = None
    if floor_z is None:
        floor_z, floor_path = _floor_top(lo, hi)
    delta = np.zeros(3)
    delta[up] = float(floor_z) - lo[up]
    _move_by(path, delta)
    res = bbox(path)
    res.update(floor_top_m=round(float(floor_z), 3), floor=floor_path)
    return res


def _stage():
    import omni.usd
    return omni.usd.get_context().get_stage()


def check_rules(paths=None, root="/"):
    """Check objects against placement_rules.RULES (default: every object a rule matches). See placement_rules."""
    return placement_rules.check_rules(_stage(), paths, root)


def set_front_axis(path, axis):
    """Record which LOCAL axis is the object's front (layout:frontAxis), e.g. after checking the door side."""
    if axis not in placement_rules._AXES:
        raise ValueError(f"axis must be one of {list(placement_rules._AXES)}")
    prim = _stage().GetPrimAtPath(path)
    if not prim or not prim.IsValid():
        raise ValueError(f"프림이 없습니다: {path}")
    prim.CreateAttribute(placement_rules.FRONT_ATTR, Sdf.ValueTypeNames.Token).Set(axis)
    return {"path": path, placement_rules.FRONT_ATTR: axis}


def _nearest_wall(geo, lo, hi, walls):
    best = None
    for path, (wlo, whi) in walls:
        if not placement_rules._overlap(lo, hi, wlo, whi, geo.up):
            continue
        sep = [max(wlo[a] - hi[a], lo[a] - whi[a], 0.0) for a in geo.horiz]
        d = float(np.hypot(*sep))
        if best is None or d < best[0]:
            best = (d, path, (wlo, whi))
    if best is None:
        raise ValueError("벽을 찾지 못했습니다: wall= 경로를 직접 주세요")
    return best[1], best[2]


def room_walls(room):
    """Walls bounding a room prim (e.g. "/World/ServerRoom"): path, normal axis, side into the room, face (m)."""
    stage = _stage()
    return [{k: v for k, v in w.items() if not k.startswith("_")} for w in placement_rules.room_walls(stage, room)]


def place_against_wall(obj, wall=None, gap=0.0, room=None, near=None):
    """Turn `obj` so its front faces away from the wall, and put its back `gap` m from the wall face.

    room: room prim path (e.g. "/World/ServerRoom"): pick a free spot on a wall of that room yourself (front
          clearance of the rule kept free, corners and equipment avoided), closest to `near` [x, y] m, or to obj
          if it is already in the room, else to the room center. Works for an object copied from another room.
    wall: wall prim path (with room: only that wall), or None = the nearest wall (names in WALL_MATCH).
    The front comes from the object's rule (placement_rules.RULES) or its layout:frontAxis attribute.
    Without room the object keeps its position along the wall. Height: a rule with on_floor puts its bottom on
    the floor under it (raised floor included); otherwise it keeps its height. Returns check_rules' result for it.
    """
    stage = _stage()
    prim = stage.GetPrimAtPath(obj)
    if not prim or not prim.IsValid():
        raise ValueError(f"프림이 없습니다: {obj}")
    geo = placement_rules._Geo(stage)
    _, rule = placement_rules.rule_for(prim)
    axis, _src = geo.front_axis(prim, rule)
    spot = None
    if room:
        spot = placement_rules.find_wall_spot(stage, obj, room, wall=wall, near=near, gap=gap, geo=geo)
        lo, hi = _box(obj)
        _move_by(obj, np.asarray(spot["center"]) - (lo + hi) / 2)   # into the room at the chosen spot
        geo = placement_rules._Geo(stage)                           # boxes changed
        wall = spot["wall"]
    lo, hi = _box(obj)
    if wall:
        wb = geo.box(stage.GetPrimAtPath(wall))
        if wb is None:
            raise ValueError(f"{wall}: 벽 경계 상자를 구할 수 없습니다")
    else:
        wall, wb = _nearest_wall(geo, lo, hi, placement_rules.find_walls(stage, geo=geo))
    wlo, whi = np.asarray(wb[0]), np.asarray(wb[1])
    h = geo.horiz
    k = h[0] if (whi[h[0]] - wlo[h[0]]) <= (whi[h[1]] - wlo[h[1]]) else h[1]   # wall normal = its thin side
    s = 1 if (lo[k] + hi[k]) / 2 > (wlo[k] + whi[k]) / 2 else -1            # pointing into the room
    want = np.zeros(3)
    want[k] = s

    # 1) yaw about the up axis so the front points along `want`
    f = np.asarray(geo.world_front(prim, axis))
    f[geo.up] = 0.0
    up = np.zeros(3)
    up[geo.up] = 1.0
    deg = float(np.degrees(np.arctan2(np.dot(up, np.cross(f, want)), np.dot(f, want))))
    center_before = (lo + hi) / 2
    xp = XformPrim(obj)
    pos, quat = xp.get_world_poses()
    pos = pos.numpy().reshape(-1, 3)[0]
    w, x, y, z = quat.numpy().reshape(-1, 4)[0]
    q = Gf.Rotation(Gf.Vec3d(*up), deg).GetQuat() * Gf.Quatd(float(w), Gf.Vec3d(float(x), float(y), float(z)))
    ori = [q.GetReal(), *q.GetImaginary()]
    try:
        xp.set_world_poses(positions=[pos.tolist()], orientations=[ori])
    except AssertionError:  # non-standard xformOps
        xp.reset_xform_op_properties()
        xp.set_world_poses(positions=[pos.tolist()], orientations=[ori])

    # 2) back face to the wall face (+gap), same spot along the wall
    lo, hi = _box(obj)
    delta = np.zeros(3)
    other = h[1] if k == h[0] else h[0]
    delta[other] = center_before[other] - (lo[other] + hi[other]) / 2
    delta[k] = (whi[k] + gap - lo[k]) if s > 0 else (wlo[k] - gap - hi[k])
    # 3) bottom on the floor at the new spot (the server room's raised floor is 0.9 m up, not 0)
    floor_used = None
    if rule and rule.get("on_floor"):
        top, floor_used = _floor_top(lo + delta, hi + delta)
        if floor_used:
            delta[geo.up] = top - lo[geo.up]
    _move_by(obj, delta)

    res = placement_rules.check_object(stage, obj)
    res.update(wall_used=wall, rotated_deg=round(deg, 1), requested_gap=gap, floor_used=floor_used)
    if spot:
        res.update(room=room, center_m=bbox(obj)["center"], candidates_checked=spot["candidates_checked"],
                   room_walls=[w["path"] for w in spot["walls"]])
    return res


HELPERS = {
    "bbox": bbox, "gap_between": gap_between, "place_next_to": place_next_to, "arrange_in_row": arrange_in_row,
    "find_overlaps": find_overlaps, "drop_to_floor": drop_to_floor,
    "place_against_wall": place_against_wall, "check_rules": check_rules, "set_front_axis": set_front_axis,
    "room_walls": room_walls,
}
