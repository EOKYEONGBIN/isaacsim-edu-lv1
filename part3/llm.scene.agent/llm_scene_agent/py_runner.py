"""Run LLM-written Python inside the running Isaac Sim (Kit) process.

Same approach as Isaac Sim 6.2's isaacsim.code_editor.python_server:
- code is compiled with top-level ``await`` allowed;
- it runs from a plain loop callback, never as the "current asyncio Task", so sync calls such as
  ``app_utils.update_app()`` and awaits such as ``await app_utils.update_app_async()`` both work;
- the namespace persists between calls (variables defined in one call are usable in the next).

The environment is trusted (education PC), so there is no sandbox: the code can do anything Kit can.
"""
import ast
import asyncio
import contextlib
import inspect
import io
import re
import traceback

MAX_OUT = 6000  # characters of stdout/stderr returned to the LLM

# Pre-imported into the namespace. Each line is tried separately so one missing extension
# does not break the rest.
_PRELUDE = [
    "import math, json, os",
    "import numpy as np",
    "import carb",
    "import omni, omni.usd, omni.kit.app, omni.kit.commands, omni.timeline",
    "from pxr import Usd, UsdGeom, UsdPhysics, UsdShade, UsdLux, Gf, Sdf, Vt",
    "import isaacsim.core.experimental.utils.stage as stage_utils",
    "import isaacsim.core.experimental.utils.prim as prim_utils",
    "import isaacsim.core.experimental.utils.xform as xform_utils",
    "import isaacsim.core.experimental.utils.bounds as bounds_utils",
    "import isaacsim.core.experimental.utils.app as app_utils",
    "import isaacsim.core.experimental.utils.physics as physics_utils",
    "import isaacsim.core.experimental.utils.transform as transform_utils",
    "from isaacsim.core.experimental.prims import XformPrim, RigidPrim, GeomPrim, Articulation",
    "from isaacsim.core.experimental.objects import Cube, Sphere, Cylinder, Cone, Capsule, Plane, GroundPlane, Mesh",
    "from isaacsim.core.experimental.objects import DistantLight, DomeLight, SphereLight, RectLight, DiskLight, CylinderLight, Camera",
    "from isaacsim.core.experimental.materials import PreviewSurfaceMaterial, OmniPbrMaterial, OmniGlassMaterial, RigidBodyMaterial",
    "import isaacsim.core.experimental.utils.semantics as semantics_utils",
    "from omni.kit.viewport.utility import get_active_viewport, capture_viewport_to_file",
    "from isaacsim.core.simulation_manager import SimulationManager",
    "from isaacsim.core.rendering_manager import ViewportManager",
    "from isaacsim.storage.native import get_assets_root_path",
]

EXTRA_NAMES = {}  # extra helpers injected by scene_tools (e.g. get_prim_info)
_ns = None
_prelude_errors = []


def reset_namespace():
    """Drop all variables from previous calls (UI "초기화" button)."""
    global _ns
    _ns = None


def _namespace():
    global _ns
    if _ns is None:
        _ns = {"__name__": "__llm_agent__", "__builtins__": __builtins__}
        _prelude_errors.clear()
        for line in _PRELUDE:
            try:
                exec(line, _ns)  # noqa: S102 - trusted, fixed import lines
            except Exception as e:
                _prelude_errors.append(f"{line} -> {type(e).__name__}: {e}")
        if _prelude_errors:
            import carb
            carb.log_warn("[llm.scene.agent] run_python 사전 import 실패 (해당 이름은 사용 불가):\n  "
                          + "\n  ".join(_prelude_errors))
        _ns.update(EXTRA_NAMES)
    # always hand the code the stage that is open right now
    _ns["stage"] = omni_stage()
    return _ns


def omni_stage():
    import omni.usd
    return omni.usd.get_context().get_stage()


def preloaded_names():
    ns = _namespace()
    return sorted(k for k in ns if not k.startswith("_") and k not in ("math", "json", "os"))


def _clip(text):
    if len(text) <= MAX_OUT:
        return text
    half = MAX_OUT // 2
    return text[:half] + f"\n... ({len(text) - MAX_OUT} chars omitted) ...\n" + text[-half:]


def _compile(source):
    """Compile so that a trailing expression's value is kept in ``__last__`` (like a notebook)."""
    flags = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
    tree = compile(source, "<llm>", "exec", flags | ast.PyCF_ONLY_AST, dont_inherit=True)
    has_value = bool(tree.body) and isinstance(tree.body[-1], ast.Expr)
    if has_value:
        last = tree.body[-1]
        tree.body[-1] = ast.copy_location(
            ast.Assign(targets=[ast.Name("__last__", ast.Store())], value=last.value), last)
        ast.fix_missing_locations(tree)
    return compile(tree, "<llm>", "exec", flags, dont_inherit=True), has_value


def _attr_hint(exc):
    """For "X has no attribute Y": the real members of X closest to Y (the LLM guesses pxr / 6.2 method names)."""
    obj = getattr(exc, "obj", None) if isinstance(exc, AttributeError) else None
    name = getattr(exc, "name", None)
    if obj is None or not name:
        return None
    try:
        import difflib
        members = [m for m in dir(obj) if not m.startswith("_")]
        close = difflib.get_close_matches(name, members, n=6, cutoff=0.45)
        words = [w for w in re.findall(r"[A-Z]?[a-z]+", name) if len(w) > 2]  # GetAppliedAPIs -> Applied, APIs...
        related = [m for m in members if any(w.lower() in m.lower() for w in words) and m not in close][:8]
        kind = obj.__name__ if inspect.isclass(obj) or inspect.ismodule(obj) else type(obj).__name__
        module = getattr(obj if inspect.isclass(obj) else type(obj), "__module__", "")
        return {"object": f"{module}.{kind}".strip("."), "missing": name, "closest": close, "related": related,
                "next": "Use one of these real members, or get_doc on the type. Do not guess another name."}
    except Exception:
        return None


