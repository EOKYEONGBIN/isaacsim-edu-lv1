"""Route markers drawn as one mesh: a ball, plus an arrow along the nozzle axis when the marker
has a direction (pure USD, no omni).

One Gprim on purpose: clicking the marker in the viewport selects the whole thing, so moving it
moves the arrow too, and rotating it turns the arrow. The direction is stored in the marker's
LOCAL frame (attribute routing:dir), so the router reads it through the marker's transform and the
route always follows the arrow (see extension._marker_dir).

The arrow points OUT of the equipment along the nozzle axis (core/ports.port_dir), at
both ends of a pipe: the side the pipe leaves the start nozzle / comes into the end nozzle from.
"""
import math

from pxr import Gf, UsdGeom, Vt

# sizes in meters (divided by metersPerUnit by the caller)
BALL_R = 0.08
ARROW_LEN = 0.45  # ball center -> arrow tip
SHAFT_R = 0.018
HEAD_R = 0.045
HEAD_LEN = 0.13
_SEGS = 16
_RINGS = 8


def _basis(direction):
    """(u, v, w) orthonormal with w = direction."""
    w = Gf.Vec3d(*direction).GetNormalized()
    a = Gf.Vec3d(1, 0, 0) if abs(w[0]) < 0.9 else Gf.Vec3d(0, 1, 0)
    u = Gf.Cross(a, w).GetNormalized()
    return u, Gf.Cross(w, u), w


def _mesh_data(scale, direction):
    """points, face counts, face indices, per-face part (0 ball, 1 arrow); local frame."""
    pts, counts, idx, part = [], [], [], []

    def ring(z, r):
        base = len(pts)
        for j in range(_SEGS):
            t = 2 * math.pi * j / _SEGS
            pts.append((r * math.cos(t), r * math.sin(t), z))
        return base

    def band(a, b, p):  # quads between two rings (a below b)
        for j in range(_SEGS):
            k = (j + 1) % _SEGS
            counts.append(4)
            idx.extend((a + j, a + k, b + k, b + j))
            part.append(p)

    def fan(center, rng, p, up):  # triangles from a ring to one point
        for j in range(_SEGS):
            k = (j + 1) % _SEGS
            counts.append(3)
            idx.extend((rng + j, rng + k, center) if up else (rng + k, rng + j, center))
            part.append(p)

    # ball
    r = BALL_R
    pts.append((0.0, 0.0, -r))
    south = 0
    rings = [ring(-r * math.cos(math.pi * i / _RINGS), r * math.sin(math.pi * i / _RINGS))
             for i in range(1, _RINGS)]
    pts.append((0.0, 0.0, r))
    north = len(pts) - 1
    fan(south, rings[0], 0, False)
    for a, b in zip(rings, rings[1:]):
        band(a, b, 0)
    fan(north, rings[-1], 0, True)

    if direction is not None:
        z0, z1 = BALL_R * 0.7, ARROW_LEN - HEAD_LEN
        s0, s1 = ring(z0, SHAFT_R), ring(z1, SHAFT_R)
        band(s0, s1, 1)
        h = ring(z1, HEAD_R)
        pts.append((0.0, 0.0, z1))
        fan(len(pts) - 1, h, 1, False)  # head base disc
        pts.append((0.0, 0.0, ARROW_LEN))
        fan(len(pts) - 1, h, 1, True)  # cone
        u, v, w = _basis(direction)
    else:
        u, v, w = Gf.Vec3d(1, 0, 0), Gf.Vec3d(0, 1, 0), Gf.Vec3d(0, 0, 1)
    out = [Gf.Vec3f(*((u * x + v * y + w * z) * scale)) for x, y, z in pts]
    return out, counts, idx, part


def define_marker(stage, path, pos, rgb, direction=None, mpu=1.0):
    """Marker mesh at `pos` (world == local, only a translate op). With `direction` (unit axis,
    world) it gets an arrow along it, drawn in a lighter shade of `rgb`. Returns the prim."""
    scale = 1.0 / (mpu or 1.0)
    points, counts, idx, part = _mesh_data(scale, direction)
    mesh = UsdGeom.Mesh.Define(stage, path)
    mesh.CreatePointsAttr(Vt.Vec3fArray(points))
    mesh.CreateFaceVertexCountsAttr(Vt.IntArray(counts))
    mesh.CreateFaceVertexIndicesAttr(Vt.IntArray(idx))
    mesh.CreateExtentAttr(UsdGeom.PointBased.ComputeExtent(Vt.Vec3fArray(points)))
    mesh.CreateSubdivisionSchemeAttr(UsdGeom.Tokens.none)
    mesh.CreateDoubleSidedAttr(True)
    ball = Gf.Vec3f(*rgb)
    arrow = Gf.Vec3f(*(c + (1.0 - c) * 0.45 for c in rgb))
    color = mesh.CreateDisplayColorPrimvar(UsdGeom.Tokens.uniform)
    color.Set(Vt.Vec3fArray([arrow if p else ball for p in part]))
    mesh.AddTranslateOp().Set(Gf.Vec3d(*pos))
    return mesh.GetPrim()


__all__ = ["define_marker"]
