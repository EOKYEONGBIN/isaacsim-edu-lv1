"""Pipes through the Pipe Router extension (findingroute.pipe_router), not hand-made cylinders.

"칠러에서 CDU2로 배관 연결해줘", "추천 경로 배관 깔아줘" -> the LLM calls find_nozzles / route_pipes, and this module
drives the router's own core (the same solver as its [동시 배치] button):
  nozzles   prims with customData "routing:portLocal" or the older world "routing:port"
            (+ direction, port:loop / port:role / port:nominalSize)
  routing   Hanan lattice + negotiated congestion (core.scene.prepare_many / solve_cached): avoids equipment,
            walls and the other pipes, leaves / enters each nozzle along its axis, keeps under-floor units under
            the raised floor (core.zones)
  output    /World/RoutedPipes/Pipe_NN (flanged straight + 90 deg elbow models, core.builder), tagged with loop,
            size, water volume and from / to nozzles (core.hydro), and stored in /World/PipeRouting/RouteCache so
            the router window and later calls reuse a route while it stays clear (core.routecache)

Split for Kit: prepare() and build() touch USD (main thread); solve() is pure numpy (worker thread).
Pure pxr + the router's core: testable without Kit (python with usd-core + numpy).
"""
import os
import re
import sys
import time

ROUTER_DIR = os.environ.get(
    "PIPE_ROUTER_DIR", r"C:/Users/DT/Desktop/LHS/education/Findingroute/exts/findingroute.pipe_router")
MARKER_ROOT = "/World/PipeRouting"          # same paths as the router window (its extension.py)
CACHE_ROOT = f"{MARKER_ROOT}/RouteCache"
OUTPUT_ROOT = "/World/RoutedPipes"
DEBUG_ROOT = "/World/RouteDebug"
SCENE_ROOT = "/World"
EXCLUDE = ["/World/ground", MARKER_ROOT, DEBUG_ROOT, CACHE_ROOT]
SETTINGS = {"res": 0.2, "clearance": 0.1, "bend": 5.0, "vertical": 1.0}   # m / cost units: the window's defaults
SOLVE_TIMEOUT_S = float(os.environ.get("PIPE_ROUTE_TIMEOUT_S", "60"))   # route_pipes gives up after this
DEFAULT_SIZE_A = 100
PORT_MATCH_M = 0.01


class _Core:
    """The router's core modules, imported on first use (the extension may load after this one)."""
    _mods = None

    @classmethod
    def get(cls):
        if cls._mods is None:
            try:
                import findingroute.pipe_router.core  # noqa: F401  (loaded by the enabled extension)
            except ImportError:
                if ROUTER_DIR not in sys.path and os.path.isdir(ROUTER_DIR):
                    sys.path.append(ROUTER_DIR)
                try:
                    import findingroute.pipe_router.core  # noqa: F401,F811
                except ImportError as e:
                    raise RuntimeError(
                        f"Pipe Router 확장(findingroute.pipe_router)을 찾지 못했습니다: {e}. "
                        f"확장을 켜거나 환경 변수 PIPE_ROUTER_DIR로 위치를 지정하세요 (기본 {ROUTER_DIR})") from e
            from findingroute.pipe_router.core import builder, hydro, ports, routecache, scene, zones
            from findingroute.pipe_router.core.negotiate import PipeSpec
            cls._mods = dict(builder=builder, hydro=hydro, ports=ports, routecache=routecache, scene=scene,
                             zones=zones, PipeSpec=PipeSpec)
        return cls._mods


def _mpu(stage):
    from pxr import UsdGeom
    return UsdGeom.GetStageMetersPerUnit(stage) or 1.0


def _attr(prim, name, default=None):
    a = prim.GetAttribute(name) if prim else None
    return a.Get() if a and a.HasAuthoredValue() else default


def _size_of(prim):
    m = re.match(r"\s*(\d+)", str(_attr(prim, "port:nominalSize", "") or ""))
    return int(m.group(1)) if m else None


def _key(text):
    return re.sub(r"[\s_\-]", "", str(text)).lower()


