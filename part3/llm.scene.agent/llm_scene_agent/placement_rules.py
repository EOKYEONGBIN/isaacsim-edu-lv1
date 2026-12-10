"""Placement rules per object kind, and a checker (pure pxr, testable without Kit).

Write the rules HERE (RULES below), not in the LLM prompt: the prompt only tells the LLM to place with
place_against_wall() and to verify with check_rules(), which read these values and measure the scene.

Front direction ("정면")
  Each asset has its own local axes, chosen by whoever modelled it. A rule's "front_axis" names the LOCAL axis that
  points out of the object's front (e.g. the door side of a fire hose cabinet). Per prim it can be overridden by the
  USD attribute  layout:frontAxis = "-y"  (authored on the instance or inside the asset), so the information can
  travel with the asset. Verify a new asset once: the door / panel / screen meshes sit at the front-axis end of the box.

Walls
  Prims whose NAME matches "wall_match" (Wall_*, Partition_*, 벽 ...), at least WALL_MIN_HEIGHT tall. Their world
  axis-aligned box is used, so walls should run along the world axes (true for plant_room.usd).

Floors
  The floor is NOT always at height 0: the server room has a raised floor (RaisedFloor/Part_xx panels, top 0.9 m).
  Floor surfaces = thin, wide geometry whose own name or an ancestor's name is a floor word (Floor_*, RaisedFloor,
  바닥 ...). The floor under an object = the highest such surface under its footprint whose top is at most
  FLOOR_REACH above the object's bottom (so an object buried under a raised floor still finds the panel top, but a
  mezzanine deck 3 m up does not count for an object on the ground).
"""
import copy
import math

from pxr import Gf, Usd, UsdGeom

from . import search

FRONT_ATTR = "layout:frontAxis"

# kind -> rule. Lengths in meters, angles in degrees.
#   match            words found in the prim name or its referenced asset file (Korean / English, like SYNONYMS)
#   front_axis       local axis the front faces: "+x" "-x" "+y" "-y" "+z" "-z"
#   back_to          "wall": the back must face a wall (the front faces into the room)
#   max_wall_gap     the back face may be at most this far from the wall
#   min_wall_gap     the back face may be sunk at most this deep into the wall (negative m; recessed cabinets)
#   front_clearance  depth in front of the object that must stay free of other objects (access / door swing)
#   angle_tol_deg    allowed deviation between the front and the wall's normal
#   on_floor         True: the bottom must sit on the floor under it (raised floor included), within FLOOR_TOL
RULES = {
    "fire_hose_cabinet": {                          # 옥내소화전함 (FireCabinet_A01_01.usd: door/glass at local -Y)
        "label": "소화전",
        "match": ["소화전", "옥내소화전", "소화전함", "hydrant", "firecabinet", "fire_cabinet", "fire_hose"],
        "front_axis": "-y",
        "back_to": "wall",
        "max_wall_gap": 0.10,
        "min_wall_gap": -0.05,                      # 반매립 허용 5 cm (보일러실 소화전은 4 cm 묻힘)
        "front_clearance": 1.0,
        "angle_tol_deg": 5.0,
        "on_floor": True,
    },
}

_RULE_DEFAULTS = copy.deepcopy(RULES)


def apply_spec_rules():
    """Reset RULES to the values above, then apply 시방서 rows 검사 = 규칙:<kind>.<param> (specs.py).
    The applied clause numbers are kept in RULES[kind]["basis"][param]."""
    from . import specs
    for kind in list(RULES):
        RULES[kind].clear()
        RULES[kind].update(copy.deepcopy(_RULE_DEFAULTS[kind]))
    for kind, param, value, basis in specs.rule_overrides():
        if kind in RULES:
            RULES[kind][param] = value
            RULES[kind].setdefault("basis", {})[param] = basis


WALL_MATCH = ["벽", "칸막이", "wall", "partition"]
WALL_MIN_HEIGHT = 1.0      # m; lower things (curbs, skirting) are not walls
WALL_SEARCH = 1.5          # m; how far behind / in front of an object to look for a wall
_AXES = {"+x": (0, 1), "-x": (0, -1), "+y": (1, 1), "-y": (1, -1), "+z": (2, 1), "-z": (2, -1)}
_FLOOR_WORDS = ["floor", "ground", "바닥", "slab"]
FLOOR_MAX_THICK = 0.4      # m; thicker floor-named parts (pedestals, beams) are not walking surfaces
FLOOR_MIN_WIDTH = 0.3      # m; both horizontal sizes, so bolts / trims are not surfaces
FLOOR_REACH = 1.2          # m; a floor top this far above the object's bottom still counts (buried under it)
FLOOR_TOL = 0.03           # m; bottom within this of the floor top = standing on it


