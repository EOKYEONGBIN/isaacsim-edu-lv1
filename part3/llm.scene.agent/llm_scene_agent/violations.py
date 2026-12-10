"""Violation check (위반사항 체크) over the scene (pure pxr, testable without Kit).

One call, several kinds; each violation has kind, severity, the asset and a Korean msg the LLM reports as is.
  placement   placement_rules.RULES (소화전: 벽 등짐, 정면 1 m, 바닥 위)                    -> check_rules
  clearance   manufacturer install clearances already in the scene (mm):
                aif:core:frontInstallationClearance / rearInstallationClearance / sideInstallationClearance
                (racks: front + rear along the depth axis, either way round; side ignores the same category =
                bayed racks in a row), aif:core:frontClearance (panels: at least one side must be that free,
                since their front side is not recorded)
  overlap     boxes of two floor-standing assets interpenetrate more than OVERLAP_TOL in every axis
  inspection  overdue inspections (inspection.py); legal ones are high severity
Distances are measured between world axis-aligned boxes (m) of assets (asset:tag) and walls.
"""
from . import facility as fa
from . import inspection, placement_rules, specs

KINDS = ("placement", "clearance", "overlap", "inspection")
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
OVERLAP_TOL = 0.05     # m; smaller interpenetration is modelling noise
SEARCH = 3.0           # m; obstacles farther than this do not matter for clearances
# categories (asset:category words) that are not floor-standing equipment: no overlap / clearance obstacle checks
NOT_EQUIPMENT = ("바닥", "슬래브", "벽", "옹벽", "기둥", "메자닌", "파이프랙", "컨테인먼트", "케이블", "버스덕트",
                 "덕트", "트레이", "래더", "지지", "헤더", "입상", "플랫폼")
# never obstacles for clearances (containment doors / roof are fixed to the rack rows by design)
STRUCTURE_SKIP = ("바닥", "슬래브", "메자닌", "파이프랙", "플랫폼", "컨테인먼트")


def _cat(prim):
    return str(fa.attr(prim, "asset:category", "") or "")


def _has(text, words):
    return any(w in text for w in words)


def _mm(prim, name):
    v = fa.num(fa.descendant_value(prim, name))
    return v if v and v > 0 else None


def _row(prim, kind, severity, msg, **extra):
    return {"kind": kind, "severity": severity, **fa.ident(prim), "msg": msg, **extra}


# ---------------------------------------------------------------- clearance
def _free(box, obstacles, k, s, up, skip=(), search=SEARCH):
    """Free distance (m) from the box face on world axis k (sign s) to the nearest obstacle, and its path."""
    best = (None, None)
    others = [a for a in range(3) if a != k]
    for path, ob, _cat_ in obstacles:
        if path in skip:
            continue
        d = fa.overlap_depth(box, ob)
        if not all(d[a] > (0.05 if a == up else 0.01) for a in others):
            continue
        gap = (ob[0][k] - box[1][k]) if s > 0 else (box[0][k] - ob[1][k])
        if -0.005 <= gap <= search and (best[0] is None or gap < best[0]):
            best = (gap, path)
    return best


def _fmt(d):
    return f"{d * 1000:.0f} mm" if d is not None else f"{SEARCH:.0f} m 이상"


_MFR = {"front": "aif:core:frontInstallationClearance", "rear": "aif:core:rearInstallationClearance",
        "side": "aif:core:sideInstallationClearance", "single": "aif:core:frontClearance"}


def _requirements(prim):
    """{"front"|"rear"|"side"|"single": (mm, basis)}: the larger of the manufacturer value in the scene and the
    시방서 row (specs.py) for each check; basis says which one."""
    req = {k: (v, "제조사 설치 이격") for k, a in _MFR.items() for v in [_mm(prim, a)] if v}
    for k, (mm, basis) in specs.clearance_requirements(prim).items():
        if k not in req or mm > req[k][0]:
            req[k] = (mm, basis)
        elif mm == req[k][0]:
            req[k] = (mm, f"{req[k][1]} = {basis}")
    return req


