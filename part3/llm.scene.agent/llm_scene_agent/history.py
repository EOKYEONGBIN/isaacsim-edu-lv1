"""Trend analysis (추이 분석) over the facility history file (pure Python, testable without Kit).

File: data/facility_history.json next to this package (or env FACILITY_HISTORY)
  samples        hourly operating data {"t": "2026-11-23T00:00", "source": "dummy", <metric>: value, ...}
                 (last week's data is DUMMY, made by data/make_dummy_history.py; the tool reports dummy=true)
  kpi_snapshots  {"t", "source": "scene", <kpi id>: value} appended by get_kpis(record=true)
  metrics / events  labels + units / annotated events in the period

The LLM never averages or subtracts by itself: get_trend returns per-period avg/min/max, change first -> last,
peak / low with time, target breaches (kpi_targets.OPS_TARGETS) and period-vs-period differences.
"""
import datetime as dt
import json
import os

from . import kpi_targets

PATH = os.environ.get("FACILITY_HISTORY") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "facility_history.json")
MAX_POINTS = 48
_cache = {"mtime": None, "data": None}


def load():
    if not os.path.isfile(PATH):
        raise FileNotFoundError(f"추이 데이터 파일이 없습니다: {PATH} (data/make_dummy_history.py 로 가상 데이터 생성)")
    m = os.path.getmtime(PATH)
    if _cache["mtime"] != m:
        with open(PATH, encoding="utf-8") as f:
            _cache["data"] = json.load(f)
        _cache["mtime"] = m
    return _cache["data"]


def _save(data):
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=0)
    os.replace(tmp, PATH)
    _cache["mtime"] = None


def _time(text, end=False):
    if text is None:
        return None
    s = str(text).strip()
    t = dt.datetime.fromisoformat(s)
    if end and len(s) <= 10:          # a bare date as end = the whole day
        t += dt.timedelta(days=1) - dt.timedelta(seconds=1)
    return t


def _meta(data):
    meta = dict(data.get("metrics", {}))
    for k, d in kpi_targets.KPIS.items():
        meta.setdefault(k, {"label": d["label"], "unit": d["unit"]})
    return meta


def _pick_metrics(words, meta, rows):
    present = [k for k in meta if any(k in r for r in rows)]
    if not words:
        return present
    words = [words] if isinstance(words, str) else words
    out = []
    for w in words:
        wl = str(w).lower()
        for k in present:
            if (wl == k.lower() or wl in k.lower() or wl in str(meta[k].get("label", "")).lower()) and k not in out:
                out.append(k)
    return out


def _period(t, interval):
    if interval == "hour":
        return t.strftime("%Y-%m-%d %H:00")
    if interval == "day":
        return t.strftime("%Y-%m-%d") + f" ({'월화수목금토일'[t.weekday()]})"
    if interval == "week":
        mon = t.date() - dt.timedelta(days=t.weekday())
        return f"{mon} 주"
    return "전체"


def _r(v):
    return round(v, 3) if isinstance(v, float) else v


def _stats(vals):
    return {"avg": _r(sum(vals) / len(vals)), "min": _r(min(vals)), "max": _r(max(vals)), "n": len(vals)}


def _breaches(series, target):
    lo, hi = target.get("min"), target.get("max")
    bad = [(t, v) for t, v in series if (lo is not None and v < lo) or (hi is not None and v > hi)]
    if not bad:
        return {"count": 0}
    worst = max(bad, key=lambda tv: max((lo - tv[1]) if lo is not None else 0, (tv[1] - hi) if hi is not None else 0))
    return {"count": len(bad), "first": bad[0][0], "last": bad[-1][0], "worst": {"t": worst[0], "value": worst[1]},
            "target": kpi_targets.target_text(target)}