# ---------------------------------------------------------------- matching
def _terms(words):
    return search._split_terms([w.lower() for w in words])


def _texts(prim):
    return [prim.GetName()] + search.asset_files(prim)


def rule_for(prim):
    """(kind, rule) whose match words hit the prim's name or asset file, else (None, None)."""
    texts = _texts(prim)
    for kind, rule in RULES.items():
        long_t, short_t = _terms(rule["match"])
        if any(search._match(t, long_t, short_t) for t in texts):
            return kind, rule
    return None, None


def _is_named(prim, words):
    long_t, short_t = _terms(words)
    return search._match(prim.GetName(), long_t, short_t) is not None


# ---------------------------------------------------------------- geometry
class _Geo:
    """Per-call caches: world boxes in meters, transforms, up axis."""

    def __init__(self, stage):
        self.stage = stage
        self.mpu = UsdGeom.GetStageMetersPerUnit(stage) or 1.0
        self.up = 1 if UsdGeom.GetStageUpAxis(stage) == UsdGeom.Tokens.y else 2
        self.horiz = [k for k in range(3) if k != self.up]
        self.bbox = UsdGeom.BBoxCache(Usd.TimeCode.Default(), [UsdGeom.Tokens.default_, UsdGeom.Tokens.render])
        self.xf = UsdGeom.XformCache()
        self.floors = None   # find_floors cache

    def box(self, prim):
        r = self.bbox.ComputeWorldBound(prim).ComputeAlignedRange()
        if r.IsEmpty():
            return None
        return [v * self.mpu for v in r.GetMin()], [v * self.mpu for v in r.GetMax()]

    def front_axis(self, prim, rule):
        attr = prim.GetAttribute(FRONT_ATTR)
        val = attr.Get() if attr and attr.HasValue() else None
        if not val and not rule:
            raise ValueError(f"{prim.GetPath()}: no placement rule and no {FRONT_ATTR}; "
                             "set it first with set_front_axis(path, '-y') after checking where the front is")
        axis = str(val) if val else rule["front_axis"]
        if axis not in _AXES:
            raise ValueError(f"{prim.GetPath()}: front axis '{axis}' must be one of {list(_AXES)}")
        return axis, ("attribute " + FRONT_ATTR if val else "rule")

    def world_front(self, prim, axis):
        """Unit vector of the local front axis in world space (scale removed)."""
        k, s = _AXES[axis]
        local = [0.0, 0.0, 0.0]
        local[k] = float(s)
        v = self.xf.GetLocalToWorldTransform(prim).TransformDir(Gf.Vec3d(*local))
        n = v.GetLength()
        return [v[i] / n for i in range(3)] if n > 1e-12 else None


def _r(v, nd=3):
    return [round(float(x), nd) for x in v] if isinstance(v, (list, tuple)) else round(float(v), nd)


def _axis_name(k, s):
    return ("+" if s > 0 else "-") + "xyz"[k]


def find_walls(stage, root="/", geo=None):
    """[(path, (lo, hi))] of wall-like prims (name match, tall enough). Children of a wall are not listed."""
    geo = geo or _Geo(stage)
    out = []
    it = iter(Usd.PrimRange(stage.GetPrimAtPath(root)))
    for prim in it:
        if prim.IsPseudoRoot() or not prim.IsA(UsdGeom.Imageable):
            continue
        if _is_named(prim, WALL_MATCH) and not _is_named(prim, _FLOOR_WORDS):
            b = geo.box(prim)
            if b and b[1][geo.up] - b[0][geo.up] >= WALL_MIN_HEIGHT:
                out.append((str(prim.GetPath()), b))
                it.PruneChildren()
    return out


