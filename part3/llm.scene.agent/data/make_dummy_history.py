"""Make DUMMY (가상) hourly operating data for last week -> facility_history.json (same folder).

    python make_dummy_history.py            # 2026-11-23 00:00 ~ 2026-11-29 23:00, seed 7

Not measured data: every sample carries source="dummy" and the tools say so. Values are shaped around the scene's
design data (서버실 IT 부하 1,745 kW 설계, 냉동기 1,582 kW / COP 6.06, CRAH 2대, CDU 2대) with a daily cycle,
lower weekend load, and two events to analyse:
  11-26 13:00~17:00  CRAH-02 필터 차압 상승 -> 서버실 온도 27 °C 초과, 습도 하락, 알람 증가
  11-28 02:00~04:00  냉동기 재기동 -> 냉수 공급 온도 상승
"""
import datetime as dt
import json
import math
import os
import random

START = dt.datetime(2026, 11, 23)
HOURS = 7 * 24
SEED = 7
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "facility_history.json")

METRICS = {
    "it_load_kW": {"label": "서버실 IT 부하", "unit": "kW"},
    "cooling_load_kW": {"label": "서버실 냉방 부하", "unit": "kW"},
    "chiller_power_kW": {"label": "냉동기 소비 전력", "unit": "kW"},
    "facility_power_kW": {"label": "시설 전체 전력", "unit": "kW"},
    "pue": {"label": "PUE", "unit": ""},
    "server_room_temp_C": {"label": "서버실 온도 (냉복도 평균)", "unit": "°C"},
    "server_room_rh_pct": {"label": "서버실 상대습도", "unit": "%"},
    "chw_supply_temp_C": {"label": "냉수 공급 온도", "unit": "°C"},
    "tcs_supply_temp_C": {"label": "TCS 공급 온도", "unit": "°C"},
    "chiller_load_pct": {"label": "냉동기 부하율", "unit": "%"},
    "alarm_count": {"label": "알람 발생 수", "unit": "건"},
}
EVENTS = [
    {"start": "2026-11-26T13:00", "end": "2026-11-26T17:00", "text": "CRAH-02 필터 차압 상승 (가상)",
     "assets": ["CRAH-02"]},
    {"start": "2026-11-28T02:00", "end": "2026-11-28T04:00", "text": "냉동기 재기동 (가상)", "assets": ["CH-01"]},
]


def _in(t, ev):
    return dt.datetime.fromisoformat(ev["start"]) <= t <= dt.datetime.fromisoformat(ev["end"])


def make():
    rnd = random.Random(SEED)
    rows = []
    for i in range(HOURS):
        t = START + dt.timedelta(hours=i)
        weekend = t.weekday() >= 5
        day = math.sin((t.hour - 9) / 24 * 2 * math.pi)          # peak around 15 h
        it = (1250 + 120 * day) * (0.9 if weekend else 1.0) + rnd.gauss(0, 15)
        cool = it * 1.02 + 30 + rnd.gauss(0, 8)
        cop = 6.0 + 0.15 * math.cos((t.hour - 4) / 24 * 2 * math.pi) + rnd.gauss(0, 0.05)
        temp = 23.2 + 0.6 * day + rnd.gauss(0, 0.15)
        rh = 47 - 2 * day + rnd.gauss(0, 1.2)
        chw = 7.0 + rnd.gauss(0, 0.12)
        tcs = 35.0 + 0.2 * day + rnd.gauss(0, 0.2)
        alarms = 1 if rnd.random() < 0.12 else 0
        if _in(t, EVENTS[0]):
            k = (t - dt.datetime.fromisoformat(EVENTS[0]["start"])).seconds / 3600   # 0..4
            temp += [1.6, 2.9, 3.8, 4.1, 2.0][int(k)]
            rh -= [2, 4, 5, 5, 3][int(k)]
            cop -= 0.2
            alarms += [2, 4, 6, 5, 2][int(k)]
        if _in(t, EVENTS[1]):
            chw += [1.1, 1.4, 0.6][(t - dt.datetime.fromisoformat(EVENTS[1]["start"])).seconds // 3600]
            alarms += 2
        chiller = cool / cop
        facility = it + chiller + 24 + 75 + 37 + 0.03 * it                # CRAH 2x12, CDU 30+45, pumps, losses
        rows.append({
            "t": t.strftime("%Y-%m-%dT%H:%M"), "source": "dummy",
            "it_load_kW": round(it, 1), "cooling_load_kW": round(cool, 1), "chiller_power_kW": round(chiller, 1),
            "facility_power_kW": round(facility, 1), "pue": round(facility / it, 3),
            "server_room_temp_C": round(temp, 2), "server_room_rh_pct": round(rh, 1),
            "chw_supply_temp_C": round(chw, 2), "tcs_supply_temp_C": round(tcs, 2),
            "chiller_load_pct": round(100 * cool / 1582, 1), "alarm_count": alarms,
        })
    return {"description": "가상(dummy) 운전 데이터: 지난주 1시간 간격. 실제 측정값이 아님. "
                           "make_dummy_history.py 로 다시 만들 수 있음",
            "dummy": True, "interval": "1h", "metrics": METRICS, "events": EVENTS, "samples": rows,
            "kpi_snapshots": []}


if __name__ == "__main__":
    data = make()
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=0)
    print(f"{OUT}: {len(data['samples'])} samples")
