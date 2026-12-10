"""KPI definitions and TARGETS (draft values: edit them HERE, not in the LLM prompt).

get_kpis (kpi.py) computes every KPI below from the open scene and compares it with its target; get_trend
(history.py) checks the measured metrics in the history file against OPS_TARGETS.

Target keys
  min / max    the value must be >= min / <= max (both = a band)
  draft        True = proposed value, not yet confirmed by the site (shown to the user as 초안)
Price / cost KPIs are intentionally absent (보안: 가격 정보는 다루지 않음).
"""

# assumptions used by the formulas (also draft)
POWER_FACTOR = 0.95          # IT load kW -> busway kVA
WARRANTY_LOOKAHEAD_DAYS = 90

# id -> definition. "scope": what part of the scene it measures.
KPIS = {
    "placement_compliance": {
        "label": "배치 규칙 준수율", "unit": "%", "min": 100, "draft": True,
        "formula": "배치 규칙(placement_rules.RULES) 위반 없는 객체 수 / 규칙 대상 객체 수 x 100",
    },
    "clearance_compliance": {
        "label": "설치 이격 준수율", "unit": "%", "min": 100, "draft": True,
        "formula": "제조사 설치 이격(aif:core:*InstallationClearance, frontClearance)을 지킨 설비 수 / 이격값이 있는 설비 수 x 100",
    },
    "inspection_compliance": {
        "label": "점검 준수율", "unit": "%", "min": 95, "draft": True,
        "formula": "(주기 점검 항목 수 - 밀린 항목 수) / 주기 점검 항목 수 x 100 (기준일 = 오늘)",
    },
    "floor_load_utilization": {
        "label": "바닥 하중 사용률 (가장 높은 방)", "unit": "%", "max": 60, "draft": True,
        "formula": "방 안 설비 운전중량 합 x 9.81 / 1000 / 방 면적 / 허용 바닥하중(space:floorLoad_kNm2) x 100",
    },
    "it_cooling_ratio": {
        "label": "서버실 냉각 용량 대비 IT 부하", "unit": "%", "max": 80, "draft": True,
        "formula": "IT 부하 합(perf:itLoad_kW) / 냉각 용량 합(CRAH·CDU perf:coolingCapacity_kW) x 100",
    },
    "air_cooling_ratio": {
        "label": "공랭 부하 대비 항온항습기 현열 용량", "unit": "%", "max": 90, "draft": True,
        "formula": "공랭 발열 합(IT 부하 x (1 - 액랭 회수율 aif:spec:heatCaptureRatio)) / CRAH 현열 용량 합"
                   "(perf:sensibleCapacity_kW) x 100",
    },
    "busway_load_max": {
        "label": "버스덕트 부하율 (가장 높은 것)", "unit": "%", "max": 80, "draft": True,
        "formula": f"랙 IT 부하 합(elec:feeder가 그 버스덕트) / (√3 x 전압 x 정격전류 x 역률 {POWER_FACTOR} / 1000) x 100",
    },
    "nozzle_connection": {
        "label": "배관 노즐 연결률", "unit": "%", "min": 100, "draft": True,
        "formula": "배관이 연결된 노즐 수 / 전체 노즐 수 x 100",
    },
    "warranty_expiring": {
        "label": f"보증 만료 임박 설비 ({WARRANTY_LOOKAHEAD_DAYS}일 안)", "unit": "대", "max": 0, "draft": True,
        "formula": f"fm:installDate + fm:warranty_months 가 오늘부터 {WARRANTY_LOOKAHEAD_DAYS}일 안인 설비 수",
    },
}

