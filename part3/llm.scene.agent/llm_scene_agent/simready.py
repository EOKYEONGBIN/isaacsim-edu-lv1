"""SimReady assets in the stage: what they are, how many, and their weight (pure pxr, testable without Kit).

A text LLM cannot reliably dig weights out of a big stage and add them up, so this module finds every SimReady
instance, reads its metadata, groups instances of the same asset and does the arithmetic. The LLM reports the
numbers (with the formula) instead of computing them.

Where SimReady assets keep their weight (checked in this order):
  1. the asset layer's customLayerData["SimReady_Metadata"]["mass"]      (Vertiv equipment, NVIDIA props)
  2. the asset root prim attribute "aif:core:weight"                     (AIF equipment, e.g. chillers)
  3. the sum of "physics:mass" of the rigid bodies under the instance     (physics-ready props)
If none exists the asset is listed under "missing_weight": never guess a weight from size or density.
"""
import os
import re

from pxr import Sdf, Usd, UsdGeom, UsdPhysics

# Metadata keys never passed to the LLM (company policy: no price / customer data in prompts)
SENSITIVE_WORDS = ("price", "cost", "customer", "가격", "고객")
# SimReady_Metadata keys worth showing (others such as validation/Variants are large and not useful)
_META_KEYS = ("asset_name", "category", "asset_type", "author", "qcode", "asset_extents", "asset_license")
_ATTR_PREFIXES = ("aif:", "semantics:labels:")
# shown without detail=True (full aif:spec:* lists are long: ask for one asset with detail=True)
_BRIEF_KEYS = ("asset_type", "author", "asset_extents", "qcode", "aif:core:manufacturer", "aif:core:modelNumber",
               "aif:core:assetDescription", "semantics:labels:wikidata_class")
_NOISE_KEYS = ("aif:core:assetValidatorVersion", "aif:core:sceneOptimizerVersion", "aif:core:geometrympv")
MAX_INSTANCES_SHOWN = 10


def _sensitive(key):
    k = str(key).lower()
    return any(w in k for w in SENSITIVE_WORDS)


