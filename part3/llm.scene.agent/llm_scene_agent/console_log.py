"""Capture Isaac Sim's console (carb log) so the LLM can read it.

Isaac Sim reports many failures only in the console, not as Python exceptions: a missing asset, a wrong
prim path, a PhysX setup problem, a tensor call before play. run_python's stdout does not contain them.
This module keeps a ring buffer of console messages so that
- run_python can attach the warnings/errors logged while the LLM's code ran (collect),
- the LLM can read later logs, e.g. during simulation or after the user's own UI actions (read_console),
- a new turn can mention errors that appeared since the previous turn (new_since_last_turn).

It reads the Kit log file (setting /log/file) instead of registering a Python carb logger
(carb.logging.add_logger). A Python logger makes every C++ thread that logs take the GIL while holding
carb's logger lock; with the main thread holding the GIL and logging (or waiting on that thread) Isaac Sim
freezes. NVIDIA's python_server ships that hook off by default for this reason ("may cause the application
to freeze"). The file is read only from the main thread, on demand: no callback, no extra lock order.
"""
import collections
import itertools
import os
import re
import threading
import time

try:
    import carb
    import carb.settings
except ImportError:  # standalone test without Kit
    carb = None

_LEVELS = {-2: "V", -1: "I", 0: "W", 1: "E", 2: "F"}  # same values as carb.logging.LEVEL_*
WARN, INFO = 0, -1
_FILE_LEVELS = {"Verbose": -2, "Info": -1, "Warning": 0, "Warn": 0, "Error": 1, "Fatal": 2}
# 2026-12-11T05:57:06Z [18,124ms] [Warning] [omni.foo] message
_LINE = re.compile(r"^\S+ \[[\d,.]+\s*m?s\] \[(\w+)\] \[([^\]]*)\] ?(.*)$")

BUFFER = 3000          # messages kept in memory
MAX_LINE = 400         # characters per message sent to the LLM
OWN_SOURCES = ("llm.scene.agent", "llm_scene_agent")  # our own logs: never feed them back

# Pure noise for an LLM operating the scene (rendering/UI chatter). Matched case-insensitively.
NOISE = [
    r"hydratexture", r"\bomni\.kit\.window\.", r"fps\b", r"vsync", r"\bimgui\b",
    r"is deprecated and will be removed",  # API deprecation notices: covered by the system prompt
]

# Known console messages -> what to do. Short, because they go straight to the LLM.
HINTS = [
    (r"tensor entity is not initialized|simulation view is not (created|valid)|physics.*not.*(running|initialized)",
     "Tensor API needs a running simulation: app_utils.play(); await app_utils.update_app_async(steps=10) first."),
    (r"could not open asset|failed to open layer|could not resolve|unresolved reference|cannot open .*\.usd",
     "Asset path is wrong or unreachable. Print the full URL; check spelling/case under get_assets_root_path()."),
    (r"invalid prim|not a valid prim|prim .* does not exist|no prim at path|is not valid",
     "Prim path is wrong. Use find_prims / get_scene_summary to get the exact path."),
    (r"no physics scene|physicsscene.*not found|physics scene.*missing",
     "Add UsdPhysics.Scene.Define(stage, '/World/PhysicsScene') once."),
    (r"cannot be a part of a dynamic body|triangle mesh collision",
     "Dynamic bodies need convex collision: GeomPrim(path).set_collision_approximations(['convexHull'])."),
    (r"missing xformstack reset|nested rigid bod|rigid body .* child of .*rigid body",
     "Rigid body nested under another rigid body: apply the rigid body API on only one level."),
    (r"articulation root|not an articulation",
     "Use the prim that has PhysicsArticulationRootAPI (find with prim_utils.has_api(path, 'PhysicsArticulationRootAPI'))."),
    (r"joint.*(limit|out of range)|target.*outside",
     "Joint target outside limits: check robot.get_dof_limits() (radians / meters)."),
    (r"material.*(not found|failed)|mdl.*(fail|error|not found)",
     "Material/MDL failed: prefer PreviewSurfaceMaterial, check the material path exists."),
]

_noise = re.compile("|".join(NOISE), re.IGNORECASE)
_hints = [(re.compile(p, re.IGNORECASE), h) for p, h in HINTS]

_buf = collections.deque(maxlen=BUFFER)  # (seq, time, level, source, message)
_seq = itertools.count(1)
_last = 0                 # seq of the newest message
_turn_mark = 0            # seq at the end of the previous agent turn
_lock = threading.Lock()  # pure-Python lock, never held while carb logs
_path = None              # Kit log file
_pos = 0                  # bytes of the file already read
_partial = b""            # last line, not finished yet
_open_msg = None          # [level, source, text] of the last message (continuation lines are appended)
MAX_READ = 4 * 1024 * 1024  # per poll: after a huge burst keep only the newest part


def _log_path():
    try:
        p = carb.settings.get_settings().get("/log/file")
        if p and "${" in p:
            import carb.tokens as _tokens  # "as": a bare `import carb.tokens` would make carb local here
            p = _tokens.get_tokens_interface().resolve(p)
        return p if p and os.path.isfile(p) else None
    except Exception:
        return None