def find_floors(stage, root="/", geo=None):
    """[(path, (lo, hi))] of floor surfaces: thin, wide geometry under a floor-named prim (Floor_*, RaisedFloor ...)."""
    geo = geo or _Geo(stage)
    if getattr(geo, "floors", None) is not None and root == "/":
        return geo.floors
    out = []
    it = iter(Usd.PrimRange(stage.GetPrimAtPath(root)))
    for prim in it:
        if prim.IsPseudoRoot():
            continue
        if not prim.IsA(UsdGeom.Imageable) or str(prim.GetPath()).startswith(search._SYSTEM_PREFIXES):
            it.PruneChildren()
            continue
        if not _is_named(prim, _FLOOR_WORDS):
            continue
        it.PruneChildren()
        for p in Usd.PrimRange(prim):   # the named prim itself, or the panels of a RaisedFloor group
            if not p.IsA(UsdGeom.Gprim):
                continue
            b = geo.box(p)
            if b is None:
                continue
            lo, hi = b
            if hi[geo.up] - lo[geo.up] <= FLOOR_MAX_THICK and all(hi[a] - lo[a] >= FLOOR_MIN_WIDTH for a in geo.horiz):
                out.append((str(p.GetPath()), b))
    if root == "/":
        geo.floors = out
    return out


def floor_under(geo, lo, hi, floors):
    """(top_m, path) of the floor under the box footprint, or None. See the module doc (FLOOR_REACH)."""
    best = None
    for path, (flo, fhi) in floors:
        if not all(_overlap(lo, hi, flo, fhi, a, 0.01) for a in geo.horiz):
            continue
        top = fhi[geo.up]
        if top <= lo[geo.up] + FLOOR_REACH and (best is None or top > best[0]):
            best = (top, path)
    return best


def _overlap(alo, ahi, blo, bhi, k, margin=0.0):
    return min(ahi[k], bhi[k]) - max(alo[k], blo[k]) > margin


def _walls_along(geo, lo, hi, walls, k, s, exclude=()):
    """Walls beyond the object's face on world axis (k, s), sorted by gap (m; negative = penetrating)."""
    found = []
    others = [a for a in range(3) if a != k]
    for path, (wlo, whi) in walls:
        if path in exclude or not all(_overlap(lo, hi, wlo, whi, a, 0.02) for a in others):
            continue
        gap = (wlo[k] - hi[k]) if s > 0 else (lo[k] - whi[k])
        thick = whi[k] - wlo[k]
        if -thick < gap <= WALL_SEARCH:
            found.append((gap, path))
    return sorted(found)


def front_blockers(stage, path, region_lo, region_hi, ignore=(), geo=None, limit=8):
    """Geometry intersecting the box region (m), reported per top object under its room. Prunes by parent bounds."""
    geo = geo or _Geo(stage)
    hits = {}
    it = iter(Usd.PrimRange(stage.GetPrimAtPath("/")))
    for prim in it:
        if prim.IsPseudoRoot():
            continue
        p = str(prim.GetPath())
        if p == path or p.startswith(path + "/") or any(p == g or p.startswith(g + "/") for g in ignore):
            it.PruneChildren()
            continue
        if not prim.IsA(UsdGeom.Imageable) or p.startswith(("/OmniverseKit_", "/Render")):
            it.PruneChildren()
            continue
        b = geo.box(prim)
        if b is None or not all(_overlap(b[0], b[1], region_lo, region_hi, a) for a in range(3)):
            it.PruneChildren()
            continue
        if _is_named(prim, _FLOOR_WORDS):
            it.PruneChildren()
            continue
        if prim.IsA(UsdGeom.Gprim):
            parts = p.split("/")
            top = "/".join(parts[:4]) if len(parts) > 4 else p   # /World/Room/Object
            hits.setdefault(top, b)
            it.PruneChildren()
    return [{"path": t, "center_m": _r([(lo + hi) / 2 for lo, hi in zip(*b)])} for t, b in list(hits.items())[:limit]]


