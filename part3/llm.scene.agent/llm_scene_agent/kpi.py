"""KPI (목표·KPI 관리): compute every KPI of kpi_targets.KPIS from the scene and judge it against its target.

Scene KPIs are measured on the open stage (design data, rules, inspections, pipes). Operating KPIs (PUE, 온도 ...)
come from the history file (history.py; last week = DUMMY data) and are marked source="dummy".
record=True appends today's scene KPI values to the history file, so get_trend can show how they change.
Pure pxr + Python: testable without Kit.
"""
import datetime as dt
import math

from . import facility as fa
from . import history, inspection, kpi_targets, pipes, placement_rules, status, violations



def _pct(ok, total):
    return round(100.0 * ok / total, 1) if total else None


def _placement(stage, root):
    r = placement_rules.check_rules(stage, root=root)
    bad = [x["path"] for x in r["results"] if x.get("violations")]
    return _pct(r["checked"] - len(bad), r["checked"]), {"checked": r["checked"], "violating": bad}


def _clearance(stage, root):
    checked, rows = violations.check_clearances(stage, root)
    bad = sorted({x["tag"] or x["path"] for x in rows})
    return _pct(checked - len(bad), checked), {"checked": checked, "violating": bad}


def _inspection(stage, root, today):
    total = 0
    for prim in inspection._assets(stage, root):
        total += sum(1 for it in inspection.asset_items(prim) if it["cycle"] not in (None, "daily"))
    s = inspection.inspection_schedule(stage, root=root, today=today, within_days=0, max_items=10_000)
    return _pct(total - s["overdue_count"], total), {"scheduled_items": total, "overdue_items": s["overdue_count"],
                                                     "today": s["today"]}


def _floor(stage, root, today):
    st = status.facility_status(stage, root=root, group_by="room", today=today)
    rooms = [{"room": g["group"], "use_pct": g["floor_load_use_pct"], "avg_kNm2": g["avg_floor_load_kNm2"],
              "allowed_kNm2": g["space"]["floorLoad_kNm2"], "weight_kg": g.get("weight_kg")}
             for g in st["groups"] if "floor_load_use_pct" in g]
    rooms.sort(key=lambda r: -r["use_pct"])
    return (rooms[0]["use_pct"] if rooms else None), {"rooms": rooms}


def _it_rooms(stage, root):
    """{room: {"it": kW, "air": kW, "cool": kW, "sensible": kW, "racks": n}} from the assets' data."""
    space_map = fa.spaces(stage)
    out = {}
    for prim in fa.assets(stage, root):
        room = fa.room_of(prim, space_map)
        r = out.setdefault(room, {"it": 0.0, "air": 0.0, "cool": 0.0, "sensible": 0.0, "racks": 0})
        it = fa.fnum(prim, "perf:itLoad_kW")
        if it:
            capture = fa.num(fa.descendant_value(prim, "aif:spec:heatCaptureRatio")) or 0.0
            r["it"] += it
            r["air"] += it * (1 - capture / 100)
            r["racks"] += 1
        if not it:   # cooling equipment (CRAH, CDU), not a rack
            r["cool"] += fa.fnum(prim, "perf:coolingCapacity_kW") or 0.0
        r["sensible"] += fa.fnum(prim, "perf:sensibleCapacity_kW") or 0.0
    return {k: v for k, v in out.items() if v["it"] > 0}


def _cooling(stage, root):
    rooms = _it_rooms(stage, root)
    rows = [{"room": k, "it_load_kW": round(v["it"], 1), "cooling_capacity_kW": round(v["cool"], 1),
             "ratio_pct": _pct(v["it"], v["cool"])} for k, v in rooms.items()]
    rows.sort(key=lambda r: -(r["ratio_pct"] or 0))
    return (rows[0]["ratio_pct"] if rows else None), {"rooms": rows}


def _air(stage, root):
    rooms = _it_rooms(stage, root)
    rows = [{"room": k, "air_heat_kW": round(v["air"], 1), "crah_sensible_kW": round(v["sensible"], 1),
             "ratio_pct": _pct(v["air"], v["sensible"]),
             "note": "공랭 발열 = IT 부하 x (1 - 액랭 회수율); 회수율 없는 랙은 전부 공랭"} for k, v in rooms.items()]
    rows.sort(key=lambda r: -(r["ratio_pct"] or 0))
    return (rows[0]["ratio_pct"] if rows else None), {"rooms": rows}


def _busway(stage, root):
    loads, ways = {}, {}
    for prim in fa.assets(stage, root):
        tag = fa.attr(prim, "asset:tag")
        feeder = str(fa.attr(prim, "elec:feeder", "") or "")
        it = fa.fnum(prim, "perf:itLoad_kW")
        if it and feeder.startswith("BW-"):
            loads.setdefault(feeder.split()[0], []).append(it)
        v, i = fa.fnum(prim, "elec:voltage_V"), fa.fnum(prim, "elec:ratedCurrent_A")
        if tag and str(tag).startswith("BW-") and v and i:
            ways[tag] = math.sqrt(3) * v * i * kpi_targets.POWER_FACTOR / 1000
    rows = []
    for tag, cap in ways.items():
        load = sum(loads.get(tag, []))
        rows.append({"busway": tag, "racks": len(loads.get(tag, [])), "load_kW": round(load, 1),
                     "capacity_kW": round(cap, 1), "load_pct": _pct(load, cap)})
    unknown = sorted(set(loads) - set(ways))
    rows.sort(key=lambda r: -r["load_pct"])
    detail = {"busways": rows[:6], "more": max(0, len(rows) - 6),
              "over_target": [r["busway"] for r in rows if r["load_pct"] > kpi_targets.KPIS["busway_load_max"]["max"]],
              "assumption": f"역률 {kpi_targets.POWER_FACTOR} (kpi_targets.POWER_FACTOR, 초안)"}
    if unknown:
        detail["feeders_without_busway_data"] = unknown
    return (rows[0]["load_pct"] if rows else None), detail


