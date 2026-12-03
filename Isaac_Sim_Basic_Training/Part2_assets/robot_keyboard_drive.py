"""
로봇 방향키 운전 스크립트 (Carter · Jackal 등 좌우 바퀴 구동 로봇) (Isaac Sim Python Scripting / BehaviorScript)

사용법
  1) Stage 패널에서 로봇 최상위 프림 선택 (예: jackal)
  2) 우클릭 > Add > Python Scripting
  3) Property 패널 > Python Scripting > Script 경로에 이 파일 지정
  4) 씬 저장 → 이후 Play만 누르면 방향키로 운전

조작
  ↑ 전진 / ↓ 후진 / ← 좌회전 / → 우회전 (동시 입력 가능)
  ※ 키 입력 전 뷰포트를 한 번 클릭해 포커스를 주세요.
"""
import carb
import carb.input
import omni.appwindow
import importlib
import sys

# Isaac Sim 버전에 따라 BehaviorScript 위치가 다름 → 순서대로 시도
BehaviorScript = None
for _mod in ("omni.behavior.scripting.core",
             "omni.behavior.scripting.core.scripts",
             "omni.behavior.scripting.core.scripts.behavior_script",
             "omni.kit.scripting"):
    try:
        BehaviorScript = getattr(importlib.import_module(_mod), "BehaviorScript")
        print(f"[RobotDrive] BehaviorScript 로드: {_mod}")
        break
    except Exception:
        pass
if BehaviorScript is None:
    _found = sorted(m for m in sys.modules if "scripting" in m)
    print("[RobotDrive] 오류: BehaviorScript를 찾지 못했습니다. 로드된 scripting 모듈:")
    for m in _found:
        print("   ", m)
    raise ImportError("BehaviorScript not found")
from pxr import UsdPhysics

# ---------------- 실습 환경에 맞게 조절 ----------------
SPEED = 1200.0        # 직진 바퀴 속도 (deg/s) - 느리면 올리기 600 → 1200
TURN = 600.0         # 회전 시 좌우 바퀴 속도 차이 (deg/s) 300 → 600
TURN_SLOWDOWN = 0.3  # 달리면서 꺾을 때 직진 속도를 이 비율로 줄임 (전복 방지)
ACCEL = 2400.0       # 바퀴 속도 변화율 (deg/s^2) - 낮을수록 부드럽게 출발/정지 (튐·전복 방지) 1200 → 2400

# 바퀴 모터 힘 (약하면 올리기)
#   DAMPING_BOOST : 바퀴 조인트 Drive Damping 에 곱할 배수 (1.0 = 원래 값 그대로)
#   MAX_FORCE     : 바퀴 조인트 Drive Max Force (모터 최대 토크 한도)
DAMPING_BOOST = 5.0
MAX_FORCE = 1.0e6
LEFT_SIGN = 1.0      # 전진키에 후진하면 두 값을 -1.0 으로
RIGHT_SIGN = 1.0
# 직진 시 한쪽으로 휘면 보정 (1.0 = 보정 없음)
#   왼쪽으로 휜다 → RIGHT_TRIM 을 0.97, 0.95 ... 로 낮춤
#   오른쪽으로 휜다 → LEFT_TRIM 을 낮춤
LEFT_TRIM = 1.0
RIGHT_TRIM = 1.0
# 바퀴 조인트 자동 탐색: 이름에 "wheel"이 있고 "left" / "right"가 들어간 회전 조인트를 모두 사용
#   Carter  : left_wheel, right_wheel (2륜)
#   Jackal  : front_left_wheel_joint, rear_left_wheel_joint ... (4륜)
#   보조바퀴(rear_wheel, caster 등 left/right가 없는 것)는 자동으로 제외
EXCLUDE_WORDS = ("caster", "pivot")
# --------------------------------------------------------

K = carb.input.KeyboardInput
ARROWS = (K.UP, K.DOWN, K.LEFT, K.RIGHT)