# ---------------------------------------------------------------- nozzles
def _connected(stage, ignore_routes=()):
    """Nozzle paths that a routed pipe already ends on (pipe:from / pipe:to written by core.hydro).
    Pipes of `ignore_routes` (route names about to be replaced) do not count."""
    out = set()
    root = stage.GetPrimAtPath(OUTPUT_ROOT)
    for pipe in (root.GetChildren() if root else []):
        if _attr(pipe, "pipe:route") in ignore_routes:
            continue
        for rel in ("pipe:from", "pipe:to"):
            r = pipe.GetRelationship(rel)
            if r:
                out |= {str(t) for t in r.GetTargets()}
    return out


def _occupying_pipes(stage, nozzle_path, ignore_routes=()):
    """Routed pipes that end on this nozzle (except those of `ignore_routes`), with both ends for the user."""
    out = []
    root = stage.GetPrimAtPath(OUTPUT_ROOT)
    for pipe in (root.GetChildren() if root else []):
        if _attr(pipe, "pipe:route") in ignore_routes:
            continue
        ends = {}
        for rel in ("pipe:from", "pipe:to"):
            r = pipe.GetRelationship(rel)
            ends[rel] = [str(t) for t in r.GetTargets()] if r else []
        if nozzle_path not in ends["pipe:from"] + ends["pipe:to"]:
            continue
        other = [p for p in ends["pipe:from"] + ends["pipe:to"] if p != nozzle_path]
        other_eq = stage.GetPrimAtPath(other[0]).GetParent() if other and stage.GetPrimAtPath(other[0]) else None
        out.append({"pipe": str(pipe.GetPath()), "route": _attr(pipe, "pipe:route"),
                    "system": _attr(pipe, "pipe:system"), "size": _attr(pipe, "pipe:nominalSize"),
                    "other_end": other[0] if other else None,
                    "other_end_equipment": (_attr(other_eq, "asset:name") or other_eq.GetName()) if other_eq else None})
    return out


def _similar_nozzles(stage, text, n=6):
    """Nozzle paths close to a wrong path / name the LLM typed (for the error message)."""
    import difflib
    paths = [str(p.GetPath()) for p in _all_nozzles(stage)]
    t = str(text).strip()
    # nozzles under the deepest prim of the typed path that exists (e.g. /World/RiserRoom/Headers/<typo>)
    near = []
    if t.startswith("/"):
        parts = t.rstrip("/").split("/")
        for k in range(len(parts) - 1, 3, -1):   # /World/<Room>/<Equipment> at least: a room is too broad
            base = "/".join(parts[:k])
            if stage.GetPrimAtPath(base):
                near = [p for p in paths if p.startswith(base + "/")]
                break

    def last2(p):   # "CRAH_1/Nozzle_ChwSupply": equipment + nozzle name, the part a guess gets nearly right
        return "/".join(p.rstrip("/").split("/")[-2:]).lower()
    keys = {last2(p): p for p in paths}
    named = [keys[k] for k in difflib.get_close_matches(last2(t), list(keys), n=n, cutoff=0.4)]
    out = []
    for p in near + named:
        if p not in out:
            out.append(p)
    return out[:n]


def _is_nozzle(prim):
    """The router's own test (core.ports.has_port): a port in either form, "routing:portLocal" or the
    older world "routing:port". The router rewrites the latter into the former when a scene opens
    (localize_ports), so a key check of our own would miss nozzles whenever that format changes."""
    return _Core.get()["ports"].has_port(prim)


def _all_nozzles(stage):
    has_port = _Core.get()["ports"].has_port
    for prim in stage.Traverse():
        if has_port(prim):
            yield prim


def _equipment(prim):
    return prim.GetParent()


def _nozzle_row(prim, connected):
    eq = _equipment(prim)
    return {"path": str(prim.GetPath()), "equipment": str(eq.GetPath()),
            "equipment_name": _attr(eq, "asset:name"), "tag": _attr(eq, "asset:tag"),
            "system": _attr(prim, "port:system"), "loop": _attr(prim, "port:loop"), "role": _attr(prim, "port:role"),
            "direction": _attr(prim, "port:direction"), "size": _attr(prim, "port:nominalSize"),
            "connected": str(prim.GetPath()) in connected}


