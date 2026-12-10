"""Write a routed pipe into the USD stage.

Pipes are flanged straight spools + 90 deg elbows taken from data/pipes.usdc.

  The two meshes in the asset are baked once per stage into normalized prototypes
  (class prims under PROTO_ROOT, outer pipe radius = 1):
    Straight: axis +X, joint planes (flange centers) at x = 0 and x = STRAIGHT_LEN
    Elbow:    bend corner at the origin, legs along +X and +Y, joint planes at LEG_LEN
  Every piece is an instanceable Xform referencing a prototype, placed by one matrix.
  Elbows are always full size (never deformed): the router only returns routes whose
  straight runs leave room for them (see route_limits). Straight runs are tiled with
  spools; each spool is stretched along its axis so the run is filled exactly.

Pipe size: nominal size "300A" = 300 mm outer diameter (pipe_size_radius).
"""
import math
import os
from typing import Dict, List, Sequence, Tuple

from pxr import Ar, Gf, Sdf, Usd, UsdGeom, UsdShade, Vt

# Pipe colour by service: loop (pipe:loop, core/hydro.py) -> {role: rgb}. Hot water in warm
# hues, chilled/cooling water in cool hues; supply strong, return a lighter tint of the same hue.
# Saturated and bright so they never match the plant dressing (greys, white, dark green).
SERVICE_COLORS = {
    "CHW": {"supply": (0.00, 0.30, 1.00), "return": (0.40, 0.75, 1.00)},  # 냉수: blue / light blue
    "CW": {"supply": (0.00, 0.85, 0.25), "return": (0.60, 1.00, 0.40)},   # 냉각수: green / light green
    "HW": {"supply": (1.00, 0.08, 0.05), "return": (1.00, 0.50, 0.45)},   # 온수: red / salmon
    "HTG": {"supply": (1.00, 0.45, 0.00), "return": (1.00, 0.75, 0.35)},  # 난방수: orange / light orange
    "TCS": {"supply": (0.55, 0.20, 1.00), "return": (0.82, 0.60, 1.00)},  # 기술냉각수: violet / lavender
    "MU": {"makeup": (0.00, 0.85, 0.85), "drain": (0.45, 0.55, 0.60)},    # 보급수: cyan, 배수: slate
}
# ends not on a nozzle (hand-placed markers) or a loop/role not in the table
UNASSIGNED_COLOR = (0.95, 0.90, 0.00)  # yellow
# self-glow as a fraction of the base colour, UsdPreviewSurface fallback only (the RTX paint
# below does not glow: a glowing pipe reads as plastic/neon). 0 = plain paint
EMISSIVE = 0.5

DATA_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "data"))
DEFAULT_ASSET = os.path.join(DATA_DIR, "pipes.usdc")
# Paint seen in RTX: NVIDIA DigitalTwin Materials/Base/Metals/Metal_Painted_White_Glossy_A (OmniPBR,
# near-white albedo + gloss/normal maps) tinted with the service colour. Bundled in data/materials
# (textures cut from 4k to 1k). Projected in world space: the scaled spools keep the same grain.
# The UsdPreviewSurface stays on outputs:surface as the fallback for Storm / other renderers.
PAINT_MDL = os.path.join(DATA_DIR, "materials", "Metal_Painted_White_Glossy_A.mdl")
PAINT_MDL_NAME = "Metal_Painted_White_Glossy_A"
PAINT_TILE = 0.5  # world-space texture tile [m]
PROTO_ROOT = "/PipeRouterPrototypes"