class RobotKeyboardDrive(BehaviorScript):

    def on_init(self):
        self._sub = None
        self._keys = set()
        self._lv = None
        self._rv = None
        self._tl = self._tr = 0.0   # 목표 속도
        self._cl = self._cr = 0.0   # 현재 적용 중인 속도
        print(f"[RobotDrive] 스크립트 로드됨: {self.prim_path}")

    def on_destroy(self):
        self._stop_input()

    # ---------- 시뮬레이션 이벤트 ----------
    def on_play(self):
        print("[RobotDrive] Play 감지")
        root = self.stage.GetPrimAtPath(self.prim_path)
        lefts, rights = self._find_wheels(root)
        if not lefts or not rights:
            print(f"[RobotDrive] 오류: 바퀴 조인트를 찾지 못했습니다 (left={len(lefts)}, right={len(rights)})")
            return
        self._lv = [self._vel_attr(j) for j in lefts]
        self._rv = [self._vel_attr(j) for j in rights]
        for j in lefts + rights:
            self._boost_drive(j)
        self._keys.clear()
        self._set_now(0.0, 0.0)
        self._start_input()
        print("[RobotDrive] 왼쪽 바퀴: " + ", ".join(j.GetName() for j in lefts))
        print("[RobotDrive] 오른쪽 바퀴: " + ", ".join(j.GetName() for j in rights))
        print("[RobotDrive] 방향키 운전 활성화")

    def on_pause(self):
        self._keys.clear()
        self._set_now(0.0, 0.0)

    def on_stop(self):
        self._keys.clear()
        self._set_now(0.0, 0.0)
        self._stop_input()
        self._restore_drive()   # Stop 하면 원래 값으로 복원 (파일에 바뀐 값이 남지 않도록)

    # ---------- 내부 ----------
    def _find_wheels(self, root):
        lefts, rights = [], []
        stack = [root]
        while stack:
            p = stack.pop()
            stack.extend(p.GetChildren())
            if not p.IsA(UsdPhysics.RevoluteJoint):
                continue
            n = p.GetName().lower()
            if "wheel" not in n or any(w in n for w in EXCLUDE_WORDS):
                continue
            if "left" in n:
                lefts.append(p)
            elif "right" in n:
                rights.append(p)
        return lefts, rights

    def _find_joint(self, root, name):
        stack = [root]
        while stack:
            p = stack.pop()
            if p.GetName() == name and p.IsA(UsdPhysics.RevoluteJoint):
                return p
            stack.extend(p.GetChildren())
        return None

    def _vel_attr(self, joint):
        attr = joint.GetAttribute("drive:angular:physics:targetVelocity")
        if not attr or not attr.IsValid():
            attr = UsdPhysics.DriveAPI.Apply(joint, "angular").CreateTargetVelocityAttr()
        return attr

    def _boost_drive(self, joint):
        drive = UsdPhysics.DriveAPI.Apply(joint, "angular")
        damp = drive.GetDampingAttr()
        force = drive.GetMaxForceAttr()
        if not hasattr(self, "_orig"):
            self._orig = {}
        path = str(joint.GetPath())
        if path not in self._orig:
            self._orig[path] = (damp.Get() if damp else None, force.Get() if force else None)
        d0, f0 = self._orig[path]
        base = d0 if d0 else 1.0e4
        drive.CreateStiffnessAttr().Set(0.0)
        drive.CreateDampingAttr().Set(base * DAMPING_BOOST)
        drive.CreateMaxForceAttr().Set(MAX_FORCE)
        print(f"[RobotDrive] {joint.GetName()} Drive: Damping {d0} -> {base * DAMPING_BOOST:.0f}, "
              f"MaxForce {f0} -> {MAX_FORCE:.0f}")

    def _restore_drive(self):
        for path, (d0, f0) in getattr(self, "_orig", {}).items():
            joint = self.stage.GetPrimAtPath(path)
            if not joint:
                continue
            drive = UsdPhysics.DriveAPI(joint, "angular")
            if d0 is not None:
                drive.GetDampingAttr().Set(d0)
            if f0 is not None:
                drive.GetMaxForceAttr().Set(f0)

    def _start_input(self):
        self._stop_input()
        app_window = omni.appwindow.get_default_app_window()
        self._input = carb.input.acquire_input_interface()
        self._kb = app_window.get_keyboard()
        self._sub = self._input.subscribe_to_keyboard_events(self._kb, self._on_key)

    def _stop_input(self):
        if getattr(self, "_sub", None) is not None:
            self._input.unsubscribe_to_keyboard_events(self._kb, self._sub)
            self._sub = None

    def _on_key(self, event, *args, **kwargs):
        if event.input in ARROWS:
            if event.type == carb.input.KeyboardEventType.KEY_PRESS:
                self._keys.add(event.input)
            elif event.type == carb.input.KeyboardEventType.KEY_RELEASE:
                self._keys.discard(event.input)
            self._apply()
        return True

    def _apply(self):
        fwd = (K.UP in self._keys) - (K.DOWN in self._keys)
        turn = (K.LEFT in self._keys) - (K.RIGHT in self._keys)
        speed = SPEED * (TURN_SLOWDOWN if (fwd and turn) else 1.0)
        left = (fwd * speed - turn * TURN) * LEFT_TRIM
        right = (fwd * speed + turn * TURN) * RIGHT_TRIM
        self._tl, self._tr = LEFT_SIGN * left, RIGHT_SIGN * right
        print(f"[RobotDrive] 목표 바퀴 속도 L={self._tl:.0f}, R={self._tr:.0f}")

    def on_update(self, current_time, delta_time):
        # 목표 속도까지 ACCEL 만큼씩 천천히 변화 → 급출발/급회전으로 튀거나 뒤집히지 않게
        if self._lv is None or self._rv is None:
            return
        dt = delta_time if (delta_time and delta_time > 0) else 1.0 / 60.0
        step = ACCEL * min(dt, 0.1)

        def ramp(cur, tgt):
            if abs(tgt - cur) <= step:
                return tgt
            return cur + step if tgt > cur else cur - step

        nl, nr = ramp(self._cl, self._tl), ramp(self._cr, self._tr)
        if nl != self._cl or nr != self._cr:
            self._cl, self._cr = nl, nr
            for a in self._lv:
                a.Set(nl)
            for a in self._rv:
                a.Set(nr)

    def _set_now(self, l, r):
        self._tl = self._cl = l
        self._tr = self._cr = r
        if self._lv is not None and self._rv is not None:
            for a in self._lv:
                a.Set(l)
            for a in self._rv:
                a.Set(r)
