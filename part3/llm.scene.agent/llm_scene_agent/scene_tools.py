"""Tools the LLM can call.

Instead of one hand-written tool per feature, the LLM writes Python and runs it inside Isaac Sim
(run_python). Because gpt-oss-120b does not know the Isaac Sim 6.2 API, it gets lookup tools
(search_api, get_doc) that read the real, installed 6.2 modules and NVIDIA's 6.2 agent guides.
get_scene_summary / get_prim_info stay as fast, reliable read-only shortcuts.

All functions are called on the Kit main thread (USD edits are main-thread only).
"""
import numpy as np
import omni.timeline
import omni.usd
from pxr import Usd, UsdGeom, UsdPhysics

from . import (api_search, compare, console_log, history, inspection, kpi, pipes, py_runner, search, simready,
               specs, status, viewport, violations)

SCENE_ROOT = "/"  # summarize the whole stage (/World, /Lab, ...)
_SYSTEM_PREFIXES = ("/OmniverseKit_", "/Render")  # Kit viewport cameras / render settings
_SKIP_TYPES = {"Shader", "Material", "GeomSubset", "Scope", "NodeGraph"}
_SUMMARY_CHAR_BUDGET = 6500  # agent.MAX_TOOL_RESULT is 8000; stop early instead of being cut mid-JSON


def _stage():
    stage = omni.usd.get_context().get_stage()
    if stage is None:
        raise RuntimeError("열린 스테이지가 없습니다")
    return stage


def _r(v, n=3):
    return [round(float(x), n) for x in v]


def _prim(path):
    prim = _stage().GetPrimAtPath(path)
    if not prim or not prim.IsValid():
        raise ValueError(f"프림이 없습니다: {path}")
    return prim


def _physics_kind(prim):
    if prim.HasAPI(UsdPhysics.ArticulationRootAPI):
        return "articulation_root"
    if prim.HasAPI(UsdPhysics.RigidBodyAPI):
        return "rigid_body"
    if prim.HasAPI(UsdPhysics.CollisionAPI):
        return "collider"
    return None


# ---------------------------------------------------------------- identification clues
# Prim names are often generic (Mesh_01, Xform), so the summary also gives text clues
# a text-only LLM can use to recognize an object: source asset file, material, shape, on-screen.
_MAX_TOPO_INDICES = 300_000  # skip hole counting for very large meshes (speed)


_asset_files = search.asset_files      # file names of references/payloads on a prim
_material_name = search.material_name  # bound material name


