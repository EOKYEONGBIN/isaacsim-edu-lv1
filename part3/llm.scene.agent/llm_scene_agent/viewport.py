"""Viewport camera control for the LLM: find -> frame (focus), zoom, orbit, pan, preset views, look_at, save/restore.

Moves the ACTIVE viewport's camera. Every move goes through Kit commands (FramePrimsCommand /
TransformPrimCommand via ViewportManager.set_camera_view), so the user can undo it with Ctrl+Z.
Distances in and out are meters (stage units converted); directions are world axes.

Camera model: eye (camera position) and target (orbit pivot = Kit's omni:kit:centerOfInterest).
zoom / orbit work around the target, the same way the mouse does in the viewport.
"""
import itertools
import math
from collections import Counter

import numpy as np
import omni.kit.commands
import omni.usd
from pxr import Gf, Sdf, Usd, UsdGeom

VIEWS = ("top", "bottom", "+x", "-x", "+y", "-y", "+z", "-z", "iso")
ACTIONS = ("focus", "zoom", "orbit", "pan", "view", "look_at", "set", "get", "save", "restore")
_MIN_DIST_M = 0.01        # never put the eye on the target
_MAX_FOCUS_PATHS = 200
_POLE_DEG = 89.0          # orbit / views stay just off straight up/down (look-at is undefined at the pole)
_saved = {}               # name -> saved view (save / restore)


# ---------------------------------------------------------------- basics
def _viewport():
    from omni.kit.viewport.utility import get_active_viewport
    vp = get_active_viewport()
    if vp is None:
        raise RuntimeError("활성 뷰포트가 없습니다")
    return vp


def _stage():
    stage = omni.usd.get_context().get_stage()
    if stage is None:
        raise RuntimeError("열린 스테이지가 없습니다")
    return stage


def _mpu(stage):
    return float(UsdGeom.GetStageMetersPerUnit(stage) or 1.0)


def _axes(stage):
    """(h1, h2, up) world unit vectors, right-handed (h1 x h2 = up). Z-up: (x, y, z); Y-up: (z, x, y)."""
    e = np.eye(3)
    if UsdGeom.GetStageUpAxis(stage) == UsdGeom.Tokens.y:
        return e[2], e[0], e[1]
    return e[0], e[1], e[2]


def _camera(vp, stage):
    prim = stage.GetPrimAtPath(str(vp.camera_path))
    if not prim or not prim.IsA(UsdGeom.Camera):
        raise RuntimeError(f"뷰포트 카메라가 올바른 Camera 프림이 아닙니다: {vp.camera_path}")
    return prim


def _xf(cam_prim):
    return UsdGeom.Xformable(cam_prim).ComputeLocalToWorldTransform(Usd.TimeCode.Default())


def _eye_target(cam_prim, stage):
    """Camera eye and target in STAGE UNITS (numpy). Target = centerOfInterest, else 5 m straight ahead."""
    xf = _xf(cam_prim)
    eye = np.array(xf.ExtractTranslation(), dtype=float)
    coi_attr = cam_prim.GetAttribute("omni:kit:centerOfInterest")
    coi = coi_attr.Get() if coi_attr and coi_attr.IsValid() else None
    if coi is not None:
        target = np.array(xf.Transform(Gf.Vec3d(*coi)), dtype=float)
        if np.linalg.norm(target - eye) > 1e-9:
            return eye, target
    fwd = np.array(xf.TransformDir(Gf.Vec3d(0, 0, -1)), dtype=float)
    return eye, eye + fwd / (np.linalg.norm(fwd) or 1.0) * (5.0 / _mpu(stage))


def _is_ortho(cam_prim):
    return UsdGeom.Camera(cam_prim).GetProjectionAttr().Get() == UsdGeom.Tokens.orthographic