def _matches_equipment(prim, text):
    """Nozzle `prim` belongs to the equipment named / pathed `text` (path prefix, name, tag or asset:name)."""
    if text.startswith("/"):
        p = str(prim.GetPath())
        return p == text or p.startswith(text.rstrip("/") + "/")
    k = _key(text)
    eq = _equipment(prim)
    return any(k and k in _key(v) for v in (eq.GetName(), _attr(eq, "asset:tag", ""), _attr(eq, "asset:name", "")))


def find_nozzles(stage, equipment=None, loop=None, free_only=False):
    """Nozzles (pipe connection points) with system / loop / role / direction / size and whether a pipe is on it."""
    connected = _connected(stage)
    words = [equipment] if isinstance(equipment, str) else list(equipment or [])
    rows = []
    for prim in _all_nozzles(stage):
        if words and not any(_matches_equipment(prim, w) for w in words):
            continue
        if loop and _key(loop) not in (_key(_attr(prim, "port:loop", "")), ) and _key(loop) not in _key(
                _attr(prim, "port:system", "")):
            continue
        row = _nozzle_row(prim, connected)
        if free_only and row["connected"]:
            continue
        rows.append(row)
    return {"count": len(rows), "nozzles": rows,
            "loops": "HW 온수, HTG 난방수(2차), CHW 냉수, CW 냉각수, TCS 기술냉각수, MU 보급수"}


# ---------------------------------------------------------------- choosing the two ends
def _is_out(prim):
    return "출구" in str(_attr(prim, "port:direction", ""))


def _is_in(prim):
    return "입구" in str(_attr(prim, "port:direction", ""))


def _pair_score(a, b, connected):
    """Lower = better pair from nozzle a to nozzle b; None = not the same loop / role (would mix systems)."""
    la, lb = _attr(a, "port:loop"), _attr(b, "port:loop")
    ra, rb = _attr(a, "port:role"), _attr(b, "port:role")
    if la and lb and la != lb:
        return None
    if ra and rb and ra != rb:
        return None
    score = 0 if (_is_out(a) and _is_in(b)) else 1
    if str(a.GetPath()) in connected or str(b.GetPath()) in connected:
        score += 10
    return score


def _candidates(stage, end):
    """Nozzle prims an end may mean: a nozzle path itself, or the nozzles of an equipment (path / name / tag)."""
    if isinstance(end, str) and re.fullmatch(r"\s*\[?\s*-?[\d.]+(\s*,\s*-?[\d.]+){2}\s*\]?\s*", end):
        return None   # "x, y, z" text from the tool call
    if isinstance(end, str):
        prim = stage.GetPrimAtPath(end) if end.startswith("/") else None
        if prim and prim.IsValid() and _is_nozzle(prim):
            return [prim]
        found = [p for p in _all_nozzles(stage) if _matches_equipment(p, end)]
        if not found:
            similar = _similar_nozzles(stage, end)
            raise ValueError(
                f"'{end}'에서 노즐(배관 연결점)을 찾지 못했습니다. 노즐 경로를 지어내지 말고 아래 후보 중 실제 경로를 쓰거나 "
                f"find_nozzles(equipment=...)로 확인하세요. 비슷한 노즐: {similar}")
        return found
    return None   # a point [x, y, z]


def _end_from_point(p, mpu):
    if isinstance(p, str):
        p = [float(v) for v in p.strip(" []").split(",")]
    if not (isinstance(p, (list, tuple)) and len(p) == 3):
        raise ValueError(f"끝점은 노즐 경로, 설비 경로/이름, 또는 [x, y, z] (m) 이어야 합니다: {p!r}")
    return {"pos": tuple(float(v) / mpu for v in p), "dir": None, "lead": 0.0, "nozzle": None}


def _end_from_nozzle(prim):
    pos, d, lead = _Core.get()["ports"].port_info(prim)
    return {"pos": pos, "dir": d, "lead": lead, "nozzle": prim}