def _mesh_holes(prim):
    """Number of through-holes (genus) of a closed mesh via Euler characteristic, else None.
    A donut/torus/ring gives 1, a sphere/cube gives 0."""
    mesh = UsdGeom.Mesh(prim)
    counts = mesh.GetFaceVertexCountsAttr().Get()
    idx = mesh.GetFaceVertexIndicesAttr().Get()
    if not counts or not idx or len(idx) > _MAX_TOPO_INDICES:
        return None
    counts = np.asarray(counts, dtype=np.int64)
    idx = np.asarray(idx, dtype=np.int64)
    ends = np.cumsum(counts) - 1
    starts = ends - counts + 1
    nxt = np.arange(len(idx)) + 1
    nxt[ends] = starts  # each face's last vertex connects back to its first
    edges = np.sort(np.stack([idx, idx[nxt]], 1), 1)
    uniq, uses = np.unique(edges, axis=0, return_counts=True)
    if np.any(uses != 2):  # open (boundary) or non-manifold -> genus is not meaningful
        return None
    euler = len(np.unique(idx)) - len(uniq) + len(counts)
    if euler % 2:
        return None
    return max(0, (2 - euler) // 2)


def _shape_hint(prim, size):
    """Short text such as 'flat; ring/torus shape (closed mesh with 1 hole)'."""
    hints = []
    dims = sorted(float(x) for x in size)
    if dims[2] > 0:
        if dims[0] < 0.35 * dims[2]:
            hints.append("flat" if dims[1] > 0.6 * dims[2] else "long/thin")
        elif dims[0] > 0.8 * dims[2]:
            hints.append("roughly cubic/round proportions")
    t = prim.GetTypeName()
    if t in ("Sphere", "Cube", "Cylinder", "Cone", "Capsule", "Plane"):
        hints.append(f"primitive {t.lower()}")
    elif prim.IsA(UsdGeom.Mesh):
        try:
            holes = _mesh_holes(prim)
        except Exception:
            holes = None
        if holes == 1:
            hints.append("ring/torus shape (closed mesh with 1 hole)")
        elif holes:
            hints.append(f"closed mesh with {holes} holes")
        elif holes == 0:
            hints.append("closed solid, no hole")
    return "; ".join(hints) or None


def _view_frustum(stage):
    """World-space frustum of the active viewport camera, or None."""
    try:
        from omni.kit.viewport.utility import get_active_viewport
        vp = get_active_viewport()
        cam_prim = stage.GetPrimAtPath(str(vp.camera_path)) if vp else None
        if not cam_prim or not cam_prim.IsA(UsdGeom.Camera):
            return None
        cam = UsdGeom.Camera(cam_prim).GetCamera(Usd.TimeCode.Default())
        res = getattr(vp, "resolution", None)
        if res and res[0] and res[1]:  # match the viewport's aspect ratio (horizontal fit)
            cam.verticalAperture = cam.horizontalAperture * res[1] / res[0]
        return cam.frustum
    except Exception:
        return None


# ---------------------------------------------------------------- read-only shortcuts
def get_scene_summary(root=SCENE_ROOT, max_prims=150, max_depth=5):
    stage = _stage()
    mpu = UsdGeom.GetStageMetersPerUnit(stage) or 1.0
    root_prim = _prim(root)
    xcache = UsdGeom.XformCache()
    bcache = UsdGeom.BBoxCache(Usd.TimeCode.Default(), [UsdGeom.Tokens.default_, UsdGeom.Tokens.render])
    base_depth = root_prim.GetPath().pathElementCount
    prims, truncated = [], False
    frustum = _view_frustum(stage)

    chars = 0  # keep the result under the tool-result limit so the LLM never sees cut-off JSON
    depth_pruned = False
    it = iter(Usd.PrimRange(root_prim))
    for prim in it:
        if prim.IsPseudoRoot():
            continue
        path = str(prim.GetPath())
        if prim.GetTypeName() in _SKIP_TYPES or path.startswith(_SYSTEM_PREFIXES):
            it.PruneChildren()
            continue
        depth = prim.GetPath().pathElementCount - base_depth
        if depth >= max_depth:
            if prim.GetChildren():
                depth_pruned = True
            it.PruneChildren()
        if len(prims) >= max_prims or chars > _SUMMARY_CHAR_BUDGET:
            truncated = True
            break
        info = {"path": path, "type": prim.GetTypeName() or "(none)"}
        if prim.IsA(UsdGeom.Xformable):
            info["position_m"] = _r(xcache.GetLocalToWorldTransform(prim).ExtractTranslation() * mpu)
        assets = _asset_files(prim)
        if assets:
            info["asset_file"] = assets
        if prim.IsA(UsdGeom.Gprim) or assets:
            bbox = bcache.ComputeWorldBound(prim)
            rng = bbox.ComputeAlignedRange()
            if not rng.IsEmpty():
                size = rng.GetSize() * mpu
                info["size_m"] = _r(size)
                if frustum is not None:
                    info["on_screen"] = bool(frustum.Intersects(bbox))
                if prim.IsA(UsdGeom.Gprim):
                    shape = _shape_hint(prim, size)
                    if shape:
                        info["shape"] = shape
            if prim.IsA(UsdGeom.Gprim):
                mat = _material_name(prim)
                if mat:
                    info["material"] = mat
        kind = _physics_kind(prim)
        if kind:
            info["physics"] = kind
        if prim.IsA(UsdPhysics.Joint):
            info["joint"] = True
        prims.append(info)
        chars += len(str(info))

    tl = omni.timeline.get_timeline_interface()
    result = {
        "up_axis": UsdGeom.GetStageUpAxis(stage),
        "meters_per_unit": mpu,
        "simulation": "playing" if tl.is_playing() else ("stopped" if tl.is_stopped() else "paused"),
        "on_screen_checked": frustum is not None,
        "prims": prims,
        "truncated": truncated,
    }
    if truncated or depth_pruned:
        result["complete"] = False
        result["note"] = ("PARTIAL LIST: some prims are not shown (count or depth limit). Absence from this list "
                          "proves nothing. To find or count objects use find_prims, or pass a narrower root.")
    return result


def find_prims(keywords, root=SCENE_ROOT, max_results=60):
    """Find and count objects in the WHOLE stage by keywords (+ Korean/English synonyms) matched against names,
    asset files, materials, semantic labels and SimReady tags. See search.py."""
    return search.find_objects(_stage(), keywords, root=root, max_results=max_results)


def get_prim_info(path):
    prim = _prim(path)
    attrs = {}
    for a in prim.GetAuthoredAttributes():
        v = a.Get()
        if v is not None:
            attrs[a.GetName()] = str(v)[:120]
        if len(attrs) >= 40:
            break
    return {
        "path": path,
        "type": prim.GetTypeName(),
        "applied_schemas": list(prim.GetAppliedSchemas()),
        "attributes": attrs,
        "children": [c.GetName() for c in prim.GetChildren()][:40],
    }


def get_simready_assets(root=SCENE_ROOT, asset=None, detail=False):
    """SimReady instances grouped by asset with count, unit weight, subtotal, formula and total (simready.py)."""
    return simready.list_simready_assets(_stage(), root=root, asset=asset, detail=bool(detail))


def get_inspection_schedule(root=SCENE_ROOT, today=None, within_days=31, asset=None):
    """Overdue / upcoming inspections and warranty / service-life ends from fm:* attributes (inspection.py)."""
    return inspection.inspection_schedule(_stage(), root=root, today=today, within_days=within_days, asset=asset)


def record_inspection(paths, task=None, date=None):
    """Record a done inspection in fm:inspectionLog (inspection.py)."""
    return inspection.record_inspection(_stage(), paths, task=task, date=date)


def find_nozzles(equipment=None, loop=None, free_only=False):
    """Pipe connection points (nozzles) with loop / role / direction / size (pipes.py)."""
    return pipes.find_nozzles(_stage(), equipment=equipment, loop=loop, free_only=bool(free_only))


async def route_pipes(routes=None, suggested=None, replace_occupying=False):
    """Make pipes with the Pipe Router extension's solver (pipes.py). The search runs in a worker thread
    (pure numpy) so Isaac Sim stays responsive; reading / writing USD stays on the main thread."""
    import asyncio
    import threading
    stage = _stage()
    job = pipes.prepare(stage, pipes.collect(stage, routes, suggested), bool(replace_occupying))
    if "choices" in job:
        return job
    job["cancel"] = threading.Event()
    work = asyncio.get_event_loop().run_in_executor(None, pipes.solve, job)
    try:
        # shield: on timeout only our wait ends; the thread is told to stop via job["cancel"]
        solved = await asyncio.wait_for(asyncio.shield(work), pipes.SOLVE_TIMEOUT_S)
    except asyncio.TimeoutError:
        job["cancel"].set()
        work.add_done_callback(lambda f: f.cancelled() or f.exception())   # silence the Cancelled it ends with
        return pipes.timeout_report(job, pipes.SOLVE_TIMEOUT_S)
    return pipes.build(_stage(), job, solved)


def get_status(root=SCENE_ROOT, group_by="room", asset=None, list_items=False, today=None):
    """Facility status grouped by room / discipline / category / system with summed loads (status.py)."""
    return status.facility_status(_stage(), root=root, group_by=group_by, asset=asset, today=today,
                                  list_items=bool(list_items))


def check_violations(root=SCENE_ROOT, kinds=None, today=None):
    """Placement rules, install clearances, overlaps and overdue inspections in one list (violations.py)."""
    return violations.check_violations(_stage(), root=root, kinds=kinds, today=today)


def compare_assets(items, fields=None, only_differences=False):
    """Equipment / rooms side by side with numeric diff and ratio (compare.py)."""
    return compare.compare_items(_stage(), items, fields=fields, only_differences=bool(only_differences))


def get_kpis(root=SCENE_ROOT, ids=None, record=False, today=None):
    """KPIs vs targets (kpi.py, targets in kpi_targets.py); record=True stores today's values for trends."""
    return kpi.get_kpis(_stage(), root=root, today=today, ids=ids, record=bool(record))


def get_spec(query=None, doc="all"):
    """Rows of the 시방서 / 성능지표 tables containing the query words (specs.py)."""
    return specs.lookup(query, doc=doc)


def get_trend(metrics=None, start=None, end=None, interval="day", periods=None):
    """Trend / period comparison of operating metrics and recorded KPIs (history.py)."""
    return history.get_trend(metrics=metrics, start=start, end=end, interval=interval, periods=periods)


# ---------------------------------------------------------------- tool definitions
def _fn(name, desc, props=None, required=()):
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": {
        "type": "object", "properties": props or {}, "required": list(required)}}}