def _set_view(cam_prim, eye, target):
    """Put the camera at eye looking at target (stage units, world) and set centerOfInterest = target so mouse
    orbit keeps working. Uses omni.kit.commands.execute (ViewportManager.set_camera_view uses create().do(),
    which skips the undo stack), so Ctrl+Z works."""
    stage = cam_prim.GetStage()
    t = Usd.TimeCode.Default()
    path = cam_prim.GetPath()
    up = np.asarray(_axes(stage)[2], dtype=float)
    eye, target = np.asarray(eye, dtype=float), np.asarray(target, dtype=float)
    fwd = target - eye
    dist = float(np.linalg.norm(fwd))
    if dist < 1e-9:
        raise ValueError("eye와 target이 같은 점입니다")
    if np.linalg.norm(np.cross(fwd / dist, up)) < 1e-4:  # straight up/down: look-at undefined, tilt a hair
        eye = eye - np.asarray(_axes(stage)[1]) * dist * 2e-3
    e, tg = Gf.Vec3d(*map(float, eye)), Gf.Vec3d(*map(float, target))
    xformable = UsdGeom.Xformable(cam_prim)
    parent = xformable.ComputeParentToWorldTransform(t)
    old_local = xformable.ComputeLocalToWorldTransform(t) * parent.GetInverse()
    cam_world = Gf.Matrix4d(1).SetLookAt(e, tg, Gf.Vec3d(*map(float, up))).GetInverse()
    omni.kit.commands.execute("TransformPrimCommand", path=path, new_transform_matrix=cam_world * parent.GetInverse(),
                              old_transform_matrix=old_local, time_code=t)
    coi_attr = cam_prim.GetAttribute("omni:kit:centerOfInterest")
    prev = coi_attr.Get() if coi_attr and coi_attr.IsValid() else None
    omni.kit.commands.execute("ChangePropertyCommand", prop_path=path.AppendProperty("omni:kit:centerOfInterest"),
                              value=Gf.Vec3d(cam_world.GetInverse().Transform(tg)), prev=prev,
                              type_to_create_if_not_exist=Sdf.ValueTypeNames.Vector3d)


def _r(v, n=3):
    return [round(float(x), n) for x in v]


def _describe_dir(fwd, stage):
    """'-x-y (from above)' style text for the camera's viewing direction (every axis with a real share)."""
    big = float(np.max(np.abs(fwd)))
    text = "".join(("+" if fwd[i] > 0 else "-") + "xyz"[i] for i in range(3) if abs(fwd[i]) >= 0.5 * big)
    up = _axes(stage)[2]
    vert = float(np.dot(fwd, up))
    if vert < -0.3:
        text += " (from above)"
    elif vert > 0.3:
        text += " (from below)"
    return text


def _state(vp, stage, cam_prim=None):
    cam_prim = cam_prim or _camera(vp, stage)
    mpu = _mpu(stage)
    eye, target = _eye_target(cam_prim, stage)
    d = target - eye
    dist = float(np.linalg.norm(d))
    out = {"camera": str(cam_prim.GetPath()),
           "projection": "orthographic" if _is_ortho(cam_prim) else "perspective",
           "eye_m": _r(eye * mpu), "target_m": _r(target * mpu), "distance_m": round(dist * mpu, 3),
           "looking_toward": _describe_dir(d / (dist or 1.0), stage)}
    if not out["camera"].startswith("/OmniverseKit_"):
        out["note"] = "the active viewport looks through a scene camera: moving it changes that camera prim"
    return out


# ---------------------------------------------------------------- geometry helpers
def _bounds(stage, paths):
    """World AABB (stage units) of all paths together. Raises with the bad paths listed."""
    cache = UsdGeom.BBoxCache(Usd.TimeCode.Default(), [UsdGeom.Tokens.default_, UsdGeom.Tokens.render])
    total = Gf.Range3d()
    missing, empty = [], []
    for p in paths:
        prim = stage.GetPrimAtPath(p)
        if not prim or not prim.IsValid():
            missing.append(p)
            continue
        rng = cache.ComputeWorldBound(prim).ComputeAlignedRange()
        if rng.IsEmpty():
            empty.append(p)
            continue
        total.UnionWith(rng)
    if missing:
        raise ValueError(f"프림이 없습니다: {missing[:10]} (find_prims로 경로를 먼저 찾으세요)")
    if total.IsEmpty():
        raise ValueError(f"보이는 형상이 없어 화면에 맞출 수 없습니다: {empty[:10]}")
    return np.array(total.GetMin(), dtype=float), np.array(total.GetMax(), dtype=float), empty


def _top_level(stage):
    """Top-level scene prims (no Kit cameras / render settings) = 'the whole scene'."""
    return [str(p.GetPath()) for p in stage.GetPseudoRoot().GetChildren()
            if p.IsActive() and not str(p.GetPath()).startswith(("/OmniverseKit_", "/Render"))]


def _dir_from_angles(az_deg, el_deg, stage):
    h1, h2, up = _axes(stage)
    az, el = math.radians(az_deg), math.radians(el_deg)
    return math.cos(el) * (math.cos(az) * h1 + math.sin(az) * h2) + math.sin(el) * up


def _angles_from_dir(v, stage):
    h1, h2, up = _axes(stage)
    n = np.linalg.norm(v) or 1.0
    el = math.degrees(math.asin(max(-1.0, min(1.0, float(np.dot(v, up)) / n))))
    az = math.degrees(math.atan2(float(np.dot(v, h2)), float(np.dot(v, h1))))
    return az, el