# --- what is inside data/pipes.usdc (mesh-local units) --------------------------------
# Straight spool: hollow tube r 50..62, flanges r 100. Axis = local -Y,
#                 joint planes at y = 0 and y = -800.
# Elbow:          joints at (0, 0, 0) facing +Y and (0, -188.66, -188.66) facing -Z,
#                 so the legs meet at the corner (0, -188.66, 0).
_SRC_OUTER_R = 62.0
_SRC_FLANGE_R = 100.0
_SRC = {
    "Straight": {
        "mesh": "/root/Subdivision_Surface_2/Cylinder/Mesh",
        "origin": (0.0, 0.0, 0.0),
        # rows = canonical X, Y, Z expressed in mesh-local axes (a proper rotation)
        "rot": ((0.0, -1.0, 0.0), (1.0, 0.0, 0.0), (0.0, 0.0, 1.0)),
    },
    "Elbow": {
        "mesh": "/root/Subdivision_Surface_1/Cylinder_3/Mesh_002",
        "origin": (0.0, -188.662, 0.0),
        "rot": ((0.0, 1.0, 0.0), (0.0, 0.0, -1.0), (-1.0, 0.0, 0.0)),
    },
}
STRAIGHT_LEN = 800.0 / _SRC_OUTER_R  # spool length in pipe radii (~12.9)
LEG_LEN = 188.662 / _SRC_OUTER_R  # elbow corner -> joint plane in pipe radii (~3.04)
FLANGE_RATIO = _SRC_FLANGE_R / _SRC_OUTER_R  # flange radius / pipe radius (~1.61)

# nominal pipe sizes offered in the UI (A = outer diameter in mm)
PIPE_SIZES_A = (15, 20, 25, 32, 40, 50, 65, 80, 100, 125, 150, 200, 250, 300)  # max 300A


def pipe_size_radius(size_a: float) -> float:
    """Outer pipe radius in meters for a nominal size: 300A -> 0.15 m."""
    return float(size_a) / 2000.0


def route_limits(radius: float) -> Tuple[float, float, float]:
    """(collision radius, min run between bends, min first/last run) in the units of `radius`.

    The model has flanges (1.61 x pipe radius) and fixed-size elbows: a run between two
    bends must hold two elbow legs, the first/last run one leg.
    """
    leg = LEG_LEN * radius
    return radius * FLANGE_RATIO, 2 * leg, leg


_template_cache: Dict[Tuple[str, float], dict] = {}


# ----------------------------------------------------------------------------- common
def next_pipe_name(stage: Usd.Stage, parent_path: str) -> str:
    i = 1
    while stage.GetPrimAtPath(f"{parent_path}/Pipe_{i:02d}"):
        i += 1
    return f"Pipe_{i:02d}"


def build_pipe(
    stage: Usd.Stage,
    parent_path: str,
    points: Sequence[Tuple[float, float, float]],
    radius: float,
    length: float = 0.0,
    bends: int = 0,
    asset_path: str = "",
) -> str:
    """Create /<parent_path>/Pipe_NN along `points` (axis-aligned polyline). Returns its path.

    The prim gets route:length and route:bends. Raises ValueError if a straight
    run is too short for full-size elbows (route with route_limits() to avoid that).

    The whole pipe is written as layer specs inside one Sdf.ChangeBlock: a pipe is hundreds of
    pieces, and authored one by one through the Usd API each edit is its own change notice
    (~10 per piece). In Kit every notice runs the renderer / physics / UI listeners, which made
    9 suggested routes (444 pieces, ~4000 notices) take over 30 s; batched it is one notice.
    """
    _ensure_prototypes(stage, asset_path or DEFAULT_ASSET)
    pieces = _plan_pieces(points, radius)  # raises ValueError before anything is written
    if not stage.GetPrimAtPath(parent_path):
        UsdGeom.Xform.Define(stage, parent_path)
    pipe_path = f"{parent_path}/{next_pipe_name(stage, parent_path)}"
    rgb = UNASSIGNED_COLOR  # the service colour is set once the ends are matched (set_service_color)
    T = Sdf.ValueTypeNames
    layer = stage.GetEditTarget().GetLayer()
    with Sdf.ChangeBlock():
        spec = _def(layer, pipe_path, "Xform")
        _attr(spec, "route:length", T.Double, float(length), custom=True)
        _attr(spec, "route:bends", T.Int, int(bends), custom=True)
        if pieces:
            _def(layer, f"{pipe_path}/Looks")
            mat_path = f"{pipe_path}/Looks/PipeMat"
            _material_spec(layer, mat_path, rgb)
            for name, proto, matrix in pieces:
                _piece_spec(layer, f"{pipe_path}/{name}", proto, matrix, mat_path)
    return pipe_path


def service_color(loop: str, role: str) -> Tuple[float, float, float]:
    return SERVICE_COLORS.get(loop, {}).get(role, UNASSIGNED_COLOR)


