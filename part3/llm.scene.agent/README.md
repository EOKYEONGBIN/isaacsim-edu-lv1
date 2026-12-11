# LLM Scene Agent (Isaac Sim 6.2)

사내 LLM(gpt-oss-120b)이 Python 코드를 직접 작성해 실행 중인 Isaac Sim 6.2 안에서 실행하는 확장.
기능마다 도구를 따로 만들지 않고, 장면·물리·로봇·카메라·조명·시뮬레이션 등 Isaac Sim이 할 수 있는 모든 것을 코드로 다룬다.
(NVIDIA가 6.2에 넣은 `isaacsim.util.agent` + `python_server`와 같은 방식. 신뢰 환경 전제 — 코드 실행에 제한 없음)

## 폴더 구조
```
samsung_Electronics_1204/
├─ isaac-sim-ko.bat       ← 6.2 + 한글 글꼴 + 이 확장으로 실행
├─ llm-client/            ← API 키·인증서 (확장이 이 위치에서 직접 import, 복사하지 않음)
└─ exts/llm.scene.agent/
   ├─ config/extension.toml
   ├─ llm_scene_agent/
      ├─ extension.py     ← UI 창 (입력 → 실행 → 로그)
      ├─ agent.py         ← LLM ↔ 도구 호출 반복 루프 + 6.2 시스템 프롬프트(치트시트)
      ├─ scene_tools.py   ← 도구 정의(TOOL_DEFS)와 장면 요약
      ├─ simready.py      ← SimReady 에셋 인식·메타데이터·무게 집계 (pxr만 사용, Kit 없이 테스트 가능)
      ├─ pipes.py         ← 배관: Pipe Router 확장(findingroute.pipe_router)의 경로 탐색·배관 생성 호출, 노즐 자동 선택
      ├─ inspection.py    ← 점검 일정: 설치일·점검 주기 문구로 밀린/다가오는 점검일 계산, 점검 기록 (pxr만 사용)
      ├─ search.py        ← find_prims 본체: 태그·라벨 검색, 한국어/영어 동의어 사전(SYNONYMS)
      ├─ placement_rules.py ← 배치 규칙(RULES: 정면 축·벽 등짐·정면 공간)과 검사기 (pxr만 사용)
      ├─ spatial.py       ← run_python용 배치 도우미 (place_next_to, place_against_wall, check_rules …)
      ├─ viewport.py      ← viewport: 뷰포트 카메라 조작 (찾은 객체 화면에 맞추기·줌·회전·이동·시점·저장)
      ├─ py_runner.py     ← run_python: Kit 메인 스레드에서 코드 실행 (top-level await, 변수 유지)
      ├─ api_search.py    ← search_api / get_doc: 설치된 6.2 모듈과 NVIDIA 가이드(skills/)에서 API 조회
      ├─ facility.py      ← 설비(asset:tag)·방(space:name) 공통 모델, 경계 상자, 민감 속성 제외 (pxr만 사용)
      ├─ status.py        ← get_status: 방·분야·분류·계통별 현황 집계
      ├─ violations.py    ← check_violations: 배치 규칙·설치 이격·겹침·밀린 점검
      ├─ compare.py       ← compare_assets: 설비·방 나란히 비교 (차이·비율)
      ├─ kpi_targets.py   ← KPI 정의와 초안 목표값 (성능지표 표가 있으면 표 값으로 덮어씀)
      ├─ specs.py         ← get_spec: 시방서·성능지표 표 읽기, 이격·규칙·설계값 적용
      ├─ kpi.py           ← get_kpis: KPI 계산·달성 판정·스냅샷 기록
      └─ history.py       ← get_trend: 이력 파일의 추이·기간 비교·목표 이탈
   └─ data/
      ├─ spec_requirements.csv       ← 가상 시방서 (조항·대상·검사·값·근거)
      ├─ performance_indicators.csv  ← 가상 성능지표 (지표번호·코드·하한·상한·근거·담당자)
      ├─ facility_history.json   ← 운전 이력 (지난주 = 가상 데이터) + KPI 스냅샷
      └─ make_dummy_history.py   ← 가상 데이터 다시 만들기
```
`llm-client` 위치를 바꾸면 환경 변수 `LLM_CLIENT_DIR`, Isaac Sim 설치 위치 자동 탐지가 안 되면 `ISAACSIM_ROOT`로 지정.

## 실행
`isaac-sim-ko.bat` 더블클릭 (6.2 설치본 `C:\isaac-sim-standalone-6.2.0-windows-x86_64` 사용).

