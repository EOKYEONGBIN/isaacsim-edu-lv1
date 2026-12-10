"""find_prims core: find and count objects by keywords (pure pxr, testable without Kit).

Searched per prim: name, referenced asset file names, bound material, semantic labels, and for SimReady instance
roots their tags (asset name, category, class, model, manufacturer, wikidata qcode / class).
Korean or English keywords are expanded with SYNONYMS, so "덕트" also finds "air_duct", "HVAC_Duct" and a SimReady
vent whose only clue is the label "ventilation".

Counting: a SimReady instance is one object (its parts merge into it). A plain prim merges into its topmost matching
plain ancestor. A plain prim that CONTAINS matching SimReady instances (e.g. an "HVAC_Duct" folder of 10 segments) is
reported as a group, not as one object, so "덕트 몇 개" counts the segments.
"""
import os
import re

from pxr import Usd, UsdGeom, UsdShade

from . import simready

# Synonym groups: a keyword equal to a term pulls in the whole group. A Korean keyword that is not a term itself
# ("덕트는", "서버랙들") uses the terms inside it, except those inside a longer one ("서버랙" wins over "서버").
# Add site-specific words freely (Korean first, then English / abbreviations / model names).
SYNONYMS = [
    ["덕트", "에어덕트", "환기덕트", "공조덕트", "환기", "환풍", "duct", "air_duct", "airduct", "hvac", "vent", "ventilation"],
    ["배관", "파이프", "pipe", "piping", "tube"],
    ["밸브", "valve"],
    ["펌프", "pump"],
    ["칠러", "냉동기", "chiller"],
    ["냉각탑", "cooling_tower", "coolingtower"],
    ["항온항습기", "공조기", "crah", "crac", "ahu", "air_handler", "airhandler"],
    ["냉각분배", "cdu", "coolant_distribution"],
    ["무정전", "무정전전원", "유피에스", "ups", "uninterruptible"],
    ["배터리", "축전지", "battery"],
    # server racks only: bare "rack"/"cabinet" also hit PipeRack, partition Frame_Rack_*, FireCabinet.
    # SimReady racks carry the class "Compute Rack".
    ["서버랙", "서버 랙", "server_rack", "serverrack", "server rack", "compute_rack", "compute rack", "it_rack"],
    ["랙", "rack"],  # generic: any rack (server, pipe, cable), asked for as such
    ["서버", "server", "server_rack", "serverrack", "compute_rack", "compute rack"],   # servers live in racks here
    ["보일러", "boiler"],
    ["열교환기", "heat_exchanger", "heatexchanger"],
    # electrical panels only: a bare "panel" would also hit floor tiles / wall panels (RaisedFloor_Panel_A)
    ["분전반", "배전반", "전기패널", "switchboard", "switchgear", "panelboard", "distribution_board",
     "power_panel", "electrical_panel", "remote_power_panel", "rpp", "pdu"],
    ["패널", "판넬", "panel"],  # generic: any panel, asked for as such
    ["변압기", "transformer"],
    ["발전기", "generator"],
    ["케이블트레이", "케이블", "cable", "cable_tray"],
    ["소화기", "extinguisher", "fire_ext", "fireext"],
    ["소화전", "옥내소화전", "소화전함", "hydrant", "firecabinet", "fire_cabinet", "fire_hose"],
    ["의자", "chair", "seat"],
    ["책상", "desk"],
    ["테이블", "table"],
    ["선반", "shelf", "shelves", "shelving"],
    ["박스", "상자", "box", "crate", "carton"],
    ["팔레트", "파레트", "pallet"],
    ["지게차", "forklift"],
    ["컨베이어", "conveyor"],
    ["로봇", "robot", "manipulator"],
    ["카메라", "camera"],
    ["조명", "라이트", "light", "lamp"],
    ["문", "door"],
    ["창문", "window"],
    ["벽", "칸막이", "wall", "partition"],
    ["바닥", "floor", "ground"],
    ["기둥", "column", "pillar"],
    ["계단", "stair", "stairs"],
    ["탱크", "tank"],
    ["모터", "motor"],
    ["팬", "송풍기", "fan", "blower"],
    ["사람", "작업자", "person", "human", "worker", "character"],
]
SHORT_TERM = 4  # terms this short match whole words only ("ups" must not match "groups", "vent" not "inventory");
                # so do one-syllable Korean terms ("문" must not match "창문")

_SKIP_TYPES = {"Shader", "Material", "GeomSubset", "Scope", "NodeGraph"}

# Names that mention a thing without being it (checked on the prim NAME only):
#   "ChillerRoom", "Floor_ServerRoom"        -> a place named after it: the term is followed by "room"
#   "Partition_Chiller_Server", "Wall_..."   -> building structure named after the rooms it separates
#   "Frame_DuctPen_A", "Pipe_Sleeve_01"      -> an opening FOR the thing (penetration / sleeve / opening)
# Such a name match is skipped unless the user asked for the structure itself (벽, 바닥 ...).
_STRUCTURE_TOKENS = {"partition", "wall", "floor", "ceiling", "slab", "roof"}
_OPENING_TOKENS = {"pen", "penetration", "sleeve", "opening", "cutout", "hole"}
_STRUCTURE_TERMS = _STRUCTURE_TOKENS | {t for g in SYNONYMS if set(g) & _STRUCTURE_TOKENS for t in g}
_PLACE_AFTER = re.compile(r"[_\s-]?rooms?(?![a-z])")