def set_service_color(stage: Usd.Stage, pipe_path: str, loop: str, role: str):
    """Paint a built pipe in the colour of its loop and role (SERVICE_COLORS)."""
    sh = UsdShade.Shader.Get(stage, f"{pipe_path}/Looks/PipeMat/Shader")
    if not sh:
        return
    rgb = Gf.Vec3f(*service_color(loop, role))
    sh.CreateInput("diffuseColor", Sdf.ValueTypeNames.Color3f).Set(rgb)
    if EMISSIVE > 0:
        sh.CreateInput("emissiveColor", Sdf.ValueTypeNames.Color3f).Set(rgb * EMISSIVE)
    md = UsdShade.Shader.Get(stage, f"{pipe_path}/Looks/PipeMat/MdlShader")
    if md:
        md.CreateInput("diffuse_tint", Sdf.ValueTypeNames.Color3f).Set(rgb)


def remove_prototypes(stage: Usd.Stage):
    if stage.GetPrimAtPath(PROTO_ROOT):
        stage.RemovePrim(PROTO_ROOT)


# ----------------------------------------------------------------------------- model
def _load_templates(asset_path: str) -> dict:
    """Read the two meshes and convert them to the canonical frame (outer radius 1)."""
    key = (os.path.abspath(asset_path), os.path.getmtime(asset_path))
    if key in _template_cache:
        return _template_cache[key]
    src = Usd.Stage.Open(asset_path, load=Usd.Stage.LoadAll)
    if src is None:
        raise RuntimeError(f"cannot open pipe asset: {asset_path}")
    out = {}
    for name, spec in _SRC.items():
        prim = src.GetPrimAtPath(spec["mesh"])
        if not prim or not prim.IsA(UsdGeom.Mesh):
            raise RuntimeError(f"{asset_path}: mesh {spec['mesh']} not found")
        mesh = UsdGeom.Mesh(prim)
        o = Gf.Vec3d(*spec["origin"])
        rx, ry, rz = (Gf.Vec3d(*r) for r in spec["rot"])
        k = 1.0 / _SRC_OUTER_R

        def to_canon(v, offset=True):
            v = Gf.Vec3d(v) - o if offset else Gf.Vec3d(v)
            return Gf.Vec3f(v * rx, v * ry, v * rz)

        pts = Vt.Vec3fArray([to_canon(p) * k for p in mesh.GetPointsAttr().Get()])
        nrm = mesh.GetNormalsAttr().Get()
        data = {
            "points": pts,
            "counts": mesh.GetFaceVertexCountsAttr().Get(),
            "indices": mesh.GetFaceVertexIndicesAttr().Get(),
            "normals": Vt.Vec3fArray([to_canon(n, offset=False) for n in nrm]) if nrm else None,
            "normals_interp": mesh.GetNormalsInterpolation(),
            "extent": UsdGeom.PointBased.ComputeExtent(pts),
            "st": None,
        }
        st = UsdGeom.PrimvarsAPI(prim).GetPrimvar("st")
        if st and st.HasValue():
            data["st"] = (st.Get(), st.GetInterpolation(), st.GetIndices() if st.IsIndexed() else None)
        out[name] = data
    _template_cache.clear()
    _template_cache[key] = out
    return out


def _ensure_prototypes(stage: Usd.Stage, asset_path: str):
    """Bake the prototypes into the stage once (abstract class prims: not rendered,
    not traversed, so they are never treated as obstacles)."""
    if stage.GetPrimAtPath(f"{PROTO_ROOT}/Straight") and stage.GetPrimAtPath(f"{PROTO_ROOT}/Elbow"):
        return
    templates = _load_templates(asset_path)
    stage.CreateClassPrim(PROTO_ROOT)
    for name, t in templates.items():
        root = stage.CreateClassPrim(f"{PROTO_ROOT}/{name}")
        root.SetTypeName("Xform")
        mesh = UsdGeom.Mesh.Define(stage, f"{PROTO_ROOT}/{name}/Mesh")
        mesh.CreatePointsAttr(t["points"])
        mesh.CreateFaceVertexCountsAttr(t["counts"])
        mesh.CreateFaceVertexIndicesAttr(t["indices"])
        mesh.CreateExtentAttr(t["extent"])
        mesh.CreateSubdivisionSchemeAttr(UsdGeom.Tokens.none)
        mesh.CreateDoubleSidedAttr(True)
        if t["normals"] is not None:
            mesh.CreateNormalsAttr(t["normals"])
            mesh.SetNormalsInterpolation(t["normals_interp"])
        if t["st"] is not None:
            values, interp, indices = t["st"]
            pv = UsdGeom.PrimvarsAPI(mesh).CreatePrimvar("st", Sdf.ValueTypeNames.TexCoord2fArray, interp)
            pv.Set(values)
            if indices is not None:
                pv.SetIndices(indices)