## 교육용 장면: `plant_room.usdz`
교육생은 배포된 단독 파일 `plant_room.usdz`(에셋·텍스처·MDL 포함, 1.7 GB)를 열어 실습한다. 에이전트는 USDZ를 만들거나 고치지 않는다.
- 열린 상태에서 이동·회전·생성, `place_against_wall`, `check_rules`, 검색·무게 집계 모두 원본 `.usd`와 같게 동작 (Isaac Sim 6.2에서 확인)
- **Ctrl+S는 저장되지 않는다**: USDZ에 저장하면 성공으로 표시되지만 파일은 그대로다 (경고 없음)
- 작업을 남기려면 **다른 이름으로 저장 → USDZ와 같은 폴더에 `.usd`** (예: `plant_room_edit.usd`). 이 파일은 에셋을 USDZ 안에서 불러오므로 두 파일을 함께 둔다.
  에이전트에 "저장해줘"라고 하면 이 방식으로 저장하도록 프롬프트에 넣어 두었다.

## 도구 목록
| 도구 | 역할 |
|---|---|
| run_python | Isaac Sim 안에서 Python 실행. stdout, 마지막 식의 값, 오류 traceback 반환 |
| search_api | 6.2 API(실제 시그니처)와 NVIDIA 6.2 가이드를 키워드로 검색 |
| get_doc | 함수·클래스의 정확한 시그니처와 docstring |
| get_scene_summary | 스테이지 전체(/World, /Lab …) 빠른 요약 |
| get_prim_info | 프림 하나의 속성·스키마·자식 |
| find_prims | 이름·에셋 파일·머티리얼·시맨틱 라벨·SimReady 태그로 장면 전체에서 객체 찾기·개수 세기 (한국어·동의어 자동 확장) |
| get_simready_assets | SimReady 에셋을 종류별로 묶어 개수·단위 무게·소계·합계(계산식 포함)와 메타데이터 요약 반환 |
| find_nozzles | 배관 연결점(노즐) 목록: 설비, 계통(냉수 공급 …), loop·role, 입구/출구, 관경, 연결 여부 |
| route_pipes | **배관 생성·연결은 항상 이것**: Pipe Router 확장으로 장애물·다른 배관을 피하는 직교 경로를 찾아 플랜지 직관+엘보 배관 생성. 노즐·설비·좌표로 끝점 지정, 추천 경로(`["all"]`) 동시 배치 |
| get_inspection_schedule | 설비 점검 일정: 밀린 점검(경과 일수·놓친 횟수), 기간 안 예정 점검, 보증·내용연수 만료, 주기 미기재 법정검사 |
| record_inspection | 점검 완료 기록(`fm:inspectionLog`): 밀린 목록에서 빠지고 다음 점검일이 갱신됨 |
| read_console | Isaac Sim 콘솔(carb 로그) 경고·오류를 묶어서(반복 횟수) 해결 힌트와 함께 반환 |
| viewport | 활성 뷰포트 카메라 조작: 객체 찾아 화면에 맞추기(focus)·줌·궤도 회전·이동·시점(top/±x/±y/iso)·바라보기·뷰 저장/복원. Ctrl+Z로 되돌림 |
| get_status | 설비 현황: 방·분야·분류·계통별 대수, 무게·IT 부하·냉각 용량·전력 합계, 밀린 점검 수, 방별 바닥 하중 사용률 |
| check_violations | 위반사항: 배치 규칙, 제조사 설치 이격, 설비 겹침, 밀린 점검을 심각도 순으로 |
| compare_assets | 설비·방 비교: 항목별 값과 차이·비율 |
| get_kpis | KPI 계산과 목표 달성 판정 (목표 초안 `kpi_targets.py`), `record=true`로 스냅샷 기록 |
| get_spec | 가상 시방서·성능지표 표 조회 (기준값, 근거 조항, 담당자) |
| get_trend | 이력 파일 추이: 일·시간·주별 평균·최소·최대, 변화량, 최고점, 목표 이탈, 기간 비교 (지난주 데이터는 가상) |

### 객체 검색: 태그·동의어 (`search.py`)
"덕트 찾아줘"처럼 사용자 단어가 프림 이름에 그대로 없어도 찾도록 `find_prims`의 검색 범위를 넓혔다.
- 검색 대상: 프림 이름, 참조 에셋 파일명, 머티리얼, **시맨틱 라벨**(`semantics:labels:*`, 옛 `semantic:*:params:semanticData`),
  **SimReady 태그**(asset_name, category, `aif:core:assetClass`·`modelNumber`·`manufacturer`, wikidata qcode/class)
- 동의어 확장: `SYNONYMS`의 한 그룹에 속한 단어가 오면 그룹 전체로 검색 (덕트 → duct, air_duct, hvac, vent, ventilation …).
  한국어는 조사가 붙어도 인식("덕트를"). 현장 용어는 `SYNONYMS`에 한 줄 추가하면 됨
- 4글자 이하 영어 단어는 단어 단위로만 일치 (`ups`가 `groups`에, `vent`가 `inventory`에 걸리지 않음)
- 이름이 그 물건을 **언급만** 하는 프림은 세지 않고 `skipped_name_mentions`로 따로 알림:
  방(`ChillerRoom`, 머티리얼 `Floor_ServerRoom` — 용어 바로 뒤에 room), 구조물(`Partition_Chiller_Server` — 벽·바닥·칸막이 검색 때는 셈),
  관통부(`Frame_DuctPen_A` — pen/sleeve/opening)