def _view_dir(view, stage):
    """Unit vector from target to eye for a preset view."""
    if view not in VIEWS:
        raise ValueError(f"view는 {list(VIEWS)} 중 하나여야 합니다 (오른쪽/정면 같은 말은 축으로 바꿔서 쓰세요)")
    _, _, up = _axes(stage)
    if view == "iso":
        return _dir_from_angles(45.0, 35.0, stage)
    if view in ("top", "bottom"):
        sign = 1 if view == "top" else -1
    else:
        axis = np.zeros(3)
        axis["xyz".index(view[1])] = 1.0 if view[0] == "+" else -1.0
        sign = int(round(float(np.dot(axis, up))))
        if sign == 0:
            return axis
    # straight up/down: tilt a hair toward -h2 so screen-up is +h2 (look-at is undefined exactly at the pole)
    return _dir_from_angles(-90.0, sign * 89.9, stage)


def _visible(stage, paths):
    """How many of paths are inside the active camera view (None if unknown)."""
    try:
        from .scene_tools import _view_frustum
        frustum = _view_frustum(stage)
        if frustum is None:
            return None
        cache = UsdGeom.BBoxCache(Usd.TimeCode.Default(), [UsdGeom.Tokens.default_, UsdGeom.Tokens.render])
        return sum(1 for p in paths if frustum.Intersects(cache.ComputeWorldBound(stage.GetPrimAtPath(p))))
    except Exception:
        return None


def _frame(vp, stage, cam_prim, paths):
    """Kit's own 'F' framing (keeps the view direction, fits the prims, sets the orbit pivot). paths None = all."""
    res = vp.resolution
    omni.kit.commands.execute(
        "FramePrimsCommand",
        prim_to_move=str(cam_prim.GetPath()),
        prims_to_frame=list(paths) if paths else None,
        time_code=Usd.TimeCode.Default(),
        usd_context_name=vp.usd_context_name,
        aspect_ratio=(res[0] / res[1]) if res and res[1] else 1.0,
    )


# ---------------------------------------------------------------- framing (perspective)
# Kit's FramePrimsCommand (legacy default) fits a sphere of 0.45 x the diagonal of the box after re-boxing it in
# camera orientation, against the narrower field of view: objects end up filling only about half the screen, and the
# box center (not the visible silhouette) is put in the middle. _fit_view instead projects the corners of every
# visible part's box and solves the distance so the silhouette fills FILL of the screen, then shifts sideways so
# it sits in the middle.
FILL = 0.9               # fraction of the limiting screen dimension the object should cover
_FIT_MAX_PARTS = 3000    # more geometry prims than this: use each path's own box instead of every part
_UNIT_BOX = np.array(list(itertools.product((0.0, 1.0), repeat=3)))


def _box_corners(bbox):
    """8 world corners of a Gf.BBox3d (its range in its own matrix = an oriented box)."""
    rng = bbox.GetRange()
    if rng.IsEmpty():
        return None
    lo, hi = np.array(rng.GetMin(), dtype=float), np.array(rng.GetMax(), dtype=float)
    local = np.hstack([lo + _UNIT_BOX * (hi - lo), np.ones((8, 1))])
    return (local @ np.array(bbox.GetMatrix(), dtype=float))[:, :3]  # USD matrices act on row vectors


def _frame_points(stage, paths):
    """Corner points of every visible geometry part under paths (oriented boxes: tighter than one big box)."""
    cache = UsdGeom.BBoxCache(Usd.TimeCode.Default(), [UsdGeom.Tokens.default_, UsdGeom.Tokens.render])
    pts, parts = [], 0
    for p in paths:
        prim = stage.GetPrimAtPath(p)
        if not prim:
            continue
        it = iter(Usd.PrimRange(prim, Usd.TraverseInstanceProxies()))
        for q in it:
            img = UsdGeom.Imageable(q)
            if img:
                if img.GetVisibilityAttr().Get() == UsdGeom.Tokens.invisible or \
                        img.GetPurposeAttr().Get() in (UsdGeom.Tokens.guide, UsdGeom.Tokens.proxy):
                    it.PruneChildren()
                    continue
            if q.IsA(UsdGeom.Gprim) or q.IsA(UsdGeom.PointInstancer):
                it.PruneChildren()
                c = _box_corners(cache.ComputeWorldBound(q))
                if c is not None:
                    pts.append(c)
                    parts += 1
                    if parts > _FIT_MAX_PARTS:
                        break
        if parts > _FIT_MAX_PARTS:
            break
    if parts > _FIT_MAX_PARTS or not pts:  # huge assets / nothing found: one oriented box per path
        pts = [c for c in (_box_corners(cache.ComputeWorldBound(stage.GetPrimAtPath(p))) for p in paths
                           if stage.GetPrimAtPath(p)) if c is not None]
    return np.vstack(pts) if pts else None


