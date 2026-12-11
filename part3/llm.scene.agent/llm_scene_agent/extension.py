"""LLM Scene Agent - Isaac Sim 안에서 자연어로 장면을 파악·조작하는 대화창."""
import asyncio
import os
import sys
import weakref

import carb
import carb.input
import carb.settings
import omni.appwindow
import omni.ext
import omni.kit.app
import omni.ui as ui

from . import agent, console_log, scene_tools

UI_SCALE = 1.5  # 글씨·창·위젯 크기 배율 (기본 글꼴 크기 /app/font/size 기준)
NEAR_CLIP = 0.001  # 뷰포트 카메라 near clipping (스테이지 단위)

# 말풍선 색 (ABGR 16진수: 0xAABBGGRR)
_USER_BG = 0xFF5A3A1E     # 사용자: 짙은 파랑
_BOT_BG = 0xFF303030      # LLM: 짙은 회색
_TOOL_COLOR = 0xFF9A9A9A  # 도구 로그: 밝은 회색
_ERR_COLOR = 0xFF5050FF   # 오류: 빨강


def _import_llm_client(ext_id):
    """llm-client 폴더(키·인증서 포함)를 복사하지 않고 그 위치의 llm_client.py를 불러온다.
    확장을 재로드할 때마다 파일에서 새로 읽으므로, llm_client.py 수정이나 LLM_CLIENT_DIR 변경이 바로 반영된다."""
    import importlib.util
    ext_path = omni.kit.app.get_app().get_extension_manager().get_extension_path(ext_id)
    # LLM_CLIENT_DIR > 확장 옆 폴더(part3/llm-client) > 두 단계 위(exts 폴더 옆의 llm-client)
    client_dir = os.environ.get("LLM_CLIENT_DIR")
    if not client_dir:
        candidates = [os.path.normpath(os.path.join(ext_path, "..", "llm-client")),
                      os.path.normpath(os.path.join(ext_path, "..", "..", "llm-client"))]
        client_dir = next((d for d in candidates if os.path.isfile(os.path.join(d, "llm_client.py"))), candidates[-1])
    path = os.path.join(client_dir, "llm_client.py")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"llm_client.py가 없습니다: {path}")
    spec = importlib.util.spec_from_file_location("llm_client", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.modules["llm_client"] = module
    return module


def _drop_inserted_newline(before, after):
    """Enter로 입력창에 들어간 줄바꿈 하나를 뺀다.
    before: Enter 직전 프레임의 값, after: 지금 값. 바뀐 구간(IME 조합 확정 글자 포함)에서 '\\n' 하나만 제거."""
    if before is None or after == before:
        return after
    p = 0
    while p < len(before) and p < len(after) and before[p] == after[p]:
        p += 1
    s = 0
    while s < len(before) - p and s < len(after) - p and before[-1 - s] == after[-1 - s]:
        s += 1
    inserted = after[p:len(after) - s]
    k = inserted.rfind("\n")
    if k < 0:
        return after
    return after[:p] + inserted[:k] + inserted[k + 1:] + after[len(after) - s:]


class _EnterWatcher:
    """입력창 편집 중 Enter = 전송, Shift+Enter = 줄바꿈 (omni.ai.langchain.widget.core 방식).
    on_enter(text)에는 Enter로 들어간 줄바꿈을 뺀 입력값을 넘긴다."""

    def __init__(self, on_enter, get_value):
        self._on_enter = on_enter
        self._get_value = get_value
        self._input = carb.input.acquire_input_interface()
        self._keyboard = omni.appwindow.get_default_app_window().get_keyboard()
        self._task = None
        self._was_down = False
        self._prev = None

    def start(self, *_):
        if self._task is None:
            self._prev = self._get_value()
            self._task = asyncio.ensure_future(self._loop())

    def stop(self, *_):
        if self._task is not None:
            self._task.cancel()
            self._task = None

    def _down(self, key):
        return self._input.get_keyboard_button_flags(self._keyboard, key) & carb.input.BUTTON_FLAG_DOWN

    async def _loop(self):
        K = carb.input.KeyboardInput
        app = omni.kit.app.get_app()
        while True:
            await app.next_update_async()
            enter = self._down(K.ENTER) or self._down(K.NUMPAD_ENTER)
            shift = self._down(K.LEFT_SHIFT) or self._down(K.RIGHT_SHIFT)
            cur = self._get_value()
            if enter and not shift:
                if not self._was_down:
                    self._on_enter(_drop_inserted_newline(self._prev, cur))
                    cur = self._get_value()  # 전송되면 입력창이 비워짐
                self._was_down = True
            else:
                self._was_down = False
            self._prev = cur


async def _apply_near_clip(frames=3):
    """Kit 뷰포트 카메라(/OmniverseKit_*)와 활성 뷰포트 카메라의 near clipping을 NEAR_CLIP으로 설정."""
    import omni.usd
    from pxr import Gf, Sdf, Usd, UsdGeom

    app = omni.kit.app.get_app()
    for _ in range(frames):  # 스테이지가 열린 직후엔 Kit 카메라가 아직 없을 수 있음
        await app.next_update_async()
    stage = omni.usd.get_context().get_stage()
    if stage is None:
        return
    paths = {f"/OmniverseKit_{n}" for n in ("Persp", "Top", "Front", "Right")}
    try:
        from omni.kit.viewport.utility import get_active_viewport
        vp = get_active_viewport()
        if vp is not None and vp.camera_path:
            paths.add(str(vp.camera_path))
    except Exception:
        pass
    for path in paths:
        prim = stage.GetPrimAtPath(path)
        if not prim or not prim.IsA(UsdGeom.Camera):
            continue
        attr = UsdGeom.Camera(prim).GetClippingRangeAttr()
        far = (attr.Get() or Gf.Vec2f(0.01, 10000000.0))[1]
        # 항상 세션 레이어에 기록: 사용자 카메라(/World/Cam 등)도 USD 파일은 바뀌지 않고, 저장해도 에셋이 그대로
        with Usd.EditContext(stage, stage.GetSessionLayer()):
            attr.Set(Gf.Vec2f(NEAR_CLIP, far))
    carb.log_info(f"[llm.scene.agent] near clipping = {NEAR_CLIP}")


# 뷰포트 HUD(성능 지표)에서 끌 항목: 표시 이름 -> 설정 키 (omni.kit.viewport.window stats 기준)
HUD_HIDDEN = {
    "FPS": "renderFPS",
    "Device Memory": "deviceMemory",
    "Process Memory": "processMemory",
    "Resolution": "renderResolution",
    "Progress": "renderProgress",
}


_hud_saved = {}  # 설정 키 -> 끄기 전 값. 확장 종료 시 되돌려, 이 확장 없이 실행할 때 HUD가 숨겨진 채 남지 않게


def _restore_hud_stats():
    settings = carb.settings.get_settings()
    for key, val in _hud_saved.items():
        if val is None:
            settings.destroy_item(key)
        else:
            settings.set(key, val)
    _hud_saved.clear()


async def _hide_hud_stats(frames=3):
    """모든 뷰포트의 HUD에서 HUD_HIDDEN 항목을 끈다 (Display 메뉴 > Heads Up Display 체크 해제와 같음)."""
    app = omni.kit.app.get_app()
    for _ in range(frames):  # 시작 직후엔 뷰포트 창이 아직 없을 수 있음
        await app.next_update_async()
    ids = set()
    try:
        from omni.kit.viewport.window import get_viewport_window_instances
        ids = {w.viewport_api.id for w in get_viewport_window_instances() if w.viewport_api}
    except Exception:
        pass
    if not ids:
        try:
            from omni.kit.viewport.utility import get_active_viewport
            vp = get_active_viewport()
            if vp is not None:
                ids.add(vp.id)
        except Exception:
            pass
    settings = carb.settings.get_settings()
    for vp_id in ids:
        for key in HUD_HIDDEN.values():
            path = f"/persistent/app/viewport/{vp_id}/hud/{key}/visible"
            if path not in _hud_saved:
                _hud_saved[path] = settings.get(path)
            settings.set(path, False)
    carb.log_info(f"[llm.scene.agent] HUD off {list(HUD_HIDDEN)} on {sorted(ids)}")


_TOOL_STATUS = {
    "run_python": "코드 실행 중...",
    "search_api": "API 문서 찾는 중...",
    "get_doc": "API 문서 읽는 중...",
    "get_scene_summary": "장면 살펴보는 중...",
    "get_prim_info": "객체 정보 확인 중...",
    "find_prims": "객체 찾는 중...",
    "read_console": "콘솔 로그 확인 중...",
    "get_simready_assets": "SimReady 에셋 확인 중...",
    "viewport": "뷰포트 카메라 이동 중...",
    "get_inspection_schedule": "점검 일정 계산 중...",
    "record_inspection": "점검 기록 중...",
    "find_nozzles": "배관 연결점 확인 중...",
    "route_pipes": "Pipe Router로 배관 경로 계산 중...",
}


def _status_text(log_text):
    """에이전트 로그 한 건을 사용자에게 보여줄 짧은 한 줄로 바꾼다 (결과 로그는 None)."""
    if log_text.startswith("[코드 실행]"):
        return _TOOL_STATUS["run_python"]
    if log_text.startswith("[도구]"):
        name = log_text[len("[도구]"):].strip().split(" ", 1)[0]
        return _TOOL_STATUS.get(name, f"{name} 실행 중...")
    if log_text.startswith("[결과]"):
        return "결과 확인 중..."
    return None


class _ImeSwitcher:
    """입력창을 떠나면 IME를 영문으로, 다시 들어오면 떠날 때의 모드(보통 한글)로 되돌린다.
    한글 상태로 뷰포트 단축키(W/A/S/D/F 등)가 안 먹히는 문제 해결용. Windows 전용."""
    _WM_IME_CONTROL = 0x0283
    _IMC_GETCONVERSIONMODE = 0x0001
    _IMC_SETCONVERSIONMODE = 0x0002
    _IME_CMODE_NATIVE = 0x0001  # 1 = 한글, 0 = 영문

    def __init__(self):
        self._saved = None
        self._left = False  # 이미 영문으로 바꿔 둔 상태면 저장값을 덮어쓰지 않음
        self._ok = sys.platform == "win32"
        if self._ok:
            try:
                import ctypes
                self._user32 = ctypes.windll.user32
                self._imm32 = ctypes.windll.imm32
                self._imm32.ImmGetDefaultIMEWnd.restype = ctypes.c_void_p
                self._imm32.ImmGetDefaultIMEWnd.argtypes = [ctypes.c_void_p]
                self._user32.GetForegroundWindow.restype = ctypes.c_void_p
                self._user32.SendMessageW.restype = ctypes.c_ssize_t
                self._user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                                      ctypes.c_size_t, ctypes.c_ssize_t]
            except Exception as e:
                carb.log_warn(f"[llm.scene.agent] IME 자동 전환 비활성: {e}")
                self._ok = False

    def _ime_wnd(self):
        hwnd = self._user32.GetForegroundWindow()
        return self._imm32.ImmGetDefaultIMEWnd(hwnd) if hwnd else None

    def to_english(self, *_):
        if not self._ok:
            return
        try:
            ime = self._ime_wnd()
            if ime:
                cur = self._user32.SendMessageW(ime, self._WM_IME_CONTROL, self._IMC_GETCONVERSIONMODE, 0)
                if not self._left:
                    self._saved = cur
                    self._left = True
                if cur & self._IME_CMODE_NATIVE:
                    self._user32.SendMessageW(ime, self._WM_IME_CONTROL, self._IMC_SETCONVERSIONMODE,
                                              cur & ~self._IME_CMODE_NATIVE)
        except Exception as e:
            carb.log_warn(f"[llm.scene.agent] IME 영문 전환 실패: {e}")

    def restore(self, *_):
        self._left = False
        if not self._ok or self._saved is None:
            return
        try:
            ime = self._ime_wnd()
            if ime:
                self._user32.SendMessageW(ime, self._WM_IME_CONTROL, self._IMC_SETCONVERSIONMODE, self._saved)
        except Exception as e:
            carb.log_warn(f"[llm.scene.agent] IME 복원 실패: {e}")