- 일반어와 구체어는 다른 그룹: "패널"·"랙"은 모든 패널·랙, "분전반"·"서버랙"은 그 설비만 (`cabinet`, `panel`, `rack` 단독으로는 안 늘림)
- 개수 세기: SimReady 에셋은 부품이 몇 개든 1개. SimReady 에셋을 담은 폴더(예: `HVAC_Duct_SimReady`)는 `groups`로 따로 보여주고 개수에 넣지 않음
- `Findingroute/plant_room.usdz`(프림 13,664개)에서 약 0.4초: "덕트" → 덕트 세그먼트 20개(관통부 프레임 8개는 skipped), "서버"·"서버랙" → 랙 37대,
  "분전반" → RPP 1대, "칠러" → 칠러 1대, "보일러" → 1대, "항온항습기" → CRAH 2대 + AirHandler, "무정전" → UPS 2대, "소화전" → FireCabinet 2개,
  "벽" → 외벽 4 + 칸막이 4

### SimReady 에셋·무게 집계 (`simready.py`)
"서버실 장비 총 무게는?" 같은 질문에 LLM이 직접 숫자를 찾아 더하지 않고, 도구가 계산한 값을 계산식과 함께 전달한다.
- 에셋 인식: 참조한 USD 레이어에 `SimReady_Metadata`가 있거나, 경로에 `simready`가 있거나, `aif:core:*` 속성이 있는 프림
  (그 아래 부품은 따로 세지 않음)
- 무게 우선순위: ① `SimReady_Metadata.mass` ② `aif:core:weight` ③ 하위 강체의 `physics:mass` 합(가장 위의 질량만, 이중 집계 없음).
  어디에도 없으면 `missing_weight`에 넣고 추정하지 않음
- 장면의 물리 질량이 카탈로그 무게와 다르면 `physics_mass_kg`로 따로 표시
- `root`(구역), `asset`(종류·이름, 예: "UPS"), `detail=true`(전체 사양) 인자 지원
- 가격·고객 관련 키(`SENSITIVE_WORDS`)는 LLM에 보내지 않음
- `Findingroute/plant_room.usd`에서 확인: 전체 13종 78개 `61,121.358 kg`, 서버실(`/World/ServerRoom`)은 11종 65개
  `649 + 339.48 + 1,660 + 2,286 + 16,500 + 757.81 + 567 + 4,316 + 650 + 1,569 + 400 = 29,694.29 kg`, 무게 없는 에셋 없음

### 배관: Pipe Router 확장 사용 (`pipes.py`)
"칠러에서 CDU2로 배관 연결해줘", "추천 경로 배관 깔아줘"는 LLM이 원기둥을 쌓지 않고 `route_pipes` 도구로 **Pipe Router 확장**
(`Findingroute/exts/findingroute.pipe_router`, 창의 [동시 배치]와 같은 계산)을 부른다.
- 확장의 `core`를 직접 호출: `prepare_many`(장애물 상자, 메인 스레드) → `solve_cached`(Hanan 격자 + 협상, **작업 스레드**라 Isaac Sim이 멈추지 않음)
  → `build_pipe` + `hydro.tag_pipes`(계통·관경·보유수량·양끝 노즐) → `routecache.write`(확장 창과 경로 공유·재사용)
- 확장이 켜져 있지 않으면 `PIPE_ROUTER_DIR`(기본 `C:/Users/DT/Desktop/LHS/education/Findingroute/exts/findingroute.pipe_router`)에서 `core`를 불러온다
- 끝점: 노즐 경로, 설비 경로·이름·태그(같은 loop·role 노즐 쌍 중 출구→입구를 고름, 여러 쌍이면 `choices`로 되물음), 또는 `"x, y, z"`(m)
- 관경: 지정 없으면 두 노즐 중 작은 관경. 같은 경로 이름으로 다시 부르면 기존 배관을 지우고 다시 만든다(그 배관이 쓰던 노즐은 "연결됨"으로 치지 않음)
- 설정은 확장 창 기본값(격자 0.2 m, 이격 0.1 m, 꺾임 벌점 5, 수직 가중치 1), 결과는 `/World/RoutedPipes/Pipe_NN`. Ctrl+Z로 되돌릴 수 없음
- **노즐 하나 = 배관 하나**: 같은 노즐에 경로 2개 이상, 또는 이미 배관이 붙은 노즐로 가는 요청은 계산 전에 `choices`로 거절(분기·헤더 없음).
  예전엔 "칠러 → CRAH 1·2호기 공급·환수" 4개 요청에서 라우터가 몇 분 넘게 멈췄다