def resolve_route(stage, start, end, size_a=None, name=None):
    """One route request -> {"name", "start", "end", "size_a"} or {"need_choice": ...} when the ends are unclear."""
    mpu = _mpu(stage)
    ca, cb = _candidates(stage, start), _candidates(stage, end)
    if not name:
        label = [(_equipment(c[0]).GetName() if c else "Point") for c in (ca, cb)]
        name = f"{label[0]}_to_{label[1]}"
    name = _Core.get()["routecache"].prim_name(str(name))
    connected = _connected(stage, {name})   # the same route asked again replaces its pipe: same nozzles
    if ca is not None and cb is not None:
        scored = sorted((s, i, j) for i, a in enumerate(ca) for j, b in enumerate(cb)
                        if a != b for s in [_pair_score(a, b, connected)] if s is not None)
        if not scored:
            return {"need_choice": f"{start} 와 {end} 사이에 계통(loop)·공급/환수(role)가 같은 노즐 쌍이 없습니다",
                    "start_nozzles": [_nozzle_row(p, connected) for p in ca],
                    "end_nozzles": [_nozzle_row(p, connected) for p in cb]}
        best = [t for t in scored if t[0] == scored[0][0]]
        if len(best) > 1:
            return {"need_choice": "조건이 같은 노즐 쌍이 여러 개입니다. 어느 쌍을 이을지 사용자에게 물어보세요",
                    "pairs": [{"start": str(ca[i].GetPath()), "end": str(cb[j].GetPath()),
                               "system": _attr(ca[i], "port:system")} for _s, i, j in best[:8]]}
        _s, i, j = scored[0]
        a, b = _end_from_nozzle(ca[i]), _end_from_nozzle(cb[j])
        others = [{"start": str(ca[x].GetPath()), "end": str(cb[y].GetPath()), "system": _attr(ca[x], "port:system")}
                  for s, x, y in scored[1:4] if s < 10]
    else:
        a = _end_from_nozzle(ca[0]) if ca and len(ca) == 1 else None
        b = _end_from_nozzle(cb[0]) if cb and len(cb) == 1 else None
        if (ca and len(ca) > 1) or (cb and len(cb) > 1):
            many = ca if ca and len(ca) > 1 else cb
            return {"need_choice": "설비에 노즐이 여러 개입니다. 노즐 경로로 다시 주세요",
                    "nozzles": [_nozzle_row(p, connected) for p in many]}
        a = a or _end_from_point(start, mpu)
        b = b or _end_from_point(end, mpu)
        others = []
    sizes = [s for s in (_size_of(e["nozzle"]) for e in (a, b) if e["nozzle"]) if s]
    size = int(size_a) if size_a else (min(sizes) if sizes else DEFAULT_SIZE_A)
    allowed = _Core.get()["builder"].PIPE_SIZES_A
    if size not in allowed:
        size = min(allowed, key=lambda s: abs(s - size))
    return {"name": name, "start": a, "end": b, "size_a": size,
            "other_pairs": others}


def suggested_routes(stage, names=None):
    """Route requests from customLayerData["routing:suggestedRoutes"] ('name: /a/nozzle -> /b/nozzle [80A]')."""
    lines = None
    for layer in stage.GetLayerStack(includeSessionLayers=False):
        lines = layer.customLayerData.get("routing:suggestedRoutes")
        if lines:
            break
    if not lines:
        raise ValueError('장면에 추천 경로(customLayerData "routing:suggestedRoutes")가 없습니다')
    want = {_key(n) for n in names} if names else None
    out = []
    for line in lines:
        m = re.match(r"\s*([^:]+):\s*(\S+)\s*->\s*(\S+)(?:\s*\[(\d+)A\])?", str(line))
        if not m or (want and _key(m.group(1)) not in want):
            continue
        out.append({"start": m.group(2), "end": m.group(3), "size_a": int(m.group(4)) if m.group(4) else None,
                    "name": m.group(1).strip()})
    if not out:
        raise ValueError(f"추천 경로에서 {names}를 찾지 못했습니다. 있는 경로: "
                         f"{[str(l).split(':')[0] for l in lines]}")
    return out