# --- layer-spec authoring (what UsdGeom/UsdShade Define & co. would write, without the notices)
def _def(layer, path, type_name=""):
    spec = Sdf.CreatePrimInLayer(layer, Sdf.Path(path))
    spec.specifier = Sdf.SpecifierDef
    if type_name:
        spec.typeName = type_name
    return spec


def _attr(spec, name, vtype, value=None, custom=False, uniform=False):
    if name in spec.attributes:
        a = spec.attributes[name]
    else:
        a = Sdf.AttributeSpec(spec, name, vtype,
                              Sdf.VariabilityUniform if uniform else Sdf.VariabilityVarying, custom)
    if value is not None:
        a.default = value
    return a


def _material_spec(layer, path, rgb):
    T = Sdf.ValueTypeNames
    mat = _def(layer, path, "Material")
    sh_path = f"{path}/Shader"
    sh = _def(layer, sh_path, "Shader")
    _attr(sh, "info:id", T.Token, "UsdPreviewSurface", uniform=True)
    _attr(sh, "inputs:diffuseColor", T.Color3f, Gf.Vec3f(*rgb))
    # painted, not bare metal: a metallic surface mirrors the grey room and loses its colour
    _attr(sh, "inputs:metallic", T.Float, 0.0)
    _attr(sh, "inputs:roughness", T.Float, 0.45)
    if EMISSIVE > 0:
        _attr(sh, "inputs:emissiveColor", T.Color3f, Gf.Vec3f(*rgb) * EMISSIVE)
    _attr(sh, "outputs:surface", T.Token)
    out = _attr(mat, "outputs:surface", T.Token)
    out.connectionPathList.explicitItems = [Sdf.Path(sh_path).AppendProperty("outputs:surface")]
    if not os.path.exists(PAINT_MDL):
        return
    # RTX: MDL paint on outputs:mdl:* (preferred over outputs:surface by the RTX renderer)
    md_path = f"{path}/MdlShader"
    md = _def(layer, md_path, "Shader")
    _attr(md, "info:implementationSource", T.Token, "sourceAsset", uniform=True)
    _attr(md, "info:mdl:sourceAsset", T.Asset, Sdf.AssetPath(_asset_path(layer, PAINT_MDL)), uniform=True)
    _attr(md, "info:mdl:sourceAsset:subIdentifier", T.Token, PAINT_MDL_NAME, uniform=True)
    _attr(md, "inputs:diffuse_tint", T.Color3f, Gf.Vec3f(*rgb))
    _attr(md, "inputs:project_uvw", T.Bool, True)
    _attr(md, "inputs:world_or_object", T.Bool, True)
    _attr(md, "inputs:texture_scale", T.Float2, Gf.Vec2f(PAINT_TILE, PAINT_TILE))
    _attr(md, "outputs:out", T.Token)
    for name in ("outputs:mdl:surface", "outputs:mdl:displacement", "outputs:mdl:volume"):
        o = _attr(mat, name, T.Token)
        o.connectionPathList.explicitItems = [Sdf.Path(md_path).AppendProperty("outputs:out")]


def _asset_path(layer, path: str) -> str:
    """`path` relative to the layer's file ("./..." or "../...", so it is anchored to the layer,
    not looked up on the search path); absolute for an anonymous layer or another drive.

    Absolute also for a layer in a package (.usdz): a relative path is resolved inside the
    package (plant_room.usdz[exts/...]), where the file does not exist, so the paint MDL fails
    and RTX drops the service colour."""
    real = layer.realPath
    in_package = layer.GetFileFormat().IsPackage() or Ar.IsPackageRelativePath(layer.identifier)
    if real and not layer.anonymous and not in_package:
        try:
            rel = os.path.relpath(path, os.path.dirname(real)).replace("\\", "/")
            return rel if rel.startswith(".") else "./" + rel
        except ValueError:
            pass
    return path.replace("\\", "/")