# ---------------------------------------------------------------- checking
def check_object(stage, path, geo=None, walls=None):
    """Measure one object against its rule. Returns facts and a list of violations (empty = OK)."""
    geo = geo or _Geo(stage)
    prim = stage.GetPrimAtPath(path)
    if not prim or not prim.IsValid():
        raise ValueError(f"프림이 없습니다: {path}")
    kind, rule = rule_for(prim)
    if rule is None:
        return {"path": path, "rule": None, "note": "no placement rule matches this object (see placement_rules.RULES)"}
    axis, src = geo.front_axis(prim, rule)
    res = {"path": path, "rule": kind, "label": rule.get("label", kind), "front_axis_local": axis,
           "front_axis_from": src, "violations": []}
    v = res["violations"]
    f = geo.world_front(prim, axis)
    b = geo.box(prim)
    if f is None or b is None:
        v.append({"type": "no_geometry", "msg": "경계 상자나 방향을 계산할 수 없습니다"})
        return res
    lo, hi = b
    h = geo.horiz
    flat = math.hypot(f[h[0]], f[h[1]])
    res["front_world"] = _r(f)
    if flat < 0.7:
        v.append({"type": "front_not_horizontal", "msg": "정면이 위나 아래를 향합니다 (눕거나 뒤집힘)"})
        return res
    k = h[0] if abs(f[h[0]]) >= abs(f[h[1]]) else h[1]
    s = 1 if f[k] > 0 else -1
    dev = math.degrees(math.acos(min(1.0, abs(f[k]) / flat)))
    res["front_world_axis"] = _axis_name(k, s)
    res["yaw_off_axis_deg"] = round(dev, 1)

    if rule.get("on_floor"):
        fl = floor_under(geo, lo, hi, find_floors(stage, geo=geo))
        if fl is None:
            v.append({"type": "no_floor", "msg": "아래에 바닥면이 없습니다"})
        else:
            top, fpath = fl
            diff = lo[geo.up] - top
            res["floor"] = {"path": fpath, "top_m": round(top, 3), "bottom_m": round(lo[geo.up], 3),
                            "diff_m": round(diff, 3)}
            if diff < -FLOOR_TOL:
                v.append({"type": "below_floor", "depth_m": round(-diff, 3), "floor_top_m": round(top, 3),
                          "msg": f"바닥면({top:.2f} m)보다 {-diff:.2f} m 아래에 묻혀 있습니다 (이중바닥 등)",
                          "fix": "drop_to_floor(path) 또는 place_against_wall(path) 로 바닥면에 올리기"})
            elif diff > FLOOR_TOL:
                v.append({"type": "floating", "gap_m": round(diff, 3), "floor_top_m": round(top, 3),
                          "msg": f"바닥면({top:.2f} m)에서 {diff:.2f} m 떠 있습니다",
                          "fix": "drop_to_floor(path)"})

    if rule.get("back_to") == "wall":
        walls = walls if walls is not None else find_walls(stage, geo=geo)
        behind = _walls_along(geo, lo, hi, walls, k, -s)
        ahead = _walls_along(geo, lo, hi, walls, k, s)
        if behind:
            gap, wall = behind[0]
            res["wall_behind"] = {"path": wall, "gap_m": round(gap, 3)}
            if gap > rule["max_wall_gap"]:
                v.append({"type": "too_far_from_wall", "gap_m": round(gap, 3), "max_m": rule["max_wall_gap"],
                          "msg": f"뒷면이 벽에서 {gap:.2f} m 떨어져 있습니다 (최대 {rule['max_wall_gap']} m)"})
            min_gap = rule.get("min_wall_gap", 0.0)
            if gap < min_gap - 0.005:
                v.append({"type": "in_wall", "depth_m": round(-gap, 3), "max_depth_m": -min_gap,
                          "msg": f"벽 속에 {-gap:.2f} m 묻혀 있습니다 (최대 {-min_gap:.2f} m)",
                          "fix": "place_against_wall(path) 로 벽면에 붙이기"})
            if dev > rule["angle_tol_deg"]:
                v.append({"type": "not_square_to_wall", "deg": round(dev, 1),
                          "msg": f"정면이 벽 법선에서 {dev:.1f}도 틀어져 있습니다 (허용 {rule['angle_tol_deg']}도)"})
        elif ahead and ahead[0][0] <= rule["max_wall_gap"] + 0.3:
            res["wall_in_front"] = {"path": ahead[0][1], "gap_m": round(ahead[0][0], 3)}
            v.append({"type": "facing_wall", "msg": "정면이 벽을 보고 있습니다 (180도 돌려야 함)",
                      "fix": "place_against_wall(path) 로 돌려서 붙이기"})
        else:
            v.append({"type": "no_wall_behind", "msg": f"뒤쪽 {WALL_SEARCH} m 안에 벽이 없습니다"})

    depth = rule.get("front_clearance") or 0
    if depth > 0:
        r_lo, r_hi = list(lo), list(hi)
        face = hi[k] if s > 0 else lo[k]
        r_lo[k], r_hi[k] = (face + 0.01, face + depth) if s > 0 else (face - depth, face - 0.01)
        for a in range(3):  # shrink 1 cm so neighbours that just touch are not counted
            if a != k:
                r_lo[a] += 0.01
                r_hi[a] -= 0.01
        res["front_zone_m"] = {"min": _r(r_lo), "max": _r(r_hi)}
        # the wall it backs onto / faces is reported above, not again as a blocker
        ignore = [w["path"] for w in (res.get("wall_behind"), res.get("wall_in_front")) if w]
        blockers = front_blockers(stage, path, r_lo, r_hi, ignore, geo)
        if blockers:
            v.append({"type": "front_blocked", "depth_m": depth, "blockers": blockers,
                      "msg": f"정면 {depth} m 안에 다른 물체가 있습니다"})
    res["ok"] = not v
    return res