def _mentions_only(name, term, place_only=False):
    """Why a name hit on `term` is not the object itself ('place' / 'structure' / 'opening'), or None.
    place_only: for material names, where "RaisedFloor_Panel_A" is a real panel material, only rooms count."""
    toks = set(_tokens(name))
    if not place_only and toks & _OPENING_TOKENS:
        return "opening"
    if not place_only and toks & _STRUCTURE_TOKENS and term not in _STRUCTURE_TERMS:
        return "structure"
    low = name.lower()
    spots = [m.end() for m in re.finditer(re.escape(term), low)]
    if spots and all(_PLACE_AFTER.match(low, e) for e in spots):
        return "place"
    return None
_SYSTEM_PREFIXES = ("/OmniverseKit_", "/Render")
_HANGUL = re.compile(r"[가-힣]")


def asset_files(prim):
    """File names of references/payloads authored on this prim (e.g. ['donut.usd'])."""
    files = []
    if not (prim.HasAuthoredReferences() or prim.HasAuthoredPayloads()):  # cheap check; GetPrimStack is slow
        return files
    for spec in prim.GetPrimStack():
        for lst in (spec.referenceList, spec.payloadList):
            for item in list(lst.prependedItems) + list(lst.appendedItems) + list(lst.explicitItems):
                name = os.path.basename(item.assetPath or "")
                if name and name not in files:
                    files.append(name)
    return files


def material_name(prim):
    try:
        mat, _ = UsdShade.MaterialBindingAPI(prim).ComputeBoundMaterial()
    except Exception:
        return None
    return mat.GetPrim().GetName() if mat else None


def semantic_labels(prim):
    """{'label wikidata_class': 'ventilation', ...} from SemanticsLabelsAPI (new) and SemanticsAPI (old)."""
    out = {}
    for schema in prim.GetAppliedSchemas():
        if ":" not in schema:
            continue
        kind, inst = schema.split(":", 1)
        if kind == "SemanticsLabelsAPI":
            val = prim.GetAttribute(f"semantics:labels:{inst}").Get()
        elif kind == "SemanticsAPI":
            val = prim.GetAttribute(f"semantic:{inst}:params:semanticData").Get()
        else:
            continue
        if val:
            out[f"label {inst}"] = " ".join(str(v) for v in val) if not isinstance(val, str) else val
    return out


def _tokens(text):
    """'HVACDuct_Seg01' -> ['hvac', 'duct', 'seg', '01']."""
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    text = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", text)
    text = re.sub(r"([A-Za-z])([0-9])|([0-9])([A-Za-z])", lambda m: " ".join(g for g in m.groups() if g), text)
    return [t for t in re.split(r"[^0-9A-Za-z가-힣]+", text.lower()) if t]


def _split_terms(terms):
    """(long terms: substring match, short terms: whole-word match)."""
    long_t = [t for t in terms if len(t) >= 2 and _HANGUL.search(t) or len(t) > SHORT_TERM]
    return long_t, [t for t in terms if t not in long_t]


def _match(text, long_t, short_t):
    """First term matching text, or None. Tokenizes only when a short term could match."""
    low = text.lower()
    for t in long_t:
        if t in low:
            return t
    if short_t and any(t in low for t in short_t):
        toks = _tokens(text)
        for t in short_t:  # whole word, plural allowed: "door"/"doors" yes, "doorframe"/"fanuc" no
            if any(tok in (t, t + "s", t + "es") for tok in toks):
                return t
    return None


def expand_keywords(keywords):
    """Original keywords + synonyms. Returns (terms, {keyword: added terms})."""
    if isinstance(keywords, str):
        keywords = keywords.replace(",", " ").split()
    kws = [k.strip().lower() for k in keywords if k and k.strip()]
    terms, added = list(dict.fromkeys(kws)), {}
    for kw in kws:
        hit = [g for g in SYNONYMS if kw in g]
        if not hit and _HANGUL.search(kw):
            inside = {t for g in SYNONYMS for t in g if len(t) >= 2 and _HANGUL.search(t) and t in kw}
            inside = {t for t in inside if not any(t != o and t in o for o in inside)}  # "서버랙": drop "서버"
            hit = [g for g in SYNONYMS if inside.intersection(g)]
        for group in hit:
            new = [t for t in group if t not in terms]
            terms += new
            if new:
                added.setdefault(kw, []).extend(new)
    return terms, added