def get_trend(metrics=None, start=None, end=None, interval="day", periods=None):
    """Trend of metrics between start and end, grouped by interval (hour / day / week / all).
    periods=[{"label", "start", "end"}, ...]: also compare those periods (avg / min / max and diff vs the first)."""
    if interval not in ("hour", "day", "week", "all"):
        raise ValueError("interval must be hour, day, week or all")
    kpi_targets.apply_documents()      # targets from the 성능지표 table
    data = load()
    rows = list(data.get("samples", [])) + list(data.get("kpi_snapshots", []))
    rows.sort(key=lambda r: r["t"])
    meta = _meta(data)
    keys = _pick_metrics(metrics, meta, rows)
    if not keys:
        return {"error": f"지표를 찾지 못했습니다: {metrics}",
                "available": {k: meta[k].get("label") for k in meta if any(k in r for r in rows)}}
    t0, t1 = _time(start), _time(end, end=True)
    sel = [r for r in rows if (t0 is None or _time(r["t"]) >= t0) and (t1 is None or _time(r["t"]) <= t1)]
    if not sel:
        first, last = (rows[0]["t"], rows[-1]["t"]) if rows else (None, None)
        return {"error": "그 기간에 데이터가 없습니다", "data_range": [first, last]}

    out_metrics = {}
    for k in keys:
        series = [(r["t"], float(r[k])) for r in sel if r.get(k) is not None]
        if not series:
            continue
        groups = {}
        for t, v in series:
            groups.setdefault(_period(_time(t), interval), []).append(v)
        table = [{"period": p, **_stats(v)} for p, v in groups.items()]
        m = {"label": meta[k].get("label"), "unit": meta[k].get("unit"), "overall": _stats([v for _, v in series])}
        if len(table) > MAX_POINTS:
            m["series_note"] = f"{len(table)}개 구간 중 처음 {MAX_POINTS}개만 표시: 기간을 줄이거나 interval을 키우세요"
        if interval != "all":
            if all(r["n"] == 1 for r in table) or len(keys) > 3:   # compact: {period: avg} (fits the result limit)
                m["series_avg"] = {r["period"]: r["avg"] for r in table[:MAX_POINTS]}
            else:
                m["series"] = table[:MAX_POINTS]
        if len(table) >= 2:
            a, b = table[0]["avg"], table[-1]["avg"]
            m["change"] = {"from": table[0]["period"], "to": table[-1]["period"], "delta": _r(b - a),
                           "pct": _r(100 * (b - a) / a) if a else None}
        pk = max(series, key=lambda tv: tv[1])
        lw = min(series, key=lambda tv: tv[1])
        m["peak"], m["low"] = {"t": pk[0], "value": pk[1]}, {"t": lw[0], "value": lw[1]}
        tgt = kpi_targets.OPS_TARGETS.get(k) or kpi_targets.KPIS.get(k)
        if tgt:
            m["target_breaches"] = _breaches(series, tgt)
        out_metrics[k] = {kk: vv for kk, vv in m.items() if vv is not None}

    comparison = None
    if periods:
        comparison = []
        for p in periods:
            a, b = _time(p.get("start")), _time(p.get("end"), end=True)
            part = [r for r in rows if (a is None or _time(r["t"]) >= a) and (b is None or _time(r["t"]) <= b)]
            entry = {"label": p.get("label") or f"{p.get('start')} ~ {p.get('end')}", "samples": len(part)}
            for k in keys:
                vals = [float(r[k]) for r in part if r.get(k) is not None]
                entry[k] = _stats(vals) if vals else None
            comparison.append(entry)
        base = comparison[0]
        for e in comparison[1:]:
            e["diff_avg_vs_first"] = {k: _r(e[k]["avg"] - base[k]["avg"]) for k in keys if e.get(k) and base.get(k)}

    sel = [r for r in sel if any(r.get(k) is not None for k in keys)] or sel   # rows of the chosen metrics only
    sources = sorted({r.get("source", "?") for r in sel})
    t_first, t_last = sel[0]["t"], sel[-1]["t"]
    events = [e for e in data.get("events", []) if e["end"] >= t_first and e["start"] <= t_last]
    res = {"range": [t_first, t_last], "interval": interval, "sources": sources,
           "dummy": "dummy" in sources, "metrics": out_metrics, "events": events}
    if comparison:
        res["comparison"] = comparison
    if res["dummy"]:
        res["note"] = "가상(dummy) 데이터입니다: 답할 때 실제 측정값이 아니라고 밝히세요"
    return res


def record_kpi_snapshot(values, when=None):
    """Append {"t", "source": "scene", kpi values} to kpi_snapshots (the trend of the scene's KPIs over time)."""
    data = load()
    t = when or dt.datetime.now().strftime("%Y-%m-%dT%H:%M")
    row = {"t": t, "source": "scene", **{k: v for k, v in values.items() if isinstance(v, (int, float))}}
    data.setdefault("kpi_snapshots", []).append(row)
    _save(data)
    return {"recorded": row, "file": PATH, "snapshots": len(data["kpi_snapshots"])}


def latest(metric, hours=24):
    """Stats of one metric over the last `hours` of samples (for get_kpis' operating KPIs)."""
    data = load()
    rows = [r for r in data.get("samples", []) if r.get(metric) is not None]
    if not rows:
        return None
    t_last = _time(rows[-1]["t"])
    part = [r for r in rows if _time(r["t"]) > t_last - dt.timedelta(hours=hours)]
    vals = [float(r[metric]) for r in part]
    return {"from": part[0]["t"], "to": part[-1]["t"], "source": sorted({r.get("source", "?") for r in part}),
            **_stats(vals)}
