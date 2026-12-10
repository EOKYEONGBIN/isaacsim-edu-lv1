"""Descriptions of the equipment-schedule properties, shown in the '설비 정보' window's tooltips.

Keyed by the USD property name (tools/asset_properties.py, core/hydro.py). Per-loop hydro properties
(hydro:HW:supplyTemp_C, hydro:CHW:flow_LPM, ...) share one entry per field, with the loop name filled in.
A property's own USD `documentation` metadata, when authored, takes precedence (see describe()).
"""
import re

LOOP_NAMES = {"HW": "온수", "HTG": "난방수 (2차)", "CHW": "냉수", "CW": "냉각수", "TCS": "기술냉각수",
              "MU": "보급수"}

DOCS = {
    # ------------------------------------------------------------------ part (picked piece)
    "part:asset": "이 구성요소가 속한 설비 프림. 버튼을 누르면 그 설비가 선택됩니다.",
    "part:assetTag": "이 구성요소가 속한 설비의 설비번호.",
    "part:assetName": "이 구성요소가 속한 설비의 이름.",
    "part:name": "설비 안에서 이 조각이 무엇인지 (예: 동체, 경판, 노즐, 받침대).",
    "part:material": "이 구성요소의 재질.",
    "part:size_mm": "장면 형상에서 측정한 이 구성요소의 외형 치수 (폭 x 깊이 x 높이).",
    "part:note": "이 구성요소에 대한 참고 사항.",
    # ------------------------------------------------------------------ identity
    "asset:tag": "설비를 유일하게 구분하는 번호. 도면·설비 일람표·유지관리 시스템에서 같은 번호를 씁니다.",
    "asset:name": "설비의 이름 (용도가 드러나는 명칭).",
    "asset:discipline": "설비가 속한 공종 (기계, 전기, 소방, 건축 등).",
    "asset:category": "설비의 종류 (보일러, 펌프, 냉동기, 탱크 등).",
    "asset:system": "설비가 속한 계통 (예: 난방 온수 계통, 냉수 계통).",
    "asset:manufacturer": "제조사.",
    "asset:model": "제조사의 모델명 또는 형번.",
    "asset:duty": "운전 구분: 상용 (평소 운전), 예비 (고장·점검 시 교대), 비상 등.",
    "asset:sourceAsset": "이 설비 형상을 가져온 3D 모델 파일 (출처).",
    "ifc:class": "BIM 표준 IFC에서 이 설비에 해당하는 클래스 (예: IfcBoiler, IfcPump).",
    "ifc:predefinedType": "IFC 클래스 안의 세부 유형 (예: WATER, CIRCULATOR).",
    # ------------------------------------------------------------------ location
    "loc:building": "설비가 있는 건물 (동).",
    "loc:level": "설비가 있는 층.",
    "loc:room": "설비가 놓인 실 (방) 이름.",
    "loc:grid": "건축 기준선 (그리드) 교차점으로 나타낸 설비 위치. 도면에서 위치를 찾는 기준입니다.",
    "loc:installLevel": "설비가 설치된 높이 (바닥 기준 레벨).",
    # ------------------------------------------------------------------ dimensions / weight
    "dim:width_mm": "설비 외형의 폭 (W). 장면 형상에서 측정한 값입니다.",
    "dim:depth_mm": "설비 외형의 깊이 (D). 장면 형상에서 측정한 값입니다.",
    "dim:height_mm": "설비 외형의 높이 (H). 장면 형상에서 측정한 값입니다.",
    "dim:length_m": "배관·덕트·트레이처럼 긴 설비의 길이.",
    "dim:section": "단면 크기 또는 규격 (예: 형강 규격, 덕트 단면).",
    "weight:dry_kg": "내용물 (물, 냉매 등) 없이 운반·양중할 때의 무게.",
    "weight:operating_kg": "물·냉매 등을 채워 운전할 때의 무게. 바닥·구조물 하중 검토에 씁니다.",
    # ------------------------------------------------------------------ performance / specification
    "perf:type": "설비의 형식 (예: 노통연관식, 원심식, 판형).",
    "perf:coolingCapacity_kW": "냉방 (냉각) 능력. 1시간에 빼앗을 수 있는 열량을 kW로 나타냅니다.",
    "perf:coolingCapacity_USRT": "냉동능력을 미국 냉동톤 (1 USRT = 3.517 kW)으로 나타낸 값.",
    "perf:sensibleCapacity_kW": "냉방능력 중 온도를 낮추는 데 쓰이는 부분 (습기 제거분 제외).",
    "perf:heatingCapacity_kW": "가열 능력. 1시간에 공급할 수 있는 열량을 kW로 나타냅니다.",
    "perf:heatDuty_kW": "열교환기가 설계 조건에서 1차측에서 2차측으로 옮기는 열량.",
    "perf:cop": "성적계수: 냉방 (가열) 능력 ÷ 소비전력. 클수록 효율이 좋습니다.",
    "perf:kWperRT": "냉동톤당 소비전력. 작을수록 효율이 좋습니다.",
    "perf:efficiency_pct": "투입 에너지 중 유효하게 쓰이는 비율 (보일러 열효율 등).",
    "perf:chwTemp_C": "냉수의 공급 / 환수 설계 온도.",
    "perf:chwFlow_LPM": "냉수의 설계 유량 (분당 리터).",
    "perf:cwTemp_C": "냉각수의 입구 / 출구 설계 온도 (냉각탑과 오가는 물).",
    "perf:cwFlow_LPM": "냉각수의 설계 유량 (분당 리터).",
    "perf:hwTemp_C": "온수의 공급 / 환수 설계 온도.",
    "perf:hwFlow_LPM": "온수의 설계 유량 (분당 리터).",
    "perf:primarySide": "열교환기 1차측 (쉘 쪽)에 흐르는 유체와 조건.",
    "perf:secondarySide": "열교환기 2차측 (튜브 쪽)에 흐르는 유체와 조건.",
    "perf:fwsTemp_C": "CDU 1차측 (시설 냉수, FWS)의 공급 / 환수 설계 온도.",
    "perf:tcsTemp_C": "CDU 2차측 기술냉각수 (TCS, 서버로 가는 냉각액)의 공급 / 환수 설계 온도.",
    "perf:tcsFlow_LPM": "기술냉각수 (TCS)의 설계 유량 (분당 리터).",
    "perf:coolant": "냉각에 쓰는 매체 (물, 글리콜 수용액 등).",
    "perf:flow_LPM": "설계 유량 (분당 리터).",
    "perf:head_m": "펌프 양정: 물을 밀어 올릴 수 있는 높이로 나타낸 압력. 배관 저항을 이겨야 합니다.",
    "perf:speed_rpm": "전동기·회전체의 분당 회전수.",
    "perf:airflow_CMH": "1시간에 보내는 공기의 양 (풍량).",
    "perf:externalStaticPressure_Pa": "기외정압: 기기 밖의 덕트·필터 저항을 이기는 데 쓸 수 있는 압력.",
    "perf:filter": "공기 필터 종류와 등급.",
    "perf:airDischarge": "공기를 내보내는 방식 (상향 토출, 하향 토출 등).",
    "perf:refrigerant": "냉동 사이클에 쓰는 냉매 종류.",
    "perf:refrigerantCharge_kg": "기기에 채워진 냉매의 양. 냉매 관리·누설 점검 대상 판단에 씁니다.",
    "perf:fuel": "사용 연료 (도시가스, 경유 등).",
    "perf:burner": "버너 형식과 연소 제어 방식.",
    "perf:fuelConsumption": "설계 조건에서의 연료 소비량.",
    "perf:capacity_m3": "탱크 등의 저장 용량.",
    "perf:designPressure_MPa": "설계압력: 기기가 견디도록 설계된 압력.",
    "perf:maxWorkingPressure_MPa": "최고사용압력: 운전 중 허용되는 최대 압력. 안전밸브 설정의 기준입니다.",
    "perf:testPressure_MPa": "수압시험 때 가하는 압력 (보통 최고사용압력의 1.5배 수준).",
    "perf:designTemp_C": "설계온도: 기기가 견디도록 설계된 온도.",
    "perf:material": "주요 재질.",
    "perf:finish": "표면 마감 또는 도장 사양.",
    "perf:insulation": "보온 (단열) 재질과 두께.",
    "perf:nominalSize": "호칭경: 배관·밸브 크기를 부르는 이름 (예: 100A). 실제 지름과는 조금 다릅니다.",
    "perf:connection": "배관을 잇는 방식 (플랜지, 용접, 나사 등).",
    "perf:pressureClass": "압력등급: 배관·플랜지가 견디는 압력 등급 (예: 10K, 16K).",
    "perf:thickness_mm": "두께.",
    "perf:velocity_mps": "배관 안 설계 유속. 너무 빠르면 소음·침식, 너무 느리면 배관이 커집니다.",
    "perf:supportSpacing_m": "배관·트레이를 받치는 지지대 사이 간격.",
    "perf:noise_dBA": "기기에서 1 m 떨어져 잰 소음 크기.",
    "perf:redundancy": "이중화 구성 (예: N+1 = 필요 대수보다 1대 더 두어 한 대가 고장나도 운전 유지).",
    "perf:itLoad_kW": "랙에 실을 수 있는 IT 장비의 설계 전력 (발열량과 같음).",
    "perf:rackUnits_U": "랙 높이를 장비 단위 (1U = 44.45 mm)로 나타낸 값.",
    "perf:staticLoad_kg": "정지 상태에서 랙이 견디는 최대 하중.",
    "perf:cooling": "냉각 방식 (공랭, 수랭, 직접 액체냉각 등).",
    "perf:containment": "뜨거운 공기와 찬 공기가 섞이지 않게 막는 차폐 방식 (열복도·냉복도 차폐).",
    "perf:backupTime_min": "정전 때 축전지로 버틸 수 있는 시간.",
    "perf:battery": "축전지 종류와 구성.",
    "perf:loadCapacity_kNm2": "바닥·구조물이 견디도록 설계된 단위면적당 하중.",
    "perf:supportedLoad": "이 구조물이 받쳐서 아래로 넓게 나눠 주는 설비와 그 무게.",
    "perf:fireRating": "화재 때 구조·차단 성능을 유지하는 시간 (내화성능).",
    "perf:concreteStrength_MPa": "콘크리트 설계기준 압축강도 (fck).",
    "perf:handrail": "난간 사양.",
    "perf:dischargePressure_MPa": "소화설비 노즐에서의 방수 압력.",
    "perf:dischargeFlow_LPM": "소화설비의 분당 방수량.",
    "perf:hose": "소화전 호스 사양.",
    "perf:circuits": "분전반에서 나가는 분기회로의 수.",
    "perf:waterproofing": "방수 사양.",
    "perf:operation": "문·셔터 등의 개폐 방식.",
    "perf:supports": "이 지지 구조물이 받치는 대상 (배관, 덕트, 트레이 등).",
    "perf:designLoad_kN": "지지 구조물의 설계 하중.",
    "perf:anchor": "바닥·구조체에 고정하는 앵커 사양.",
    "perf:fillRatio": "케이블 트레이 단면에서 케이블이 차지하는 비율. 기준 이하로 유지해야 합니다.",
    # ------------------------------------------------------------------ electrical
    "elec:voltage_V": "정격전압: 기기가 사용하도록 설계된 전압.",
    "elec:phase": "상/선식 (예: 3상 4선식). 전원 공급 방식입니다.",
    "elec:frequency_Hz": "전원 주파수.",
    "elec:inputPower_kW": "설계 조건에서 기기가 쓰는 전력.",
    "elec:motorPower_kW": "전동기의 정격 출력.",
    "elec:rating_kVA": "변압기·UPS 등이 공급할 수 있는 정격 용량.",
    "elec:ratedCurrent_A": "정격전류: 정상 운전 때 흐르는 전류.",
    "elec:breakingCapacity_kA": "차단기가 안전하게 끊을 수 있는 최대 고장 전류.",
    "elec:startMethod": "전동기 기동 방식 (직입, Y-Δ, 인버터 등).",
    "elec:ipRating": "보호등급 (IP): 먼지·물이 들어오는 것을 막는 정도.",
    "elec:feeder": "이 설비에 전원을 공급하는 분전반·회로.",
    "elec:fedBy": "이 설비에 전원을 공급하는 설비 프림. 버튼을 누르면 그 설비가 선택됩니다.",
    "elec:emergencyPower": "정전 때 비상발전기·UPS 전원을 받는지 여부.",
    # ------------------------------------------------------------------ facility management
    "fm:installDate": "설비를 설치한 날짜.",
    "fm:warranty_months": "시공사·제조사가 하자를 책임지는 기간.",
    "fm:serviceLife_years": "내용연수: 교체 계획의 기준이 되는 사용 가능 기간.",
    "fm:pmInterval": "예방 정비 (정기점검) 주기.",
    "fm:legalInspection": "법에 따라 받아야 하는 검사·점검과 주기.",
    # ------------------------------------------------------------------ standards
    "code:standards": "설계·시공에 적용한 기준과 법규.",
    "code:seismic": "내진설계 적용 여부와 기준·방법.",
    # ------------------------------------------------------------------ space
    "space:name": "실 (방) 이름.",
    "space:use": "실의 용도.",
    "space:area_m2": "실의 바닥 면적.",
    "space:volume_m3": "실의 체적 (바닥 면적 x 높이). 환기량 계산에 씁니다.",
    "space:clearHeight_mm": "바닥에서 천장 (또는 구조체 아래)까지의 높이.",
    "space:floorFinish": "바닥 마감 재료.",
    "space:designTemp": "실내 설계 온도 범위.",
    "space:designHumidity": "실내 설계 습도 범위.",
    "space:ventilation": "환기 방식과 환기량.",
    "space:fireCompartment": "방화구획: 불이 번지지 않게 나눈 구역과 그 내화 시간.",
    "space:fireSuppression": "이 실에 설치된 소화설비.",
    "space:floorLoad_kNm2": "바닥이 견디도록 설계된 단위면적당 하중.",
    "space:note": "이 실에 대한 참고 사항.",
    # ------------------------------------------------------------------ nozzles (ports)
    "port:system": "이 접속구 (노즐)에 연결되는 계통.",
    "port:loop": "이 접속구가 속한 배관 계통의 코드 (HW 온수, CHW 냉수, CW 냉각수 등).",
    "port:role": "이 접속구가 계통의 공급관 쪽인지 환수관 쪽인지 (흐름 방향이 아니라 관의 구분).",
    "port:direction": "이 접속구에서 유체가 들어오는지 (입구) 나가는지 (출구).",
    "port:nominalSize": "접속구의 호칭경 (연결할 배관 크기).",
    "port:connection": "접속구의 배관 연결 방식 (플랜지, 용접, 나사 등).",
    "port:temperature_C": "이 접속구를 지나는 유체의 설계 온도.",
    "port:flow_LPM": "이 접속구를 지나는 설계 유량 (분당 리터).",
    # ------------------------------------------------------------------ hydro (whole asset / pipe)
    "hydro:loops": "이 설비·배관이 연결된 배관 계통.",
    "hydro:waterVolume_L": "이 설비·배관 안에 차 있는 물의 양 (모든 계통 합계). 보급수·약품 주입량 계산에 씁니다.",
    # ------------------------------------------------------------------ routed pipes (core/hydro.py)
    "pipe:route": "배관 경로의 이름.",
    "pipe:nominalSize": "배관의 호칭경 (예: 100A).",
    "pipe:insideDiameter_mm": "Sch40 강관 기준 배관 안지름. 보유수량 계산에 씁니다.",
    "pipe:system": "양끝 노즐에서 읽은 이 배관의 계통.",
    "pipe:loop": "이 배관이 속한 계통의 코드 (HW, CHW, CW 등). 배관 색상도 이것으로 정해집니다.",
    "pipe:role": "이 배관이 공급관인지 환수관인지.",
    "pipe:loopCheck": "양끝 노즐의 계통·공급/환수 구분이 서로 같은지 확인한 결과. 다르면 잘못 이어진 배관입니다.",
    "pipe:from": "이 배관이 시작하는 노즐. 버튼을 누르면 그 노즐이 선택됩니다.",
    "pipe:to": "이 배관이 끝나는 노즐. 버튼을 누르면 그 노즐이 선택됩니다.",
}

