"""Check LLM code BEFORE it runs, against the Isaac Sim 6.2 Core Experimental API.

gpt-oss-120b was trained mostly on old Isaac Sim (omni.isaac.*, isaacsim.core.api World, Single* prims). Running such
code costs a round trip and often fails half-way (scene partly changed). This catches the common mistakes first and
returns the 6.2 replacement, so the model fixes the code without executing it.

Two kinds of findings:
- block: certain to fail or forbidden (old modules, wrong keyword names, infinite loops) -> code is NOT run
- warn:  probably wrong (radians/degrees, URL joins) -> code runs, the note is attached to the result

Keyword checks use the REAL signatures of the 6.2 classes/functions in the run_python namespace (inspect), so they
follow the installed API instead of a hand-written list.
"""
import ast
import difflib
import inspect
import re

# old module -> 6.2 replacement (shown to the LLM)
OLD_MODULES = [
    ("omni.isaac", "omni.isaac.* does not exist in 6.2. Use isaacsim.core.experimental.* (already imported: "
                   "stage_utils, prim_utils, XformPrim, RigidPrim, Articulation, Cube, ...)."),
    ("isaacsim.core.api", "isaacsim.core.api (World, SimulationContext, DynamicCuboid...) is deprecated since 6.0. "
                          "Use app_utils.play()/stop(), await app_utils.update_app_async(steps=N), SimulationManager, "
                          "Cube(path, sizes=..) + physics_utils.apply_rigid_body(path)."),
    ("isaacsim.core.prims", "isaacsim.core.prims (SingleXFormPrim, SingleArticulation, ...) is deprecated since 6.0. "
                            "Use XformPrim / RigidPrim / GeomPrim / Articulation (isaacsim.core.experimental.prims)."),
    ("isaacsim.core.utils", "isaacsim.core.utils.* is deprecated since 6.0. Use stage_utils, prim_utils, xform_utils, "
                            "transform_utils, bounds_utils, physics_utils (isaacsim.core.experimental.utils.*)."),
]

# old method names (Single*/World era) -> 6.2 Core Experimental names
OLD_METHODS = {
    "set_world_pose": "set_world_poses(positions=[[x,y,z]], orientations=[[w,x,y,z]])",
    "get_world_pose": "get_world_poses() -> (positions, orientations) warp arrays: .numpy()",
    "set_local_pose": "set_local_poses(translations=[[x,y,z]])",
    "get_local_pose": "get_local_poses()",
    "set_joint_positions": "set_dof_positions(...) (teleport) or set_dof_position_targets(...) (drive)",
    "get_joint_positions": "get_dof_positions().numpy()",
    "set_joint_position_targets": "set_dof_position_targets(np.array([[...]]), dof_indices=...)",
    "set_joint_velocities": "set_dof_velocities(...)",
    "get_joint_velocities": "get_dof_velocities().numpy()",
    "apply_action": "set_dof_position_targets(...) / set_dof_velocity_targets(...)",
    "set_linear_velocity": "RigidPrim.set_velocities(linear_velocities=[[..]])",
    "get_linear_velocity": "RigidPrim.get_velocities()[0].numpy()",
    "set_mass": "RigidPrim.set_masses([m])",
    "set_world_scale": "set_local_scales([[sx,sy,sz]])",
}
# module-level functions with these names are fine (xform_utils.get_world_pose(path) exists)
_MODULE_OK = {"xform_utils", "xform"}

_OLD_NAMES = {  # bare names from old APIs used without import (model "remembers" them)
    "World": "World (isaacsim.core.api) is deprecated: use app_utils.play() and await app_utils.update_app_async().",
    "SimulationContext": "Use SimulationManager / app_utils instead of SimulationContext.",
    "SingleXFormPrim": "Use XformPrim(path).", "SingleArticulation": "Use Articulation(path).",
    "SingleRigidPrim": "Use RigidPrim(path).", "XFormPrim": "Use XformPrim (lowercase f) from experimental.",
    "DynamicCuboid": "Use Cube(path, sizes=..) then physics_utils.apply_rigid_body(path).",
    "VisualCuboid": "Use Cube(path, sizes=.., colors=..).", "FixedCuboid": "Use Cube + physics_utils.apply_collision.",
}


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _params(obj):
    """(accepted keyword names, has **kwargs) of a callable / class constructor, or None if unknown."""
    try:
        sig = inspect.signature(obj)
    except (TypeError, ValueError):
        return None
    names, var_kw = set(), False
    for p in sig.parameters.values():
        if p.kind == p.VAR_KEYWORD:
            var_kw = True
        elif p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY):
            names.add(p.name)
    return names - {"self"}, var_kw