- 이미 쓰는 노즐이면 `occupied_by`에 그 배관(경로·반대쪽 설비)을 알려 주고, LLM은 "기존 배관을 지우고 새로 연결할까요?"라고 묻는다.
  사용자가 동의하면 `replace_occupying=true`로 그 배관을 지우고 연결한다(`removed_blocking_pipes`로 보고). 같은 요청 안의 중복은 이 옵션으로도 허용 안 함
- 없는 노즐 경로를 주면 오류에 비슷한 실제 노즐 후보(같은 설비 아래, 설비·노즐 이름이 비슷한 것)를 함께 돌려준다
- 경로 계산 제한 시간 60초(`PIPE_ROUTE_TIMEOUT_S`): 넘으면 `timed_out=true`로 아무것도 만들지 않고 돌려주며, 계산 스레드는 다음 라운드에서 멈춘다
- 실행 전 검사기가 run_python에서 배관을 원기둥으로 만드는 코드(`pipe`/`배관` + `Cylinder`)를 막고 `route_pipes`로 안내한다
- `Findingroute/plant_room.usd`에서 확인 (Kit 없이 pxr + 확장 core): 칠러 → CDU_2 = 냉수 공급 노즐끼리 150A, 38.39 m, 엘보 11개, 계통 일치, 2~3초.
  같은 요청 재실행은 저장 경로 재사용 0.6초, 추천 경로 11개 동시 배치 11/11 성공 3.2초, "Headers → CRAH"는 후보 6쌍으로 되물음

### 점검 일정 (`inspection.py`)
"밀린 점검 있어?", "이번 달 점검할 설비는?", "UPS 다음 점검일은?" 같은 질문에 LLM이 날짜를 직접 더하지 않고 도구가 계산한 값을 전달한다.
- 읽는 속성: `fm:installDate`, `fm:pmInterval`(예: "월간 필터 차압 점검, 분기 필터 교체, 반기 코일 세척"), `fm:legalInspection`,
  `fm:warranty_months`, `fm:serviceLife_years`, `fm:inspectionLog`(record_inspection이 씀)
- 주기 단어: 일상(일정에 넣지 않고 따로 표시), 주간, 월간/매월, 분기, 반기, 연 1회/매년, "N년", "N개월".
  문구에서 **가장 앞에 나온** 주기를 쓴다("월간 분기 부하 감시"의 분기는 분기회로). "연 1회 튜브 세관 + 정밀점검"처럼 주기가 없는 뒷부분은 앞 주기를 따른다
- 다음 점검일 = (그 항목의 마지막 기록일, 없으면 설치일) + 주기. 지난 날짜면 밀린 점검으로 보고 놓친 횟수를 함께 표시
- 법정검사 문구에 주기가 없으면(예: "전기안전관리법 정기점검") 추측하지 않고 `legal_cycle_unknown`으로 따로 알린다
- 점검 기록은 장면 속성이라 USDZ에서는 다른 이름(.usd)으로 저장해야 남는다
- `Findingroute/plant_room.usd`, 기준일 2026-12-02에서 확인: 설비 99개, 주기 문구 35종 모두 해석, 밀린 점검 16건(가장 오래된 것: 저압 주배전반 월간 육안·열화상 점검, 104일 경과),
  31일 안 예정 3건, 주기 미기재 법정검사 4종. 0.01초

### 뷰포트 조작 (`viewport.py`)
"소화기 보여줘", "더 가까이", "위에서 보여줘", "아까 화면으로" 같은 요청을 카메라 계산 없이 도구 하나로 처리한다.
LLM은 `find_prims`로 경로를 찾은 뒤 `viewport(action="focus", paths=[...])`를 부른다.

| action | 하는 일 | 주요 인자 |
|---|---|---|
| focus | 객체(여러 개면 전체)를 화면에 맞추고 선택. 빈 paths = 현재 선택, `["/"]` = 장면 전체 | paths, view, factor, select |
| zoom | 회전 중심(target) 쪽으로 가까이/멀리. 직교 카메라는 aperture 조절 | factor (2 = 2배 가까이) |
| orbit | target 주위 회전 (위에서 볼 때 + = 반시계) | yaw_deg, pitch_deg (±89° 제한) |
| pan | 카메라와 target을 함께 평행 이동 (화면 기준) | right_m, up_m, forward_m |
| view | 현재 target을 정해진 방향에서 보기 | view: top, bottom, ±x, ±y, ±z, iso |
| look_at | 카메라 위치는 두고 객체/점을 바라보기 | paths 또는 target |
| set / get | 카메라 위치·target 직접 지정 / 현재 상태·선택·저장된 뷰 | eye, target (m) |
| save / restore | 현재 뷰를 이름으로 저장 / 복원 | name |

- 모든 이동은 Kit 명령(`FramePrimsCommand`, `TransformPrimCommand`, `ChangePropertyCommand`)으로 실행되어 **Ctrl+Z 한 번**으로 되돌린다
  (`ViewportManager.set_camera_view`는 undo 기록이 남지 않아 쓰지 않음)
