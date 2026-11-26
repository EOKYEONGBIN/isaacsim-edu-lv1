"""Mesh / triangle statistics for the current USD stage.

Pure pxr code (no omni.* imports) so it can be tested outside Kit.

What is counted
- Only prims that are active, loaded and visible. A subtree hidden with the
  eye icon, deactivated, or an unloaded Payload is skipped. This matches what
  the viewport draws, so hiding a group in the Stage window lowers the numbers.
- Instanceable references are walked through instance proxies, so every
  instance is counted ("drawn"), while each prototype is counted once in the
  "unique" columns.
- A PointInstancer adds (meshes and triangles of each prototype) x (number of
  instances of that prototype) to "drawn", and the prototype once to "unique".
- Triangles per mesh = sum(faceVertexCounts) - 2 * number_of_faces, which is
  what a fan triangulation of each polygon produces.
"""
import re
from collections import OrderedDict

from pxr import Usd, UsdGeom

MODE_GROUP = 0  # one row per direct child of the root prim (Frame, Rollers, ...)
MODE_PART = 1   # one row per part type (Rollers/Bearing, Fasteners/Bolt_M8x20, ...)

# Prim names that describe geometry pieces rather than parts (Mesh, mesh_0, Body3, Solid12 ...)
_GENERIC = re.compile(r"^(mesh|meshes|geom|geometry|body|bodies|solid|shape|part|surface|face|subset|polygon|prototype|prototypes)?[_\-]?\d*$", re.I)


def _clean(name):
    """Roller_01 -> Roller, Bolt_M8x20_001 -> Bolt_M8x20, Bearing_A -> Bearing."""
    n = re.sub(r"(_\d+)+$", "", name)
    n = re.sub(r"_[A-Z]$", "", n)
    return n or name


def _row_key(names, mode):
    """names: prim names below the root, the last one being the mesh (or instancer/prototype)."""
    if not names:
        return "(root)"
    group = names[0]
    if mode == MODE_GROUP:
        return group
    parts = [n for n in names[1:] if not _GENERIC.match(n)]
    if not parts:
        return group
    return f"{group}/{_clean(parts[-1])}"


def _mesh_triangles(mesh):
    counts = mesh.GetFaceVertexCountsAttr().Get()
    if not counts:
        return 0
    return max(0, int(sum(counts)) - 2 * len(counts))


def _is_invisible(prim):
    if not prim.IsA(UsdGeom.Imageable):
        return False
    attr = UsdGeom.Imageable(prim).GetVisibilityAttr()
    return bool(attr) and attr.Get() == UsdGeom.Tokens.invisible


def _subtree_meshes(prim):
    """(meshes, triangles) under prim, walking instance proxies, skipping hidden subtrees."""
    meshes = tris = 0
    rng = iter(Usd.PrimRange(prim, Usd.TraverseInstanceProxies(Usd.PrimDefaultPredicate)))
    for p in rng:
        if _is_invisible(p):
            rng.PruneChildren()
            continue
        if p.IsA(UsdGeom.Mesh):
            meshes += 1
            tris += _mesh_triangles(UsdGeom.Mesh(p))
    return meshes, tris


_SCENE_HELPERS = {"Environment", "GroundPlane", "Looks", "Render", "OmniverseKit_Persp"}


def _has_mesh(prim):
    for p in Usd.PrimRange(prim, Usd.TraverseInstanceProxies(Usd.PrimDefaultPredicate)):
        if p.IsA(UsdGeom.Mesh) or p.IsA(UsdGeom.PointInstancer):
            return True
    return False


def _resolve_root(stage, root_path):
    if root_path:
        prim = stage.GetPrimAtPath(root_path)
        if not prim or not prim.IsValid():
            raise ValueError(f"Prim not found: {root_path}")
        return prim
    prim = stage.GetDefaultPrim()
    if not prim or not prim.IsValid():
        prim = stage.GetPseudoRoot()
    # Import often wraps the model in one or more single-child Xforms
    # (/World/Conveyor_raw/Conveyor_raw/...). Walk down until the level where the
    # model's groups (Frame, Rollers, ...) appear, ignoring scene helpers.
    for _ in range(8):
        kids = [c for c in prim.GetFilteredChildren(Usd.TraverseInstanceProxies(Usd.PrimDefaultPredicate))
                if c.GetName() not in _SCENE_HELPERS and _has_mesh(c)]
        if len(kids) != 1 or kids[0].IsA(UsdGeom.Mesh) or kids[0].IsA(UsdGeom.PointInstancer):
            break
        prim = kids[0]
    return prim