def _fov_tans(cam_prim, vp):
    """tan(half horizontal fov), tan(half vertical fov) as the viewport shows them (aperture conform aware)."""
    import carb.settings
    cam = UsdGeom.Camera(cam_prim)
    f = float(cam.GetFocalLengthAttr().Get() or 18.147562)
    ha = float(cam.GetHorizontalApertureAttr().Get() or 20.955)
    va = float(cam.GetVerticalApertureAttr().Get() or ha)
    th, tv = ha / (2 * f), va / (2 * f)
    res = getattr(vp, "resolution", None)
    aspect = (res[0] / res[1]) if res and res[1] else ha / va
    conform = carb.settings.get_settings().get("/app/hydra/aperture/conform")
    if conform in (0, "vertical"):
        th = tv * aspect
    elif conform in (2, "fit", 3, "crop"):
        wider = th / tv > aspect  # aperture wider than the image
        if wider == (conform in (2, "fit")):
            tv = th / aspect
        else:
            th = tv * aspect
    else:  # horizontal (Kit default)
        tv = th / aspect
    return th, tv


def _fit_view(pts, fwd, stage, th, tv, fill=FILL):
    """(eye, target) looking along fwd so pts fill `fill` of the screen, centered. Stage units."""
    fwd = np.asarray(fwd, dtype=float) / np.linalg.norm(fwd)
    _, h2, up = _axes(stage)
    right = np.cross(fwd, up)
    if np.linalg.norm(right) < 1e-4:  # looking straight up/down: screen-up = +h2 (as _set_view does)
        right = np.cross(fwd, h2)
    right /= np.linalg.norm(right)
    upc = np.cross(right, fwd)
    lo, hi = pts.min(axis=0), pts.max(axis=0)
    c = (lo + hi) / 2
    near = max(_MIN_DIST_M / _mpu(stage), 1e-3 * float(np.linalg.norm(hi - lo)))
    d = near
    for _ in range(4):
        rel = pts - c
        x, y, z = rel @ right, rel @ upc, rel @ fwd  # z > 0 = farther than c
        d = max(float(np.max(np.abs(x) / (th * fill) - z)), float(np.max(np.abs(y) / (tv * fill) - z)),
                float(np.max(-z)) + near)
        depth = d + z
        sx, sy = x / depth, y / depth  # screen position in tan units
        mx, my = (sx.max() + sx.min()) / 2, (sy.max() + sy.min()) / 2
        if abs(mx) < 1e-3 * th and abs(my) < 1e-3 * tv:
            break
        c = c + right * mx * d + upc * my * d  # slide so the silhouette is symmetric on screen
    return c - fwd * d, c


def _dolly(cam_prim, stage, factor):
    """factor > 1 = closer (zoom in), < 1 = farther. Orthographic cameras scale the aperture instead."""
    if factor <= 0:
        raise ValueError("factor는 0보다 커야 합니다 (2 = 2배 가까이, 0.5 = 2배 멀리)")
    if _is_ortho(cam_prim):
        cam = UsdGeom.Camera(cam_prim)
        for attr in (cam.GetHorizontalApertureAttr(), cam.GetVerticalApertureAttr()):
            old = attr.Get()
            if old:
                omni.kit.commands.execute("ChangePropertyCommand", prop_path=attr.GetPath(),
                                          value=float(old) / factor, prev=old)
        return
    eye, target = _eye_target(cam_prim, stage)
    off = (eye - target) / factor
    min_d = _MIN_DIST_M / _mpu(stage)
    n = np.linalg.norm(off)
    if n < min_d:
        off = off / (n or 1.0) * min_d
    _set_view(cam_prim, target + off, target)


