"""Inspection (점검) schedule from the scene's facility-management attributes (pure pxr, testable without Kit).

"이번 달 점검할 설비는?", "밀린 점검 있어?", "UPS 다음 점검일은?", "보증 끝나는 장비는?" are answered by this tool,
not by the LLM's own date arithmetic.

Attributes read (plant_room.usd)
  fm:installDate        "2026-10-14"                     base date while no inspection is recorded
  fm:pmInterval         "월간 필터 차압 점검, 분기 필터 교체, 반기 코일 세척"   one item per comma / "+" part
  fm:legalInspection    "기계설비법 성능점검 (연 1회)"     the cycle is used only when the text states it
  fm:warranty_months    24                               warranty end = install + months
  fm:serviceLife_years  15                               end of service life = install + years
  fm:inspectionLog      ["2026-12-02|분기 열화상·기류 점검", ...]   written by record_inspection()

Rules
  next due = (last recorded date of that item, else install date) + cycle. Past due = overdue.
  Cycle words: 일상 (daily: listed, not scheduled), 주간 1 week, 월간 / 매월 1 month, 분기 3, 반기 6,
  연 1회 / 매년 / 연간 12, "N년" 12*N, "N개월" N months.
  A legal inspection whose text has no cycle (e.g. "전기안전관리법 정기점검") is NOT guessed: it is listed under
  legal_cycle_unknown so the user checks the law / the site's plan.
"""
import calendar
import datetime as dt
import re

from pxr import Sdf, Usd

LOG_ATTR = "fm:inspectionLog"
SENSITIVE_WORDS = ("price", "cost", "customer", "가격", "고객")
_SYSTEM_PREFIXES = ("/OmniverseKit_", "/Render")

# (regex, months, label); weeks are stored as negative "months" = days / -7 handled in _add
_CYCLES = [
    (re.compile(r"(\d+)\s*년(?!\s*\d)(?:마다|주기)?"), None, "년"),        # "3년 튜브 세관", "5년 두께 측정"
    (re.compile(r"(\d+)\s*개월"), None, "개월"),
    (re.compile(r"연\s*1\s*회|매년|연간|년\s*1\s*회"), 12, "연 1회"),
    (re.compile(r"반기"), 6, "반기"),
    (re.compile(r"분기"), 3, "분기"),
    (re.compile(r"월간|매월|월\s*1\s*회"), 1, "월간"),
    (re.compile(r"주간|매주"), "week", "주간"),
    (re.compile(r"일상|매일|일일"), "daily", "일상"),
]


def _date(text):
    try:
        return dt.date.fromisoformat(str(text).strip()[:10])
    except (TypeError, ValueError):
        return None


def _add_months(d, months):
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    return dt.date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def _advance(d, cycle):
    return d + dt.timedelta(days=7) if cycle == "week" else _add_months(d, cycle)


def parse_cycle(text):
    """(cycle, label, task) of one item: cycle = months (int), "week", "daily" or None (no cycle word).
    The cycle word that comes FIRST wins: in "월간 분기 부하 감시" 분기 means a branch circuit, not a quarter."""
    found = [(m.start(), m, months, label) for rx, months, label in _CYCLES for m in [rx.search(text)] if m]
    if found:
        _pos, m, months, label = min(found, key=lambda t: t[0])
        if months is None:   # "3년" / "6개월"
            n = int(m.group(1))
            months, label = (12 * n, f"{n}년") if label == "년" else (n, f"{n}개월")
        task = (text[:m.start()] + " " + text[m.end():]).strip(" ,·-")
        task = re.sub(r"\s+", " ", task) or text.strip()
        return months, label, task
    return None, None, text.strip()