def _request_users(resolved):
    """nozzle path -> route names of this request that end on it."""
    users = {}
    for r in resolved:
        for end in (r["start"], r["end"]):
            if end["nozzle"] is not None:
                users.setdefault(str(end["nozzle"].GetPath()), []).append(r["name"])
    return users


def nozzle_conflicts(stage, resolved, replace_occupying=False):
    """One nozzle takes one pipe. Requests that put two routes on the same nozzle, or a route on a nozzle an
    existing pipe already ends on, can never be routed: the solver negotiates for all its rounds and then
    searches the whole lattice in vain (minutes). Catch them before solving. [] = fine.
    replace_occupying: the user agreed to remove the pipes already on these nozzles, so those are no conflict
    (two routes of this request on one nozzle still are)."""
    names = {r["name"] for r in resolved}
    connected = _connected(stage, names)          # pipes of the routes being replaced do not count
    users = _request_users(resolved)
    out = []
    for path, routes in users.items():
        taken = path in connected and not replace_occupying
        if len(routes) < 2 and not taken:
            continue
        prim = stage.GetPrimAtPath(path)
        eq = _equipment(prim)
        loop, role = _attr(prim, "port:loop"), _attr(prim, "port:role")
        free = [_nozzle_row(p, connected) for p in _all_nozzles(stage)
                if p.GetParent() == eq and str(p.GetPath()) != path and str(p.GetPath()) not in connected
                and str(p.GetPath()) not in users and _attr(p, "port:loop") == loop and _attr(p, "port:role") == role]
        occupying = _occupying_pipes(stage, path, names) if path in connected else []
        if len(routes) >= 2:
            why = (f"경로 {len(routes)}개 {routes}가 같은 노즐에 연결하려 합니다"
                   + (" (이미 다른 배관도 연결되어 있음)" if path in connected else "")
                   + ". 분기(T)·헤더 배관은 지원하지 않으므로, 이 노즐과 직접 이을 설비 하나를 사용자에게 물어보세요")
        else:
            held = ", ".join(f"{o['pipe']}({o['route']}, 반대쪽: {o['other_end_equipment']})" for o in occupying)
            why = (f"이 노즐은 기존 배관 {held}이(가) 이미 쓰고 있습니다. 사용자에게 이 배관을 보여 주고 "
                   "'기존 배관을 지우고 새로 연결할까요?'라고 물어보세요. 동의하면 같은 요청에 replace_occupying=true를 "
                   "붙여 다시 부르면 그 배관을 지우고 연결합니다. run_python으로 따로 조사하지 마세요")
        out.append({
            "need_choice": "노즐 하나에는 배관 하나만 연결할 수 있습니다. " + why + ". 아무것도 만들지 않았습니다"
                           + (" (같은 계통의 빈 노즐이 free_alternatives에 있음)" if free else ""),
            "nozzle": path, "equipment_name": _attr(eq, "asset:name"), "system": _attr(prim, "port:system"),
            "routes": routes, "already_connected": path in connected, "occupied_by": occupying,
            "free_alternatives": free})
    return out


def _remove_occupying(stage, resolved):
    """Delete the existing pipes that sit on this request's nozzles (replace_occupying=true)."""
    names = {r["name"] for r in resolved}
    gone = []
    for path in _request_users(resolved):
        for o in _occupying_pipes(stage, path, names):
            if o["pipe"] not in [g["pipe"] for g in gone] and stage.GetPrimAtPath(o["pipe"]):
                stage.RemovePrim(o["pipe"])
                gone.append(o)
    return gone