- `omni:kit:centerOfInterest`를 함께 갱신해 이후 마우스 회전도 그 객체를 중심으로 돈다
- 결과에 `camera_state`(eye_m, target_m, distance_m, looking_toward)와 focus의 `in_view`(화면에 들어온 개수)가 들어 있어 LLM이 실제 값으로 보고
- **화면 맞춤 (focus)**: Kit `FramePrimsCommand` 기본(legacy) 방식은 상자를 카메라 방향으로 다시 감싸 부풀린 대각선 × 0.45를
  반지름으로 좁은 쪽 화각에 맞춰, 객체가 화면의 절반 남짓만 차지하고 상자 중심(실루엣 중심이 아님)이 가운데 온다.
  그래서 원근 카메라는 직접 맞춘다(`_fit_view`): 보이는 형상 부품마다의 회전 상자 꼭짓점(부품 3000개 초과 시 경로별 상자)을
  현재 시선 방향(또는 `view=`)으로 투영해, 제한 방향(가로 또는 세로)의 **90%**(`FILL`)를 채우는 거리를 구하고
  화면 위 좌우·상하 여백이 같아지도록 옆으로 옮긴다. 화각은 카메라 초점거리·조리개, 뷰포트 해상도 비율, `/app/hydra/aperture/conform`을 따른다.
  직교 카메라는 Kit 방식 그대로
- **가림 검사 (focus)**: 화면 맞춤은 형상만 보므로 벽·다른 설비가 앞을 막아도 그대로 둔다.
  맞춘 뒤 RTX 레이캐스트(`omni.kit.raycast.query`, 뷰포트에 그려지는 형상 그대로)로 카메라→객체 시선을 검사한다
  - 표본점: 객체 1개면 박스 중심 + 모서리 쪽 8점(모서리 절반 위치), 여러 개면 객체별 중심(최대 24개)
  - 가려지면 객체 주위 방향 72개(방위 30° 간격 × 고도 10~85°)마다 같은 방식으로 화면을 맞춘 뒤 바깥으로 쏴 막힘 없는 거리를 재고, 그 안쪽에서 표본점이 가장 많이 보이는 시점으로 옮긴다
    (같으면 덜 돌고 덜 다가가는 쪽). 닫힌 방처럼 돌아서도 안 되면 가리는 물체 안쪽으로 다가간다
  - `view=`를 준 경우는 그 방향을 지키고 거리만 줄인다
  - 결과 `line_of_sight`: visible_points("4/9"), blocked_by(가린 객체), result, 옮겼으면 visible_points_after·turned_deg·distance_m
  - 레이캐스트는 몇 프레임 걸리므로 LLM 도구는 비동기 `viewport_tool`. 화면 맞춤과 가림 보정이 **Ctrl+Z 한 번**에 함께 되돌아간다.
    `run_python` 안의 `viewport()`는 동기 그대로(가림 검사 없음)
- 장면 카메라(`/OmniverseKit_*`가 아닌 카메라)로 보고 있으면 그 카메라 프림이 움직인다는 `note`를 붙인다

### 현황·위반·비교·KPI·추이 도구
6개 업무 기능과 도구의 대응. 숫자와 판정은 모두 도구가 계산하고, LLM은 결과를 옮겨 말한다.

| 기능 | 도구 | 비고 |
|---|---|---|
| 배치·구성·간격 | run_python 도우미(`place_against_wall`, `place_next_to`, `arrange_in_row`, `gap_between`) → `check_violations` | 배치 뒤 같은 방에서 규칙·이격·겹침 검사 |
| 위반사항 체크 | `check_violations` | placement / clearance / overlap / inspection |
| 조회·검색·현황 | `find_prims`, `get_simready_assets`, `get_status` | 방·분야·분류·계통별 집계 |
| 유지보수 관리 | `get_inspection_schedule`, `record_inspection` | 기존 도구 |
| 비교·추이 분석 | `compare_assets`, `get_trend` | 설비·방 비교, 기간별 평균·최고·변화·목표 이탈 |
| 목표·KPI 관리 | `get_kpis` | 목표는 `kpi_targets.py` (초안) |

- **위반 검사** (`violations.py`): 장면에 이미 있는 제조사 설치 이격(`aif:core:front/rear/sideInstallationClearance`, `frontClearance`, mm)을
  경계 상자 거리로 잰다. 랙은 깊이 방향 앞뒤를 어느 쪽이든 만족하면 통과, 측면은 같은 분류(한 열로 붙은 랙)와 컨테인먼트를 장애물로 보지 않는다.
  배전반처럼 정면 정보가 없는 설비는 네 면 중 가장 넓은 면을 정면으로 본다. 벽·바닥·덕트·트레이 같은 구조물은 겹침 검사에서 뺀다