def check_clearances(stage, root="/", boxes=None):
    boxes = boxes or fa.Boxes(stage)
    up, h = boxes.up, boxes.horiz
    obstacles = []
    for prim in fa.assets(stage, "/"):
        cat = _cat(prim)
        if _has(cat, STRUCTURE_SKIP):
            continue
        b = boxes.box(prim)
        if b:
            obstacles.append((str(prim.GetPath()), b, cat))
    obstacles += [(p, b, "벽") for p, b in placement_rules.find_walls(stage)]

    checked, out = 0, []
    for prim in fa.assets(stage, root):
        req = _requirements(prim)
        if not req:
            continue
        (front, fb), (rear, rb) = req.get("front", (None, "")), req.get("rear", (None, ""))
        (side, sb), (single, gb) = req.get("side", (None, "")), req.get("single", (None, ""))
        b = boxes.box(prim)
        if not b:
            continue
        checked += 1
        path = str(prim.GetPath())
        # obstacles already intersecting the object (enclosing structure, its own parts) are not "in front" of it
        obs = [o for o in obstacles if o[0] != path and not o[0].startswith(path + "/")
               and not all(x > 0.01 for x in fa.overlap_depth(b, o[1]))]
        search = max(SEARCH, max(v[0] for v in req.values()) / 1000 + 0.5)   # look past the largest requirement
        free = {(k, s): _free(b, obs, k, s, up, search=search) for k in h for s in (1, -1)}
        size = [b[1][k] - b[0][k] for k in h]
        depth_k = h[0] if size[0] >= size[1] else h[1]
        side_k = h[1] if depth_k == h[0] else h[0]
        measured = {fa_axis(k, s): _fmt(v[0]) for (k, s), v in free.items()}

        def ok(dist, need_mm):
            return dist is None or dist * 1000 >= need_mm - 1

        if front or rear:
            a, bk = free[(depth_k, 1)], free[(depth_k, -1)]
            f, r = front or 0, rear or 0
            if not ((ok(a[0], f) and ok(bk[0], r)) or (ok(a[0], r) and ok(bk[0], f))):
                worst = min((x for x in (a, bk) if x[0] is not None), key=lambda x: x[0])
                out.append(_row(prim, "clearance", "high",
                                f"앞뒤 설치 이격 부족: 필요 전면 {f:.0f} mm ({fb}) / 후면 {r:.0f} mm ({rb}), "
                                f"실제 {fa_axis(depth_k, 1)} {_fmt(a[0])} / {fa_axis(depth_k, -1)} {_fmt(bk[0])}",
                                blocked_by=worst[1], required_mm={"front": f, "rear": r},
                                basis={"front": fb, "rear": rb}, free=measured))
        if side:
            same = {o[0] for o in obs if o[2] == _cat(prim)}
            for s in (1, -1):
                d, by = _free(b, obs, side_k, s, up, skip=same, search=search)
                if not ok(d, side):
                    out.append(_row(prim, "clearance", "medium",
                                    f"측면({fa_axis(side_k, s)}) 설치 이격 부족: 필요 {side:.0f} mm ({sb}), 실제 {_fmt(d)}",
                                    blocked_by=by, required_mm={"side": side}, basis=sb))
        if single:
            best = max(free.items(), key=lambda t: search + 1 if t[1][0] is None else t[1][0])
            if not ok(best[1][0], single):
                out.append(_row(prim, "clearance", "high",
                                f"정비 공간 부족: 네 면 중 가장 넓은 {fa_axis(*best[0])} 쪽도 {_fmt(best[1][0])} "
                                f"(필요 {single:.0f} mm, {gb}; 정면 방향 정보가 없어 가장 넓은 면을 정면으로 봄)",
                                blocked_by=best[1][1], required_mm={"service": single}, basis=gb, free=measured))
    return checked, out