TOOL_DEFS = [
    _fn("run_python",
        "Execute Python inside the running Isaac Sim 6.2 app (main thread) and return stdout, the value of the last "
        "expression, or the traceback. Top-level `await` is allowed. Variables persist between calls. Use it for ANY "
        "inspection or change (create, move, delete, physics, robots, cameras, lights, materials, simulation, files).",
        {"code": {"type": "string", "description": "Python source. print() what you need to see."}}, ["code"]),
    _fn("search_api",
        "Search the installed Isaac Sim 6.2 Python API (real signatures) and NVIDIA's 6.2 guides by keywords. "
        "Only for API/how-to questions; it cannot find objects or assets in the scene (use find_prims).",
        {"query": {"type": "string", "description": "English keywords, e.g. 'articulation joint position target'"}},
        ["query"]),
    _fn("get_doc", "Exact signature and docstring of an Isaac Sim / Omniverse function, class or method "
        "(full dotted name, e.g. isaacsim.core.experimental.prims.Articulation.set_dof_position_targets).",
        {"name": {"type": "string"}}, ["name"]),
    _fn("get_scene_summary",
        "Fast overview of the whole stage (all top-level paths such as /World, /Lab): path, type, world position m, "
        "size m, physics role, simulation state, plus identification clues: asset_file (source USD file name), "
        "material (bound material name), shape (e.g. 'flat; ring/torus shape (closed mesh with 1 hole)'), "
        "on_screen (inside the active viewport camera view). Prim names are often generic (Mesh_01); "
        "use these clues to find an object the user describes. Output is size-capped (~150 prims): raising "
        "max_prims does not show more; pass root to zoom into a subtree, or use find_prims. Call it once per turn.",
        {"root": {"type": "string"}, "max_prims": {"type": "integer"}, "max_depth": {"type": "integer"}}),
    _fn("get_prim_info", "Authored attributes, applied schemas and children of one prim", {"path": {"type": "string"}},
        ["path"]),
    _fn("find_prims",
        "Find and COUNT objects anywhere in the stage (no depth or count limit). Keywords are matched against prim "
        "name, asset file name, material, semantic labels and SimReady tags (asset name, category, class, model, "
        "wikidata label), and expanded with a built-in Korean/English synonym list (덕트 -> duct, hvac, vent, "
        "ventilation, ...; see synonyms_added). Short words (<=4 letters) match whole words only. A SimReady asset "
        "counts once (its parts merged); folders that contain SimReady assets are listed under 'groups', not counted. "
        "Always use this for 'how many X' / 'is there an X' / 'where is X' / 'X 찾아줘'. Pass the user's word "
        "(Korean is fine) plus any extra English synonyms, e.g. ['덕트', 'air_duct'].",
        {"keywords": {"type": "array", "items": {"type": "string"}},
         "root": {"type": "string"}, "max_results": {"type": "integer"}}, ["keywords"]),
    _fn("get_simready_assets",
        "List the SimReady assets (equipment / props with SimReady metadata) in the stage, grouped by asset: count, "
        "category (UPS, CRAH, CDU, ...), unit_weight_kg and where it came from, subtotal_kg with a ready formula "
        "('830 kg x 2 = 1,660 kg'), total_weight_kg / total_formula, instance paths and a metadata summary "
        "(manufacturer, model, size). Use it for ANY question about SimReady assets, equipment lists, counts, "
        "weight / mass / load totals or asset specs. The arithmetic is already done: report its numbers.",
        {"root": {"type": "string", "description": "subtree to count, e.g. /World/ServerRoom (default: whole stage)"},
         "asset": {"type": "string",
                   "description": "only assets whose name or category contains this text, e.g. 'UPS', 'APM2'"},
         "detail": {"type": "boolean",
                    "description": "true = full metadata / spec sheet (use with asset=, output is long)"}}),
    _fn("read_console",
        "Read Isaac Sim's console log (carb warnings/errors from PhysX, USD, Kit, extensions), grouped with counts "
        "and fix hints. run_python already attaches logs from its own run; use this for logs produced later or "
        "outside your code: while the simulation plays, after the user's own UI actions, or to diagnose "
        "'why does X not move / not appear'.",
        {"level": {"type": "string", "enum": ["error", "warn", "info"], "description": "minimum level (default warn)"},
         "scope": {"type": "string", "enum": ["new", "all"],
                   "description": "new = since your previous answer (default), all = whole recent buffer"},
         "contains": {"type": "array", "items": {"type": "string"},
                      "description": "keep only messages containing any of these words (e.g. ['physx', 'joint'])"},
         "max_lines": {"type": "integer"}}),
    _fn("get_inspection_schedule",
        "Inspection (점검) schedule of the facility equipment from its fm:* attributes: overdue items (with due date, "
        "days_left < 0 and missed_cycles), items due within within_days, warranty / service-life ends, daily tasks, "
        "and legal inspections whose cycle is not written (legal_cycle_unknown: never guess those). Due date = last "
        "recorded inspection (else install date) + cycle parsed from fm:pmInterval ('월간', '분기', '반기', "
        "'연 1회', '3년'). Use it for ANY question about 점검일, 점검 주기, 밀린/다음 점검, 이번 달 점검, 보증 만료. "
        "The date arithmetic is done: report its dates.",
        {"root": {"type": "string", "description": "subtree, e.g. /World/ServerRoom (default: whole stage)"},
         "today": {"type": "string", "description": "YYYY-MM-DD reference date (default: today)"},
         "within_days": {"type": "integer", "description": "look-ahead window in days (default 31)"},
         "asset": {"type": "string", "description": "only assets whose path / tag / name / category / room "
                                                    "contains this text, e.g. 'UPS', 'CRAH-01', '항온항습기'"}}),
    _fn("record_inspection",
        "Record that an inspection was done (appends 'date|item' to the asset's fm:inspectionLog), so it leaves the "
        "overdue list and its next due date moves. Returns the next due date of each recorded item. Only when the "
        "user says an inspection WAS done (점검했어 / 점검 완료 기록해줘). saved_to.file = the scene file it goes into "
        "(in memory until saved, see saved_to.state) and saved_at = prim path.attribute: tell both.",
        {"paths": {"type": "array", "items": {"type": "string"}, "description": "asset prim paths"},
         "task": {"type": "string", "description": "text of the item, e.g. '월간' or '필터' (default: all items)"},
         "date": {"type": "string", "description": "YYYY-MM-DD (default: today)"}}, ["paths"]),
    _fn("find_nozzles",
        "List pipe connection points (nozzles, customData routing:portLocal or routing:port) with equipment, system (e.g. '냉수 공급 "
        "(CHS)'), loop (HW/HTG/CHW/CW/TCS/MU), role (supply/return/makeup/drain), direction (입구/출구), nominal "
        "size and whether a pipe is already connected. Use it before route_pipes when the user names equipment "
        "but the right nozzle is unclear, or for '어디에 배관을 연결할 수 있어?'.",
        {"equipment": {"type": "string", "description": "equipment path, name or tag, e.g. '/World/ServerRoom/CDU_2'"},
         "loop": {"type": "string", "description": "loop code or system word, e.g. 'CHW', '냉수'"},
         "free_only": {"type": "boolean", "description": "only nozzles with no pipe yet"}}),
    _fn("route_pipes",
        "Create or connect PIPES with the Pipe Router extension (findingroute.pipe_router): orthogonal routes that "
        "avoid equipment, walls and other pipes, leave / enter each nozzle along its axis, flanged straight + "
        "elbow models under /World/RoutedPipes, tagged with system, size, water volume and loop check. ALWAYS use "
        "this for 배관 만들기 / 연결 / 깔기 / 다시 배치; never build pipes from cylinders in run_python. "
        "start / end: a nozzle path (best), an equipment path / name (the matching nozzle pair of the same loop and "
        "role, outlet -> inlet, is chosen; ambiguous -> 'choices' to ask the user), or 'x, y, z' m. size_a "
        "(15-300, A = outside diameter mm) defaults to the smaller nozzle size. A route with the same name "
        "replaces its old pipe. suggested=['all'] routes every route listed in the scene (routing:suggestedRoutes) "
        "together, or a list of their names. Several routes in one call are placed together (no order effects). "
        "One nozzle takes ONE pipe: two routes on the same nozzle (no tee / header pipes), or a route onto a nozzle "
        "another pipe already uses (occupied_by lists it), are refused with 'choices'. replace_occupying=true "
        "deletes those occupying pipes first: ONLY after the user agreed. Use nozzle paths exactly as find_nozzles "
        "returned them; never invent one. Routing stops after a time limit (timed_out=true, nothing built).",
        {"routes": {"type": "array", "items": {"type": "object", "properties": {
            "start": {"type": "string", "description": "nozzle path, equipment path / name, or 'x, y, z' m"},
            "end": {"type": "string", "description": "nozzle path, equipment path / name, or 'x, y, z' m"},
            "size_a": {"type": "integer"}, "name": {"type": "string"}}, "required": ["start", "end"]}},
         "suggested": {"type": "array", "items": {"type": "string"},
                       "description": "suggested route names of the scene, or ['all'] for every one"},
         "replace_occupying": {"type": "boolean", "description": "delete the existing pipes on the requested "
                               "nozzles (occupied_by) and connect; only after the user said yes"}}),
    _fn("get_status",
        "Facility status (현황) of the assets (prims with asset:tag) grouped by room (default), discipline (기계/전기/"
        "통신/소방/건축), category or system: count, tags, summed weight_kg, it_load_kW, cooling_capacity_kW, "
        "input_power_kW, ups_rating_kVA, overdue / upcoming inspections, and per room the area, allowed floor load and "
        "floor_load_use_pct. *_n says how many assets had a value. Use it for 현황 / 몇 대 / 방별·분야별 집계 / "
        "IT 부하 합계. asset= words narrow it (all must match) and list the items.",
        {"root": {"type": "string"},
         "group_by": {"type": "string", "enum": ["room", "discipline", "category", "system"]},
         "asset": {"type": "string", "description": "e.g. 'UPS', '전기', 'CRAH', '서버실'"},
         "list_items": {"type": "boolean", "description": "list every asset with its values (longer output)"},
         "today": {"type": "string", "description": "YYYY-MM-DD for the inspection counts (default today)"}}),
    _fn("check_violations",
        "Find violations (위반사항) in one call: placement (placement_rules: 소화전 벽 등짐·정면 공간·바닥), "
        "clearance (the larger of the 시방서 table and the manufacturer install clearances in the scene: rack "
        "front/rear/side mm, equipment service space mm; basis = clause), "
        "overlap (two floor-standing assets' boxes interpenetrate), inspection (overdue; legal = high). Each item has "
        "kind, severity (high/medium), tag, path and a Korean msg to report as is, plus blocked_by / fix. Use it for "
        "위반 / 규칙 검사 / 간격 확인 / 이격 / 겹침 / 문제 있는 설비, and after any placement change "
        "(kinds=['placement','clearance','overlap'], root=the room).",
        {"root": {"type": "string", "description": "subtree, e.g. /World/ServerRoom (default whole stage)"},
         "kinds": {"type": "array", "items": {"type": "string",
                                             "enum": ["placement", "clearance", "overlap", "inspection"]}},
         "today": {"type": "string", "description": "YYYY-MM-DD for overdue inspections (default today)"}}),
    _fn("compare_assets",
        "Compare equipment or rooms side by side (비교): items are tags ('CRAH-01'), paths, names or room names "
        "('서버실'); one word matching several (['UPS']) compares all of them. Rows: field, values per item, and for "
        "numbers diff (item - first item) and ratio (item / first). Rooms are compared on summed status values "
        "(count, weight, IT load, cooling, overdue inspections, floor load) and space data. Report its diff/ratio, "
        "never subtract yourself. 'choices' in the result = ask the user which one.",
        {"items": {"type": "array", "items": {"type": "string"}},
         "fields": {"type": "array", "items": {"type": "string"},
                    "description": "only fields containing these words, e.g. ['perf', 'elec', 'weight']"},
         "only_differences": {"type": "boolean", "description": "hide fields that are the same everywhere"}},
        ["items"]),
    _fn("get_kpis",
        "KPIs (목표·KPI 관리) computed from the scene and judged against the targets of the 성능지표 table (pi, basis, owner given; kpi_targets.py drafts marked 초안 only where the table has no row): "
        "배치 규칙 준수율, 설치 이격 준수율, 점검 준수율, 바닥 하중 사용률, 냉각 용량 대비 IT 부하, 공랭 부하 대비 CRAH "
        "현열 용량, 버스덕트 부하율, 배관 노즐 연결률, 보증 만료 임박, plus operating_kpis (PUE, 서버실 온도·습도, 냉수 "
        "온도, 냉동기 부하율, 알람) from the history file over its last 7 days. Each has value, target, status "
        "(달성/미달), formula and detail. record=true stores today's scene KPI values in the history for later "
        "trends (only when the user asks to 기록/저장); the result's recorded.file is the saved file path - tell it.",
        {"root": {"type": "string"},
         "ids": {"type": "array", "items": {"type": "string"},
                 "description": "only these KPI ids or label words, e.g. ['점검'] (skips operating KPIs)"},
         "record": {"type": "boolean"},
         "today": {"type": "string", "description": "YYYY-MM-DD (default today)"}}),
    _fn("get_trend",
        "Trend (추이) of operating metrics and recorded KPIs from the history file: per day / hour / week avg, min, "
        "max, change first -> last period (delta, pct), peak / low with time, target breaches (count, first, worst), "
        "annotated events, and periods=[{label,start,end},...] for period-vs-period comparison (주중 vs 주말, 날짜 "
        "비교). Metrics: it_load_kW, cooling_load_kW, chiller_power_kW, facility_power_kW, pue, server_room_temp_C, "
        "server_room_rh_pct, chw_supply_temp_C, tcs_supply_temp_C, chiller_load_pct, alarm_count (Korean words such "
        "as '온도' also match). LAST WEEK'S DATA IS DUMMY (dummy=true): always tell the user it is 가상 데이터.",
        {"metrics": {"type": "array", "items": {"type": "string"}},
         "start": {"type": "string", "description": "YYYY-MM-DD or YYYY-MM-DDTHH:MM"},
         "end": {"type": "string", "description": "YYYY-MM-DD (whole day) or YYYY-MM-DDTHH:MM"},
         "interval": {"type": "string", "enum": ["hour", "day", "week", "all"]},
         "periods": {"type": "array", "items": {"type": "object", "properties": {
             "label": {"type": "string"}, "start": {"type": "string"}, "end": {"type": "string"}}}}}),
    _fn("get_spec",
        "Look up the design documents (DUMMY training documents, data/*.csv): 시방서 (spec: clause 조항, item, "
        "target equipment, check type, value, unit, basis) and 성능지표 (pi: indicator no., KPI code, lower / upper "
        "limit, judged statistic, measuring cycle, basis, department, person in charge). Use it for '시방서에 ~ 기준 "
        "뭐야', '~ 근거', '이 KPI 담당자', '점검 주기 기준'. Every word of query must appear in the row. Cite 조항 / "
        "지표번호 and say the documents are 가상 문서.",
        {"query": {"type": "string", "description": "words, e.g. 'UPS', '이격 서버랙', 'PUE', '정우진'"},
         "doc": {"type": "string", "enum": ["all", "spec", "pi"]}}),
    viewport.TOOL_DEF,
]