def _flush_open():
    global _last, _open_msg
    if _open_msg is None:
        return
    level, src, text = _open_msg
    _open_msg = None
    if level < INFO or not text or src.startswith(OWN_SOURCES):
        return
    _last = next(_seq)
    _buf.append((_last, time.time(), level, src, text.strip()))


def _poll():
    """Read what Kit appended to its log file since the last call (main thread, cheap when nothing new)."""
    global _pos, _partial, _open_msg, _path
    if carb is None:
        return
    with _lock:
        if _path is None:
            _path = _log_path()
            if _path is None:
                return
            _pos = os.path.getsize(_path)  # like the old hook: only what is logged from now on
            return
        try:
            size = os.path.getsize(_path)
            if size < _pos:  # file replaced
                _pos, _partial, _open_msg = 0, b"", None
            if size == _pos:
                return
            start = max(_pos, size - MAX_READ)
            if start != _pos:
                _partial, _open_msg = b"", None
            # share mode: Kit keeps the file open for writing
            with open(_path, "rb") as f:
                f.seek(start)
                data = f.read(size - start)
            _pos = start + len(data)
        except OSError:
            return
        lines = (_partial + data).split(b"\n")
        _partial = lines.pop()  # unfinished line: wait for the rest
        for raw in lines:
            line = raw.decode("utf-8", "replace").rstrip("\r")
            m = _LINE.match(line)
            if m:
                _flush_open()
                level = _FILE_LEVELS.get(m.group(1))
                _open_msg = [level, m.group(2), m.group(3)] if level is not None else None
            elif _open_msg is not None and line.strip():
                _open_msg[2] += "\n" + line  # multi-line message (traceback etc.)
        _flush_open()


def start():
    """Extension startup: remember where the log file is now; later messages are collected."""
    global _path
    _path = None
    _poll()


def stop():
    global _path, _partial, _open_msg
    _path, _partial, _open_msg = None, b"", None


def mark():
    """Current position; pass it to collect() later to get only what was logged after it."""
    _poll()
    return _last


def _entries(since=0, min_level=WARN, contains=None):
    _poll()
    with _lock:
        items = [e for e in _buf if e[0] > since and e[2] >= min_level]
    if contains:
        words = [w.lower() for w in (contains if isinstance(contains, (list, tuple)) else [contains])]
        items = [e for e in items if any(w in (e[3] + " " + e[4]).lower() for w in words)]
    return [e for e in items if not _noise.search(e[4])]


def _format(items, max_lines):
    """Group identical messages (x count), errors first, add fix hints. Returns (lines, counts, hints)."""
    groups = collections.OrderedDict()
    for _, _, level, src, msg in items:
        key = (level, src, msg)
        groups[key] = groups.get(key, 0) + 1
    ordered = sorted(groups.items(), key=lambda kv: -kv[0][0])  # stable: errors first, then time order
    lines, hints = [], []
    for (level, src, msg), n in ordered[:max_lines]:
        text = msg if len(msg) <= MAX_LINE else msg[:MAX_LINE] + "..."
        lines.append(f"{_LEVELS.get(level, level)} [{src}] {text}" + (f" (x{n})" if n > 1 else ""))
        for rx, hint in _hints:
            if rx.search(msg) and hint not in hints:
                hints.append(hint)
    if len(ordered) > max_lines:
        lines.append(f"... {len(ordered) - max_lines} more distinct messages (read_console with contains= to filter)")
    counts = collections.Counter(_LEVELS.get(e[2], e[2]) for e in items)
    return lines, counts, hints


def collect(since, max_lines=15):
    """Warnings/errors logged after `since`, as a dict to merge into a tool result ({} if none)."""
    items = _entries(since)
    if not items:
        return {}
    lines, counts, hints = _format(items, max_lines)
    out = {"console": lines}
    if hints:
        out["console_hints"] = hints
    return out


def read_console(level="warn", scope="new", contains=None, max_lines=40):
    """Tool: read Isaac Sim console messages.

    level: "error" | "warn" | "info".  scope: "new" = since the previous agent turn ended
    (includes the user's own UI actions and simulation), "all" = whole buffer.
    """
    min_level = {"error": WARN + 1, "warn": WARN, "info": INFO}.get(str(level).lower(), WARN)
    since = _turn_mark if scope == "new" else 0
    items = _entries(since, min_level, contains)
    if not items:
        return {"console": [], "note": f"No {level}+ messages ({scope})" + (f" containing {contains}" if contains else "")}
    lines, counts, hints = _format(items, max(1, min(int(max_lines), 100)))
    res = {"counts": dict(counts), "console": lines}
    if hints:
        res["console_hints"] = hints
    return res


def new_since_last_turn():
    """Short note for the next user message when errors/warnings appeared between turns ('' if none)."""
    items = _entries(_turn_mark)
    if not items:
        return ""
    c = collections.Counter("E" if e[2] > WARN else "W" for e in items)
    return (f"[console] Since your last answer Isaac Sim logged {c['E']} error(s), {c['W']} warning(s) "
            "(e.g. from simulation or the user's own actions). Call read_console if they may be relevant.")


def end_turn():
    global _turn_mark
    _poll()
    _turn_mark = _last