# ---------------------------------------------------------------- routing
def prepare(stage, routes, replace_occupying=False):
    """Main thread: resolve the ends, drop the old pipes of the same route names, collect obstacles.
    routes: [{"start", "end", "size_a"?, "name"?}]. Returns a job dict for solve() / build().
    replace_occupying: also delete other pipes already on the requested nozzles (only after the user agreed)."""
    c = _Core.get()
    mpu = _mpu(stage)
    resolved, choices = [], []
    for r in routes:
        res = resolve_route(stage, r.get("start"), r.get("end"), r.get("size_a"), r.get("name"))
        (choices if "need_choice" in res else resolved).append(res if "need_choice" not in res else
                                                               {"request": r, **res})
    if choices:
        return {"choices": choices}
    names = [r["name"] for r in resolved]
    if len(set(names)) != len(names):
        raise ValueError(f"경로 이름이 겹칩니다: {names}")
    conflicts = nozzle_conflicts(stage, resolved, replace_occupying)
    if conflicts:
        return {"choices": conflicts, "built": 0}
    removed_blocking = _remove_occupying(stage, resolved) if replace_occupying else []
    under = c["zones"].underfloor_ports(stage)
    specs, radii = [], []
    for r in resolved:
        radius = c["builder"].pipe_size_radius(r["size_a"]) / mpu
        collide, min_run, min_end = c["builder"].route_limits(radius)
        a, b = r["start"], r["end"]
        specs.append(c["PipeSpec"](a["pos"], b["pos"], collide, min_run, min_end, r["name"],
                                   start_dir=a["dir"], end_dir=b["dir"],
                                   keepout=c["zones"].keepout_for(under, (a["pos"], b["pos"]), PORT_MATCH_M / mpu)))
        radii.append(radius)
    replaced = _remove_pipes(stage, set(names))
    boxes, cfg = c["scene"].prepare_many(
        stage, SCENE_ROOT, EXCLUDE, res=SETTINGS["res"] / mpu, clearance=SETTINGS["clearance"] / mpu,
        bend_cost=SETTINGS["bend"], vertical_cost=SETTINGS["vertical"])
    key = c["routecache"].settings_key(SETTINGS["res"], SETTINGS["clearance"], SETTINGS["bend"], SETTINGS["vertical"])
    stored = c["routecache"].read(stage, CACHE_ROOT)
    cached = {}
    for j, (spec, r) in enumerate(zip(specs, resolved)):
        entry = stored.get(spec.name)
        if entry and entry.matches(spec, r["size_a"], key, 1e-3 * cfg.unit):
            cached[j] = entry.points
    return {"routes": resolved, "specs": specs, "radii": radii, "boxes": boxes, "cfg": cfg, "cached": cached,
            "key": key, "replaced": replaced, "removed_blocking": removed_blocking, "t0": time.perf_counter()}


def _remove_pipes(stage, names):
    """Delete routed pipes of these route names (they are replaced, and would block their own new route)."""
    root = stage.GetPrimAtPath(OUTPUT_ROOT)
    gone = []
    for p in list(root.GetChildren() if root else []):
        if _attr(p, "pipe:route") in names:
            gone.append(str(p.GetPath()))
            stage.RemovePrim(p.GetPath())
    return gone


class Cancelled(Exception):
    """The caller stopped waiting (time limit): the worker thread quits at the solver's next checkpoint."""


def solve(job, log=None):
    """Worker thread (no USD): negotiated routing of every pipe in the job.
    job["cancel"] (threading.Event), when set, ends the solve at the next progress message: the router logs
    between rounds and before its fallback, so an abandoned solve stops instead of burning CPU for minutes."""
    cancel = job.get("cancel")

    def say(msg):
        if cancel is not None and cancel.is_set():
            raise Cancelled(msg)
        if log:
            log(msg)
    return _Core.get()["scene"].solve_cached(job["boxes"], job["specs"], job["cfg"], job["cached"], log=say)


def timeout_report(job, seconds):
    """Result for a solve that ran past the time limit: nothing built."""
    return {"made": 0, "pipes": [], "timed_out": True,
            "failed": [{"name": r["name"], "error": f"경로 계산이 {seconds:.0f}초 안에 끝나지 않아 중단"}
                       for r in job["routes"]],
            "replaced_old_pipes": job["replaced"],
            **({"removed_blocking_pipes": job["removed_blocking"]} if job.get("removed_blocking") else {}),
            "note": f"{seconds:.0f}초 제한을 넘어 중단했고 배관은 만들지 않았습니다. 같은 요청을 다시 보내지 말고 "
                    "사용자에게 알리세요. 원인 후보: 끝점이 막힘(장비 안·벽 너머), 경로가 너무 멂, 한 번에 너무 많은 배관"
                    + (". 같은 이름의 기존 배관은 이미 지워졌습니다" if job["replaced"] else "")
                    + (". 노즐을 쓰던 기존 배관도 이미 지워졌습니다" if job.get("removed_blocking") else "")}