def stage_info(stage, root_path=None):
    """Units, up axis and model size (in metres) for the quick checks of the exercise."""
    root = _resolve_root(stage, root_path)
    mpu = UsdGeom.GetStageMetersPerUnit(stage)
    up = UsdGeom.GetStageUpAxis(stage)
    cache = UsdGeom.BBoxCache(Usd.TimeCode.Default(), [UsdGeom.Tokens.default_, UsdGeom.Tokens.render])
    rng = cache.ComputeWorldBound(root).ComputeAlignedRange()
    size = (0.0, 0.0, 0.0) if rng.IsEmpty() else tuple(float(v) * mpu for v in rng.GetSize())
    return {"root": str(root.GetPath()), "meters_per_unit": mpu, "up_axis": str(up), "size_m": size}


def collect_stats(stage, root_path=None, mode=MODE_GROUP):
    """Return (rows, total). Each row: dict(name, meshes, triangles, share, unique_meshes, unique_triangles)."""
    root = _resolve_root(stage, root_path)
    root_len = root.GetPath().pathElementCount  # 0 for the pseudo-root "/"
    rows = OrderedDict()
    seen = set()

    def row(key):
        if key not in rows:
            rows[key] = {"name": key, "meshes": 0, "triangles": 0, "unique_meshes": 0, "unique_triangles": 0}
        return rows[key]

    def rel_names(prim):
        parts = str(prim.GetPath()).strip("/").split("/")
        return parts[root_len:]

    rng = iter(Usd.PrimRange(root, Usd.TraverseInstanceProxies(Usd.PrimDefaultPredicate)))
    for prim in rng:
        if prim == root:
            continue
        if _is_invisible(prim):
            rng.PruneChildren()
            continue

        if prim.IsA(UsdGeom.PointInstancer):
            pi = UsdGeom.PointInstancer(prim)
            indices = list(pi.GetProtoIndicesAttr().Get() or [])
            names = rel_names(prim)
            for i, target in enumerate(pi.GetPrototypesRel().GetTargets()):
                proto = stage.GetPrimAtPath(target)
                if not proto:
                    continue
                n = indices.count(i)
                m, t = _subtree_meshes(proto)
                r = row(_row_key(names + [proto.GetName()], mode))
                r["meshes"] += m * n
                r["triangles"] += t * n
                if str(target) not in seen:
                    seen.add(str(target))
                    r["unique_meshes"] += m
                    r["unique_triangles"] += t
            rng.PruneChildren()  # prototypes live under the instancer; already counted
            continue

        if prim.IsA(UsdGeom.Mesh):
            t = _mesh_triangles(UsdGeom.Mesh(prim))
            r = row(_row_key(rel_names(prim), mode))
            r["meshes"] += 1
            r["triangles"] += t
            uid = str(prim.GetPrimInPrototype().GetPath()) if prim.IsInstanceProxy() else str(prim.GetPath())
            if uid not in seen:
                seen.add(uid)
                r["unique_meshes"] += 1
                r["unique_triangles"] += t

    total = {"name": "TOTAL", "meshes": 0, "triangles": 0, "unique_meshes": 0, "unique_triangles": 0}
    for r in rows.values():
        for k in ("meshes", "triangles", "unique_meshes", "unique_triangles"):
            total[k] += r[k]
    out = sorted(rows.values(), key=lambda r: r["triangles"], reverse=True)
    for r in out:
        r["share"] = 100.0 * r["triangles"] / total["triangles"] if total["triangles"] else 0.0
    total["share"] = 100.0 if total["triangles"] else 0.0
    return out, total


def format_table(rows, total, info=None):
    """Plain-text table for the Console or a copy-paste into the record sheet."""
    lines = []
    if info:
        sx, sy, sz = info["size_m"]
        lines.append(f"Root: {info['root']}  |  metersPerUnit: {info['meters_per_unit']:g}  |  upAxis: {info['up_axis']}  |  size: {sx:.2f} x {sy:.2f} x {sz:.2f} m")
    head = f"{'Name':<32}{'Meshes':>10}{'Triangles':>14}{'Share':>9}{'Unique meshes':>15}{'Unique tris':>14}"
    lines += [head, "-" * len(head)]
    for r in list(rows) + [total]:
        lines.append(f"{r['name'][:31]:<32}{r['meshes']:>10,}{r['triangles']:>14,}{r['share']:>8.1f}%{r['unique_meshes']:>15,}{r['unique_triangles']:>14,}")
    return "\n".join(lines)