# ---------------------------------------------------------------- the tool
def viewport(action, paths=None, view=None, factor=None, yaw_deg=0.0, pitch_deg=0.0,
             right_m=0.0, up_m=0.0, forward_m=0.0, eye=None, target=None, name="default", select=True,
             _group=True, _ctx=None):
    """Control the active viewport camera. See TOOL_DEF for the argument meaning per action.
    Synchronous: no occlusion check (the LLM tool is viewport_tool, which adds it for focus).
    _group=False: the caller holds the undo group. _ctx: dict filled with what focus framed (for viewport_tool)."""
    if action not in ACTIONS:
        raise ValueError(f"action은 {list(ACTIONS)} 중 하나여야 합니다")
    vp, stage = _viewport(), _stage()
    cam = _camera(vp, stage)
    mpu = _mpu(stage)
    result = {"action": action}
    import omni.kit.undo
    grouped = _group and action not in ("get", "save")
    if grouped:
        omni.kit.undo.begin_group()  # one Ctrl+Z undoes the whole action
    try:
        if action == "get":
            sel = omni.usd.get_context().get_selection().get_selected_prim_paths()
            result["selected"] = list(sel)[:20]
            result["saved_views"] = sorted(_saved)

        elif action == "focus":
            paths = [p for p in (paths or []) if p]
            if paths == ["/"]:  # "전체 보여줘": top-level prims (Kit's frame-all with no prims uses a huge default extent)
                paths, select = _top_level(stage), False
                result["used"] = "whole scene"
            elif not paths:  # "선택한 거 보여줘": use the selection; nothing selected -> whole scene
                paths = list(omni.usd.get_context().get_selection().get_selected_prim_paths())
                result["used"] = "selection" if paths else "whole scene (nothing selected)"
                if not paths:
                    paths, select = _top_level(stage), False
            if len(paths) > _MAX_FOCUS_PATHS:
                raise ValueError(f"경로가 너무 많습니다({len(paths)}개). 상위 폴더 프림 하나를 넘기세요")
            if paths:
                lo, hi, empty = _bounds(stage, paths)
                center = (lo + hi) / 2
                result["bbox_center_m"] = _r(center * mpu)
                result["bbox_size_m"] = _r((hi - lo) * mpu)
                if empty:
                    result["skipped_no_geometry"] = empty[:10]
                if select:
                    omni.usd.get_context().get_selection().set_selected_prim_paths(paths, True)
            pts = _frame_points(stage, paths) if paths and not _is_ortho(cam) else None
            if pts is not None:  # own fit: fills FILL of the screen, silhouette centered
                e, t = _eye_target(cam, stage)
                fwd = -_view_dir(view, stage) if view else (t - e)
                th, tv = _fov_tans(cam, vp)
                new_eye, new_t = _fit_view(pts, fwd, stage, th, tv)
                _set_view(cam, new_eye, new_t)
            else:  # orthographic camera / no geometry found: Kit's framing
                if view:  # turn to the requested side first; framing keeps that direction
                    e, t = _eye_target(cam, stage)
                    c = center if paths else t
                    _set_view(cam, c + _view_dir(view, stage) * max(float(np.linalg.norm(e - t)), _MIN_DIST_M / mpu), c)
                _frame(vp, stage, cam, paths or None)
            if factor:
                _dolly(cam, stage, float(factor))
            if pts is not None and _ctx is not None and not result.get("used", "").startswith("whole scene"):
                _ctx.update(paths=list(paths), lo=lo, hi=hi, view=view, pts=pts, tans=(th, tv),
                            factor=float(factor) if factor else 1.0)
            if paths:
                vis = _visible(stage, paths)
                if vis is not None:
                    result["in_view"] = f"{vis}/{len(paths)}"
            result["framed"] = paths[:20] if paths else "all"

        elif action == "zoom":
            _dolly(cam, stage, float(factor or 2.0))
            result["factor"] = float(factor or 2.0)

        elif action == "orbit":
            e, t = _eye_target(cam, stage)
            az, el = _angles_from_dir(e - t, stage)
            new_el = max(-_POLE_DEG, min(_POLE_DEG, el + float(pitch_deg or 0)))
            new_az = az + float(yaw_deg or 0)
            _set_view(cam, t + _dir_from_angles(new_az, new_el, stage) * float(np.linalg.norm(e - t)), t)
            result["elevation_deg"] = round(new_el, 1)
            if new_el != el + float(pitch_deg or 0):
                result["note"] = f"pitch clamped to +-{_POLE_DEG} deg (cannot go over the top)"

        elif action == "pan":
            xf = _xf(cam)
            vec = np.zeros(3)
            for local, amount in (((1, 0, 0), right_m), ((0, 1, 0), up_m), ((0, 0, -1), forward_m)):
                if amount:
                    d = np.array(xf.TransformDir(Gf.Vec3d(*local)), dtype=float)
                    vec += d / (np.linalg.norm(d) or 1.0) * float(amount) / mpu
            e, t = _eye_target(cam, stage)
            _set_view(cam, e + vec, t + vec)
            result["moved_m"] = _r(vec * mpu)

        elif action == "view":
            e, t = _eye_target(cam, stage)
            _set_view(cam, t + _view_dir(view or "iso", stage) * float(np.linalg.norm(e - t)), t)
            result["view"] = view or "iso"

        elif action == "look_at":
            if paths:
                lo, hi, _ = _bounds(stage, paths)
                new_t = (lo + hi) / 2
            elif target is not None:
                new_t = np.asarray(target, dtype=float) / mpu
            else:
                raise ValueError("look_at에는 paths 또는 target(m)이 필요합니다")
            e, _ = _eye_target(cam, stage)
            _set_view(cam, e, new_t)

        elif action == "set":
            if eye is None or target is None:
                raise ValueError("set에는 eye와 target(m, [x,y,z])이 둘 다 필요합니다")
            _set_view(cam, np.asarray(eye, dtype=float) / mpu, np.asarray(target, dtype=float) / mpu)

        elif action == "save":
            e, t = _eye_target(cam, stage)
            c = UsdGeom.Camera(cam)
            _saved[name] = {"camera": str(cam.GetPath()), "eye": e, "target": t,
                            "aperture": (c.GetHorizontalApertureAttr().Get(), c.GetVerticalApertureAttr().Get())}
            result["saved"] = name

        elif action == "restore":
            if name not in _saved:
                raise ValueError(f"저장된 뷰 '{name}'이 없습니다. 저장된 뷰: {sorted(_saved)}")
            s = _saved[name]
            if s["camera"] != str(cam.GetPath()):
                vp.camera_path = s["camera"]
                cam = _camera(vp, stage)
            _set_view(cam, s["eye"], s["target"])
            if _is_ortho(cam):
                c = UsdGeom.Camera(cam)
                for attr, val in zip((c.GetHorizontalApertureAttr(), c.GetVerticalApertureAttr()), s["aperture"]):
                    if val:
                        omni.kit.commands.execute("ChangePropertyCommand", prop_path=attr.GetPath(),
                                                  value=val, prev=attr.Get())
            result["restored"] = name
    finally:
        if grouped:
            omni.kit.undo.end_group()

    result["camera_state"] = _state(vp, stage)
    return result