def build(stage, job, solved):
    """Main thread: make the pipe prims, tag them (loop / size / water), store the routes. Returns the report."""
    c = _Core.get()
    mpu = _mpu(stage)
    routes, info = solved
    reused = set(info.get("reused", ()))
    made, failed, tagged = [], [], []
    for j, (r, radius, req) in enumerate(zip(routes, job["radii"], job["routes"])):
        a, b = req["start"], req["end"]
        if not r.ok:
            failed.append({"name": req["name"], "error": r.error + (" (이중바닥 아래 전용 장비)" if r.spec.keepout else "")})
            continue
        try:
            points, added = c["ports"].extend_to_faces(r.points, a["dir"], a["lead"], b["dir"], b["lead"])
            path = c["builder"].build_pipe(stage, OUTPUT_ROOT, points, radius, r.length + added, r.bends)
        except Exception as e:  # noqa: BLE001 - e.g. a run too short for the elbow model
            failed.append({"name": req["name"], "error": f"{type(e).__name__}: {e}"})
            continue
        tagged.append((path, req["size_a"], req["name"], a["pos"], b["pos"]))
        if j not in reused:
            c["routecache"].write(stage, CACHE_ROOT, r.spec, r.points, req["size_a"], job["key"])
        made.append((j, path, req, r, added))
    try:
        c["hydro"].tag_pipes(stage, tagged, mpu)
    except Exception as e:  # noqa: BLE001 - pipes are built; tags are extra
        failed.append({"name": "(tagging)", "error": f"{type(e).__name__}: {e}"})
    pipes = []
    for j, path, req, r, added in made:
        prim = stage.GetPrimAtPath(path)
        pipes.append({
            "name": req["name"], "path": path, "size": f"{req['size_a']}A",
            "from": str(req["start"]["nozzle"].GetPath()) if req["start"]["nozzle"] else list(req["start"]["pos"]),
            "to": str(req["end"]["nozzle"].GetPath()) if req["end"]["nozzle"] else list(req["end"]["pos"]),
            "length_m": round((r.length + added) * mpu, 2), "elbows": r.bends,
            "system": _attr(prim, "pipe:system"), "loop_check": _attr(prim, "pipe:loopCheck"),
            "water_L": _attr(prim, "hydro:waterVolume_L"), "reused_stored_route": j in reused,
            **({"other_pairs": req["other_pairs"]} if req.get("other_pairs") else {}),
        })
    return {"made": len(pipes), "failed": failed, "pipes": pipes, "replaced_old_pipes": job["replaced"],
            **({"removed_blocking_pipes": job["removed_blocking"]} if job.get("removed_blocking") else {}),
            "seconds": round(time.perf_counter() - job["t0"], 1), "rounds": info.get("rounds"),
            "sequential_fallback": info.get("fallback") or [],
            "note": "Pipe Router 확장으로 생성 (/World/RoutedPipes). Ctrl+Z로 되돌릴 수 없으니 지우려면 해당 Pipe_NN을 삭제"}


def route_pipes_sync(stage, routes=None, suggested=None, replace_occupying=False):
    """prepare + solve + build in one thread (offline tests). In Kit, scene_tools runs solve() in a worker."""
    reqs = collect(stage, routes, suggested)
    job = prepare(stage, reqs, replace_occupying)
    if "choices" in job:
        return job
    return build(stage, job, solve(job))


def collect(stage, routes=None, suggested=None):
    """Route requests from the tool arguments: explicit routes and / or the scene's suggested routes."""
    reqs = list(routes or [])
    if suggested:
        names = None if suggested is True or [str(x).lower() for x in suggested] == ["all"] else (
            [suggested] if isinstance(suggested, str) else list(suggested))
        reqs += suggested_routes(stage, names)
    if not reqs:
        raise ValueError("routes 또는 suggested 중 하나는 주세요 (예: routes=[{start, end}])")
    return reqs