def _method_index(namespace):
    """method name -> list of (Class, accepted kwargs, has **kwargs) for the 6.2 classes in the namespace."""
    index = {}
    for cls in namespace.values():
        if not inspect.isclass(cls) or not getattr(cls, "__module__", "").startswith("isaacsim.core.experimental"):
            continue
        for name, fn in inspect.getmembers(cls, inspect.isfunction):
            if name.startswith("_"):
                continue
            p = _params(fn)
            if p:
                index.setdefault(name, []).append((cls.__name__, *p))
    return index


def _resolve(dotted, namespace):
    obj = namespace
    for i, part in enumerate(dotted.split(".")):
        obj = obj.get(part) if i == 0 else getattr(obj, part, None)
        if obj is None:
            return None
    return obj


def _bad_kwargs(call, accepted, var_kw):
    if var_kw:
        return []
    return [k.arg for k in call.keywords if k.arg and k.arg not in accepted]


def _is_infinite_loop(node):
    if not (isinstance(node, ast.While) and isinstance(node.test, ast.Constant) and node.test.value is True):
        return False
    return not any(isinstance(n, (ast.Break, ast.Return, ast.Raise)) for n in ast.walk(node))


def _big_angle_literal(node):
    for n in ast.walk(node):
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) and abs(n.value) > 6.3:
            return True
    return False


_PIPE_WORD = re.compile(r"pipe|배관|piping", re.I)
_PIPE_SHAPE = re.compile(r"\b(Cylinder|Capsule)\s*\(|UsdGeom\.(Cylinder|Capsule)|define_prim\([^)]*[\"'](Cylinder|Capsule)")


_HELPER_MODULE_GUESSES = {"placement_helpers", "placement", "helpers", "scene_helpers", "spatial",
                          "placement_rules", "spatial_helpers"}