def find_ruled_objects(stage, root="/"):
    """Paths of objects that a rule applies to (topmost match; parts of a matched asset are not listed)."""
    out = []
    it = iter(Usd.PrimRange(stage.GetPrimAtPath(root)))
    for prim in it:
        if prim.IsPseudoRoot():
            continue
        if prim.GetTypeName() in search._SKIP_TYPES or str(prim.GetPath()).startswith(search._SYSTEM_PREFIXES):
            it.PruneChildren()
            continue
        if prim.IsA(UsdGeom.Xformable) and rule_for(prim)[0]:
            out.append(str(prim.GetPath()))
            it.PruneChildren()
    return out


def check_rules(stage, paths=None, root="/"):
    """Check objects (default: every object some rule matches under root). Summary first, details after."""
    apply_spec_rules()
    geo = _Geo(stage)
    walls = find_walls(stage, geo=geo)
    paths = paths or find_ruled_objects(stage, root)
    if isinstance(paths, str):
        paths = [paths]
    results = [check_object(stage, p, geo, walls) for p in paths]
    bad = [r for r in results if r.get("violations")]
    return {"checked": len(results), "violating": len(bad), "walls_known": len(walls),
            "floor_surfaces_known": len(find_floors(stage, geo=geo)),
            "rules": {k: {kk: vv for kk, vv in r.items() if kk != "match"} for k, r in RULES.items()},
            "results": bad + [r for r in results if not r.get("violations")]}


# ---------------------------------------------------------------- rooms: where can an object go along a wall
ROOM_WALL_TOL = 0.6        # m; a wall whose center is this close to the room footprint's edge bounds the room
ROOM_WALL_MIN_LEN = 1.0    # m; the wall must run at least this far along the room's edge
SPOT_STEP = 0.2            # m; candidate spacing along a wall
DEFAULT_CLEARANCE = 0.6    # m; front space kept free for objects whose rule has no front_clearance


def _room_key(name):
    return name.lower().replace("_", "").replace(" ", "")


def room_footprint(stage, room, geo=None):
    """(lo, hi, source): extent of a room prim in meters.

    Union of the floor surfaces whose path mentions the room's name (Floor_ServerRoom, ServerRoom/RaisedFloor/...),
    else the room prim's own bounding box (its contents).
    """
    geo = geo or _Geo(stage)
    prim = stage.GetPrimAtPath(room)
    if not prim or not prim.IsValid():
        raise ValueError(f"방 프림이 없습니다: {room} (get_scene_summary의 경로, 예: /World/ServerRoom)")
    key = _room_key(prim.GetName())
    boxes = [b for p, b in find_floors(stage, geo=geo) if key in _room_key(p)]
    if boxes:
        lo = [min(b[0][a] for b in boxes) for a in range(3)]
        hi = [max(b[1][a] for b in boxes) for a in range(3)]
        return lo, hi, "floor"
    b = geo.box(prim)
    if b is None:
        raise ValueError(f"{room}: 바닥면도 경계 상자도 없어 방 범위를 알 수 없습니다")
    return list(b[0]), list(b[1]), "room bbox"