def find_objects(stage, keywords, root="/", max_results=60):
    terms, added = expand_keywords(keywords)
    if not terms:
        raise ValueError("keywords is empty")
    long_t, short_t = _split_terms(terms)
    root_prim = stage.GetPrimAtPath(root)
    if not root_prim or not root_prim.IsValid():
        raise ValueError(f"프림이 없습니다: {root}")
    mpu = UsdGeom.GetStageMetersPerUnit(stage) or 1.0
    xcache = UsdGeom.XformCache()
    cache = simready._LayerCache()

    hits = {}            # path -> (prim, why, owning SimReady root or None)
    sr_roots = {}        # SimReady root path -> asset name
    cur_sr = None        # SimReady root we are inside (depth-first traversal)
    skipped = {}         # reason -> paths whose NAME only mentions the term (rooms, walls, openings)
    scanned = 0
    it = iter(Usd.PrimRange(root_prim))
    for prim in it:
        if prim.IsPseudoRoot():
            continue
        path = str(prim.GetPath())
        if prim.GetTypeName() in _SKIP_TYPES or path.startswith(_SYSTEM_PREFIXES):
            it.PruneChildren()
            continue
        scanned += 1
        if cur_sr and not path.startswith(cur_sr + "/"):
            cur_sr = None
        fields = {"name": prim.GetName()}
        files = asset_files(prim)
        if files:
            fields["asset_file"] = " ".join(files)
        if prim.IsA(UsdGeom.Gprim):
            fields["material"] = material_name(prim) or ""
        fields.update(semantic_labels(prim))
        if cur_sr is None:
            info = simready.root_info(prim, cache)
            if info:
                cur_sr = path
                tags = simready.tag_fields(info)
                fields.update(tags)
                sr_roots[path] = tags.get("simready asset_name") or (info[1] or prim.GetName())
        for field, text in fields.items():
            term = _match(text, long_t, short_t) if text else None
            if term and field in ("name", "material"):   # materials are named after rooms too (Floor_ServerRoom)
                why_not = _mentions_only(text, term, place_only=field == "material")
                if why_not:
                    lst = skipped.setdefault(why_not, [])
                    if not lst or lst[-1] != path:
                        lst.append(path)
                    continue
            if term:
                hits[path] = (prim, f"{field} '{text[:60]}' ~ '{term}'", cur_sr)
                break

    # unit = the object a hit belongs to (parts of a SimReady asset -> the asset)
    units = {}
    for path, (prim, why, owner) in hits.items():
        unit = owner or path
        if unit not in units or unit == path:
            units[unit] = why if unit == path else f"part {path.rsplit('/', 1)[-1]}: {why}"
    sr_units = {u for u in units if u in sr_roots}
    plain = set(units) - sr_units
    # a group holds MATCHING SimReady instances (counted instead); a rack of unrelated SimReady servers is one rack
    groups = {u for u in plain if any(s.startswith(u + "/") for s in sr_units)}
    objects_plain = plain - groups
    objects = sr_units | {u for u in objects_plain
                          if not any(u.startswith(a + "/") for a in objects_plain if a != u)}

    def pos(path):
        p = stage.GetPrimAtPath(path)
        if p.IsA(UsdGeom.Xformable):
            return [round(v * mpu, 3) for v in xcache.GetLocalToWorldTransform(p).ExtractTranslation()]
        return None

    items = []
    for path in sorted(objects, key=lambda p: (p not in sr_roots, p)):  # SimReady assets first (survive truncation)
        prim = stage.GetPrimAtPath(path)
        info = {"path": path, "type": prim.GetTypeName() or "(none)", "matched_by": units[path]}
        if path in sr_roots:
            info["simready_asset"] = sr_roots[path]
        p = pos(path)
        if p is not None:
            info["position_m"] = p
        items.append(info)
    group_items = []
    for g in sorted(groups):
        inside = [s for s in sr_roots if s.startswith(g + "/")]
        group_items.append({"path": g, "matched_by": units[g], "simready_instances_inside": len(inside),
                            "matched_objects_inside": sum(1 for o in objects if o.startswith(g + "/"))})

    result = {
        "keywords": terms,
        "count": len(items),
        "matching_prims_total": len(hits),
        "prims_scanned": scanned,
        "results": items[:max_results],
        "results_truncated": len(items) > max_results,
        "note": ("count = distinct objects: a SimReady asset counts once (its parts merged), other nested matches "
                 "merge into their topmost matching prim. Searched: names, asset files, materials, semantic labels, "
                 "SimReady tags (asset name, category, class, model). If count is 0, try other synonyms before "
                 "saying the object does not exist."),
    }
    if added:
        result["synonyms_added"] = added
    if skipped:
        result["skipped_name_mentions"] = {k: {"count": len(v), "examples": v[:4]} for k, v in skipped.items()}
        result["note"] += (" skipped_name_mentions = names that only mention the word (a room 'ChillerRoom', a wall "
                           "'Partition_Chiller_Server', an opening 'Frame_DuctPen'): not counted. Use them only if the "
                           "user asks for the room/wall itself.")
    if group_items:
        result["groups"] = group_items
        result["note"] += (" groups = folders whose name matched and that contain matching SimReady instances: they are NOT "
                           "counted as objects; their matching instances are counted individually.")
    return result