def _importable(name):
    import importlib.util
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def lint(code, namespace=None):
    """Return {"block": [...], "warn": [...]} (empty lists when the code looks fine)."""
    namespace = namespace or {}
    block, warn = [], []
    try:
        tree = compile(code, "<llm>", "exec", ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT, dont_inherit=True)
    except SyntaxError:
        return {"block": [], "warn": []}  # run_python reports the syntax error itself

    # hand-made pipes: cylinders / capsules named like pipes -> the Pipe Router tool does it properly
    if _PIPE_WORD.search(code) and _PIPE_SHAPE.search(code):
        block.append("Pipes are not built from cylinders in run_python: call the route_pipes TOOL (Pipe Router "
                     "extension) with the two nozzles / equipment, e.g. routes=[{start: '/World/ChillerRoom/Chiller', "
                     "end: '/World/ServerRoom/CDU_2'}]. It avoids obstacles and builds flanged pipes + elbows.")

    defined = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    imported = set()
    methods = None

    for node in ast.walk(tree):
        # --- old modules
        mods = []
        if isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
            imported |= {(a.asname or a.name).split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods = [node.module]
            imported |= {a.asname or a.name for a in node.names}
        for m in mods:
            if m in _HELPER_MODULE_GUESSES or (m in namespace and not _importable(m)):
                block.append(f"`import {m}`: there is no such module. The run_python namespace already has "
                             "prim_utils, stage_utils, ... and the placement helpers (place_against_wall, "
                             "room_walls, check_rules, drop_to_floor, bbox ...): call them directly, no import.")
                continue
            for old, fix in OLD_MODULES:
                if (m == old or m.startswith(old + ".")) and "experimental" not in m:
                    block.append(f"`{m}`: {fix}")

        # --- infinite loops, exiting the app
        if _is_infinite_loop(node):
            block.append("`while True` without break: it would freeze Isaac Sim. Use a bounded for-loop "
                         "with await app_utils.update_app_async(steps=..).")
        if not isinstance(node, ast.Call):
            continue
        name = _dotted(node.func) or ""
        if name in ("sys.exit", "exit", "quit", "os._exit"):
            block.append(f"`{name}()` would close Isaac Sim. Remove it.")
            continue

        # --- bare old class names (not defined/imported in this code, not in namespace)
        if isinstance(node.func, ast.Name) and node.func.id in _OLD_NAMES \
                and node.func.id not in defined and node.func.id not in imported and node.func.id not in namespace:
            block.append(f"`{node.func.id}(...)`: {_OLD_NAMES[node.func.id]}")
            continue

        # --- known 6.2 traps
        if name.endswith("xform_utils.set_world_pose") or name == "xform_utils.set_world_pose":
            block.append("xform_utils.set_world_pose raises NotImplementedError on the USD backend. "
                         "Use XformPrim(path).set_world_poses(positions=[[x,y,z]]).")
            continue
        if name.endswith("euler_angles_to_quaternion"):
            kws = {k.arg for k in node.keywords}
            if "degrees" not in kws and node.args and _big_angle_literal(node.args[0]):
                warn.append("euler_angles_to_quaternion: degrees defaults to False (radians). "
                            "Values > 6.3 look like degrees: pass degrees=True.")
        if name.endswith("os.path.join") and any("get_assets_root_path" in (_dotted(a.func) or "")
                                                 for a in node.args if isinstance(a, ast.Call)):
            warn.append("os.path.join on an asset URL inserts backslashes on Windows. "
                        "Use get_assets_root_path() + '/Isaac/...'.")

        # --- name that does not exist on a module / class in the namespace (Vt.Vec3f, xform_utils.set_xyz)
        if "." in name:
            base_name, attr = name.rsplit(".", 1)
            base_obj = _resolve(base_name, namespace)
            if (inspect.ismodule(base_obj) or inspect.isclass(base_obj)) and not hasattr(base_obj, attr) \
                    and base_name.split(".")[0] not in defined:
                close = difflib.get_close_matches(attr, [a for a in dir(base_obj) if not a.startswith("_")], n=4,
                                                  cutoff=0.5)
                block.append(f"`{name}` does not exist" + (f". Similar: {close}" if close else "")
                             + ". Check with get_doc / search_api instead of guessing.")
                continue

        # --- keywords of a resolvable callable (class constructor / module function in the namespace)
        target = _resolve(name, namespace) if name else None
        if not str(getattr(target, "__module__", "") or "").startswith(("isaacsim", "llm_scene_agent")):
            target = None  # only check the 6.2 API (numpy, pxr, builtins are left alone)
        if target is not None:
            p = _params(target)
            if p:
                bad = _bad_kwargs(node, *p)
                if bad:
                    block.append(f"`{name}(...)` has no keyword {bad}. Valid: {sorted(p[0])}")
            continue

        # --- method call on an object: old name, or keywords unknown to every 6.2 class with that method
        if isinstance(node.func, ast.Attribute):
            meth = node.func.attr
            base = _dotted(node.func.value) or ""
            base_obj = _resolve(base, namespace) if base else None
            if inspect.ismodule(base_obj) or base in imported or base.split(".")[-1] in _MODULE_OK:
                continue  # module function (e.g. xform_utils.get_world_pose), not a method
            if meth in OLD_METHODS:
                block.append(f"`.{meth}()` is the old (pre-6.0) API. 6.2 Core Experimental: .{OLD_METHODS[meth]}")
                continue
            if methods is None:
                methods = _method_index(namespace)
            cands = methods.get(meth) if "_" in meth else None  # generic names (update, set) collide with other libs
            if cands and node.keywords:
                bad_all = [set(_bad_kwargs(node, acc, vk)) for _, acc, vk in cands]
                bad = set.intersection(*bad_all) if bad_all else set()
                if bad:
                    valid = sorted(set().union(*(acc for _, acc, _ in cands)))
                    owners = sorted({c for c, _, _ in cands})[:4]
                    block.append(f"`.{meth}(...)` ({'/'.join(owners)}) has no keyword {sorted(bad)}. Valid: {valid}")

    return {"block": _uniq(block), "warn": _uniq(warn)}


def _uniq(items):
    seen, out = set(), []
    for x in items:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out[:8]


_SKIP_RE = re.compile(r"#\s*nolint\b")

# Common runtime errors -> 6.2 fix. Matched against the traceback text.
ERROR_HINTS = [
    (r"Invalid indexing in slice|warp.*(index|subscript)|'array' object is not subscriptable",
     "6.2 getters return warp arrays shaped (N, ...): convert first, e.g. pos = xp.get_world_poses()[0].numpy()[0]."),
    (r"Boost\.Python\.ArgumentError.*(Light|Prim|Xform|Mesh|Cube|Scope|Camera|Shader|Material)",
     "pxr classes: create with Schema.Define(stage, path), wrap with Schema(prim) or Schema.Get(stage, path); "
     "get a prim with stage.GetPrimAtPath(path). Simpler: the 6.2 classes (DomeLight(path), Cube(path), XformPrim(path))."),
    (r"Tf\.ErrorException.*(type|Type)|Type mismatch|value type|Cannot set .* to type",
     "Value type must match the USD attribute type, e.g. displayColor = Vt.Vec3fArray([Gf.Vec3f(r,g,b)]). "
     "Prefer the 6.2 setters: Cube(path).set_display_colors('#0000ff'), light.set_intensities([1000])."),
    (r"does not have attribute '",
     "Attribute not authored or wrong name: list with prim_utils.get_prim_attribute_names(path), or use the 6.2 "
     "getter (DomeLight(path).get_intensities().numpy(), Cube(path).get_sizes().numpy())."),
    (r"has no attribute 'Get(AttributeNames|PrimSpec|AssetIdentifier|Identifier)'|has no attribute 'IsVisible'",
     "Not a USD API. Check the real method with get_doc (e.g. pxr.Usd.Prim) instead of guessing."),
    (r"physics tensor entity is not initialized|simulation view",
     "Tensor API needs a running simulation: app_utils.play(); await app_utils.update_app_async(steps=10) first."),
    (r"out of bounds for axis 0 with size 1",
     "Arrays are shaped (N, 3) even for one prim: take the row first, e.g. pos.numpy()[0][2] for z."),
    (r"'tuple' object has no attribute 'numpy'",
     "get_world_poses()/get_local_poses()/get_velocities() return a tuple: pos, quat = xp.get_world_poses(); pos.numpy()."),
    (r"No module named '(prim_utils|stage_utils|xform_utils|bounds_utils|app_utils|physics_utils)'|"
     r"cannot import name '(prim_utils|stage_utils|xform_utils|bounds_utils|app_utils|physics_utils)'",
     "These are already imported in run_python: use stage_utils / prim_utils / ... directly, no import needed."),
    (r"'(RigidBodyAPI|CollisionAPI|MassAPI)'.*has no attribute|type object '(RigidBodyAPI|CollisionAPI)'",
     "Use physics_utils.apply_rigid_body(path) / remove_rigid_body / apply_collision / remove_collision, "
     "RigidPrim(path).set_masses([m]); to disable keep the API and set physics:rigidBodyEnabled False."),
    (r"does not have attribute '(primvars:)?displayColor'|no attribute 'get_display_colors'",
     "Read a shape color with UsdGeom.Gprim(stage.GetPrimAtPath(path)).GetDisplayColorAttr().Get()."),
    (r"Quat[df]\.__init__\(Quat[df], (list|tuple|numpy)",
     "Gf.Quatd takes numbers: Gf.Quatd(w, x, y, z) or Gf.Quatd(w, Gf.Vec3d(x, y, z)); 6.2 poses take [[w,x,y,z]] lists."),
    (r"cannot be instantiated from Python",
     "pxr schema: Schema.Define(stage, path) to create, Schema(prim) to wrap; or use the 6.2 class."),
    (r"AssertionError.*xformOp",
     "Prim lacks standard xformOps: XformPrim(path, reset_xform_op_properties=True) or xp.reset_xform_op_properties()."),
]
_ERROR_HINTS = [(re.compile(p, re.DOTALL), h) for p, h in ERROR_HINTS]


def error_hints(error_text):
    """Fix hints for a runtime traceback (list, possibly empty)."""
    return [h for rx, h in _ERROR_HINTS if rx.search(error_text or "")][:3]


def check(code, namespace=None):
    """Result dict for run_python when the code must not run, or None. `# nolint` in the code skips blocking."""
    found = lint(code, namespace)
    if found["block"] and not _SKIP_RE.search(code):
        return {"ok": False, "not_executed": True,
                "error": "Code was NOT run: it uses API that does not exist / is wrong in Isaac Sim 6.2. Fix:",
                "lint": found["block"] + found["warn"]}
    return None