- **KPI** (`kpi.py`, `kpi_targets.py`): 배치 규칙 준수율, 설치 이격 준수율, 점검 준수율, 바닥 하중 사용률, 냉각 용량 대비 IT 부하,
  공랭 부하 대비 CRAH 현열 용량, 버스덕트 부하율(역률 0.95 가정), 노즐 연결률, 보증 만료 임박 + 이력 파일의 운전 지표(PUE, 서버실 온도·습도, 냉수·TCS 온도, 냉동기 부하율, 알람).
  가격·비용 KPI는 넣지 않는다. `record=true`면 오늘 값을 이력 파일의 `kpi_snapshots`에 쌓아 `get_trend`로 추이를 본다
- **가상 데이터**: `data/facility_history.json`의 2026-11-23 ~ 11-29 1시간 간격 운전값은 **가상(dummy)** 이다. 장면 설계값(IT 1,745 kW, 냉동기 1,582 kW 등)에 맞춰 만들었고,
  분석 연습용 사건 2개(11-26 13~17시 CRAH-02 필터 차압 상승 → 서버실 27.88 °C, 11-28 02~04시 냉동기 재기동 → 냉수 8.27 °C)가 들어 있다.
  도구 결과에 `dummy: true`가 붙고 LLM은 "가상 데이터 기준"이라고 밝힌다. 실측 데이터가 생기면 같은 형식(`samples`의 `t`, `source`, 지표값)으로 넣으면 된다
- `Findingroute/plant_room.usd`, 기준일 2026-12-03에서 확인 (Kit 없이 pxr):
  현황 설비 106대 0.06초, 위반 18건(UPS-01·UPS-02 경계 상자 10 cm 겹침 1건 + 밀린 점검 17건, 설치 이격 28대 모두 통과) 0.8초,
  KPI 9개 중 달성 5개 1.2초. 미달: 점검 준수율 87.9 %(140항목 중 17건 밀림), 공랭 부하 대비 CRAH 현열 129.4 %(453.1 / 350 kW),
  버스덕트 부하율 최고 269.9 %(BW-C2: GB300 5대 675 kW / 250.1 kW), 노즐 연결률 0 %(배관 전)

### 시방서·성능지표 표 (`data/*.csv`, `specs.py`)
교육용 **가상 문서** 2개를 표(CSV, UTF-8)로 두고 도구가 직접 읽는다. 엑셀로 고쳐 저장하면 다음 도구 호출부터 바로 반영된다 (재시작 불필요).
- `spec_requirements.csv` (시방서 25행): `검사` 열이 동작을 정한다
  - `전면이격`·`후면이격`·`측면이격`·`정비공간` (mm) → `check_violations`. 대상(`asset:category` 단어)이 맞는 설비에 대해
    장면의 제조사 이격과 **큰 값**을 쓰고 결과의 `basis`에 조항을 적는다. `정비공간` = 네 면 중 한 면 이상 비어야 함
  - `규칙:fire_hose_cabinet.front_clearance` 등 → `placement_rules.RULES` 값을 덮어씀 (`place_against_wall`도 같은 값 사용)
  - `설계값:power_factor` → 버스덕트 부하율 계산의 역률, `참고` → 자동 검사 없이 `get_spec`으로 조회만
- `performance_indicators.csv` (지표 16개): `코드`가 KPI·운전 지표 id, `하한`·`상한`이 목표, `판정 통계`(값/평균/범위).
  `get_kpis` 결과에 지표번호·근거·담당 부서·담당자가 붙고, 표에 없는 KPI만 `kpi_targets.py` 초안(`(초안)` 표시)을 쓴다
- `plant_room.usd`에서 확인: 이격 검사 대상 28 → 50대(시방서로 항온항습기·CDU·배전반·UPS·냉동기 등 추가), 위반 0건
  (실측 여유가 기준보다 큼, 예: UPS-01 한쪽 8.6 m). 지표 16개 모두 적용, UPS 정비공간을 20,000 mm로 바꾸면 즉시
  "정비 공간 부족 … 시방서 3.3.4"로 검출됨

### 콘솔 로그 활용 (`console_log.py`)
Isaac Sim은 많은 실패(잘못된 에셋 경로·프림 경로, PhysX 설정 문제, 재생 전 텐서 호출)를 예외가 아닌 **콘솔 로그로만** 알린다.
- 확장 시작부터 Kit 로그 파일(`/log/file`)에 새로 쌓인 줄을 필요할 때 읽어 링 버퍼(3000개)에 저장.
  `carb.logging.add_logger`(파이썬 콜백)는 쓰지 않는다: 다른 스레드의 로그가 GIL을 기다리며 carb 로그 잠금을 쥐고 있어
  Isaac Sim이 멈출 수 있다(NVIDIA `python_server`도 같은 이유로 기본 꺼둠)
