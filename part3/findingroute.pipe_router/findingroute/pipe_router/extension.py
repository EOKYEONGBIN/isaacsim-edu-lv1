"""Omniverse Kit extension: pipe router window.

Workflow
  1. [마커 생성] creates Start / End spheres under /World/PipeRouting (always this one pair:
     pressing it again deletes them and makes them anew at the default nozzles).
  2. Move the markers to the nozzle positions with the viewport gizmo.
  3. [경로 찾기] routes a pipe and adds it under /World/RoutedPipes/Pipe_NN.
     Already-routed pipes are obstacles for the next route.
  4. Every step is written as a timeline animation under
     /World/RouteDebug. Press ▶ or a step button to watch it.

Several pipes at once
  [추천 경로 불러오기] adds one marker pair per route listed in the scene
  (customLayerData["routing:suggestedRoutes"], ports from customData["routing:port"]) and places
  the pipes. Routes stored by an earlier solve (CACHE_ROOT, core/routecache.py) are reused while
  their nozzles, pipe size and settings are unchanged and nothing new is in their way; only the
  other pipes are routed together with negotiated congestion (no order effects), around the
  reused ones, and stored for the next load. The solver runs in a worker thread so the UI stays
  responsive; the earlier pipes of the same routes are replaced.

Nozzle direction
  A marker made from a nozzle keeps the nozzle's outward axis (attribute routing:dir) and the gap
  to the nozzle face (routing:lead), see core/ports.py. The pipe then leaves / enters that marker
  along the nozzle axis and is extended onto the nozzle face. Such a marker shows an arrow along
  the axis (out of the equipment); routing:dir is in the marker's local frame, so rotating the
  marker turns the arrow and the route direction together (core/markers.py). Delete routing:dir
  on a marker to let the pipe arrive from any side again (hand-made markers have none).

Moved equipment
  Nozzle ports are stored in each nozzle's own frame (core/ports.py) and read through its current
  transform, so after equipment is moved or turned, [마커 생성] / [추천 경로 불러오기] put the
  markers and routes at the new nozzle places. Scenes that still hold world-frame ports are
  converted when they are opened (and when this extension starts); save the scene to keep that.
  Markers and pipes already placed do not move by themselves: load / route them again.

Under-floor equipment
  Equipment with customData "routing:underfloor" = a raised-floor prim path (e.g. the CRAH units)
  is only reached from under that floor: a route with an end on one of its nozzles may not enter
  the space above the floor slab (core/zones.py). Markers are matched to the nozzles by position.
"""
import asyncio
import re
import time

import omni.ext
import omni.kit.app
import omni.timeline
import omni.ui as ui
import omni.usd
from pxr import Gf, Sdf, Usd, UsdGeom, Vt

from .asset_info import AssetInfoWindow
from .core import PipeSpec, RouteError, build_pipe
from .core import routecache
from .core.builder import PIPE_SIZES_A, pipe_size_radius, remove_prototypes, route_limits
from .core.markers import define_marker
from .core.ports import extend_to_faces, localize_ports, port_info, snap_axis
from .core.scene import prepare_many, prepare_one, route_boxes, solve_cached
from .core.zones import keepout_for, underfloor_ports

DEFAULT_SIZE_A = 100
from .core import debugviz, hydro

MARKER_ROOT = "/World/PipeRouting"
CACHE_ROOT = f"{MARKER_ROOT}/RouteCache"  # stored routes (no geometry), see core/routecache.py
OUTPUT_ROOT = "/World/RoutedPipes"
DEBUG_ROOT = "/World/RouteDebug"
WINDOW_TITLE = "Pipe Router"
# UI text / row sizes (Kit default font is 14)
FONT = 26  # base font for every widget in the window
FONT_HEAD = 30  # section titles
ROW_H = 40  # settings rows, parts-table rows
BTN_H = 54  # main action buttons
STEP_BTN_H = 48  # step-view buttons
LABEL_W = 220  # settings label column
METHODS = (("hanan", "Hanan (느림, 정확)"), ("voxel", "Uniform (빠름, 근사)"))
SIZE_ATTR = "routing:sizeA"
PORT_MATCH_M = 0.01  # a marker within this distance [m] of a nozzle port counts as on that nozzle
DIR_ATTR = "routing:dir"  # on a marker: outward axis of its nozzle (the pipe leaves/enters along it)
LEAD_ATTR = "routing:lead"  # on a marker: distance back to the nozzle face along -dir
# [마커 생성] default: chiller chilled-water outlet -> CDU-02 facility-water supply inlet (both on the
# chilled-water supply side). Scenes without these nozzles fall back to two points near the origin.
DEFAULT_START_NOZZLE = "/World/ChillerRoom/Chiller/Nozzle_EvapOut"
DEFAULT_END_NOZZLE = "/World/ServerRoom/CDU_2/Nozzle_FwsSupply"

STEP_HELP = {
    "1 영역 수집": "장면의 형상마다 감싸는 상자(하늘색 선)를 구합니다.",
    "2 격자화": "공간을 격자로 나누고 장애물에 걸리는 칸(점)을 막습니다.\n"
              "큐브: 빨강=배관이 부딪히는 곳, 주황=이격거리 때문에 막은 곳.\n"
              "선 상자: 빨강=장애물+배관 반지름, 주황=여기에 이격거리를 더한 범위. "
              "두 상자 사이의 띠가 이격 영역입니다(마커 주변에서는 이 띠를 지나갈 수 있음).\n"
              "Hanan 방식은 이 얇은 띠 안에 격자 점이 거의 없어서 큐브가 주로 빨간색으로 보입니다.",
    "3 경로 탐색": "탐색이 방문한 칸이 방문 순서대로 점으로 나타납니다(파랑=먼저 → 보라 → 노랑=나중). "
                "색은 순서만 나타내며 막힘과는 관계없습니다.",
    "4 격자 경로": "가장 비용이 낮은 경로(노란 선). 칸 중심을 따라가는 경로입니다.",
    "5 경로 확정": "직선 구간의 중간 칸을 지우고 꺾이는 점(흰 공)만 남겨 경로를 확정합니다.",
    "6 배관화": "확정된 경로를 지정한 배관 모델로 배관화합니다. "
              
}
CLEAR_DEBUG_HELP = "과정 시각화를 지웁니다."