class Extension(omni.ext.IExt):
    def on_startup(self, ext_id):
        console_log.start()  # 콘솔(carb 로그)을 지금부터 모아 LLM이 읽을 수 있게
        self._window = None
        self._enter = None
        self._llm = None
        self._llm_error = None
        try:
            self._llm = _import_llm_client(ext_id)
        except Exception as e:  # 경로·인증서 문제여도 창은 띄우고 원인을 보여준다
            self._llm_error = f"{type(e).__name__}: {e}"
            carb.log_error(f"[llm.scene.agent] llm_client import 실패: {self._llm_error}")
        self._history = []
        self._busy = False
        self._thinking = None
        self._status_base = ""
        self._dots = 1
        self._scroll_pending = False
        self._last_label = None
        self._stream_label = None
        self._stream_text = ""
        self._stream_flush_pending = False
        self._answer_label = None
        self._run_task = None  # 진행 중인 LLM 요청 (중지 버튼·확장 재로드 시 취소)
        self._user_stopped = False  # 중지 버튼으로 취소했는지 (재로드 취소와 구분)
        self._build_ui()
        if self._llm is None:
            self._add_msg("error", self._llm_unavailable_text())
        # 지금 장면과, 이후 새로 열리는 장면마다 near clipping 적용
        import omni.usd
        asyncio.ensure_future(_apply_near_clip())
        asyncio.ensure_future(_hide_hud_stats(frames=10))
        self._stage_sub = omni.usd.get_context().get_stage_event_stream().create_subscription_to_pop(
            self._on_stage_event, name="llm.scene.agent near clip")

    def _on_stage_event(self, event):
        import omni.usd
        if event.type == int(omni.usd.StageEventType.OPENED):
            asyncio.ensure_future(_apply_near_clip())
            asyncio.ensure_future(_hide_hud_stats())

    def on_shutdown(self):
        # 진행 중인 요청을 취소: 안 하면 코루틴이 이 객체를 붙잡아 "still alive" 경고가 나고,
        # Kit이 __dict__를 비운 뒤에도 스트리밍 콜백이 불려 AttributeError가 쏟아진다.
        if getattr(self, "_run_task", None) is not None:
            self._run_task.cancel()
            self._run_task = None
        console_log.stop()
        try:
            _restore_hud_stats()
        except Exception as e:
            carb.log_warn(f"[llm.scene.agent] HUD 설정 복원 실패: {e}")
        self._stage_sub = None
        if self._enter is not None:
            self._enter.stop()
        if getattr(self, "_guard_task", None) is not None:
            self._guard_task.cancel()
            self._guard_task = None
        if getattr(self, "_mouse_sub", None) is not None:
            self._carb_input.unsubscribe_to_mouse_events(self._mouse, self._mouse_sub)
            self._mouse_sub = None
        if self._window:
            self._window.destroy()
            self._window = None

    # ------------------------------------------------------------ UI
    def _build_ui(self):
        s = UI_SCALE
        self._font = round((carb.settings.get_settings().get("/app/font/size") or 14) * s)
        style = {
            "Label": {"font_size": self._font},
            "Button.Label": {"font_size": self._font},
            "Field": {"font_size": self._font},
        }
        self._window = ui.Window("LLM Scene Agent", width=int(520 * s), height=int(600 * s))
        # 하단 Content 브라우저와 같은 영역에 탭으로 붙이고, 이 탭을 앞에 보여줌
        # (Content 창이 아직 없으면 생길 때 붙음 = deferred)
        self._window.deferred_dock_in("Content", ui.DockPolicy.CURRENT_WINDOW_IS_ACTIVE)
        with self._window.frame:
            with ui.VStack(spacing=int(6 * s), style=style):
                # 대화 내용
                with ui.ScrollingFrame(
                    horizontal_scrollbar_policy=ui.ScrollBarPolicy.SCROLLBAR_ALWAYS_OFF,
                    vertical_scrollbar_policy=ui.ScrollBarPolicy.SCROLLBAR_AS_NEEDED,
                ) as self._scroll:
                    with ui.VStack(spacing=int(6 * s), height=0):
                        self._chat = ui.VStack(spacing=int(6 * s), height=0)
                        # '생각 중' 상태 줄 자리: 대화 내용 바로 아래에 하나만 두고 내용만 바꾼다
                        self._status_frame = ui.Frame(height=0)
                # 입력창 + 버튼
                ui.Label("Enter: 전송   Shift+Enter: 줄바꿈", height=int(18 * s),
                         style={"font_size": round(self._font * 0.7), "color": _TOOL_COLOR})
                with ui.HStack(height=int(60 * s), spacing=int(6 * s)):
                    self._input = ui.StringField(multiline=True)
                    with ui.VStack(width=int(110 * s), spacing=int(4 * s)):
                        self._send_btn = ui.Button("전송", clicked_fn=self._on_send_btn)
                        self._reset_btn = ui.Button("초기화", clicked_fn=self._on_reset, tooltip="대화 기록 지우기")

        self._enter = _EnterWatcher(self._send, self._input.model.get_value_as_string)
        self._input.model.add_begin_edit_fn(self._enter.start)
        self._input.model.add_end_edit_fn(self._enter.stop)
        # 입력창 포커스가 빠지면(뷰포트 클릭 등) 영문으로, 다시 들어오면 한글로 복원
        self._ime = _ImeSwitcher()
        self._input.model.add_begin_edit_fn(self._ime.restore)
        self._input.model.add_end_edit_fn(self._ime.to_english)
        # 우클릭/휠클릭(뷰포트 카메라 조작) 또는 입력창 밖 좌클릭이 눌리는 순간 바로 영문 전환
        self._input_hovered = False
        self._input.set_mouse_hovered_fn(lambda h: setattr(self, "_input_hovered", h))
        self._carb_input = carb.input.acquire_input_interface()
        self._mouse = omni.appwindow.get_default_app_window().get_mouse()
        self._mouse_sub = self._carb_input.subscribe_to_mouse_events(self._mouse, self._on_mouse)
        # 마우스가 뷰포트 위에 있으면 입력 상태 해제 (매 프레임 위치 검사)
        self._editing = False
        self._input.model.add_begin_edit_fn(lambda *_: setattr(self, "_editing", True))
        self._input.model.add_end_edit_fn(lambda *_: setattr(self, "_editing", False))
        self._vp_locked = False
        self._guard_task = asyncio.ensure_future(self._viewport_guard(weakref.ref(self)))
        self._add_msg("bot", "무엇을 도와드릴까요? 예: '지금 장면에 뭐가 있어?'")

    # ------------------------------------------------ 뷰포트 hover → 입력 해제
    @staticmethod
    def _inside(win, x, y):
        try:
            if win is None or not win.visible:
                return False
            if win.docked and not win.is_selected_in_dock():
                return False  # 뒤에 가려진 탭
            return (win.position_x <= x < win.position_x + win.width
                    and win.position_y <= y < win.position_y + win.height)
        except Exception:
            return False

    @staticmethod
    def _viewport_windows():
        try:
            from omni.kit.viewport.window import get_viewport_window_instances
            wins = list(get_viewport_window_instances())
            if wins:
                return wins
        except Exception:
            pass
        try:
            from omni.kit.viewport.utility import get_active_viewport_window
            w = get_active_viewport_window()
            return [w] if w is not None else []
        except Exception:
            return []

    def _mouse_over_viewport(self):
        p = self._carb_input.get_mouse_coords_pixel(self._mouse)
        dpi = ui.Workspace.get_dpi_scale() or 1.0
        x, y = p.x / dpi, p.y / dpi  # 픽셀 → omni.ui 좌표
        if self._inside(self._window, x, y):
            return False  # 대화창이 뷰포트 위에 떠 있는 경우
        return any(self._inside(w, x, y) for w in self._viewport_windows())

    @staticmethod
    async def _viewport_guard(ext_ref):
        """매 프레임 _guard_tick 호출. self를 weakref로만 들고 있어야 확장 재로드 때
        Kit이 'extension object is still alive' 경고를 내지 않는다 (cancel은 다음 프레임에야 반영됨)."""
        app = omni.kit.app.get_app()
        while True:
            await app.next_update_async()
            ext = ext_ref()
            if ext is None or not ext._alive():
                return
            ext._guard_tick()
            del ext  # await 동안 강한 참조를 들고 있지 않도록

    def _guard_tick(self):
        try:
            over_vp = self._mouse_over_viewport()
        except Exception:
            return
        if over_vp and self._editing and not self._vp_locked:
            # 뷰포트로 들어오는 순간 입력 해제 + 잠시 비활성화해 키 입력이 들어가지 않게
            self._vp_locked = True
            self._leave_input()
            self._input.enabled = False
        elif not over_vp and self._vp_locked:
            self._vp_locked = False
            self._input.enabled = True

    def _on_mouse(self, e):
        M = carb.input.MouseEventType
        if e.type in (M.RIGHT_BUTTON_DOWN, M.MIDDLE_BUTTON_DOWN) or (
                e.type == M.LEFT_BUTTON_DOWN and not self._input_hovered):
            self._leave_input()
        return True  # 이벤트는 그대로 다른 곳(뷰포트 등)에 전달

    def _leave_input(self):
        """입력창 포커스를 풀고 IME를 영문으로 → 뷰포트 단축키가 바로 동작."""
        try:
            self._input.focus_keyboard(False)
        except Exception:
            pass
        self._editing = False
        self._enter.stop()  # end_edit가 안 오더라도 뷰포트에서 Enter가 전송되지 않게
        self._ime.to_english()

    def _add_msg(self, kind, text):
        """kind: user / bot / tool / error. 추가한 위젯을 반환."""
        pad = int(8 * UI_SCALE)
        text = agent.plain_text(text)  # glyphs missing from the Korean font would show as "?"
        with self._chat:
            if kind in ("user", "bot"):
                bg = _USER_BG if kind == "user" else _BOT_BG
                with ui.HStack(height=0) as row:
                    if kind == "user":
                        ui.Spacer(width=ui.Percent(15))
                    with ui.ZStack(height=0):
                        ui.Rectangle(style={"background_color": bg, "border_radius": 6})
                        with ui.HStack(height=0):
                            ui.Spacer(width=pad)
                            with ui.VStack(height=0):
                                ui.Spacer(height=pad)
                                self._last_label = ui.Label(text, word_wrap=True, height=0)
                                ui.Spacer(height=pad)
                            ui.Spacer(width=pad)
                    if kind == "bot":
                        ui.Spacer(width=ui.Percent(15))
            else:
                color = _ERR_COLOR if kind == "error" else _TOOL_COLOR
                row = self._last_label = ui.Label(text, word_wrap=True, height=0,
                                                  style={"color": color, "font_size": round(self._font * 0.75)})
        self._request_scroll()
        return row

    def _request_scroll(self):
        """맨 아래로 스크롤 예약 (스트리밍 중 조각마다 불려도 한 번만 실행)."""
        if not self._scroll_pending:
            self._scroll_pending = True
            asyncio.ensure_future(self._scroll_to_bottom())

    async def _scroll_to_bottom(self):
        app = omni.kit.app.get_app()
        try:
            for _ in range(2):  # 레이아웃이 계산된 뒤에 맨 아래로
                await app.next_update_async()
            self._scroll.scroll_y = self._scroll.scroll_y_max
        finally:
            self._scroll_pending = False

    # ------------------------------------------------------------ 스트리밍
    def _alive(self):
        """on_shutdown 뒤 Kit이 __dict__를 비우면 False (늦게 도착한 스트리밍 콜백 무시용)."""
        return "_chat" in self.__dict__

    def _set_status(self, base):
        if not self._alive():
            return
        if self._thinking is not None and self._status_base != base:
            self._status_base = base
            self._thinking.text = base + "." * self._dots

    def _on_stream_thinking(self, _piece):
        self._set_status("생각 중")

    def _on_stream_text(self, piece):
        """답변 조각이 올 때마다 말풍선에 이어 붙인다 (글자가 처음 나올 때 말풍선 생성).
        서버가 도구만 부르는 회차에도 content로 빈 줄("\\n\\n")을 보낼 수 있다: 공백뿐이면 말풍선을 만들지 않는다."""
        if not self._alive():
            return
        self._stream_text += piece
        if self._stream_label is None:
            if not self._stream_text.strip():
                return
            self._add_msg("bot", "")
            self._stream_label = self._last_label
        self._set_status("답변 작성 중")
        # 조각마다 전체 텍스트를 다시 그리면 긴 답변에서 화면이 버벅인다: 프레임당 한 번만 갱신
        if not self._stream_flush_pending:
            self._stream_flush_pending = True
            asyncio.ensure_future(self._flush_stream_next_frame())

    def _flush_stream(self):
        """지금까지 받은 답변을 말풍선에 반영."""
        if self._alive() and self._stream_label is not None:
            self._stream_label.text = agent.plain_text(self._stream_text.lstrip())  # 서버가 앞에 빈 줄을 붙여 보냄
            self._request_scroll()

    async def _flush_stream_next_frame(self):
        try:
            await omni.kit.app.get_app().next_update_async()
        finally:
            if self._alive():
                self._stream_flush_pending = False
        self._flush_stream()

    def _show_status(self, text):
        """대화 내용 아래의 상태 줄을 만든다 (이미 있으면 교체)."""
        self._status_frame.clear()
        with self._status_frame:
            self._thinking = ui.Label(text, word_wrap=True, height=0,
                                      style={"color": _TOOL_COLOR, "font_size": round(self._font * 0.75)})
        self._request_scroll()

    def _hide_status(self):
        self._status_frame.clear()
        self._thinking = None

    async def _complete(self, messages, **kwargs):
        """agent.run_agent에 넘기는 LLM 호출: 스트리밍으로 받으면서 화면에 바로 표시."""
        self._stream_label = None  # 회차마다 새 말풍선
        self._stream_text = ""
        msg = await self._llm.complete_stream(
            messages, on_text=self._on_stream_text, on_thinking=self._on_stream_thinking, **kwargs)
        self._flush_stream()  # 마지막 프레임 갱신을 기다리지 않고 이 회차 말풍선을 마무리
        if not msg.get("tool_calls"):
            self._answer_label = self._stream_label  # 최종 답변이 이미 화면에 나와 있음
        return msg

    def _tool_log(self, text):
        """작업 과정은 콘솔 로그에만 남기고, 대화창에는 '생각 중' 한 줄만 최신 작업으로 바꿔 보여준다."""
        carb.log_info(f"[llm.scene.agent] {text}")
        if not self._alive():
            return
        status = _status_text(text)
        if status and self._thinking is not None:
            self._status_base = status.rstrip(".")
            self._thinking.text = self._status_base + "." * self._dots

    async def _animate_dots(self):
        """'생각 중' 줄 끝의 점을 0.3초마다 하나씩 늘린다 (. → .. → ... → . 반복)."""
        try:
            while self._alive() and self._thinking is not None:
                await asyncio.sleep(0.3)
                if not self._alive() or self._thinking is None:
                    break
                self._dots = self._dots % 3 + 1
                self._thinking.text = self._status_base + "." * self._dots
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------ 동작
    def _llm_unavailable_text(self):
        return (f"LLM 클라이언트(llm-client)를 불러오지 못했습니다: {self._llm_error}\n"
                "llm-client 폴더 위치(환경 변수 LLM_CLIENT_DIR)와 그 안의 llm_client.py를 확인한 뒤 Isaac Sim을 다시 시작하세요.")

    def _on_send_btn(self):
        """실행 중에는 '중지', 아니면 '전송'. (Enter는 실행 중에도 중지하지 않는다)"""
        if self._busy:
            self._stop()
        else:
            self._send()

    def _stop(self):
        """진행 중인 요청을 취소한다. LLM 연결은 llm_client가 바로 닫아 서버 생성도 멈춘다."""
        if self._run_task is not None and not self._run_task.done():
            self._user_stopped = True
            self._send_btn.enabled = False  # 취소가 반영될 때까지 중복 클릭 방지
            self._set_status("중지하는 중")
            self._run_task.cancel()

    def _send(self, entered=None):
        """전송 버튼 또는 Enter. entered: Enter로 들어간 줄바꿈을 뺀 입력값 (버튼이면 None)."""
        if entered is not None and entered != self._input.model.get_value_as_string():
            self._input.model.set_value(entered)  # 전송하지 못해도 입력창에 빈 줄이 쌓이지 않게
        text = self._input.model.get_value_as_string().strip()
        if not text or self._busy:
            return
        if self._llm is None:
            self._add_msg("error", self._llm_unavailable_text())
            return
        self._input.model.set_value("")
        self._leave_input()  # 보내고 나면 바로 뷰포트 조작 가능하도록
        self._run_task = asyncio.ensure_future(self._run(text))

    async def _run(self, text):
        self._busy = True
        self._user_stopped = False
        self._send_btn.text = "중지"
        self._send_btn.tooltip = "진행 중인 요청 멈추기"
        self._reset_btn.enabled = False  # 실행 중 초기화하면 run_agent가 쓰는 대화 기록이 깨짐
        history_before = list(self._history)  # 중지하면 이 질문 이전 상태로 되돌림
        self._add_msg("user", text)
        self._status_base = "생각 중"
        self._dots = 1
        self._show_status(self._status_base + ".")
        dots_task = asyncio.ensure_future(self._animate_dots())
        self._answer_label = None
        # 스트리밍을 지원하는 llm_client면 글자가 나오는 대로 표시, 아니면 기존처럼 한 번에
        complete = self._complete if hasattr(self._llm, "complete_stream") else self._llm.complete
        # 지난 답 이후 시뮬레이션·사용자 조작으로 콘솔에 오류가 쌓였으면 LLM에게만 한 줄 알림
        note = console_log.new_since_last_turn()
        try:
            answer = await agent.run_agent(
                f"{text}\n\n{note}" if note else text, complete, scene_tools.TOOL_DEFS, scene_tools.execute_tool,
                history=self._history, log=self._tool_log,
            )
            if not answer.strip():
                # 빈 답은 기록에서 빼서 다음 질문 때 모델이 빈 답을 따라 하지 않게
                if self._history and self._history[-1].get("role") == "assistant" \
                        and not (self._history[-1].get("content") or "").strip():
                    self._history.pop()
                self._add_msg("error", "답변이 비어 있습니다. 다시 질문하거나 질문을 바꿔 보세요.")
            elif self._answer_label is not None:
                self._answer_label.text = agent.plain_text(answer.strip())  # 스트리밍된 말풍선을 최종 답으로 확정
            else:
                self._add_msg("bot", answer)
        except asyncio.CancelledError:
            if not (self._alive() and self._user_stopped):
                raise  # 확장 재로드·종료로 취소됨
            # 도구 호출 도중 멈추면 기록이 '도구 호출 + 결과 없음' 상태로 남아 다음 요청이 서버 오류가 난다
            self._history[:] = history_before
            self._add_msg("error", "중지했습니다. 이 질문은 대화 기록에서 뺐습니다. "
                                   "멈추기 전에 실행된 코드가 있으면 장면은 이미 바뀌었을 수 있습니다.")
        except Exception as e:
            if self._alive():
                self._add_msg("error", f"오류: {type(e).__name__}: {e}")
        finally:
            dots_task.cancel()
            if self._alive():  # 확장이 재로드되어 취소됐으면 UI는 이미 사라졌다
                console_log.end_turn()
                self._run_task = None
                self._hide_status()
                self._busy = False
                self._user_stopped = False
                self._send_btn.text = "전송"
                self._send_btn.tooltip = ""
                self._send_btn.enabled = True
                self._reset_btn.enabled = True

    def _on_reset(self):
        if self._busy:  # 버튼이 꺼져 있어도 한 번 더 막음
            return
        self._history.clear()
        scene_tools.reset()  # also forget variables defined by earlier run_python calls
        self._chat.clear()
        self._add_msg("bot", "대화 기록을 지웠습니다. 새로 시작하세요.")