_REGISTRY = {
    "find_prims": find_prims,
    "run_python": py_runner.run_python,  # async
    "search_api": api_search.search_api,
    "get_doc": api_search.get_doc,
    "get_scene_summary": get_scene_summary,
    "get_prim_info": get_prim_info,
    "read_console": console_log.read_console,
    "get_simready_assets": get_simready_assets,
    "viewport": viewport.viewport_tool,  # async (focus checks the line of sight with RTX raycasts)
    "get_inspection_schedule": get_inspection_schedule,
    "record_inspection": record_inspection,
    "find_nozzles": find_nozzles,
    "route_pipes": route_pipes,  # async
    "get_status": get_status,
    "check_violations": check_violations,
    "compare_assets": compare_assets,
    "get_kpis": get_kpis,
    "get_trend": get_trend,
    "get_spec": get_spec,
}


def execute_tool(name, args):
    """Return the tool result, or an awaitable for async tools (run_python)."""
    fn = _REGISTRY.get(name)
    if fn is None:
        raise ValueError(f"unknown tool: {name}. Available: {', '.join(_REGISTRY)}")
    return fn(**args)


def reset():
    py_runner.reset_namespace()


# the LLM sometimes calls these from inside run_python code; make that work too
py_runner.EXTRA_NAMES.update(get_scene_summary=get_scene_summary, get_prim_info=get_prim_info, find_prims=find_prims,
                             read_console=console_log.read_console, get_simready_assets=get_simready_assets,
                             viewport=viewport.viewport, get_inspection_schedule=get_inspection_schedule,
                             record_inspection=record_inspection, find_nozzles=find_nozzles,
                             get_status=get_status, check_violations=check_violations,
                             compare_assets=compare_assets, get_kpis=get_kpis, get_trend=get_trend,
                             get_spec=get_spec)
try:  # bounding-box placement helpers (bbox, place_next_to, arrange_in_row, gap_between, find_overlaps, drop_to_floor)
    from . import spatial
    py_runner.EXTRA_NAMES.update(spatial.HELPERS)
except Exception as _e:  # never break the extension because of helpers
    import carb
    carb.log_warn(f"[llm.scene.agent] spatial helpers unavailable: {_e}")