# hydro:<LOOP>:<field> -> description with {loop} = loop name
LOOP_DOCS = {
    "supplyTemp_C": "{loop} 공급관 쪽의 설계 온도.",
    "returnTemp_C": "{loop} 환수관 쪽의 설계 온도.",
    "flow_LPM": "이 설비를 지나는 {loop}의 설계 유량 (분당 리터).",
    "pressureDrop_kPa": "{loop}가 이 설비를 지나며 잃는 압력. 펌프 양정 계산에 들어갑니다.",
    "waterVolume_L": "이 설비·배관 안에 차 있는 {loop}의 양.",
    "fluid": "{loop} 계통에 흐르는 유체.",
    "supplyPort": "{loop} 공급관이 연결되는 노즐. 버튼을 누르면 그 노즐이 선택됩니다.",
    "returnPort": "{loop} 환수관이 연결되는 노즐. 버튼을 누르면 그 노즐이 선택됩니다.",
    "makeupPort": "{loop} 보급관이 연결되는 노즐. 버튼을 누르면 그 노즐이 선택됩니다.",
}
_LOOP_PROP = re.compile(r"^hydro:([^:]+):([^:]+)$")


def describe(prop):
    """Description of a USD property: its own documentation metadata, else the table above, else ''."""
    doc = prop.GetDocumentation()
    if doc:
        return doc
    name = prop.GetName()
    if name in DOCS:
        return DOCS[name]
    m = _LOOP_PROP.match(name)
    if m and m.group(2) in LOOP_DOCS:
        return LOOP_DOCS[m.group(2)].format(loop=LOOP_NAMES.get(m.group(1), m.group(1)))
    return ""