def split_items(pm_text):
    """'월간 진동 점검, 반기 정렬 점검' -> parsed items [{"cycle", "label", "task", "key"}]."""
    out = []
    for part in re.split(r"[,+/]|\s및\s", pm_text or ""):
        part = part.strip()
        if not part:
            continue
        cycle, label, task = parse_cycle(part)
        if cycle is None and out:   # "연 1회 튜브 세관 + 정밀점검": the second part shares the first one's cycle
            cycle, label = out[-1]["cycle"], out[-1]["label"]
        out.append({"cycle": cycle, "label": label, "task": task, "key": f"{label or '?'} {task}"})
    return out


def _attr(prim, name):
    a = prim.GetAttribute(name)
    return a.Get() if a and a.HasAuthoredValue() else None


def _log(prim):
    """{item key: latest date} from fm:inspectionLog."""
    done = {}
    for entry in _attr(prim, LOG_ATTR) or []:
        day, _, key = str(entry).partition("|")
        d = _date(day)
        if d and key and (key not in done or d > done[key]):
            done[key] = d
    return done


def _assets(stage, root="/"):
    """Prims carrying facility-management data (fm:installDate / fm:pmInterval); children of one are skipped."""
    it = iter(Usd.PrimRange(stage.GetPrimAtPath(root)))
    for prim in it:
        if prim.IsPseudoRoot():
            continue
        if str(prim.GetPath()).startswith(_SYSTEM_PREFIXES):
            it.PruneChildren()
            continue
        if any(prim.HasAttribute(n) for n in ("fm:installDate", "fm:pmInterval", "fm:legalInspection")):
            yield prim
            it.PruneChildren()


def _ident(prim):
    return {"path": str(prim.GetPath()), "tag": _attr(prim, "asset:tag"), "name": _attr(prim, "asset:name")}


def _matches(prim, words):
    if not words:
        return True
    text = " ".join(str(v) for v in (prim.GetPath(), _attr(prim, "asset:tag"), _attr(prim, "asset:name"),
                                      _attr(prim, "asset:category"), _attr(prim, "loc:room")) if v).lower()
    return any(w.lower() in text for w in words)


def asset_items(prim):
    """All scheduled items of one asset: pm items + a legal inspection whose cycle is written in its text."""
    items = split_items(_attr(prim, "fm:pmInterval"))
    legal = _attr(prim, "fm:legalInspection")
    if legal:
        cycle, label, _task = parse_cycle(legal)
        items.append({"cycle": cycle, "label": label, "task": str(legal), "key": f"{label or '?'} {legal}",
                      "legal": True})
    return items


def inspection_schedule(stage, root="/", today=None, within_days=31, asset=None, max_items=40):
    """Overdue and upcoming inspections, warranty / service-life ends. See the module doc for the rules."""
    today = _date(today) if today else dt.date.today()
    horizon = today + dt.timedelta(days=int(within_days))
    words = [asset] if isinstance(asset, str) and asset else (asset or [])
    overdue, upcoming, daily, unknown, no_install, warranty, life = [], [], {}, {}, [], [], []
    n_assets = 0
    for prim in _assets(stage, root):
        if not _matches(prim, words):
            continue
        n_assets += 1
        ident = _ident(prim)
        install = _date(_attr(prim, "fm:installDate"))
        done = _log(prim)
        for it in asset_items(prim):
            if it["cycle"] == "daily":
                daily[it["task"]] = daily.get(it["task"], 0) + 1
                continue
            if it["cycle"] is None:
                if it.get("legal"):
                    unknown[it["task"]] = unknown.get(it["task"], 0) + 1
                continue
            last = done.get(it["key"])
            base = last or install
            if base is None:
                no_install.append({**ident, "task": it["key"]})
                continue
            due = _advance(base, it["cycle"])
            row = {**ident, "task": it["task"], "cycle": it["label"], "legal": bool(it.get("legal")),
                   "base": f"{'last done' if last else 'installed'} {base}", "due": str(due),
                   "days_left": (due - today).days}
            if due < today:
                missed = 0
                d = due
                while d < today and missed < 999:
                    d = _advance(d, it["cycle"])
                    missed += 1
                row["missed_cycles"] = missed
                overdue.append(row)
            elif due <= horizon:
                upcoming.append(row)
        if install:
            wm, sl = _attr(prim, "fm:warranty_months"), _attr(prim, "fm:serviceLife_years")
            if wm:
                end = _add_months(install, int(wm))
                if end <= horizon:
                    warranty.append({**ident, "warranty_end": str(end), "days_left": (end - today).days})
            if sl:
                end = _add_months(install, int(sl) * 12)
                if end <= horizon:
                    life.append({**ident, "service_life_end": str(end), "days_left": (end - today).days})
    overdue.sort(key=lambda r: r["days_left"])
    upcoming.sort(key=lambda r: r["days_left"])

    def cap(rows):
        return rows[:max_items] + ([{"more": len(rows) - max_items}] if len(rows) > max_items else [])

    return {
        "today": str(today), "window_days": int(within_days), "until": str(horizon), "assets_checked": n_assets,
        "overdue_count": len(overdue), "upcoming_count": len(upcoming),
        "overdue": cap(overdue), "upcoming": cap(upcoming),
        "warranty_ending": warranty, "service_life_ending": life,
        "daily_tasks": daily,
        "legal_cycle_unknown": unknown,
        "no_install_date": no_install[:20],
        "rule": "due = (last recorded inspection, else install date) + cycle; record done ones with "
                "record_inspection so they leave the overdue list",
    }