# ---------------------------------------------------------------- line of sight (focus)
# FramePrimsCommand only fits the bounding box: it does not care that a wall or another machine stands between the
# camera and the object. After framing, RTX raycasts (omni.kit.raycast.query = exactly what the viewport draws) check
# the line of sight; if the object is hidden, the camera turns around it / steps in front of the blocker.
_OCC_AZ_STEP = 30.0                              # candidate directions around the object
_OCC_ELEVATIONS = (10.0, 25.0, 40.0, 55.0, 70.0, 85.0)
_OCC_MAX_FRAMES = 90                             # give up waiting for raycast results after this many updates
_OCC_MAX_CENTERS = 24                            # sample points for many objects: one bbox center each


def _under(path, roots):
    return any(path == r or path.startswith(r.rstrip("/") + "/") for r in roots)


def _ray_box_exit(o, d, lo, hi):
    """t where a ray from o (inside [lo, hi]) leaves the box; 0 if o is outside."""
    with np.errstate(divide="ignore", invalid="ignore"):
        tfar = np.maximum((lo - o) / d, (hi - o) / d)
    tfar[np.isnan(tfar)] = np.inf
    return max(0.0, float(np.min(tfar)))


def _occ_samples(stage, paths, lo, hi):
    """Points the camera should see + each object's box. One object: its center and 8 points halfway to its box
    corners (the corners themselves often sit in the floor or a wall). Several: each object's center."""
    pts, boxes = [], []
    for p in paths:
        try:
            a, b, _ = _bounds(stage, [p])
        except ValueError:  # no geometry: nothing to see
            continue
        boxes.append((a, b))
        if len(pts) < _OCC_MAX_CENTERS:
            pts.append((a + b) / 2)
    if len(paths) == 1 and pts:
        c, h = (lo + hi) / 2, (hi - lo) / 4
        pts += [c + h * np.array(s) for s in itertools.product((-1.0, 1.0), repeat=3)]
    return pts, boxes


async def _raycast(rays):
    """rays: [(origin, unit dir, min_t, max_t)] in stage units -> closest RTX hit of each (one batch)."""
    import omni.kit.app
    import omni.kit.raycast.query as rq
    iface = rq.acquire_raycast_query_interface()
    want = [rq.Ray(tuple(map(float, o)), tuple(map(float, d)), float(t0), float(t1)) for o, d, t0, t1 in rays]
    seq = iface.add_raycast_sequence()
    if seq == -1:
        raise RuntimeError("raycast sequence could not be created")
    try:
        err = iface.submit_ray_to_raycast_sequence_array(seq, want)
        if err != rq.Result.SUCCESS:
            raise RuntimeError(f"raycast submit failed: {err}")
        app, last = omni.kit.app.get_app(), None
        for _ in range(_OCC_MAX_FRAMES):
            await app.next_update_async()
            err, got, results = iface.get_latest_result_from_raycast_sequence_array(seq)
            if err == rq.Result.RAYCAST_RESULT_NOT_READY:
                continue
            if err != rq.Result.SUCCESS:
                raise RuntimeError(f"raycast failed: {err}")
            if len(results) == len(want):
                if all(g == w for g, w in zip(got, want)):
                    return results
                last = results
        if last is not None:
            return last
        raise TimeoutError(f"no raycast result after {_OCC_MAX_FRAMES} frames (is the viewport rendering?)")
    finally:
        iface.remove_raycast_sequence(seq)