def _error_text(exc):
    tb = traceback.format_exception(type(exc), exc, exc.__traceback__)
    # keep only frames from the LLM code and the library frames right after it
    text = "".join(tb)
    return _clip(text[-3000:] if len(text) > 3000 else text)


LOG_SETTLE_FRAMES = 2  # many Kit/PhysX messages are logged on the next update, not during the call


async def run_python(code, timeout=120.0):
    """Execute ``code`` and return {"ok", "stdout", "result"?, "error"?, "console"?, "console_hints"?}.

    "console" holds the Isaac Sim warnings/errors logged while the code ran: many failures (bad asset path,
    wrong prim, PhysX setup) only show up there, never as an exception.
    """
    from . import code_lint, console_log, scene_diff

    # 1) check against the 6.2 Core Experimental API before touching the scene
    try:
        found = code_lint.lint(code, _namespace())
    except Exception:
        found = {"block": [], "warn": []}
    blocked = code_lint.check(code, _namespace()) if found["block"] else None
    if blocked:
        return blocked

    # 2) run, recording console logs and stage changes
    start = console_log.mark()
    rec = scene_diff.start()
    res = await _run(code, timeout)
    try:
        import omni.kit.app
        for _ in range(LOG_SETTLE_FRAMES):
            await omni.kit.app.get_app().next_update_async()
    except Exception:
        pass
    if found["block"] or found["warn"]:  # block only reaches here with "# nolint"
        res["lint"] = found["block"] + found["warn"]
    if res.get("error"):
        hints = code_lint.error_hints(res["error"])
        if hints:
            res["fix_hints"] = hints
        if _prelude_errors and "NameError" in res["error"]:  # a pre-imported name may be missing
            res["prelude_errors"] = list(_prelude_errors)
    logs = console_log.collect(start)
    if logs:
        if res.get("ok") and any(line.startswith(("E ", "F ")) for line in logs["console"]):
            res["warning"] = ("No Python exception, but Isaac Sim logged errors while this code ran: "
                              "the change may NOT have taken effect. Check console, fix, and verify.")
        res.update(logs)
    if rec is not None:
        try:
            res["scene_changes"] = rec.finish() or "none (the stage was not modified)"
        except Exception as e:
            res["scene_changes"] = f"unavailable: {type(e).__name__}"
    # long stdout last: if the agent truncates the result, the important parts survive
    order = ["ok", "warning", "error", "attr_hint", "fix_hints", "prelude_errors", "lint", "console", "console_hints", "scene_changes", "result",
             "stdout"]
    return {k: res[k] for k in order if k in res}


async def _run(code, timeout):
    loop = asyncio.get_event_loop()
    done = loop.create_future()
    out = io.StringIO()
    state = {"cancel": False}

    def finish(ok, value=None, exc=None):
        if done.done():
            return
        res = {"ok": ok, "stdout": _clip(out.getvalue())}
        if ok and value is not None:
            res["result"] = _clip(repr(value))
        if exc is not None:
            res["error"] = _error_text(exc)
            hint = _attr_hint(exc)
            if hint:
                res["attr_hint"] = hint
        done.set_result(res)

    def last_value(ns, has_value):
        return ns.pop("__last__", None) if has_value else None

    def start():
        ns = _namespace()
        try:
            code_obj, has_value = _compile(code)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                ret = eval(code_obj, ns)  # noqa: S307 - trusted environment by design
        except SystemExit as e:
            return finish(False, exc=RuntimeError(f"SystemExit({e.code}) blocked: do not exit the app"))
        except BaseException as e:
            return finish(False, exc=e)
        if not (inspect.CO_COROUTINE & code_obj.co_flags) or not asyncio.iscoroutine(ret):
            return finish(True, last_value(ns, has_value))
        drive(ret, ns, has_value)

    def drive(coro, ns, has_value):
        def step(value=None, exc=None):
            if state["cancel"]:
                coro.close()
                return
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    yielded = coro.throw(exc) if exc is not None else coro.send(value)
            except StopIteration:
                return finish(True, last_value(ns, has_value))
            except SystemExit as e:
                return finish(False, exc=RuntimeError(f"SystemExit({e.code}) blocked: do not exit the app"))
            except BaseException as e:
                return finish(False, exc=e)
            if isinstance(yielded, asyncio.Future):
                yielded.add_done_callback(on_future)
            else:
                loop.call_soon(step)

        def on_future(fut):
            try:
                value = fut.result()
            except BaseException as e:
                loop.call_soon(step, None, e)
            else:
                loop.call_soon(step, value)

        loop.call_soon(step)

    loop.call_soon(start)
    try:
        return await asyncio.wait_for(asyncio.shield(done), timeout)
    except asyncio.CancelledError:
        state["cancel"] = True  # 중지 버튼·확장 재로드: shield 안에서 돌던 코드도 다음 await에서 멈춤
        raise
    except asyncio.TimeoutError:
        state["cancel"] = True
        return {"ok": False, "stdout": _clip(out.getvalue()),
                "error": f"TimeoutError: no result after {timeout:.0f}s (stopped). Avoid long blocking loops."}
