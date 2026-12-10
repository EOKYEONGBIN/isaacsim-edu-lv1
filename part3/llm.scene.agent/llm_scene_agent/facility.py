"""Facility asset model shared by status / violations / compare / kpi (pure pxr, testable without Kit).

What counts as what (plant_room.usd)
  asset   topmost prim with asset:tag (RK-B01, UPS-01, CRAH-01, SL-02 ...); its parts are not assets
  space   prim with space:name (/World/ServerRoom = 서버실): area, allowed floor load, design temperature ...
  room    of an asset = its loc:room text, else the space it sits under, else "기타"

Sensitive attributes (price, cost, customer ...) are never returned (SENSITIVE).
"""
import re

from pxr import Usd, UsdGeom

SENSITIVE = re.compile(r"price|cost|customer|가격|고객|단가|금액|견적", re.I)
SYSTEM_PREFIXES = ("/OmniverseKit_", "/Render")
DATA_NS = ("asset:", "perf:", "elec:", "weight:", "hydro:", "dim:", "fm:", "loc:", "space:", "code:", "layout:")
G = 9.80665
_NUM = re.compile(r"^\s*[-+]?\d[\d,]*(\.\d+)?\s*$")


def attr(prim, name, default=None):
    a = prim.GetAttribute(name) if prim else None
    return a.Get() if a and a.HasAuthoredValue() else default


def num(v):
    """float of a number or a numeric string ('1,067'), else None."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v)
    return float(s.replace(",", "")) if _NUM.match(s) else None


def fnum(prim, name):
    return num(attr(prim, name))


def plain(v):
    if isinstance(v, (bool, int, str)) or v is None:
        return v
    if isinstance(v, float):
        return round(v, 4)
    try:
        return [plain(x) for x in v]
    except TypeError:
        return str(v)


def data_attrs(prim):
    """{name: value} of the facility data namespaces (asset:, perf:, elec: ...), sensitive keys left out."""
    out = {}
    for a in prim.GetAuthoredAttributes():
        n = a.GetName()
        if n.startswith(DATA_NS) and not SENSITIVE.search(n):
            v = a.Get()
            if v is not None and v != "":
                out[n] = plain(v)
    return out


def descendant_value(prim, name):
    """First authored value of `name` on the prim or a descendant (e.g. aif:spec:* lives on <asset>/SimReady)."""
    for p in Usd.PrimRange(prim):
        v = attr(p, name)
        if v is not None:
            return v
    return None


# ---------------------------------------------------------------- walking the stage
def _root_prim(stage, root):
    prim = stage.GetPrimAtPath(root or "/")
    if not prim or not prim.IsValid():
        raise ValueError(f"프림이 없습니다: {root}")
    return prim


def assets(stage, root="/"):
    """Topmost prims with asset:tag under root (spaces themselves are walked through, not returned)."""
    it = iter(Usd.PrimRange(_root_prim(stage, root)))
    for prim in it:
        if prim.IsPseudoRoot():
            continue
        if str(prim.GetPath()).startswith(SYSTEM_PREFIXES):
            it.PruneChildren()
            continue
        if prim.HasAttribute("asset:tag") and not prim.HasAttribute("space:name"):
            yield prim
            it.PruneChildren()


def spaces(stage):
    """{path: {name, area_m2, floorLoad_kNm2, designTemp, designHumidity, use}} of prims with space:name."""
    out = {}
    for prim in stage.Traverse():
        if prim.HasAttribute("space:name"):
            out[str(prim.GetPath())] = {
                "path": str(prim.GetPath()), "name": attr(prim, "space:name"),
                "area_m2": fnum(prim, "space:area_m2"), "floorLoad_kNm2": fnum(prim, "space:floorLoad_kNm2"),
                "designTemp": attr(prim, "space:designTemp"), "designHumidity": attr(prim, "space:designHumidity"),
                "use": attr(prim, "space:use")}
    return out


def room_of(prim, space_map):
    """Room name of an asset: loc:room, else the enclosing space's name, else '기타'."""
    r = attr(prim, "loc:room")
    if r:
        return str(r)
    p = prim.GetParent()
    while p and not p.IsPseudoRoot():
        s = space_map.get(str(p.GetPath()))
        if s:
            return s["name"]
        p = p.GetParent()
    return "기타 (방 밖)"


def space_by_name(space_map, name):
    for s in space_map.values():
        if s["name"] == name:
            return s
    return None


def ident(prim):
    return {"path": str(prim.GetPath()), "tag": attr(prim, "asset:tag"), "name": attr(prim, "asset:name")}


def weight_kg(prim):
    """(kg, source): weight:operating_kg, else weight:dry_kg, else (None, None). Never estimated."""
    for n in ("weight:operating_kg", "weight:dry_kg"):
        v = fnum(prim, n)
        if v is not None:
            return v, n
    return None, None


def _key(text):
    return re.sub(r"[\s_\-]", "", str(text or "")).lower()


def resolve(stage, text, root="/"):
    """Prims for a user word: a prim path, else assets / spaces whose tag, name, asset:name or space:name match.
    Exact tag / name first; then 'contains'."""
    text = str(text).strip()
    if text.startswith("/"):
        prim = stage.GetPrimAtPath(text)
        return [prim] if prim and prim.IsValid() else []
    k = _key(text)
    cands = list(assets(stage, root)) + [stage.GetPrimAtPath(p) for p in spaces(stage)]
    fields = lambda p: [p.GetName(), attr(p, "asset:tag"), attr(p, "asset:name"), attr(p, "space:name")]  # noqa: E731
    exact = [p for p in cands if any(_key(f) == k for f in fields(p) if f)]
    if exact:
        return exact
    return [p for p in cands if any(k in _key(f) for f in fields(p) if f)]


# ---------------------------------------------------------------- geometry
class Boxes:
    """World axis-aligned boxes in meters, cached per call."""

    def __init__(self, stage):
        self.mpu = UsdGeom.GetStageMetersPerUnit(stage) or 1.0
        self.up = 1 if UsdGeom.GetStageUpAxis(stage) == UsdGeom.Tokens.y else 2
        self.horiz = [k for k in range(3) if k != self.up]
        self._cache = UsdGeom.BBoxCache(Usd.TimeCode.Default(), [UsdGeom.Tokens.default_, UsdGeom.Tokens.render])
        self._boxes = {}

    def box(self, prim):
        p = str(prim.GetPath())
        if p not in self._boxes:
            r = self._cache.ComputeWorldBound(prim).ComputeAlignedRange()
            self._boxes[p] = None if r.IsEmpty() else (
                [v * self.mpu for v in r.GetMin()], [v * self.mpu for v in r.GetMax()])
        return self._boxes[p]


def overlap_depth(a, b):
    """Per-axis overlap (m) of two boxes; all > 0 = the boxes intersect."""
    return [min(a[1][k], b[1][k]) - max(a[0][k], b[0][k]) for k in range(3)]