def _sees(res, dist, roots, boxes, tol):
    """(visible, blocker path) for one eye -> sample ray."""
    if not res.valid:
        return True, None
    path = res.get_target_usd_path() or ""
    if _under(path, roots) or res.hit_t >= dist - tol:
        return True, None
    pos = np.array(res.hit_position, dtype=float)
    if any(np.all(pos >= a - tol) and np.all(pos <= b + tol) for a, b in boxes):
        return True, None  # instanced assets report prototype paths: a hit inside the object's box is the object
    return False, path


def _top_blockers(paths, n=5):
    short = Counter("/".join(p.split("/")[:5]) or p for p in paths)  # /World/Room/Group/Object
    return [p for p, _ in short.most_common(n)]


async def _clear_line_of_sight(ctx):
    """After focus framed ctx['paths']: if other objects hide them, move the camera to the best clear view
    (most sample points visible, then least turning and least stepping in)."""
    vp, stage = _viewport(), _stage()
    cam = _camera(vp, stage)
    mpu = _mpu(stage)
    roots, lo, hi = ctx["paths"], ctx["lo"], ctx["hi"]
    samples, boxes = _occ_samples(stage, roots, lo, hi)
    center = (lo + hi) / 2
    eye, _ = _eye_target(cam, stage)
    dist0 = float(np.linalg.norm(eye - center))
    if not samples or dist0 < 1e-9:
        return {"checked": False, "reason": "nothing to check"}
    n = len(samples)
    tol = 1e-3 / mpu + 0.01 * float(np.linalg.norm(hi - lo))

    async def score(eyes):
        rays, lens = [], []
        for e in eyes:
            for s in samples:
                v = s - e
                d = float(np.linalg.norm(v)) or 1e-9
                rays.append((e, v / d, 0.0, d))
                lens.append(d)
        res = await _raycast(rays)
        out = []
        for i in range(len(eyes)):
            seen = [_sees(res[i * n + j], lens[i * n + j], roots, boxes, tol) for j in range(n)]
            out.append((sum(ok for ok, _ in seen), [who for _, who in seen if who]))
        return out

    (vis0, blk0), = await score([eye])
    info = {"visible_points": f"{vis0}/{n}"}
    if vis0 == n:
        info["result"] = "clear: nothing in front"
        return info
    info["blocked_by"] = _top_blockers(blk0)

    _, cur_t = _eye_target(cam, stage)
    d0 = (eye - cur_t) / (float(np.linalg.norm(eye - cur_t)) or 1.0)
    if ctx.get("view"):  # the user chose the side: only step in front of the blocker
        dirs = [d0]
    else:
        az0, el0 = _angles_from_dir(d0, stage)
        dirs = [d0] + [_dir_from_angles(az0 + k * _OCC_AZ_STEP, el, stage)
                       for el in _OCC_ELEVATIONS for k in range(int(round(360 / _OCC_AZ_STEP)))]
    # each direction framed like focus does (same fill, centered), then capped by the free distance:
    # first hit outward from the object's box along the view line
    th, tv = ctx["tans"]
    fits = []
    for d in dirs:
        e, t = _fit_view(ctx["pts"], -d, stage, th, tv)
        fits.append((t, float(np.linalg.norm(e - t)) / ctx["factor"]))
    exits = [_ray_box_exit(t, d, lo, hi) for d, (t, _) in zip(dirs, fits)]
    hits = await _raycast([(t, d, x + tol, want) for d, (t, want), x in zip(dirs, fits, exits)])
    cands = []
    for d, (t, want), t_exit, h in zip(dirs, fits, exits, hits):
        margin = max(0.15 / mpu, 0.03 * want)
        dist = min(want, float(h.hit_t) - margin) if h.valid else want
        if dist >= max(t_exit + margin, 0.3 / mpu):  # else the eye would sit inside / right behind something
            cands.append((d, t, dist, want))
    if not cands:
        info["result"] = "no clear viewpoint found: left as framed, the object stays hidden"
        return info

    best = None
    for (d, t, dist, want), (vis, _) in zip(cands, await score([t + d * dist for d, t, dist, _ in cands])):
        turn = math.degrees(math.acos(max(-1.0, min(1.0, float(np.dot(d, d0))))))
        s = vis / n + 0.3 * dist / want - 0.2 * turn / 180.0
        if best is None or s > best[0]:
            best = (s, d, t, dist, want, vis, turn)
    _, d, t, dist, want, vis, turn = best
    if vis <= vis0:
        info["result"] = "no better viewpoint found: left as framed, partly hidden"
        return info
    _set_view(cam, t + d * dist, t)
    info.update(result="camera moved to see past the blockers", visible_points_after=f"{vis}/{n}",
                turned_deg=round(turn), distance_m=round(dist * mpu, 3))
    if dist < 0.9 * want:
        info["note"] = "camera stepped in front of the blockers: the object may not fit entirely on screen"
    return info


