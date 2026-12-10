"""Help gpt-oss-120b use the Isaac Sim 6.2 API it was never trained on.

- search_api(query): keyword search over (1) the live, importable 6.2 Python modules (real signatures)
  and (2) NVIDIA's 6.2 agent guides shipped in <install>/skills/**.md.
- get_doc(name): exact signature + docstring of one function/class (methods listed for classes).
"""
import importlib
import inspect
import os
import re

# Modules introspected for search. Missing ones are skipped silently.
API_MODULES = [
    "isaacsim.core.experimental.utils.stage",
    "isaacsim.core.experimental.utils.prim",
    "isaacsim.core.experimental.utils.xform",
    "isaacsim.core.experimental.utils.bounds",
    "isaacsim.core.experimental.utils.app",
    "isaacsim.core.experimental.utils.physics",
    "isaacsim.core.experimental.utils.transform",
    "isaacsim.core.experimental.utils.semantics",
    "isaacsim.core.experimental.prims",
    "isaacsim.core.experimental.objects",
    "isaacsim.core.experimental.materials",
    "isaacsim.core.simulation_manager",
    "isaacsim.core.rendering_manager",
    "isaacsim.core.cloner",
    "isaacsim.storage.native",
    "isaacsim.robot.surface_gripper",
    "isaacsim.robot_motion.experimental.motion_generation",
    "isaacsim.sensors.experimental.physics",
    "isaacsim.sensors.experimental.rtx",
    "omni.usd",
    "omni.kit.viewport.utility",
]

_api_index = None   # list of (qualname, signature, first_doc_line)
_doc_index = None   # list of (source, heading, text)


def _install_root():
    root = os.environ.get("ISAACSIM_ROOT")
    if root:
        return root
    try:
        import omni.kit.app
        mgr = omni.kit.app.get_app().get_extension_manager()
        ext_id = mgr.get_enabled_extension_id("isaacsim.core.experimental.utils")
        if ext_id:
            # <root>/exts/isaacsim.core.experimental.utils
            return os.path.dirname(os.path.dirname(mgr.get_extension_path(ext_id)))
    except Exception:
        pass
    return ""


def _sig(obj):
    try:
        return str(inspect.signature(obj))
    except (TypeError, ValueError):
        return "(...)"


def _first_line(obj):
    doc = inspect.getdoc(obj) or ""
    return doc.strip().splitlines()[0] if doc.strip() else ""


def _public_members(mod):
    names = getattr(mod, "__all__", None) or [n for n in dir(mod) if not n.startswith("_")]
    for n in names:
        try:
            yield n, getattr(mod, n)
        except Exception:
            continue


def _build_api_index():
    idx = []
    seen = set()
    for mod_name in API_MODULES:
        try:
            mod = importlib.import_module(mod_name)
        except Exception:
            continue
        for name, obj in _public_members(mod):
            if inspect.ismodule(obj):
                continue
            own = getattr(obj, "__module__", "") or ""
            if not own.startswith(("isaacsim", "omni")):
                continue  # skip re-exported numpy/pxr/typing names
            q = f"{mod_name}.{name}"
            if id(obj) in seen and inspect.isclass(obj):
                continue
            seen.add(id(obj))
            if inspect.isclass(obj):
                idx.append((q, "class" + _sig(obj), _first_line(obj)))
                for mname, m in inspect.getmembers(obj):
                    if mname.startswith("_"):
                        continue
                    if isinstance(inspect.getattr_static(obj, mname, None), property):
                        idx.append((f"{q}.{mname}", "[property]", _first_line(m) if not isinstance(m, property) else _first_line(m.fget)))
                    elif callable(m):
                        idx.append((f"{q}.{mname}", _sig(m), _first_line(m)))
            elif callable(obj):
                idx.append((q, _sig(obj), _first_line(obj)))
    try:
        import omni.kit.commands
        for c in sorted(omni.kit.commands.get_commands().keys()):
            idx.append((f"omni.kit.commands.execute('{c}', ...)", "", "registered Kit command (undoable)"))
    except Exception:
        pass
    return idx


