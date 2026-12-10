"""Facility status (현황) grouped by room / discipline / category / system (pure pxr, testable without Kit).

"서버실 현황", "분야별 설비 현황", "전기설비 몇 대야?", "방별 IT 부하" are answered with numbers this module adds up,
not with the LLM's own arithmetic. Every sum lists how many assets had the value (n) so gaps are visible.
"""
from . import facility as fa
from . import inspection

GROUP_KEYS = {"room": None, "discipline": "asset:discipline", "category": "asset:category", "system": "asset:system"}

# summed per group: (output key, attribute)
SUMS = [
    ("it_load_kW", "perf:itLoad_kW"),
    ("cooling_capacity_kW", "perf:coolingCapacity_kW"),
    ("heating_capacity_kW", "perf:heatingCapacity_kW"),
    ("input_power_kW", "elec:inputPower_kW"),
    ("motor_power_kW", "elec:motorPower_kW"),
    ("ups_rating_kVA", None),          # elec:rating_kVA of UPS only (filled below)
]


def _group(prim, by, space_map):
    if by == "room":
        return fa.room_of(prim, space_map)
    v = fa.attr(prim, GROUP_KEYS[by])
    return str(v) if v else "(미기재)"


def _type_words(words, assets):
    """Words naming an equipment type: found in the last part of some asset:category ("예비전원설비 > UPS" -> "UPS").
    A type word means the equipment itself, so it skips
      - asset:system: "UPS" is the 2 UPS units, not the busways / STS / RPP of "IT 전원 (UPS 계통)"
      - room names: "냉동기" is CH-01, not everything in 냉동기실 or named "냉동기실 메자닌" (same for 보일러 / 보일러실)
    Other words ("냉수", "IT", "전원", "냉동기실") match everything, so 계통 / 방 queries keep the whole set."""
    kinds = {str(fa.attr(p, "asset:category") or "").split(">")[-1].strip().lower() for p in assets}
    return {w for w in words if any(w.lower() in k for k in kinds if k)}


def _room_names(assets, space_map):
    """Every room name, longest first ("보일러실 / 냉동기실" -> both), to blank out of the text for type words."""
    names = {s["name"] for s in space_map.values() if s["name"]}
    for p in assets:
        names.update(fa.room_of(p, space_map).split("/"))
    return sorted({str(n).strip().lower() for n in names if str(n).strip()}, key=len, reverse=True)


def _matches(prim, words, space_map, type_words=(), room_names=()):
    if not words:
        return True
    lower = lambda vs: " ".join(str(v) for v in vs if v).lower()
    ident = lower((prim.GetPath(), fa.attr(prim, "asset:tag"), fa.attr(prim, "asset:name"),
                   fa.attr(prim, "asset:category"), fa.attr(prim, "asset:discipline")))
    full = ident + " " + lower((fa.room_of(prim, space_map), fa.attr(prim, "asset:system")))
    equip = ident
    if type_words:
        for r in room_names:
            equip = equip.replace(r, " ")
    return all(w.lower() in (equip if w in type_words else full) for w in words)


def facility_status(stage, root="/", group_by="room", asset=None, today=None, list_items=False, max_items=30):
    """Counts and sums per group. asset: words that must all appear in path / tag / name / category /
    discipline / room / system (equipment-type words such as "UPS", "냉동기" skip system and room: see _type_words)."""
    if group_by not in GROUP_KEYS:
        raise ValueError(f"group_by must be one of {list(GROUP_KEYS)}")
    space_map = fa.spaces(stage)
    words = [asset] if isinstance(asset, str) and asset else list(asset or [])
    sched = inspection.inspection_schedule(stage, root=root, today=today, within_days=31, max_items=10_000)
    overdue_by_path, upcoming_by_path = {}, {}
    for r in sched["overdue"]:
        if "path" in r:
            overdue_by_path[r["path"]] = overdue_by_path.get(r["path"], 0) + 1
    for r in sched["upcoming"]:
        if "path" in r:
            upcoming_by_path[r["path"]] = upcoming_by_path.get(r["path"], 0) + 1

    all_assets = list(fa.assets(stage, root))
    type_words = _type_words(words, all_assets)
    room_names = _room_names(all_assets, space_map) if type_words else ()
    matched = [p for p in all_assets if _matches(p, words, space_map, type_words, room_names)]

    groups = {}
    total = {"count": 0}
    for prim in matched:
        g = groups.setdefault(_group(prim, group_by, space_map), {"count": 0, "items": [], "_sum": {}, "_n": {}})
        g["count"] += 1
        total["count"] += 1
        path = str(prim.GetPath())
        vals = {}
        w, _src = fa.weight_kg(prim)
        if w is not None:
            vals["weight_kg"] = w
        for key, name in SUMS:
            if name:
                v = fa.fnum(prim, name)
            else:
                v = fa.fnum(prim, "elec:rating_kVA") if "UPS" in str(fa.attr(prim, "asset:category", "")) else None
            if v is not None:
                vals[key] = v
        if overdue_by_path.get(path):
            vals["overdue_inspections"] = overdue_by_path[path]
        if upcoming_by_path.get(path):
            vals["upcoming_inspections_31d"] = upcoming_by_path[path]
        for k, v in vals.items():
            g["_sum"][k] = g["_sum"].get(k, 0) + v
            g["_n"][k] = g["_n"].get(k, 0) + 1
        g["items"].append({"tag": fa.attr(prim, "asset:tag"), "name": fa.attr(prim, "asset:name"), "path": path,
                           **{k: round(v, 2) for k, v in vals.items()}})

    out_groups = []
    for name, g in sorted(groups.items(), key=lambda t: -t[1]["count"]):
        row = {"group": name, "count": g["count"]}
        for k, v in g["_sum"].items():
            row[k] = round(v, 2)
            if k not in ("overdue_inspections", "upcoming_inspections_31d") and g["_n"][k] != g["count"]:
                row[k + "_n"] = f"{g['_n'][k]}/{g['count']}대에 값 있음"
        if group_by == "room":
            sp = fa.space_by_name(space_map, name)
            if sp:
                row["space"] = {k: sp[k] for k in ("path", "area_m2", "floorLoad_kNm2", "designTemp", "use") if sp[k]}
                if sp["area_m2"] and "weight_kg" in g["_sum"]:
                    load = g["_sum"]["weight_kg"] * fa.G / 1000 / sp["area_m2"]
                    row["avg_floor_load_kNm2"] = round(load, 3)
                    if sp["floorLoad_kNm2"]:
                        row["floor_load_use_pct"] = round(100 * load / sp["floorLoad_kNm2"], 1)
        if list_items or words:
            row["items"] = g["items"][:max_items] + ([{"more": len(g["items"]) - max_items}]
                                                     if len(g["items"]) > max_items else [])
        else:
            tags = [i["tag"] for i in g["items"] if i["tag"]]
            row["tags"] = ", ".join(tags[:12]) + (f" 외 {len(tags) - 12}" if len(tags) > 12 else "")
        out_groups.append(row)
    for k in ("weight_kg", "it_load_kW", "cooling_capacity_kW", "input_power_kW", "overdue_inspections"):
        s = sum(g.get(k, 0) for g in out_groups)
        if s:
            total[k] = round(s, 2)
    return {"group_by": group_by, "root": root, "filter": words or None,
            **({"type_words": sorted(type_words)} if type_words else {}),
            "today": sched["today"],
            "total": total, "groups": out_groups,
            "note": "weight = weight:operating_kg (없으면 dry_kg); 값이 없는 설비는 합계에서 빠지고 *_n 에 표시"}