def fa_axis(k, s):
    return ("+" if s > 0 else "-") + "xyz"[k]


# ---------------------------------------------------------------- overlap
def check_overlaps(stage, root="/", boxes=None):
    boxes = boxes or fa.Boxes(stage)
    items = []
    for prim in fa.assets(stage, root):
        if _has(_cat(prim), NOT_EQUIPMENT):
            continue
        b = boxes.box(prim)
        if b:
            items.append((prim, b))
    out = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            d = fa.overlap_depth(items[i][1], items[j][1])
            if all(x > OVERLAP_TOL for x in d):
                a, b = items[i][0], items[j][0]
                out.append(_row(a, "overlap", "high",
                                f"{fa.attr(a, 'asset:tag') or a.GetName()} 와 {fa.attr(b, 'asset:tag') or b.GetName()} "
                                f"경계 상자가 겹칩니다 (x {d[0]:.2f} / y {d[1]:.2f} / z {d[2]:.2f} m)",
                                other=fa.ident(b), depth_m=[round(x, 3) for x in d]))
    return len(items), out


# ---------------------------------------------------------------- all
def check_violations(stage, root="/", kinds=None, today=None, max_items=40):
    kinds = [kinds] if isinstance(kinds, str) else list(kinds or KINDS)
    bad = [k for k in kinds if k not in KINDS]
    if bad:
        raise ValueError(f"kinds must be from {list(KINDS)}: {bad}")
    boxes = fa.Boxes(stage)
    checked, rows = {}, []
    if "placement" in kinds:
        res = placement_rules.check_rules(stage, root=root)
        checked["placement"] = res["checked"]
        for r in res["results"]:
            prim = stage.GetPrimAtPath(r["path"])
            for v in r.get("violations", []):
                rows.append(_row(prim, "placement", "high", f"[{r.get('label')}] {v['msg']}",
                                 type=v["type"], fix=v.get("fix"),
                                 basis=placement_rules.RULES.get(r.get("rule"), {}).get("basis")))
    if "clearance" in kinds:
        checked["clearance"], found = check_clearances(stage, root, boxes)
        rows += found
    if "overlap" in kinds:
        checked["overlap"], found = check_overlaps(stage, root, boxes)
        rows += found
    if "inspection" in kinds:
        s = inspection.inspection_schedule(stage, root=root, today=today, within_days=0, max_items=10_000)
        checked["inspection"] = s["assets_checked"]
        for r in s["overdue"]:
            if "path" not in r:
                continue
            prim = stage.GetPrimAtPath(r["path"])
            rows.append(_row(prim, "inspection", "high" if r["legal"] else "medium",
                             f"점검 밀림: {r['cycle']} {r['task']} (예정일 {r['due']}, {-r['days_left']}일 경과, "
                             f"{r['missed_cycles']}회 놓침)", due=r["due"]))
    rows.sort(key=lambda r: (SEVERITY_ORDER[r["severity"]], KINDS.index(r["kind"]), r["path"]))
    by_kind = {k: sum(1 for r in rows if r["kind"] == k) for k in kinds}
    by_sev = {s: sum(1 for r in rows if r["severity"] == s) for s in SEVERITY_ORDER}
    shown = rows[:max_items]
    return {"root": root, "kinds": kinds, "checked": checked, "violation_count": len(rows),
            "by_kind": by_kind, "by_severity": by_sev, "violations": shown,
            "more": max(0, len(rows) - len(shown)),
            "method": "경계 상자(m) 기준 측정. clearance 기준 = 시방서 표(data/spec_requirements.csv, 가상)와 "
                      "장면의 제조사 설치 이격(aif:core, mm) 중 큰 값 (basis 에 근거). placement = "
                      "placement_rules.RULES + 시방서 7장 값"}