def _num(value):
    """'830', 830.0, '830 kg' -> 830.0; anything else -> None."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    m = re.search(r"-?\d+(?:\.\d+)?", str(value).replace(",", ""))
    return float(m.group()) if m else None


def _fmt(x):
    """Number for a formula: no trailing .0, thousands separators."""
    x = round(float(x), 3)
    return f"{x:,.0f}" if x == int(x) else f"{x:,.3f}".rstrip("0").rstrip(".")


def _plain(v):
    if isinstance(v, (list, tuple)) or type(v).__name__.startswith(("Vec", "Vt")):
        try:
            return [round(float(x), 3) for x in v]
        except Exception:
            pass
    if isinstance(v, float):
        return round(v, 3)
    return v if isinstance(v, (int, str, bool)) or v is None else str(v)


class _LayerCache:
    def __init__(self):
        self._meta = {}

    def simready_meta(self, layer, asset_path):
        """SimReady_Metadata of the referenced layer ({} if none), plus its file name."""
        try:
            abs_path = layer.ComputeAbsolutePath(asset_path)
        except Exception:
            abs_path = asset_path
        if abs_path not in self._meta:
            meta = {}
            try:
                ref = Sdf.Layer.Find(abs_path) or Sdf.Layer.FindOrOpen(abs_path)
                data = ref.customLayerData if ref else {}
                meta = dict(data.get("SimReady_Metadata") or {})
                if not meta.get("asset_name") and data.get("asset_name"):
                    meta["asset_name"] = data["asset_name"]
            except Exception:
                pass
            self._meta[abs_path] = meta
        return self._meta[abs_path]


def _references(prim):
    """(layer, assetPath) of every external reference / payload authored on this prim."""
    out = []
    for spec in prim.GetPrimStack():
        for lst in (spec.referenceList, spec.payloadList):
            for item in list(lst.prependedItems) + list(lst.appendedItems) + list(lst.explicitItems):
                if item.assetPath:
                    out.append((spec.layer, item.assetPath))
    return out


def _aif_attrs(prim):
    return {a.GetName(): a.Get() for a in prim.GetAttributes()
            if a.GetName().startswith(_ATTR_PREFIXES) and a.HasAuthoredValue()}


def _physics_mass(prim, kg_per_unit):
    """Sum of authored physics:mass under prim (instance proxies included), in kg; (None, 0) if none.
    The topmost mass wins: a rigid body's mass overrides the masses of its child colliders (UsdPhysics rule),
    so children of a prim with a mass are not added again."""
    total, bodies = 0.0, 0
    it = iter(Usd.PrimRange(prim, Usd.TraverseInstanceProxies()))
    for p in it:
        if p.HasAPI(UsdPhysics.MassAPI):
            m = UsdPhysics.MassAPI(p).GetMassAttr().Get()
            if m:  # 0 = "not set, use density"
                total += float(m)
                bodies += 1
                it.PruneChildren()
    return (total * kg_per_unit, bodies) if bodies else (None, 0)


_AIF_MARKERS = ("aif:core:simreadyVersion", "aif:core:assetClass", "aif:core:weight")


def root_info(prim, cache):
    """(meta, asset_file, attrs) if prim is a SimReady instance root, else None. Cheap for ordinary prims."""
    meta, asset_file = {}, None
    if prim.HasAuthoredReferences() or prim.HasAuthoredPayloads():
        for layer, asset_path in _references(prim):
            m = cache.simready_meta(layer, asset_path)
            if m or "simready" in asset_path.lower():
                meta, asset_file = m, os.path.basename(asset_path)
                break
    # asset_file is set only for a layer with SimReady_Metadata or a path containing "simready"
    if asset_file is None and not any(prim.HasAttribute(a) for a in _AIF_MARKERS):
        return None
    return meta, asset_file, _aif_attrs(prim)


# SimReady fields used as search tags (find_prims): field label -> metadata key / attribute
_TAG_META = {"asset_name": "asset_name", "category": "category", "qcode": "qcode"}
_TAG_ATTRS = {"class": "aif:core:assetClass", "model": "aif:core:modelNumber", "manufacturer": "aif:core:manufacturer"}


def tag_fields(info):
    """{label: text} search tags of a SimReady root from root_info()."""
    meta, asset_file, attrs = info
    out = {f"simready {k}": str(meta[v]) for k, v in _TAG_META.items() if meta.get(v)}
    out.update({f"simready {k}": str(attrs[v]) for k, v in _TAG_ATTRS.items() if attrs.get(v)})
    for k, v in attrs.items():  # semantics:labels:wikidata_class = [ventilation]
        if k.startswith("semantics:labels:") and v:
            out[f"label {k.rsplit(':', 1)[-1]}"] = " ".join(str(x) for x in v)
    return {k: v for k, v in out.items() if not _sensitive(k)}


def _instance(prim, cache, kg_per_unit, mpu, xcache):
    """Info dict if prim is a SimReady instance root, else None."""
    found = root_info(prim, cache)
    if found is None:
        return None
    meta, asset_file, attrs = found

    name = (meta.get("asset_name") or (os.path.splitext(asset_file)[0] if asset_file else None)
            or attrs.get("aif:core:assetClass") or prim.GetName())
    category = meta.get("category") or attrs.get("aif:core:assetClass")
    if not category:
        labels = attrs.get("semantics:labels:wikidata_class")
        category = ", ".join(labels) if labels else None

    weight, source = _num(meta.get("mass")), "SimReady_Metadata.mass"
    if weight is None:
        weight, source = _num(attrs.get("aif:core:weight")), "aif:core:weight"
    phys, bodies = (None, 0)
    if weight is None or _num(meta.get("rigid_body_count")):
        phys, bodies = _physics_mass(prim, kg_per_unit)
    if weight is None and phys is not None:
        weight, source = phys, f"physics:mass (sum of {bodies} bodies)"
    if weight is None:
        source = None

    info = {
        "path": str(prim.GetPath()),
        "asset": str(name),
        "category": category,
        "weight_kg": None if weight is None else round(weight, 3),
        "weight_source": source,
        "position_m": [round(v * mpu, 3) for v in xcache.GetLocalToWorldTransform(prim).ExtractTranslation()],
    }
    if phys is not None and weight is not None and abs(phys - weight) > 0.01 * max(weight, 1e-9):
        info["physics_mass_kg"] = round(phys, 3)  # simulation mass differs from the catalogue weight
    extra = {k: _plain(meta[k]) for k in _META_KEYS if k in meta and k not in ("asset_name", "category")}
    extra.update({k: _plain(v) for k, v in attrs.items() if k not in ("aif:core:weight", "aif:core:assetClass")})
    if asset_file:
        extra["asset_file"] = asset_file
    info["metadata"] = {k: v for k, v in extra.items()
                        if not _sensitive(k) and k not in _NOISE_KEYS and v not in ("", None, [])}
    return info


def _brief(meta):
    out = {k: meta[k] for k in _BRIEF_KEYS if k in meta}
    desc = out.get("aif:core:assetDescription")
    if isinstance(desc, str) and len(desc) > 100:
        out["aif:core:assetDescription"] = desc[:100] + "..."
    return out


def list_simready_assets(stage, root="/", asset=None, detail=False, max_instances_shown=MAX_INSTANCES_SHOWN):
    """Group the SimReady instances under root by asset and total their weight.

    asset:  keep only assets whose name or category contains this text (case-insensitive), e.g. "UPS", "APM2"
    detail: include every metadata field (spec sheet) instead of a short summary
    """
    root_prim = stage.GetPrimAtPath(root)
    if not root_prim or not root_prim.IsValid():
        raise ValueError(f"프림이 없습니다: {root}")
    kg_per_unit = UsdPhysics.GetStageKilogramsPerUnit(stage) or 1.0
    mpu = UsdGeom.GetStageMetersPerUnit(stage) or 1.0
    cache, xcache = _LayerCache(), UsdGeom.XformCache()

    instances = []
    it = iter(Usd.PrimRange(root_prim))
    for prim in it:
        path = str(prim.GetPath())
        if path.startswith(("/OmniverseKit_", "/Render")):
            it.PruneChildren()
            continue
        info = _instance(prim, cache, kg_per_unit, mpu, xcache)
        if info:
            it.PruneChildren()  # parts of one asset are not separate assets
            if asset and asset.lower() not in f"{info['asset']} {info['category'] or ''}".lower():
                continue
            instances.append(info)

    groups = {}
    for inst in instances:  # same asset with a different weight (overridden) becomes its own group
        groups.setdefault((inst["asset"], inst["weight_kg"]), []).append(inst)

    assets, missing, total = [], [], 0.0
    for (name, w), items in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1] or 0)):
        first = items[0]
        entry = {"asset": name, "category": first["category"], "count": len(items), "unit_weight_kg": w,
                 "weight_source": first["weight_source"],
                 "metadata": first["metadata"] if detail else _brief(first["metadata"])}
        if w is not None:
            sub = w * len(items)
            total += sub
            entry["subtotal_kg"] = round(sub, 3)
            entry["formula"] = f"{_fmt(w)} kg x {len(items)} = {_fmt(sub)} kg"
        else:
            missing.append(name)
        if "physics_mass_kg" in first:
            entry["physics_mass_kg"] = first["physics_mass_kg"]
        entry["instances"] = [{"path": i["path"], "position_m": i["position_m"]} for i in items[:max_instances_shown]]
        if len(items) > max_instances_shown:
            entry["instances_truncated"] = len(items) - max_instances_shown
        assets.append(entry)

    weighed = [a for a in assets if a["unit_weight_kg"] is not None]
    return {
        "root": root,
        "filter": asset,
        "asset_types": len(assets),
        "instance_count": len(instances),
        "assets": assets,
        "total_weight_kg": round(total, 3),
        "total_formula": (" + ".join(_fmt(a["subtotal_kg"]) for a in weighed) + f" = {_fmt(total)} kg") if weighed else None,
        "missing_weight": missing,
        "note": ("Numbers are computed by this tool: report them with the formula, do not recompute. "
                 "missing_weight = no weight metadata: say so, never estimate. "
                 "physics_mass_kg = the simulation mass set in the stage differs from the catalogue weight. "
                 + ("" if detail else "metadata is a summary: pass asset=<name> and detail=true for the full spec.")),
    }