async def viewport_tool(action, **kwargs):
    """The LLM tool: viewport() plus, for focus, the line-of-sight fix. One Ctrl+Z undoes both."""
    if action != "focus":
        return viewport(action, **kwargs)
    import omni.kit.undo
    ctx = {}
    omni.kit.undo.begin_group()
    try:
        result = viewport(action, _group=False, _ctx=ctx, **kwargs)
        if ctx:
            try:
                result["line_of_sight"] = await _clear_line_of_sight(ctx)
            except Exception as e:  # never fail the focus itself because of the check
                result["line_of_sight"] = {"checked": False, "reason": f"{type(e).__name__}: {e}"}
    finally:
        omni.kit.undo.end_group()
    if ctx and str(result.get("line_of_sight", {}).get("result", "")).startswith("camera moved"):
        vp, stage = _viewport(), _stage()
        vis = _visible(stage, ctx["paths"])
        if vis is not None:
            result["in_view"] = f"{vis}/{len(ctx['paths'])}"
        result["camera_state"] = _state(vp, stage)
    return result


TOOL_DEF = {"type": "function", "function": {
    "name": "viewport",
    "description": (
        "Move the ACTIVE viewport camera (what the user sees). Undoable with Ctrl+Z; does not change scene objects. "
        "Units: meters, world axes. Returns camera_state (eye_m, target_m, distance_m, looking_toward). Actions:\n"
        "- focus: show objects. paths = prim paths from find_prims (several = fit all); [\"/\"] = whole scene; "
        "empty = current selection (nothing selected = whole scene). Selects them (select=false to skip). Optional view = side to "
        "look from, factor = extra zoom after fitting (2 = closer, 0.5 = more context). Use for "
        "'X 보여줘 / X로 가줘 / X 줌해줘 / 화면에 맞춰줘'. in_view says how many ended up on screen. "
        "focus also checks the line of sight: if walls or other objects hide the target it turns / steps the "
        "camera to a clear view (line_of_sight: visible_points, blocked_by, result). Tell the user when it moved "
        "or when the object is still hidden.\n"
        "- zoom: factor > 1 closer (2 = twice as close), < 1 farther. Around the target (orbit pivot).\n"
        "- orbit: rotate around the target. yaw_deg + = counter-clockwise seen from above; pitch_deg + = look "
        "more from above.\n"
        "- pan: slide camera and target together. right_m / up_m (screen directions), forward_m (into the screen).\n"
        "- view: look at the current target from a side: top, bottom, +x, -x, +y, -y, +z, -z (camera on that "
        "side of the target) or iso. Map words like 정면/오른쪽 to an axis and say which one you used.\n"
        "- look_at: turn toward paths (bbox center) or target [x,y,z] m without moving the camera.\n"
        "- set: eye and target [x,y,z] in m.   - get: current camera, selection, saved views.\n"
        "- save / restore: remember a view under name and go back to it later."),
    "parameters": {"type": "object", "properties": {
        "action": {"type": "string", "enum": list(ACTIONS)},
        "paths": {"type": "array", "items": {"type": "string"}, "description": "prim paths (focus, look_at)"},
        "view": {"type": "string", "enum": list(VIEWS)},
        "factor": {"type": "number", "description": "zoom factor: 2 = twice as close, 0.5 = twice as far"},
        "yaw_deg": {"type": "number"}, "pitch_deg": {"type": "number"},
        "right_m": {"type": "number"}, "up_m": {"type": "number"}, "forward_m": {"type": "number"},
        "eye": {"type": "array", "items": {"type": "number"}},
        "target": {"type": "array", "items": {"type": "number"}},
        "name": {"type": "string", "description": "save / restore name (default 'default')"},
        "select": {"type": "boolean", "description": "focus: also select the prims (default true)"},
    }, "required": ["action"]}}}