def _axis_vec(a, b) -> Tuple[Gf.Vec3d, float]:
    d = Gf.Vec3d(*b) - Gf.Vec3d(*a)
    k = max(range(3), key=lambda i: abs(d[i]))
    u = Gf.Vec3d(0, 0, 0)
    u[k] = 1.0 if d[k] > 0 else -1.0
    return u, abs(d[k])


def _frame(x: Gf.Vec3d, y: Gf.Vec3d, origin: Gf.Vec3d, sx: float, s: float) -> Gf.Matrix4d:
    """Matrix sending canonical X->x*sx, Y->y*s, Z->(x cross y)*s, then translating to origin."""
    z = Gf.Cross(x, y)
    return Gf.Matrix4d(
        x[0] * sx, x[1] * sx, x[2] * sx, 0,
        y[0] * s, y[1] * s, y[2] * s, 0,
        z[0] * s, z[1] * s, z[2] * s, 0,
        origin[0], origin[1], origin[2], 1,
    )


def _any_perp(d: Gf.Vec3d) -> Gf.Vec3d:
    return Gf.Vec3d(0, 0, 1) if abs(d[2]) < 0.5 else Gf.Vec3d(1, 0, 0)


def _piece_spec(layer, path, proto, matrix, mat_path):
    """Instanceable Xform referencing a prototype, placed by one matrix, bound to the material."""
    T = Sdf.ValueTypeNames
    spec = _def(layer, path, "Xform")
    spec.referenceList.Prepend(Sdf.Reference("", Sdf.Path(f"{PROTO_ROOT}/{proto}")))
    spec.instanceable = True
    spec.SetInfo("apiSchemas", Sdf.TokenListOp.Create(prependedItems=["MaterialBindingAPI"]))
    _attr(spec, "xformOp:transform", T.Matrix4d, matrix)
    _attr(spec, "xformOpOrder", T.TokenArray, Vt.TokenArray(["xformOp:transform"]), uniform=True)
    rel = Sdf.RelationshipSpec(spec, "material:binding", custom=False)
    rel.targetPathList.explicitItems = [Sdf.Path(mat_path)]


def _plan_pieces(points, radius) -> List[Tuple[str, str, Gf.Matrix4d]]:
    """[(piece name, prototype, matrix)] along the polyline. Raises ValueError if a straight
    run is too short for full-size elbows."""
    pts = [Gf.Vec3d(*p) for p in points]
    segs = [_axis_vec(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]
    segs = [(d, L) for d, L in segs if L > 1e-9]
    if not segs:
        return []
    # rebuild corner list without zero-length segments
    corners = [pts[0]]
    for d, L in segs:
        corners.append(corners[-1] + d * L)
    dirs = [d for d, _ in segs]
    lens = [L for _, L in segs]
    leg = LEG_LEN * radius
    n = len(segs)
    legs = [0.0] + [leg] * (n - 1) + [0.0]  # elbow leg at each corner (none at the ends)
    for i in range(n):
        if lens[i] < legs[i] + legs[i + 1] - 1e-6 * max(radius, 1e-9):
            raise ValueError(f"run {i + 1} ({lens[i]:.3f}) is too short for full-size elbows "
                             f"({legs[i] + legs[i + 1]:.3f})")

    pieces = []
    for i in range(1, n):
        m = _frame(-dirs[i - 1], dirs[i], corners[i], radius, radius)
        pieces.append((f"Elbow_{i:02d}", "Elbow", m))

    # straight runs, tiled with spools stretched to fit exactly
    spool = STRAIGHT_LEN * radius
    for i in range(n):
        d = dirs[i]
        run = lens[i] - legs[i] - legs[i + 1]
        if run <= 1e-6 * max(radius, 1e-9):
            continue
        count = max(1, int(round(run / spool)))
        piece_len = run / count
        start = corners[i] + d * legs[i]
        for j in range(count):
            m = _frame(d, _any_perp(d), start + d * (piece_len * j), piece_len / STRAIGHT_LEN, radius)
            pieces.append((f"Seg_{i:02d}_{j:02d}", "Straight", m))
    return pieces