def record_inspection(stage, paths, task=None, date=None):
    """Append 'date|item' to fm:inspectionLog of each asset for items whose text contains `task`
    (None = every scheduled item of that asset). Returns what was recorded and each item's next due date."""
    day = _date(date) if date else dt.date.today()
    if day is None:
        raise ValueError(f"date must be YYYY-MM-DD, got {date!r}")
    if isinstance(paths, str):
        paths = [paths]
    out = []
    for path in paths:
        prim = stage.GetPrimAtPath(path)
        if not prim or not prim.IsValid():
            raise ValueError(f"프림이 없습니다: {path}")
        items = [it for it in asset_items(prim) if it["cycle"] not in (None, "daily")]
        if task:
            items = [it for it in items if task in it["key"]]
        if not items:
            raise ValueError(f"{path}: '{task}'에 맞는 점검 항목이 없습니다. 항목: "
                             f"{[it['key'] for it in asset_items(prim)]}")
        attr = prim.GetAttribute(LOG_ATTR) or prim.CreateAttribute(LOG_ATTR, Sdf.ValueTypeNames.StringArray)
        log = list(attr.Get() or [])
        log += [f"{day}|{it['key']}" for it in items]
        attr.Set(log)
        out.append({**_ident(prim), "date": str(day), "saved_at": f"{path}.{LOG_ATTR}",
                    "recorded": [{"item": it["key"], "next_due": str(_advance(day, it["cycle"]))} for it in items]})
    return {"recorded": out, "attribute": LOG_ATTR, "saved_to": _saved_to(stage)}


def _saved_to(stage):
    """Where the record lives: the edit-target layer file. It is in memory until that file is saved."""
    layer = stage.GetEditTarget().GetLayer()
    file = layer.realPath or layer.identifier
    usdz = str(file).lower().endswith(".usdz") or ".usdz[" in str(file).lower()
    if layer.anonymous:
        state = "메모리에만 있음: 장면이 파일로 저장된 적이 없어 다른 이름으로 저장해야 남습니다"
    elif usdz:
        state = "메모리에만 있음: USDZ는 Ctrl+S로 저장되지 않으니 같은 폴더에 다른 이름(.usd)으로 저장해야 남습니다"
    else:
        state = "메모리에 기록됨: 이 파일을 저장(Ctrl+S)해야 디스크에 남습니다"
    return {"file": file, "on_disk": False, "usdz": usdz, "anonymous": bool(layer.anonymous), "state": state}