def _nozzles(stage, root):
    rows = pipes.find_nozzles(stage)["nozzles"]
    if root and root != "/":
        rows = [r for r in rows if r["path"].startswith(root.rstrip("/") + "/")]
    ok = sum(1 for r in rows if r["connected"])
    return _pct(ok, len(rows)), {"nozzles": len(rows), "connected": ok}


def _warranty(stage, root, today):
    days = kpi_targets.WARRANTY_LOOKAHEAD_DAYS
    s = inspection.inspection_schedule(stage, root=root, today=today, within_days=days, max_items=10_000)
    soon = [w for w in s["warranty_ending"] if w["days_left"] >= 0]
    ended = [w for w in s["warranty_ending"] if w["days_left"] < 0]
    return len(soon), {"expiring": [{"tag": w["tag"], "end": w["warranty_end"], "days_left": w["days_left"]}
                                    for w in soon][:10], "already_ended": len(ended)}


def _doc(d):
    """Indicator-document fields of a target: PI number, basis, owner, cycle."""
    return {k: d[k] for k in ("pi", "basis", "owner", "cycle") if d.get(k)}


def get_kpis(stage, root="/", today=None, ids=None, include_ops=True, record=False):
    today_s = str(dt.date.fromisoformat(today) if today else dt.date.today())
    docs = kpi_targets.apply_documents()     # 성능지표 table -> targets, 시방서 -> design values
    calc = {
        "placement_compliance": lambda: _placement(stage, root),
        "clearance_compliance": lambda: _clearance(stage, root),
        "inspection_compliance": lambda: _inspection(stage, root, today_s),
        "floor_load_utilization": lambda: _floor(stage, root, today_s),
        "it_cooling_ratio": lambda: _cooling(stage, root),
        "air_cooling_ratio": lambda: _air(stage, root),
        "busway_load_max": lambda: _busway(stage, root),
        "nozzle_connection": lambda: _nozzles(stage, root),
        "warranty_expiring": lambda: _warranty(stage, root, today_s),
    }
    want = [ids] if isinstance(ids, str) else list(ids or [])
    rows = []
    for kid, d in kpi_targets.KPIS.items():
        if want and kid not in want and not any(w in d["label"] for w in want):
            continue
        try:
            value, detail = calc[kid]()
        except Exception as e:   # one broken KPI must not hide the others
            value, detail = None, {"error": f"{type(e).__name__}: {e}"}
        rows.append({"id": kid, "label": d["label"], "value": value, "unit": d["unit"],
                     "target": kpi_targets.target_text(d), "status": kpi_targets.judge(value, d),
                     "source": "scene", **_doc(d), "detail": detail})
        if want or rows[-1]["status"] != "달성":   # formulas only where they explain something (result size)
            rows[-1]["formula"] = d["formula"]

    ops = []
    if include_ops and not want:
        try:
            for mid, t in kpi_targets.OPS_TARGETS.items():
                s = history.latest(mid, hours=24 * 7)
                if not s:
                    continue
                stat = t.get("stat")
                if stat == "avg":
                    value, verdict = s[stat], kpi_targets.judge(s[stat], t)
                else:
                    value = {"min": s["min"], "max": s["max"]}
                    verdict = "달성" if kpi_targets.judge(s["min"], t) == kpi_targets.judge(s["max"], t) == "달성" \
                        else "미달"
                ops.append({"id": mid, "label": t["label"], "value": value, "avg": s["avg"], "unit": t["unit"],
                            "target": kpi_targets.target_text(t), "status": verdict, **_doc(t),
                            "period": f"{s['from']} ~ {s['to']}", "source": "/".join(s["source"])})
        except FileNotFoundError as e:
            ops = [{"error": str(e)}]

    res = {"today": today_s, "root": root,
           "summary": {"scene_kpis": len(rows), "achieved": sum(r["status"] == "달성" for r in rows),
                       "missed": [r["label"] for r in rows if r["status"] == "미달"],
                       "ops_missed": [r["label"] for r in ops if r.get("status") == "미달"]},
           "kpis": rows, "operating_kpis": ops,
           "documents": docs,
           "notes": ["목표값 = 성능지표 표(data/performance_indicators.csv, 가상 문서)의 하한·상한. "
                     "표에 없는 KPI 는 kpi_targets.py 초안 (target 에 '(초안)')",
                     "operating_kpis 는 이력 파일 값 (source=dummy 이면 가상 데이터)"]}
    if record:
        res["recorded"] = history.record_kpi_snapshot({r["id"]: r["value"] for r in rows}, when=None)
    return res