# measured (time series) metrics in the history file -> target band. Keys = metric ids of facility_history.json.
# Temperature / humidity bands follow the server room's design values (space:designTemp 18 ~ 27 °C, RH <= 60 %).
OPS_TARGETS = {
    "pue": {"label": "PUE", "unit": "", "max": 1.5, "draft": True},
    "server_room_temp_C": {"label": "서버실 온도", "unit": "°C", "min": 18, "max": 27, "draft": False},
    "server_room_rh_pct": {"label": "서버실 상대습도", "unit": "%", "max": 60, "draft": False},
    "chw_supply_temp_C": {"label": "냉수 공급 온도", "unit": "°C", "min": 6, "max": 8, "draft": True},
    "tcs_supply_temp_C": {"label": "TCS 공급 온도", "unit": "°C", "min": 33, "max": 37, "draft": True},
    "chiller_load_pct": {"label": "냉동기 부하율", "unit": "%", "max": 90, "draft": True},
    "alarm_count": {"label": "알람 발생 수 (시간당)", "unit": "건", "max": 2, "draft": True},
}


def judge(value, target):
    """'달성' / '미달' / '판정 불가' for a value against a {min, max} target."""
    if value is None:
        return "판정 불가"
    lo, hi = target.get("min"), target.get("max")
    if lo is not None and value < lo:
        return "미달"
    if hi is not None and value > hi:
        return "미달"
    return "달성"


def target_text(target):
    lo, hi, u = target.get("min"), target.get("max"), target.get("unit", "")
    if lo is not None and hi is not None:
        s = f"{lo} ~ {hi} {u}"
    elif lo is not None:
        s = f">= {lo} {u}"
    elif hi is not None:
        s = f"<= {hi} {u}"
    else:
        s = "-"
    if target.get("draft"):
        return s.strip() + " (초안)"
    return s.strip() + (f" ({target['pi']})" if target.get("pi") else "")


# ---------------------------------------------------------------- 성능지표 문서 (data/performance_indicators.csv)
import copy as _copy  # noqa: E402

_DEFAULTS = (_copy.deepcopy(KPIS), _copy.deepcopy(OPS_TARGETS), POWER_FACTOR)
_STAT = {"평균": "avg", "범위": "range", "값": None}


def apply_documents():
    """Reset to the draft values above, then apply the 성능지표 table (targets) and the 시방서 design values.
    Called at the start of get_kpis / get_trend, so edits of the CSV files take effect without a restart."""
    global POWER_FACTOR
    from . import specs
    for live, default in zip((KPIS, OPS_TARGETS), _DEFAULTS[:2]):
        live.clear()
        live.update(_copy.deepcopy(default))
    unknown = []
    for r in specs.pi_rows():
        code = r.get("코드")
        d = KPIS.get(code) or OPS_TARGETS.get(code)
        if d is None:
            unknown.append(code)
            continue
        d["min"], d["max"] = _num(r.get("하한")), _num(r.get("상한"))
        d["draft"] = False
        d["pi"] = r.get("지표번호")
        d["basis"] = r.get("근거")
        d["owner"] = " / ".join(x for x in (r.get("담당 부서"), r.get("담당자")) if x)
        d["cycle"] = r.get("측정 주기")
        if _STAT.get(r.get("판정 통계")):
            d["stat"] = _STAT[r["판정 통계"]]
    POWER_FACTOR, pf_basis = specs.design_value("power_factor", _DEFAULTS[2])
    KPIS["busway_load_max"]["formula"] = (
        f"랙 IT 부하 합(elec:feeder가 그 버스덕트) / (√3 x 전압 x 정격전류 x 역률 {POWER_FACTOR} / 1000) x 100"
        + (f" (역률 근거 {pf_basis})" if pf_basis else ""))
    return {"indicators_file": specs.PI_PATH, "applied": sum(1 for d in list(KPIS.values()) + list(
        OPS_TARGETS.values()) if d.get("pi")), "unknown_codes": unknown, "power_factor": POWER_FACTOR,
        "power_factor_basis": pf_basis}


def _num(text):
    try:
        return float(str(text).replace(",", "")) if str(text or "").strip() else None
    except ValueError:
        return None