- `run_python` 결과에 **실행 중 찍힌 경고·오류(`console`)와 해결 힌트(`console_hints`)** 자동 첨부.
  예외 없이 끝났는데 오류 로그가 있으면 `warning`을 붙여 "성공"으로 보고하지 않게 함
- 새 질문 때 지난 답 이후(시뮬레이션·사용자 직접 조작) 쌓인 오류 개수를 LLM에게 한 줄로 알림
- 노이즈 패턴(`NOISE`)과 오류→해결 힌트(`HINTS`)는 `console_log.py` 상단에서 추가·수정

### 실행 전 코드 검사 (`code_lint.py`)
`run_python` 코드를 **실행 전에** 6.2 Core Experimental API 기준으로 검사. 확실한 오류면 실행하지 않고(`not_executed`) 6.2 대체법을 돌려준다.
- 옛 모듈: `omni.isaac.*`, `isaacsim.core.api`(World), `isaacsim.core.prims`(Single*), `isaacsim.core.utils.*`
- 옛 메서드: `set_world_pose` → `set_world_poses`, `set_joint_positions` → `set_dof_positions`, `apply_action` 등
- 6.2 함정: `xform_utils.set_world_pose`(USD에서 NotImplementedError), `set_local_poses(positions=)`(→ `translations`)
- **키워드 인자**: 네임스페이스에 import된 실제 6.2 클래스·함수의 시그니처(inspect)로 검사 (`Cube(size=)` → `sizes`)
- 경고만(실행은 함): `euler_angles_to_quaternion`에 도 단위 값인데 `degrees=True` 없음, 에셋 URL에 `os.path.join`
- 모듈·클래스에 **없는 이름**(`Vt.Vec3f`, `xform_utils.set_prim_world_position`)은 실제 멤버 중 비슷한 이름을 제안
- 없는 모듈 import: `import prim_utils`, `from placement_helpers import *` 등 (네임스페이스에 이미 있음)
- 코드에 `# nolint`가 있으면 막지 않음

### 실행 오류 힌트
- `attr_hint`: `AttributeError`가 나면 그 객체의 **실제 메서드 목록**에서 가까운 이름을 찾아 알려줌 (pxr 메서드 짐작 방지)
- `fix_hints`: 자주 나는 오류(warp 배열 인덱싱, pxr 생성 방식, 속성 타입 불일치 등) → 6.2 해결법 (`code_lint.ERROR_HINTS`)

### 변경 요약 (`scene_diff.py`)
`run_python` 결과의 `scene_changes`에 실제로 추가·삭제·변경된 프림과 월드 중심·크기(m)를 붙인다 (`Usd.Notice.ObjectsChanged`).
LLM이 확인용 코드를 따로 돌리지 않아도 되고, "만들었다"는데 목록에 없으면 실패가 바로 드러난다.

### 공간 도우미 (`spatial.py`, run_python에서 바로 사용)
| 함수 | 역할 |
|---|---|
| `place_next_to(obj, ref, side="+x", gap=0.3)` | 경계 상자 면 사이 간격 기준 배치 (월드 축 `+x -x +y -y +z -z`, 위에 올리기 `above`) |
| `arrange_in_row(paths, axis="+y", gap=0.1)` | 일렬 배치 |
| `gap_between(a, b)` / `find_overlaps(paths, min_gap)` | 간격·겹침 측정, 규칙 위반 찾기 |
| `bbox(path)` / `drop_to_floor(path)` | 경계 상자(m), 발밑 바닥면에 내려놓기 (서버실 이중바닥 0.9 m 자동 인식) |
| `place_against_wall(obj, wall=None, gap=0, room=None, near=None)` | 정면이 벽 반대쪽을 보도록 돌리고 뒷면을 벽에 붙이고 바닥면에 올림 (벽 생략 = 가장 가까운 벽). `room="/World/ServerRoom"`이면 그 방 벽에서 정면 공간이 빈 자리를 직접 고름 (`near=[x, y]` 선호 위치, `wall=` 벽 지정) |
| `room_walls(room)` | 방을 둘러싼 벽 목록: 경로, 법선 축, 방 쪽 방향, 벽면 위치(m), 방 안 구간 |
| `check_rules(paths=None)` | 배치 규칙 검사: 위반 목록과 측정값 |
| `set_front_axis(path, "-y")` | 규칙 없는 객체의 정면 축을 프림 속성으로 기록 |
모두 m 단위(스테이지 단위 자동 변환), 자식 포함 월드 AABB(`bounds_utils.compute_aabb`), 이동은 `XformPrim.set_world_poses`.

### 배치 규칙 (`placement_rules.py`)
규칙은 LLM 프롬프트가 아니라 `placement_rules.RULES`에 적는다. 프롬프트에는 "배치는 `place_against_wall`, 확인은 `check_rules`"만 있고,
두 함수가 이 값을 읽어 장면을 실제로 재고 위반을 돌려준다.