def _build_doc_index():
    root = _install_root()
    sections = []
    if not root:
        return sections
    skills = os.path.join(root, "skills")
    for dirpath, dirs, files in os.walk(skills):
        dirs[:] = [d for d in dirs if d not in ("evals", "scripts", "__pycache__")]
        for f in files:
            if not f.endswith(".md"):
                continue
            path = os.path.join(dirpath, f)
            try:
                text = open(path, encoding="utf-8").read()
            except Exception:
                continue
            rel = os.path.relpath(path, root).replace("\\", "/")
            heading, buf = "(top)", []
            for line in text.splitlines():
                if re.match(r"^#{1,4} ", line):
                    if buf:
                        sections.append((rel, heading, "\n".join(buf).strip()))
                    heading, buf = line.lstrip("# ").strip(), []
                else:
                    buf.append(line)
            if buf:
                sections.append((rel, heading, "\n".join(buf).strip()))
    return sections


_GENERIC_TERMS = {"usd", "isaac", "isaacsim", "sim", "omni", "asset", "assets", "path", "file", "api", "python",
                  "get", "set", "prim", "prims", "the", "in", "of", "to", "how"}


def _terms(query):
    return [t for t in re.split(r"[\s_.,/()\-]+", query.lower()) if len(t) >= 2]


def search_api(query, max_results=15):
    """Keyword search; returns matching API signatures and guide sections."""
    global _api_index, _doc_index
    if _api_index is None:
        _api_index = _build_api_index()
    if _doc_index is None:
        _doc_index = _build_doc_index()
    terms = _terms(query)
    if not terms:
        return {"error": "query is empty"}
    # words that match almost everything; a hit on only these is noise (e.g. "donut usd" -> omni.usd.Selection)
    key_terms = [t for t in terms if t not in _GENERIC_TERMS] or terms

    scored = []
    for q, sig, doc in _api_index:
        name, d = q.lower(), doc.lower()
        if not any(t in name or t in d for t in key_terms):
            continue
        s = sum(3 for t in terms if t in name) + sum(1 for t in terms if t in d)
        if s:
            scored.append((s, -len(q), q, sig, doc))
    scored.sort(reverse=True)
    apis = [f"{q}{sig}  # {doc}" if doc else f"{q}{sig}" for _, _, q, sig, doc in scored[:max_results]]

    docs = []
    for src, head, text in _doc_index:
        h, t = head.lower(), text.lower()
        s = sum(4 for x in terms if x in h) + sum(min(t.count(x), 5) for x in terms)
        if s and all(x in h or x in t for x in key_terms[:3]):
            docs.append((s, src, head, text))
    docs.sort(key=lambda x: -x[0])
    guides = [{"source": src, "section": head, "text": text[:1500] + (" ..." if len(text) > 1500 else "")}
              for _, src, head, text in docs[:3]]
    if not apis and not guides:
        return {"api": [], "guides": [],
                "hint": "No API matches. search_api only searches Python API names and NVIDIA guides; it cannot "
                        "find objects or asset files in the scene - use find_prims for that. Do not retry with "
                        "small variations of the same words."}
    return {"api": apis, "guides": guides,
            "hint": "Call get_doc(<full name>) for the exact signature and examples before using an API."}


def _resolve(name):
    name = name.strip().split("(")[0]
    parts = name.split(".")
    for i in range(len(parts), 0, -1):
        try:
            obj = importlib.import_module(".".join(parts[:i]))
        except Exception:
            continue
        for p in parts[i:]:
            obj = getattr(obj, p)
        return obj
    # bare name: look it up in the search index modules
    for mod_name in API_MODULES:
        try:
            mod = importlib.import_module(mod_name)
        except Exception:
            continue
        if hasattr(mod, parts[0]):
            obj = getattr(mod, parts[0])
            for p in parts[1:]:
                obj = getattr(obj, p)
            return obj
    raise LookupError(f"not found: {name}. Use search_api first to get the full name")


def get_doc(name, max_chars=6000):
    """Signature + docstring of a module, class, function or method."""
    obj = _resolve(name)
    if isinstance(obj, property):
        obj = obj.fget
    lines = [f"{name}{_sig(obj) if callable(obj) else ''}", "", inspect.getdoc(obj) or "(no docstring)"]
    if inspect.isclass(obj) or inspect.ismodule(obj):
        lines += ["", "Members:"]
        members = inspect.getmembers(obj)
        for mname, m in members:
            if mname.startswith("_") or inspect.ismodule(m):
                continue
            if inspect.isclass(obj) and isinstance(inspect.getattr_static(obj, mname, None), property):
                lines.append(f"  [property] {mname}")
            elif callable(m):
                lines.append(f"  {mname}{_sig(m)}  # {_first_line(m)}")
    text = "\n".join(lines)
    return text if len(text) <= max_chars else text[:max_chars] + "\n... (truncated; ask get_doc for a specific member)"
