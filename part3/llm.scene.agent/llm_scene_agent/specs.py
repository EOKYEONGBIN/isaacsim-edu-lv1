"""Design documents as tables: 시방서 (data/spec_requirements.csv) and 성능지표 (data/performance_indicators.csv).

Edit the CSV files (Excel is fine, keep UTF-8): the tools re-read them when they change, no restart needed.
Both are DUMMY documents for training (문서명·담당자 모두 가상).

spec_requirements.csv  조항, 항목, 대상, 검사, 값, 단위, 근거, 비고
  대상   words matched against an asset's asset:category (e.g. "서버랙", "UPS", "옥내소화전")
  검사   전면이격 / 후면이격 / 측면이격   mm, along the asset's depth / width (violations.py)
         정비공간                          mm, at least one side this free (front side unknown)
         규칙:<rule kind>.<param>         overrides placement_rules.RULES (mm -> m for lengths)
         설계값:<name>                     a design constant (e.g. power_factor)
         참고                              not checked automatically; get_spec reports it
performance_indicators.csv  지표번호, 코드, 지표명, 구분, 단위, 하한, 상한, 판정 통계, 측정 주기, 근거, 담당 부서, 담당자, 비고
  코드 = KPI / metric id of kpi_targets.KPIS / OPS_TARGETS; 하한·상한 replace the draft targets.
Pure Python: testable without Kit.
"""
import csv
import os

from . import facility as fa

_DATA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
SPEC_PATH = os.environ.get("SPEC_REQUIREMENTS") or os.path.join(_DATA, "spec_requirements.csv")
PI_PATH = os.environ.get("PERFORMANCE_INDICATORS") or os.path.join(_DATA, "performance_indicators.csv")
CLEARANCE_CHECKS = {"전면이격": "front", "후면이격": "rear", "측면이격": "side", "정비공간": "single"}
_cache = {}


def _read(path):
    """Rows of a CSV (cached by modification time); [] if the file is missing."""
    if not os.path.isfile(path):
        return []
    m = os.path.getmtime(path)
    hit = _cache.get(path)
    if hit and hit[0] == m:
        return hit[1]
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = [{(k or "").strip(): (v or "").strip() for k, v in r.items()} for r in csv.DictReader(f)]
    rows = [r for r in rows if any(r.values())]
    _cache[path] = (m, rows)
    return rows


def spec_rows():
    return _read(SPEC_PATH)


def pi_rows():
    return _read(PI_PATH)


def _mm_to_m(value, unit):
    v = fa.num(value)
    return v / 1000 if v is not None and unit == "mm" else v


# ---------------------------------------------------------------- 시방서 -> checks
def _targets(row):
    return [w.strip() for w in row.get("대상", "").split(",") if w.strip()]


def matches(prim, row):
    cat = str(fa.attr(prim, "asset:category", "") or "")
    tag = str(fa.attr(prim, "asset:tag", "") or "")
    return any(w in cat or w == tag for w in _targets(row))


def clearance_requirements(prim):
    """{"front"|"rear"|"side"|"single": (mm, "시방서 3.1.1")} of the spec rows whose 대상 matches the asset."""
    out = {}
    for r in spec_rows():
        key = CLEARANCE_CHECKS.get(r.get("검사"))
        v = fa.num(r.get("값"))
        if key and v and matches(prim, r):
            mm = v * 1000 if r.get("단위") == "m" else v
            if key not in out or mm > out[key][0]:
                out[key] = (mm, f"시방서 {r.get('조항')}")
    return out


def rule_overrides():
    """[(rule kind, param, value in rule units, basis)] from 검사 = 규칙:<kind>.<param>."""
    out = []
    for r in spec_rows():
        check = r.get("검사", "")
        if check.startswith("규칙:") and "." in check:
            kind, param = check[3:].split(".", 1)
            v = _mm_to_m(r.get("값"), r.get("단위"))
            if v is not None:
                out.append((kind.strip(), param.strip(), v, f"시방서 {r.get('조항')}"))
    return out


def design_value(name, default):
    """(value, basis) of 검사 = 설계값:<name>, else (default, None)."""
    for r in spec_rows():
        if r.get("검사") == f"설계값:{name}":
            v = fa.num(r.get("값"))
            if v is not None:
                return v, f"시방서 {r.get('조항')}"
    return default, None


# ---------------------------------------------------------------- lookup for the LLM
def lookup(query=None, doc="all", max_rows=40):
    """Rows of the two documents containing every word of query (any column). doc = spec / pi / all."""
    words = [w for w in str(query or "").split() if w]
    out = {}
    for key, path, rows in (("spec", SPEC_PATH, spec_rows()), ("pi", PI_PATH, pi_rows())):
        if doc not in ("all", key):
            continue
        hit = [r for r in rows if all(w.lower() in " ".join(r.values()).lower() for w in words)]
        out[key] = {"file": os.path.basename(path), "found": len(hit), "rows": hit[:max_rows]}
    out["note"] = ("가상(dummy) 문서입니다. spec 의 검사 열: 전면이격·후면이격·측면이격·정비공간 = check_violations 가 "
                   "자동 검사, 규칙: = 배치 규칙 값, 설계값: = 계산 상수, 참고 = 자동 검사 안 함. pi 의 하한·상한 = "
                   "get_kpis 목표값")
    return out