def _step_name(title):
    """'2 격자화' -> '2. 격자화' (button / help caption)."""
    return title.replace(" ", ". ", 1)


def _active_viewport():
    """The active Viewport API, or None (no viewport extension / window open)."""
    try:
        from omni.kit.viewport.utility import get_active_viewport
        return get_active_viewport()
    except Exception:  # noqa: BLE001
        return None


def _hide_light_icons(viewport):
    """Turn off the light gizmo icons in `viewport` (= Show By Type > Lights in the viewport menu).
    True when done."""
    try:  # the viewport's own action: updates its menu check mark too
        import omni.kit.actions.core as actions_core
        action = actions_core.get_action_registry().get_action(
            "omni.kit.viewport.actions", "toggle_light_visibility")
        if action:
            action.execute(viewport_api=viewport, visible=False)
            return True
    except Exception as e:  # noqa: BLE001
        print(f"[findingroute.pipe_router] light icon action failed, setting directly: {e}")
    try:  # no viewport actions extension: write the settings it would write
        import carb.settings
        settings = carb.settings.get_settings()
        settings.set(f"/persistent/app/viewport/{viewport.id}/scene/lights/visible", False)
        settings.set("/app/viewport/show/lights", False)  # legacy viewport key
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[findingroute.pipe_router] could not hide light icons: {e}")
        return False


