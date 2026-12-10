"""Side-by-side comparison of equipment or rooms (비교 분석) (pure pxr, testable without Kit).

"CRAH-01과 CDU-02 비교", "UPS 두 대 차이", "서버실이랑 냉동기실 비교" -> compare_items(["CRAH-01", "CDU-02"]).
Items are paths, tags, names or room names (facility.resolve). Equipment rows come from the data attributes
(perf:, elec:, weight:, hydro:, dim:, fm:, asset:); rooms are compared on the status sums (status.py) plus their
space:* data. Numeric rows get diff (= each item - the first) and ratio, so the LLM never subtracts by itself.
"""
from . import facility as fa
from . import status

SKIP_FIELDS = ("asset:sourceAsset", "loc:grid", "layout:")


def _room_values(stage, prim, root_status):
    name = fa.attr(prim, "space:name")
    row = next((g for g in root_status["groups"] if g["group"] == name), {})
    vals = {f"space:{k}": v for k, v in (row.get("space") or {}).items() if k != "path"}
    for k in ("count", "weight_kg", "it_load_kW", "cooling_capacity_kW", "heating_capacity_kW", "input_power_kW",
              "motor_power_kW", "overdue_inspections", "avg_floor_load_kNm2", "floor_load_use_pct"):
        if k in row:
            vals[f"sum:{k}"] = row[k]
    for k, v in fa.data_attrs(prim).items():
        vals.setdefault(k, v)
    return vals


def compare_items(stage, items, fields=None, only_differences=False, max_rows=45, today=None):
    items = [items] if isinstance(items, str) else list(items or [])
    if len(items) == 1:      # "UPS 비교" = every match of one word, side by side
        found = fa.resolve(stage, items[0])
        if not 2 <= len(found) <= 6:
            raise ValueError(f"'{items[0]}'에 맞는 대상이 {len(found)}개입니다. 비교할 대상을 2~6개 주세요 "
                             "(경로, 태그, 이름, 방 이름)")
        items = [str(p.GetPath()) for p in found]
    resolved, ambiguous, missing = [], {}, []
    for text in items:
        found = fa.resolve(stage, text)
        if not found:
            missing.append(text)
        elif len(found) > 1 and not str(text).startswith("/"):
            ambiguous[text] = [fa.ident(p) for p in found[:10]]
        else:
            resolved.append((text, found[0]))
    if missing or ambiguous:
        return {"error": "대상을 정하지 못했습니다", "not_found": missing, "choices": ambiguous,
                "hint": "choices 중 경로나 태그로 다시 부르거나, 사용자에게 어느 것인지 물어보세요"}

    st = None
    cols, values = [], []
    for text, prim in resolved:
        if prim.HasAttribute("space:name"):
            st = st or status.facility_status(stage, today=today)
            values.append(_room_values(stage, prim, st))
            cols.append({"item": text, "path": str(prim.GetPath()), "room": fa.attr(prim, "space:name")})
        else:
            values.append(fa.data_attrs(prim))
            cols.append({"item": text, **fa.ident(prim)})

    words = [fields] if isinstance(fields, str) else list(fields or [])
    keys = []
    for v in values:
        for k in v:
            if k not in keys and not k.startswith(SKIP_FIELDS):
                keys.append(k)
    if words:
        keys = [k for k in keys if any(w.lower() in k.lower() for w in words)]

    rows, same = [], []
    for k in keys:
        vals = [v.get(k) for v in values]
        nums = [fa.num(x) for x in vals]
        if len(set(map(str, vals))) == 1:
            same.append(k)
            if only_differences:
                continue
        row = {"field": k, "values": vals}
        if all(n is not None for n in nums) and len(set(nums)) > 1:
            row["diff"] = [round(n - nums[0], 4) for n in nums[1:]]
            if nums[0]:
                row["ratio"] = [round(n / nums[0], 3) for n in nums[1:]]
        rows.append(row)
    # numeric differences first: they are what "비교" questions are about
    rows.sort(key=lambda r: (0 if "diff" in r else 1 if len(set(map(str, r["values"]))) > 1 else 2))
    return {"items": cols, "row_count": len(rows), "rows": rows[:max_rows],
            "more_rows": max(0, len(rows) - max_rows), "identical_fields": len(same),
            "note": "diff/ratio = 각 대상 - 첫 번째 대상 / 각 대상 ÷ 첫 번째 대상. 값이 없으면 null. "
                    "fields=['perf', 'elec'] 로 좁힐 수 있음"}