def room_walls(stage, room, geo=None, walls=None):
    """Walls bounding a room: [{"path", "normal_axis", "side", "face_m", "along", "length_m"}].

    side = direction from the wall into the room (+1 / -1 along normal_axis); face_m = the wall surface facing the
    room; along = the wall's span inside the room along the other horizontal axis.
    """
    geo = geo or _Geo(stage)
    lo, hi, _src = room_footprint(stage, room, geo)
    walls = walls if walls is not None else find_walls(stage, geo=geo)
    h = geo.horiz
    out = []
    for path, (wlo, whi) in walls:
        k = h[0] if (whi[h[0]] - wlo[h[0]]) <= (whi[h[1]] - wlo[h[1]]) else h[1]   # normal = thin side
        o = h[1] if k == h[0] else h[0]
        a0, a1 = max(lo[o], wlo[o]), min(hi[o], whi[o])
        if a1 - a0 < ROOM_WALL_MIN_LEN:
            continue
        c = (wlo[k] + whi[k]) / 2
        if abs(c - lo[k]) <= ROOM_WALL_TOL:
            side, face = 1, whi[k]
        elif abs(c - hi[k]) <= ROOM_WALL_TOL:
            side, face = -1, wlo[k]
        else:
            continue
        out.append({"path": path, "normal_axis": "xyz"[k], "side": side, "face_m": round(face, 3),
                    "along": [round(a0, 3), round(a1, 3)], "length_m": round(a1 - a0, 2),
                    "_k": k, "_o": o, "_box": (wlo, whi)})
    return out


def _obstacles(stage, region_lo, region_hi, skip, geo):
    """([lo], [hi], [top path]) of geometry in the region; floors and `skip` paths (and their children) left out."""
    los, his, names = [], [], []
    it = iter(Usd.PrimRange(stage.GetPrimAtPath("/")))
    for prim in it:
        if prim.IsPseudoRoot():
            continue
        p = str(prim.GetPath())
        if (not prim.IsA(UsdGeom.Imageable) or p.startswith(search._SYSTEM_PREFIXES)
                or any(p == s or p.startswith(s + "/") for s in skip)):
            it.PruneChildren()
            continue
        b = geo.box(prim)
        if b is None or not all(_overlap(b[0], b[1], region_lo, region_hi, a) for a in range(3)):
            it.PruneChildren()
            continue
        if _is_named(prim, _FLOOR_WORDS):
            it.PruneChildren()
            continue
        if prim.IsA(UsdGeom.Gprim):
            los.append(b[0])
            his.append(b[1])
            parts = p.split("/")
            names.append("/".join(parts[:4]) if len(parts) > 4 else p)
            it.PruneChildren()
    return los, his, names


def _hits(lo, hi, boxes):
    return any(all(blo[a] < hi[a] and bhi[a] > lo[a] for a in range(3)) for blo, bhi in boxes)