| 항목 | 뜻 | 소화전 값 |
|---|---|---|
| match | 이 규칙을 적용할 프림 이름·에셋 파일의 단어 | 소화전, hydrant, firecabinet … |
| front_axis | 정면이 향하는 **에셋 로컬 축** | `-y` |
| back_to | `"wall"` = 뒷면이 벽을 향해야 함 | wall |
| max_wall_gap | 뒷면과 벽 사이 최대 간격 (m) | 0.10 |
| min_wall_gap | 벽 속으로 묻혀도 되는 최대 깊이 (m, 음수 = 반매립) | -0.05 |
| front_clearance | 정면 앞에 비워 둘 깊이 (m) | 1.0 |
| angle_tol_deg | 정면과 벽 법선의 허용 각도 | 5 |
| on_floor | 밑면이 그 자리 바닥면 위에 있어야 함 (이중바닥 포함, 허용 3 cm) | True |

- **정면 축 확인법**: 에셋을 열어 문·유리·패널 메시가 경계 상자의 어느 끝에 있는지 본다.
  `FireCabinet_A01_01.usd`는 문(`door`)이 로컬 y −20 ~ −17.5 cm, 몸체가 −20 ~ +20 cm라서 **−Y가 정면**이다.
- 프림이나 에셋에 `layout:frontAxis` 속성(token, 예: `"-y"`)이 있으면 규칙보다 우선한다. 같은 종류인데 모델링 축이 다른 에셋에 쓴다.
- 벽 = 이름이 `WALL_MATCH`(wall, partition, 벽, 칸막이)에 맞고 높이 1 m 이상인 프림. 월드 축 정렬 경계 상자를 쓰므로 벽은 월드 축과 나란해야 한다.
- 바닥 = 이름(자신 또는 상위 프림)이 floor·바닥·slab에 맞는 프림 아래의 얇고(두께 0.4 m 이하) 넓은(가로·세로 0.3 m 이상) 면.
  물체 발밑에서 "밑면 + 1.2 m" 이하인 가장 높은 면을 그 자리 바닥으로 본다. 서버실은 `RaisedFloor/Part_xx` 상판 **0.9 m**가 바닥이다
  (지지대 `Pedestal_xx`는 두꺼워서 제외). 그래서 z=0에 묻힌 물체도 0.9 m 상판을 찾고, 3 m 위 메자닌 바닥은 지상 물체의 바닥으로 잡지 않는다.
- `place_against_wall`은 `on_floor` 규칙이면 밑면을 그 자리 바닥면에 올린다. `drop_to_floor(path)`도 기본값이 0이 아니라 발밑 바닥면이다.
- 검사 항목: `facing_wall`(벽을 보고 섬), `no_wall_behind`, `too_far_from_wall`, `in_wall`(min_wall_gap보다 깊이 묻힘), `not_square_to_wall`, `front_blocked`(정면 영역에 물체, 경로 포함), `front_not_horizontal`,
  `below_floor`(이중바닥 밑에 묻힘), `floating`(바닥에서 뜸), `no_floor`
- `Findingroute/plant_room.usd`에서 확인: 소화전 2개 모두 통과 (보일러실: 칸막이에 4 cm 묻힘, 칠러실: 동쪽 벽과 1 cm). 0.3초
- **방 단위 배치** (`place_against_wall(obj, room=...)`, `placement_rules.find_wall_spot`): 방 범위 = 경로에 방 이름이 들어간 바닥면의 합(`Floor_ServerRoom`, `ServerRoom/RaisedFloor/...`), 없으면 방 프림 경계 상자.
  방 가장자리에서 0.6 m 안에 있는 벽을 그 방의 벽으로 보고, 벽을 따라 0.2 m 간격 후보 중 "물체 + 정면 공간"이 다른 물체·옆 벽과 겹치지 않는 가장 가까운 자리를 고른다.
  다른 방에서 복사해 온 물체도 바로 된다. `Findingroute/plant_room.usd`에서 서버실 0.96초(이중바닥 0.9 m, 샤프트실 칸막이), 칠러실·샤프트실 0.6~0.8초
  (2026-12-02 이전에는 이 도우미가 없어 LLM이 벽 찾기·손 배치를 반복하다 도구 호출 20회 한도에 걸렸다: 약 8분 30초)
- 새 규칙은 `RULES`에 항목 하나를 추가하면 된다 (예: 분전반 정면 1.2 m 확보, 벽 등짐)

- gpt-oss-120b는 6.2 API(`isaacsim.core.experimental.*`)를 학습하지 않았으므로, 시스템 프롬프트(`agent.py`)에
  6.2 규칙·치트시트를 넣고 모르면 search_api/get_doc으로 확인하게 한다.
- `run_python` 실행 네임스페이스는 대화 동안 유지되고, UI의 "초기화"로 비운다.
- 단위: 사용자는 m·도로 말하고, 코드는 스테이지 metersPerUnit을 읽어 변환한다.