class PipeRouterExtension(omni.ext.IExt):
    def on_startup(self, ext_id):
        self._m = {
            "root": ui.SimpleStringModel("/World"),
            "exclude": ui.SimpleStringModel(f"/World/ground, {MARKER_ROOT}"),
            "res": ui.SimpleFloatModel(0.2),
            "clearance": ui.SimpleFloatModel(0.1),
            "bend": ui.SimpleFloatModel(5.0),
            "vertical": ui.SimpleFloatModel(1.0),
        }
        self._steps = []
        self._status = None
        self._step_label = None
        self._bom_frame = None
        self._size_combo = None
        self._method_combo = None
        self._busy = False
        self._task = None
        self._window = ui.Window(WINDOW_TITLE, width=1400, height=560,
                                 dockPreference=ui.DockPreference.LEFT_BOTTOM)
        # Wide, short layout for the bottom dock: settings | actions | step view
        self._window.frame.set_style({
            "Label": {"font_size": FONT},
            "Button.Label": {"font_size": FONT},
            "Field": {"font_size": FONT},
            "ComboBox": {"font_size": FONT},
            "Tooltip": {"font_size": FONT},
        })
        with self._window.frame:
            with ui.ScrollingFrame(
                horizontal_scrollbar_policy=ui.ScrollBarPolicy.SCROLLBAR_AS_NEEDED,
                vertical_scrollbar_policy=ui.ScrollBarPolicy.SCROLLBAR_AS_NEEDED,
            ):
                with ui.HStack(spacing=16, height=0):
                    with ui.VStack(spacing=6, height=0, width=ui.Fraction(1)):
                        ui.Label("장애물 설정", style={"font_size": FONT_HEAD}, height=FONT_HEAD + 8)
                        self._row("장애물 루트", ui.StringField, "root",
                                  "해당 경로 아래의 형상만 장애물로 인식합니다")
                        self._row("제외 경로(,)", ui.StringField, "exclude",
                                  "계산에서 제외합니다.많을수록 계산이 최적화됩니다.")
                        ui.Spacer(height=6)
                        ui.Label("배관 설정 (단위: m)", style={"font_size": FONT_HEAD}, height=FONT_HEAD + 8)
                        with ui.HStack(height=ROW_H):
                            tip = ("Hanan: 장비에 바짝 붙어 지나가는 정확한 경로\n"
                                   "Uniform: 같은 크기 칸으로 나눔. 빠르지만 칸 단위로 근사")
                            ui.Label("격자 방식", width=LABEL_W, tooltip=tip)
                            self._method_combo = ui.ComboBox(
                                0, *[label for _, label in METHODS], tooltip=tip)
                        with ui.HStack(height=ROW_H):
                            tip = ("Uniform: 칸 크기. Hanan: 격자선 간격의 기준. "
                                   "꺾임 벌점 1칸의 길이이기도 함")
                            ui.Label("격자 크기", width=LABEL_W, tooltip=tip)
                            ui.FloatField(model=self._m["res"], tooltip=tip)
                        with ui.HStack(height=ROW_H):
                            tip = "'경로 찾기'와 새 마커 쌍에 쓰일 배관 크기"
                            ui.Label("관경 (A=외경 mm)", width=LABEL_W, tooltip=tip)
                            self._size_combo = ui.ComboBox(PIPE_SIZES_A.index(DEFAULT_SIZE_A),
                                                           *[f"{a}A" for a in PIPE_SIZES_A],
                                                           tooltip=tip)
                        self._row("이격거리", ui.FloatField, "clearance",
                                  "배관 표면과 장애물 사이에 남길 최소 간격 (m)")
                        self._row("꺾임 경계", ui.FloatField, "bend",
                                  "수치가 높을수록 꺾임이 적은 길을 찾습니다.")
                        self._row("수평 선호도", ui.FloatField, "vertical",
                                  "수치가 높을수록 수평이동을 선호합니다.")
                    with ui.VStack(spacing=6, height=0, width=ui.Fraction(1)):
                        ui.Spacer(height=FONT_HEAD + 8)
                        with ui.HStack(spacing=4, height=BTN_H):
                            ui.Button("마커 생성", clicked_fn=self._create_markers,
                                      tooltip="시작(초록)/끝(빨강) 마커를 기본 노즐 위치에 새로 생성 (기존 시작/끝 마커는 지움).")
                            ui.Button("경로 찾기", clicked_fn=self._route,
                                      tooltip="시작-끝 마커 사이에 장애물을 피하는 배관 하나를 배치")
                            ui.Button("배관 모두 삭제", clicked_fn=self._clear,
                                      tooltip="생성된 배관과 시각화를 모두 지움 (마커는 남음)")
                        with ui.HStack(spacing=4, height=BTN_H):
                            ui.Button("추천 경로 불러오기", clicked_fn=self._load_suggested,
                                      tooltip="장면의 추천 경로를 배치.")
                            ui.Button("마커 삭제", clicked_fn=self._delete_markers,
                                      tooltip="시작/끝 마커와 추천 경로 마커 쌍을 모두 지움 "
                                              "(배관과 저장된 경로는 남음)")
                        self._status = ui.Label("마커를 만들고 시작/끝 위치로 옮긴 뒤 '경로 찾기'를 누르세요.",
                                                word_wrap=True, height=FONT * 4)
                    with ui.VStack(spacing=6, height=0, width=ui.Fraction(1.2)):
                        ui.Label("과정 시각화", style={"font_size": FONT_HEAD}, height=FONT_HEAD + 8)
                        titles = [title for title, _ in self._step_titles()]
                        for row in (titles[:3], titles[3:]):  # 2 rows x 3 so the names fit
                            with ui.HStack(spacing=3, height=STEP_BTN_H):
                                for title in row:
                                    ui.Button(_step_name(title), tooltip=STEP_HELP.get(title, ""),
                                              clicked_fn=lambda t=title: self._goto_step(t))
                        with ui.HStack(spacing=4, height=STEP_BTN_H):
                            ui.Button("시각화 지우기", clicked_fn=self._clear_debug, tooltip=CLEAR_DEBUG_HELP)
                        self._step_label = ui.Label("", word_wrap=True, height=0)
                        self._bom_frame = ui.Frame(height=0)
        self._dock_task = asyncio.ensure_future(self._dock_bottom())
        self._lights_task = asyncio.ensure_future(self._hide_light_icons_when_ready())
        self._asset_info = AssetInfoWindow()
        self._info_dock_task = asyncio.ensure_future(self._asset_info.dock())
        self._stage_sub = self._watch_stage_open()
        self._report_ports(self._localize_ports())  # a scene may be open already

    async def _dock_bottom(self):
        """Dock next to the Content browser (bottom panel), like a tab."""
        app = omni.kit.app.get_app()
        for _ in range(10):  # wait until the main layout windows exist
            await app.next_update_async()
            if not self._window:
                return
            for name in ("Content", "Console"):
                target = ui.Workspace.get_window(name)
                if target and target.visible:
                    self._window.dock_in(target, ui.DockPosition.SAME)
                    await app.next_update_async()
                    if self._window:
                        self._window.focus()
                    return
        # no bottom panel in this layout: split below the viewport instead
        viewport = ui.Workspace.get_window("Viewport")
        if viewport and self._window:
            self._window.dock_in(viewport, ui.DockPosition.BOTTOM, 0.3)

    async def _hide_light_icons_when_ready(self):
        """Hide the light icons once the viewport exists (it may open after this extension)."""
        app = omni.kit.app.get_app()
        for _ in range(300):  # ~5 s at 60 fps
            await app.next_update_async()
            if not self._window:
                return
            viewport = _active_viewport()
            if viewport:
                if _hide_light_icons(viewport):
                    print("[findingroute.pipe_router] viewport light icons hidden")
                return
        print("[findingroute.pipe_router] no viewport found: light icons left as they are")

    def on_shutdown(self):
        self._stage_sub = None  # releasing the subscription ends it
        for name in ("_dock_task", "_lights_task", "_info_dock_task", "_task"):
            task = getattr(self, name, None)
            if task and not task.done():
                task.cancel()
            setattr(self, name, None)
        if getattr(self, "_asset_info", None):
            self._asset_info.destroy()
        self._asset_info = None
        if self._window:
            self._window.destroy()
        self._window = None
        self._status = None
        self._step_label = None
        self._bom_frame = None
        self._size_combo = None
        self._method_combo = None

    # ---------------------------------------------------------------- helpers
    @staticmethod
    def _step_titles():
        return [(title, f) for _, title, f in debugviz.STEPS]

    def _row(self, label, widget_cls, key, tooltip=""):
        with ui.HStack(height=ROW_H):
            ui.Label(label, width=LABEL_W, tooltip=tooltip)
            widget_cls(model=self._m[key], tooltip=tooltip)

    def _f(self, key):
        return self._m[key].get_value_as_float()

    def _size_a(self):
        return PIPE_SIZES_A[self._size_combo.model.get_item_value_model().as_int]

    def _method(self):
        return METHODS[self._method_combo.model.get_item_value_model().as_int][0]

    def _excludes(self):
        return self._m["exclude"].get_value_as_string().split(",") + [DEBUG_ROOT]

    def _set_status(self, text):
        print(f"[findingroute.pipe_router] {text}")
        if self._status:
            self._status.text = text

    def _set_step_text(self, text):
        if self._step_label:
            self._step_label.text = text

    def _show_bom(self, stage=None, pipes=()):
        """Draw the parts table for [(pipe path, size A)] under the step buttons (empty = clear),
        grouped by system (pipe:system from the end nozzles, see core/hydro.py)."""
        if not self._bom_frame:
            return
        groups = self._bom(stage, pipes) if stage is not None else {}
        self._bom_frame.clear()
        if not groups:
            return
        cols = (ui.Fraction(0.8), ui.Fraction(1.3), ui.Fraction(0.8), ui.Fraction(1.0), ui.Fraction(1.1))
        line = {"background_color": 0x00000000, "border_color": 0xFF5A5A5A, "border_width": 1}
        head = dict(line, background_color=0xFF3A3A3A)
        group_style = dict(line, background_color=0xFF2C3E50)

        def row(cells, style, bold=False):
            with ui.HStack(height=ROW_H):
                for text, w in zip(cells, cols):
                    with ui.ZStack(width=w):
                        ui.Rectangle(style=style)
                        ui.Label(text, alignment=ui.Alignment.CENTER, elided_text=True,  # never widen the cell
                                 style={"font_size": FONT, "color": 0xFFFFFFFF if bold else 0xFFCCCCCC})

        def group_row(text):  # one cell across the table: the system and its subtotal
            with ui.ZStack(height=ROW_H):
                ui.Rectangle(style=group_style)
                with ui.HStack():
                    ui.Spacer(width=8)
                    ui.Label(text, style={"font_size": FONT, "color": 0xFFFFFFFF})

        with self._bom_frame:
            with ui.VStack(height=0, spacing=0):
                ui.Spacer(height=6)
                row(("품목", "규격", "수량", "길이 (m)", "보유수량 (L)"), head, bold=True)
                total = [0, 0, 0.0, 0.0]  # pipes, parts, length, water
                for key in sorted(groups):
                    label, by_size = groups[key]
                    n = sum(r[0] for r in by_size.values())
                    length = sum(r[3] for r in by_size.values())
                    water = sum(r[4] for r in by_size.values())
                    group_row(f"{label}  ·  배관 {n}개, {length:.2f} m, {water:,.0f} L")
                    for size_a in sorted(by_size):
                        _, elbows, spools, s_len, s_water = by_size[size_a]
                        if elbows:
                            row(("엘보", f"{size_a} X {size_a}A", f"{elbows}개", "-", "-"), line)
                        row(("직관", f"{size_a}A", f"{spools}개", f"{s_len:.2f}", f"{s_water:,.0f}"), line)
                        total[1] += elbows + spools
                    total[0] += n
                    total[2] += length
                    total[3] += water
                row(("합계", f"{total[0]}경로", f"{total[1]}개", f"{total[2]:.2f}", f"{total[3]:,.0f}"),
                    head, bold=True)

    def _bom(self, stage, pipes):
        """{group key: (system label, {size A: [pipes, elbows, straight spools, length m, water L]})}
        for [(pipe path, size A)]."""
        mpu = self._mpu(stage)
        groups = {}
        for path, size_a in pipes:
            prim = stage.GetPrimAtPath(path)
            if not prim:
                continue
            names = [c.GetName() for c in prim.GetChildren()]
            attr = prim.GetAttribute("route:length")
            length = (attr.Get() or 0.0) * mpu if attr and attr.HasValue() else 0.0
            water = prim.GetAttribute("hydro:waterVolume_L")
            water = water.Get() if water and water.HasValue() else hydro.pipe_water_l(size_a, length)
            key, label = hydro.pipe_group(prim)
            row = groups.setdefault(key, (label, {}))[1].setdefault(size_a, [0, 0, 0, 0.0, 0.0])
            row[0] += 1
            row[1] += sum(n.startswith("Elbow_") for n in names)
            row[2] += sum(n.startswith("Seg_") for n in names)
            row[3] += length
            row[4] += water
        return groups

    def _tag_pipes(self, stage, tagged):
        """Loop, service colour and water volume on the new pipes (core/hydro.py). A failure is
        only logged: the pipes are already built and must stay."""
        try:
            hydro.tag_pipes(stage, tagged, self._mpu(stage))
            hydro.clear_totals(stage, OUTPUT_ROOT)
        except Exception as e:  # noqa: BLE001
            print(f"[findingroute.pipe_router] pipe tagging skipped: {type(e).__name__}: {e}")

    def _watch_stage_open(self):
        """Convert old world-frame nozzle ports whenever a scene is opened (core/ports.py)."""
        ctx = omni.usd.get_context()
        try:
            import carb.eventdispatcher

            return carb.eventdispatcher.get_eventdispatcher().observe_event(
                observer_name="findingroute.pipe_router/localize_ports",
                event_name=ctx.stage_event_name(omni.usd.StageEventType.OPENED),
                on_event=lambda _e: self._report_ports(self._localize_ports()))
        except (ImportError, AttributeError):  # Kit before Events 2.0
            opened = int(omni.usd.StageEventType.OPENED)
            return ctx.get_stage_event_stream().create_subscription_to_pop(
                lambda e: self._report_ports(self._localize_ports()) if e.type == opened else None,
                name="findingroute.pipe_router/localize_ports")

    @staticmethod
    def _localize_ports(stage=None):
        """Store the nozzle ports in each nozzle's own frame, so they follow moved equipment
        (core/ports.localize_ports). Returns a status warning about nozzles left unconverted, else ''."""
        try:
            stage = stage or omni.usd.get_context().get_stage()
            if stage is None:
                return ""
            done, moved = localize_ports(stage)
        except Exception as e:  # noqa: BLE001
            print(f"[findingroute.pipe_router] nozzle port conversion skipped: {type(e).__name__}: {e}")
            return ""
        if done:  # routine: console only, not the status line
            print(f"[findingroute.pipe_router] {done} nozzle ports converted to their nozzle's local frame")
        if not moved:
            return ""
        names = ", ".join(moved[:3]) + (f" 외 {len(moved) - 3}개" if len(moved) > 3 else "")
        return (f"노즐 {len(moved)}개는 저장된 포트가 노즐에서 벗어나 있어(장비를 옮긴 뒤로 보임) "
                f"바꾸지 않았습니다: {names}")

    def _report_ports(self, note):
        if note:
            self._set_status(note)

    @staticmethod
    def _stage():
        stage = omni.usd.get_context().get_stage()
        if stage is None:
            raise RouteError("열린 스테이지가 없습니다")
        return stage

    @staticmethod
    def _mpu(stage):
        return UsdGeom.GetStageMetersPerUnit(stage) or 1.0

    # ---------------------------------------------------------------- actions
    def _create_markers(self):
        try:
            stage = self._stage()
            ports_note = self._localize_ports(stage)
            mpu = self._mpu(stage)
            up_z = UsdGeom.GetStageUpAxis(stage) == UsdGeom.Tokens.z
            h = 1.0 / mpu
            # (position, outward nozzle axis or None, lead) per marker, see core/ports.py
            nozzles = [stage.GetPrimAtPath(p) for p in (DEFAULT_START_NOZZLE, DEFAULT_END_NOZZLE)]
            infos = [port_info(n) if n else None for n in nozzles]
            on_nozzles = all(i is not None for i in infos)
            if on_nozzles:
                ends = {"Start": infos[0], "End": infos[1]}
            else:
                ends = {
                    "Start": ((0, 0, h) if up_z else (0, h, 0), None, 0.0),
                    "End": ((2 / mpu, 0, h) if up_z else (2 / mpu, h, 0), None, 0.0),
                }
            colors = {"Start": (0.1, 0.9, 0.2), "End": (0.95, 0.15, 0.15)}
            # this button owns exactly one pair: the old Start / End go, the new ones take their place
            # (the suggested-route pairs under MARKER_ROOT are left alone)
            old = [f"{MARKER_ROOT}/{name}" for name in ends if stage.GetPrimAtPath(f"{MARKER_ROOT}/{name}")]
            left = self._remove_prims(stage, old)
            if left:
                raise RouteError(f"기존 마커를 지우지 못했습니다(잠긴 레이어): {', '.join(left)}")
            UsdGeom.Xform.Define(stage, MARKER_ROOT)
            for name, (pos, direction, lead) in ends.items():
                self._make_marker(stage, f"{MARKER_ROOT}/{name}", pos, colors[name], direction, lead)
            omni.usd.get_context().get_selection().set_selected_prim_paths([f"{MARKER_ROOT}/Start"], True)
            where = "Chiller 냉수 출구 → CDU_2 냉수 공급 입구에" if on_nozzles else "원점 근처에"
            msg = (f"{'기존 마커를 지우고 ' if old else ''}마커를 {where} 만들었습니다. "
                   "초록=시작, 빨강=끝. 이동 도구(W)로 위치를 옮기세요.")
            self._set_status(msg + (f"\n{ports_note}" if ports_note else ""))
        except Exception as e:  # noqa: BLE001
            self._set_status(f"오류: {e}")

    def _delete_markers(self):
        """Remove every marker under MARKER_ROOT; the stored routes (CACHE_ROOT) stay."""
        try:
            stage = self._stage()
            root = stage.GetPrimAtPath(MARKER_ROOT)
            doomed = [p.GetPath() for p in root.GetChildren()
                      if str(p.GetPath()) != CACHE_ROOT] if root else []
            if not doomed:
                self._set_status("지울 마커가 없습니다.")
                return
            left = self._remove_prims(stage, doomed)
            self._set_status("마커를 모두 삭제했습니다." if not left else
                             f"지우지 못한 마커(잠긴 레이어): {', '.join(left)}")
        except Exception as e:  # noqa: BLE001
            self._set_status(f"오류: {e}")

    def _remove_prims(self, stage, paths):
        """Delete these prims (markers) from the scene. Returns the paths that could not be removed."""
        if not paths:
            return []
        omni.usd.get_context().get_selection().set_selected_prim_paths([], True)
        try:  # Kit command: undoable, removes the specs from every layer (destructive)
            # imported under another name: `import omni.kit.commands` here would make `omni` a
            # local of this method and break omni.usd above (UnboundLocalError)
            import omni.kit.commands as kit_commands
            kit_commands.execute("DeletePrims", paths=[str(p) for p in paths], destructive=True)
        except Exception as e:  # noqa: BLE001
            print(f"[findingroute.pipe_router] DeletePrims failed, removing directly: {e}")
        # a marker defined in a sublayer (e.g. the scene's base layer) survives RemovePrim on the
        # edit target: remove its specs from every editable layer of the stack
        for path in paths:
            if stage.GetPrimAtPath(path):
                self._remove_specs(stage, path)
        return [str(p) for p in paths if stage.GetPrimAtPath(p)]

    @staticmethod
    def _remove_specs(stage, path):
        """Delete the prim's specs from every editable layer of the stage's layer stack."""
        path = Sdf.Path(path)
        for layer in stage.GetLayerStack(includeSessionLayers=True):
            spec = layer.GetPrimAtPath(path)
            if not spec or not layer.permissionToEdit:
                continue
            parent = layer.GetPrimAtPath(path.GetParentPath()) if path.GetParentPath() != Sdf.Path.absoluteRootPath \
                else layer.pseudoRoot
            if parent:
                del parent.nameChildren[path.name]

    def _marker_pos(self, stage, name):
        prim = stage.GetPrimAtPath(f"{MARKER_ROOT}/{name}")
        if not prim:
            raise RouteError(f"{MARKER_ROOT}/{name} 마커가 없습니다. 먼저 '마커 생성'을 누르세요.")
        m = UsdGeom.Xformable(prim).ComputeLocalToWorldTransform(Usd.TimeCode.Default())
        return tuple(m.ExtractTranslation())

    @staticmethod
    def _marker_dir(stage, name):
        """(nozzle outward axis or None, lead to the nozzle face) stored on a marker.

        routing:dir is in the marker's local frame, so rotating the marker (and its arrow) in the
        viewport turns the route direction with it. A rotation off the world axes -> no direction.
        """
        prim = stage.GetPrimAtPath(f"{MARKER_ROOT}/{name}")
        d = prim.GetAttribute(DIR_ATTR) if prim else None
        direction = None
        if d and d.HasValue():
            m = UsdGeom.Xformable(prim).ComputeLocalToWorldTransform(Usd.TimeCode.Default())
            direction = snap_axis(m.TransformDir(Gf.Vec3d(*d.Get())))
        lead = prim.GetAttribute(LEAD_ATTR) if prim and direction else None
        return direction, (float(lead.Get()) if lead and lead.HasValue() else 0.0)

    async def _wait_with_progress(self, fut):
        """Show '진행중.' .. '진행중....' (repeating) in the status line until `fut` is done.

        The viewport stops rendering meanwhile, so a heavy scene costs no GPU while we compute;
        only this small panel keeps redrawing.
        """
        app = omni.kit.app.get_app()
        viewport = _active_viewport()
        was_enabled = viewport.updates_enabled if viewport else None
        if viewport:
            viewport.updates_enabled = False
        try:
            t0 = time.perf_counter()
            shown = None
            while not fut.done():
                text = "진행중" + "." * (int((time.perf_counter() - t0) / 0.4) % 4 + 1)
                if text != shown and self._status:
                    self._status.text = text
                    shown = text
                await app.next_update_async()
            return fut.result()
        finally:
            if viewport:
                viewport.updates_enabled = was_enabled

    def _route(self):
        if self._busy:
            self._set_status("이미 배치가 진행 중입니다.")
            return
        self._task = asyncio.ensure_future(self._route_async())

    async def _route_async(self):
        self._busy = True
        keepout = ()
        try:
            stage = self._stage()
            mpu = self._mpu(stage)
            start = self._marker_pos(stage, "Start")
            end = self._marker_pos(stage, "End")
            (s_dir, s_lead), (e_dir, e_lead) = self._marker_dir(stage, "Start"), self._marker_dir(stage, "End")
            excludes = self._excludes()
            size_a = self._size_a()
            radius = pipe_size_radius(size_a) / mpu
            collide_r, min_run, min_end = route_limits(radius)
            # an end on an under-floor equipment's nozzle: stay under its raised floor
            keepout = keepout_for(underfloor_ports(stage), (start, end), PORT_MATCH_M / mpu)
            debugviz.clear_debug(stage, DEBUG_ROOT, OUTPUT_ROOT)
            trace = {}
            t0 = time.perf_counter()
            # max height comes from the scene hint customLayerData["routing:maxHeight"]
            boxes, vertical_axis, max_height = prepare_one(
                stage, self._m["root"].get_value_as_string().strip(), excludes)
            kwargs = dict(
                res=self._f("res") / mpu,
                pipe_radius=collide_r,
                min_run=min_run,
                min_end=min_end,
                clearance=self._f("clearance") / mpu,
                bend_cost=self._f("bend"),
                vertical_cost=self._f("vertical"),
                method=self._method(),
                trace=trace,
                start_dir=s_dir,
                end_dir=e_dir,
                keepout=keepout,
            )
            # the search is pure numpy (no USD): run it off the main thread so the UI stays alive
            fut = asyncio.get_event_loop().run_in_executor(
                None, lambda: route_boxes(boxes, start, end, vertical_axis, max_height, **kwargs))
            result = await self._wait_with_progress(fut)
            points, added = extend_to_faces(result.points, s_dir, s_lead, e_dir, e_lead)
            path = build_pipe(stage, OUTPUT_ROOT, points, radius, result.length + added, result.bends)
            dt = time.perf_counter() - t0
            msg = f"소요 시간 {dt:.1f}초" + (" (이중바닥 아래 전용)" if keepout else "")
            self._tag_pipes(stage, [(path, size_a, "Start-End", start, end)])
            self._set_status(msg)
            self._steps = debugviz.write_debug(stage, DEBUG_ROOT, trace, pipe_path=path)
            self._show_bom(stage, [(path, size_a)])
            self._select([path])
            self._setup_timeline()
            self._goto_step(self._steps[-1][0])  # land on "6 배관화"
        except RouteError as e:
            hint = ""
            if keepout:
                hint = " (이중바닥 아래 전용 장비: 바닥 밑 공간으로 이어지는 길이 있는지 확인하세요)"
            self._set_status(f"경로를 찾지 못했습니다: {e}{hint}")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self._set_status(f"오류: {type(e).__name__}: {e}")
        finally:
            self._busy = False

    # ---------------------------------------------------------------- several pipes
    def _make_marker(self, stage, path, pos, rgb, direction=None, lead=0.0):
        """Ball marker; with a nozzle direction, one mesh with an arrow along it (core/markers.py)."""
        if direction is None:
            sph = UsdGeom.Sphere.Define(stage, path)
            r = 0.08 / self._mpu(stage)
            sph.CreateRadiusAttr(r)
            sph.CreateExtentAttr([Gf.Vec3f(-r), Gf.Vec3f(r)])
            sph.CreateDisplayColorAttr(Vt.Vec3fArray([Gf.Vec3f(*rgb)]))
            sph.AddTranslateOp().Set(Gf.Vec3d(*pos))
            return
        prim = define_marker(stage, path, pos, rgb, direction, self._mpu(stage))
        # local frame == world here (translate only); rotating the marker later turns both
        prim.CreateAttribute(DIR_ATTR, Sdf.ValueTypeNames.Vector3d).Set(Gf.Vec3d(*direction))
        prim.CreateAttribute(LEAD_ATTR, Sdf.ValueTypeNames.Double).Set(float(lead))

    def _make_pair(self, stage, name, start, end, size_a):
        """start / end: (position, outward axis or None, lead) of each end."""
        path = f"{MARKER_ROOT}/{name}"
        UsdGeom.Xform.Define(stage, MARKER_ROOT)
        UsdGeom.Xform.Define(stage, path)
        stage.GetPrimAtPath(path).CreateAttribute(SIZE_ATTR, Sdf.ValueTypeNames.Int).Set(int(size_a))
        self._make_marker(stage, f"{path}/Start", *start[:1], (0.1, 0.9, 0.2), *start[1:])
        self._make_marker(stage, f"{path}/End", *end[:1], (0.95, 0.15, 0.15), *end[1:])
        return path

    def _load_suggested(self):
        if self._busy:
            self._set_status("이미 배치가 진행 중입니다.")
            return
        self._task = asyncio.ensure_future(self._load_suggested_async())

    async def _load_suggested_async(self):
        self._busy = True
        try:
            stage = self._stage()
            ports_note = self._localize_ports(stage)
            names, skipped = self._make_suggested_markers(stage)
            if not names:
                raise RouteError("추천 경로의 노즐을 찾지 못했습니다")
            pairs = [p for p in self._marker_pairs(stage) if p[0] in names]
            note = f"\n포트가 없어 건너뜀: {', '.join(skipped)}" if skipped else ""
            note += f"\n{ports_note}" if ports_note else ""
            await self._place(stage, pairs, note=note)
        except RouteError as e:
            self._set_status(f"추천 경로 배치 실패: {e}")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self._set_status(f"오류: {type(e).__name__}: {e}")
        finally:
            self._busy = False

    def _make_suggested_markers(self, stage):
        """One marker pair per suggested route. Returns (names made, names skipped)."""
        routes = None
        for layer in stage.GetLayerStack(includeSessionLayers=False):
            routes = layer.customLayerData.get("routing:suggestedRoutes")
            if routes:
                break
        if not routes:
            raise RouteError('장면에 추천 경로(customLayerData "routing:suggestedRoutes")가 없습니다')
        made, skipped = [], []
        for line in routes:
            # "name: /from/nozzle -> /to/nozzle" with an optional pipe size suffix " [80A]"
            m = re.match(r"\s*([^:]+):\s*(\S+)\s*->\s*(\S+)(?:\s*\[(\d+)A\])?", str(line))
            if not m:
                continue
            size_a = int(m.group(4)) if m.group(4) else self._size_a()
            if size_a not in PIPE_SIZES_A:
                size_a = self._size_a()
            name = routecache.prim_name(m.group(1).strip())
            # (port, outward nozzle axis, lead to the nozzle face) of each end, see core/ports.py
            ports = []
            for p in (m.group(2), m.group(3)):
                prim = stage.GetPrimAtPath(p)
                ports.append(port_info(prim) if prim else None)
            if any(p is None for p in ports):
                skipped.append(name)
                continue
            if stage.GetPrimAtPath(f"{MARKER_ROOT}/{name}"):
                stage.RemovePrim(f"{MARKER_ROOT}/{name}")
            self._make_pair(stage, name, ports[0], ports[1], size_a)
            made.append(name)
        return made, skipped

    def _marker_pairs(self, stage):
        """[(name, start, end, size A, (start dir, lead), (end dir, lead))] for Start/End and every
        child group with Start + End."""
        pairs = []
        root = stage.GetPrimAtPath(MARKER_ROOT)
        if not root:
            return pairs

        def pair(name, prefix, size_a):
            return (name, self._marker_pos(stage, f"{prefix}Start"), self._marker_pos(stage, f"{prefix}End"),
                    size_a, self._marker_dir(stage, f"{prefix}Start"), self._marker_dir(stage, f"{prefix}End"))

        if root.GetChild("Start") and root.GetChild("End"):
            pairs.append(pair("Start-End", "", self._size_a()))
        for child in root.GetChildren():
            if not (child.GetChild("Start") and child.GetChild("End")):
                continue
            name = child.GetName()
            attr = child.GetAttribute(SIZE_ATTR)
            size_a = int(attr.Get()) if attr and attr.HasValue() else self._size_a()
            pairs.append(pair(name, f"{name}/", size_a))
        return pairs

    def _cache_key(self):
        """Settings a stored route depends on (besides its ends and size)."""
        return routecache.settings_key(self._f("res"), self._f("clearance"), self._f("bend"),
                                       self._f("vertical"))

    @staticmethod
    def _remove_pipes(stage, names):
        """Delete the routed pipes of these routes (pipe:route, core/hydro.py): they are replaced,
        and left in place they would be obstacles for their own new routes."""
        root = stage.GetPrimAtPath(OUTPUT_ROOT)
        if not root:
            return
        for p in list(root.GetChildren()):
            attr = p.GetAttribute("pipe:route")
            if attr and attr.HasValue() and attr.Get() in names:
                stage.RemovePrim(p.GetPath())

    async def _place(self, stage, pairs, note=""):
        """Route the marker pairs together and build the pipes. Stored routes that are still clear
        are kept and only the rest are routed (core/routecache.py); new results are stored for
        the next load."""
        mpu = self._mpu(stage)
        ports = underfloor_ports(stage)
        specs, radii = [], []
        for name, start, end, size_a, (s_dir, _), (e_dir, _) in pairs:
            radius = pipe_size_radius(size_a) / mpu
            collide_r, min_run, min_end = route_limits(radius)
            specs.append(PipeSpec(start, end, collide_r, min_run, min_end, name,
                                  start_dir=s_dir, end_dir=e_dir,
                                  keepout=keepout_for(ports, (start, end), PORT_MATCH_M / mpu)))
            radii.append(radius)
        self._remove_pipes(stage, {p[0] for p in pairs})
        debugviz.clear_debug(stage, DEBUG_ROOT, OUTPUT_ROOT)
        self._steps = []
        boxes, cfg = prepare_many(
            stage, self._m["root"].get_value_as_string().strip(), self._excludes() + [CACHE_ROOT],
            res=self._f("res") / mpu, clearance=self._f("clearance") / mpu, bend_cost=self._f("bend"),
            vertical_cost=self._f("vertical"))
        key = self._cache_key()
        cached = {}
        stored = routecache.read(stage, CACHE_ROOT)
        tol = 1e-3 * cfg.unit
        for j, (spec, pair) in enumerate(zip(specs, pairs)):
            entry = stored.get(routecache.prim_name(spec.name))
            if entry and entry.matches(spec, pair[3], key, tol):
                cached[j] = entry.points
        log = []
        t0 = time.perf_counter()
        # the solver is pure numpy (no USD): run it off the main thread so the UI stays alive
        fut = asyncio.get_event_loop().run_in_executor(
            None, lambda: solve_cached(boxes, specs, cfg, cached, log=log.append))
        routes, info = await self._wait_with_progress(fut)
        for line in log:
            print(f"[findingroute.pipe_router] {line}")
        reused = set(info.get("reused", ()))
        failed, made, tagged = [], [], []
        for j, (r, radius, pair) in enumerate(zip(routes, radii, pairs)):
            if not r.ok:
                failed.append(f"{r.spec.name}: {r.error}" + (" (이중바닥 아래 전용)" if r.spec.keepout else ""))
                continue
            try:
                name, start, end, size_a, (s_dir, s_lead), (e_dir, e_lead) = pair
                points, added = extend_to_faces(r.points, s_dir, s_lead, e_dir, e_lead)
                path = build_pipe(stage, OUTPUT_ROOT, points, radius, r.length + added, r.bends)
                made.append((path, size_a))
                tagged.append((path, size_a, name, start, end))
                if j not in reused:
                    routecache.write(stage, CACHE_ROOT, r.spec, r.points, size_a, key)
            except Exception as e:  # noqa: BLE001
                failed.append(f"{r.spec.name}: {e}")
        msg = f"소요 시간 {time.perf_counter() - t0:.1f}초"
        if info["fallback"]:
            msg += f" (협상으로 못 푼 {len(info['fallback'])}개는 순차 배치)"
        self._tag_pipes(stage, tagged)
        if failed:
            msg += "\n실패: " + " | ".join(failed)
        self._set_status(msg + note)
        self._set_step_text("")
        self._show_bom(stage, made)
        self._select([p for p, _ in made])

    # ---------------------------------------------------------------- visibility
    @staticmethod
    def _select(paths):
        """Select the new pipes: the viewport draws its selection outline around them
        (press F in the viewport to frame them)."""
        try:
            omni.usd.get_context().get_selection().set_selected_prim_paths(list(paths), True)
        except Exception:  # noqa: BLE001
            pass

    def _clear(self):
        try:
            stage = self._stage()
            debugviz.clear_debug(stage, DEBUG_ROOT, OUTPUT_ROOT)
            if stage.GetPrimAtPath(OUTPUT_ROOT):
                stage.RemovePrim(OUTPUT_ROOT)
            remove_prototypes(stage)
            self._steps = []
            self._show_bom()
            self._set_step_text("")
            self._set_status("생성된 배관과 시각화를 모두 삭제했습니다.")
        except Exception as e:  # noqa: BLE001
            self._set_status(f"오류: {e}")

    # ---------------------------------------------------------------- timeline
    @staticmethod
    def _timeline():
        return omni.timeline.get_timeline_interface()

    def _setup_timeline(self):
        tl = self._timeline()
        fps = debugviz.FPS
        tl.set_time_codes_per_second(fps)
        tl.set_start_time(0)
        tl.set_end_time(debugviz.END_FRAME / fps)
        tl.set_looping(False)

    def _goto_step(self, title):
        if not self._steps:
            self._set_step_text("'경로 찾기'를 먼저 실행하세요.")
            return
        frame = dict(self._steps)[title]
        tl = self._timeline()
        tl.pause()
        # land a few frames into the step so its prims are already visible
        tl.set_current_time((frame + 1) / debugviz.FPS if title != "3 경로 탐색" else
                            (debugviz.STEPS[3][2] - 1) / debugviz.FPS)
        self._set_step_text("")

    def _clear_debug(self):
        try:
            debugviz.clear_debug(self._stage(), DEBUG_ROOT, OUTPUT_ROOT)
            self._steps = []
            self._set_step_text("시각화를 지웠습니다.")
        except Exception as e:  # noqa: BLE001
            self._set_status(f"오류: {e}")