def find_wall_spot(stage, obj, room, wall=None, near=None, gap=0.0, geo=None):
    """Choose a free spot for `obj` with its back on a wall of `room` and its front zone clear.

    wall: only this wall (path). near: [x, y] m to prefer; default = obj's center if it is already in the room,
    else the room's center (the closest free spot wins). Returns {"wall", "wall_box", "center" (target box center,
    m), "size", "floor_top_m", "front_clearance_m", "candidates_checked", "walls"}; raises ValueError if none fits.
    """
    apply_spec_rules()
    geo = geo or _Geo(stage)
    prim = stage.GetPrimAtPath(obj)
    if not prim or not prim.IsValid():
        raise ValueError(f"프림이 없습니다: {obj}")
    _, rule = rule_for(prim)
    axis, _src = geo.front_axis(prim, rule)
    b = geo.box(prim)
    if b is None:
        raise ValueError(f"{obj}: 경계 상자를 구할 수 없습니다")
    olo, ohi = b
    size = [ohi[a] - olo[a] for a in range(3)]
    f = geo.world_front(prim, axis)
    h, up = geo.horiz, geo.up
    fk = h[0] if abs(f[h[0]]) >= abs(f[h[1]]) else h[1]   # world axis the front points along now
    clearance = (rule or {}).get("front_clearance") or DEFAULT_CLEARANCE

    flo, fhi, fsrc = room_footprint(stage, room, geo)
    floor_cap = fhi[up] + 0.01 if fsrc == "floor" else olo[up] + FLOOR_REACH   # no mezzanine decks
    all_walls = find_walls(stage, geo=geo)
    walls = room_walls(stage, room, geo, all_walls)
    if wall:
        walls = [w for w in walls if w["path"] == wall]
        if not walls:
            raise ValueError(f"{wall}: {room}을(를) 둘러싼 벽이 아닙니다. room_walls('{room}')로 벽 목록을 확인하세요")
    if not walls:
        raise ValueError(f"{room}: 방을 둘러싼 벽을 찾지 못했습니다 (벽 이름 단어: {WALL_MATCH})")

    oc = [(olo[a] + ohi[a]) / 2 for a in range(3)]
    if near is not None:
        pref = [float(near[0]), float(near[1])]
    elif all(flo[a] <= oc[a] <= fhi[a] for a in h):
        pref = [oc[h[0]], oc[h[1]]]
    else:
        pref = [(flo[h[0]] + fhi[h[0]]) / 2, (flo[h[1]] + fhi[h[1]]) / 2]

    floors = find_floors(stage, geo=geo)
    wall_paths = [p for p, _ in all_walls]
    reg_lo = [flo[a] - 0.5 for a in range(3)]
    reg_hi = [fhi[a] + 0.5 for a in range(3)]
    reg_lo[up], reg_hi[up] = min(flo[up], olo[up]) - 1.0, fhi[up] + size[up] + 2.0
    los, his, names = _obstacles(stage, reg_lo, reg_hi, [obj] + wall_paths, geo)

    cands = []
    for w in walls:
        k, o, s = w["_k"], w["_o"], w["side"]
        depth = size[k] if fk == k else size[o]      # size along the wall normal once turned to face the room
        width = size[o] if fk == k else size[k]
        a0, a1 = w["along"][0] + width / 2, w["along"][1] - width / 2
        if a1 < a0:
            continue
        n = int((a1 - a0) / SPOT_STEP)
        for i in range(n + 1):
            c = [0.0, 0.0, 0.0]
            c[o] = a0 + i * SPOT_STEP
            c[k] = w["face_m"] + s * (gap + depth / 2)
            cands.append((math.hypot(c[h[0]] - pref[0], c[h[1]] - pref[1]), i, w, c, depth, width))
    cands.sort(key=lambda t: (t[0], t[1]))

    blocked, no_floor = {}, 0
    for checked, (_d, _i, w, c, depth, width) in enumerate(cands, 1):
        k, o, s = w["_k"], w["_o"], w["side"]
        lo, hi = [0.0] * 3, [0.0] * 3
        lo[o], hi[o] = c[o] - width / 2, c[o] + width / 2
        lo[k], hi[k] = c[k] - depth / 2, c[k] + depth / 2
        # floor under the spot: the highest floor surface there (the object may come from another room / height)
        tops = [fb[1][up] for _p, fb in floors
                if fb[1][up] <= floor_cap and all(_overlap(lo, hi, fb[0], fb[1], a, 0.01) for a in h)]
        top = max(tops) if tops else None
        if top is None:
            if rule and rule.get("on_floor"):
                no_floor += 1
                continue
            top = olo[up]
        lo[up], hi[up] = top, top + size[up]
        c[up] = top + size[up] / 2
        z_lo, z_hi = list(lo), list(hi)                     # object box + front zone, shrunk 1 cm
        if s > 0:
            z_hi[k] = hi[k] + clearance
        else:
            z_lo[k] = lo[k] - clearance
        for a in range(3):
            z_lo[a] += 0.01
            z_hi[a] -= 0.01
        hit = next((names[i] for i in range(len(los))
                    if all(los[i][a] < z_hi[a] and his[i][a] > z_lo[a] for a in range(3))), None)
        if hit is None:   # side walls at corners; the wall it backs onto is allowed
            hit = next((p for p, wb in all_walls if p != w["path"] and _hits(z_lo, z_hi, [wb])), None)
        if hit:
            blocked[hit] = blocked.get(hit, 0) + 1
            continue
        return {"wall": w["path"], "wall_box": w["_box"], "center": _r(c), "size": _r(size),
                "floor_top_m": round(top, 3), "front_clearance_m": clearance, "candidates_checked": checked,
                "walls": [{kk: vv for kk, vv in x.items() if not kk.startswith("_")} for x in walls]}
    worst = sorted(blocked.items(), key=lambda t: -t[1])[:5]
    raise ValueError(f"{room}: 벽을 따라 {len(cands)}곳을 봤지만 정면 {clearance} m까지 비어 있는 자리가 없습니다 "
                     f"(바닥 없음 {no_floor}곳). 막은 물체(횟수): {worst}. wall= 로 다른 벽을 주거나 물체를 옮기세요")
