"""What did this run_python call actually change in the stage?

Listens to Usd.Notice.ObjectsChanged while the LLM's code runs and summarizes prims added / removed / changed, with
their world box center and size in meters. The LLM then sees the real effect without a separate verification call,
and "I created X" with nothing in `scene_changes` is an obvious failure.
"""
from pxr import Tf, Usd

MAX_ITEMS = 12
_IGNORE = ("/OmniverseKit_", "/Render", "/persistent")  # viewport cameras, render settings


def _ignored(path):
    return path.startswith(_IGNORE)


def _tops(paths):
    """Keep only the top-most paths (drop descendants of another path in the set)."""
    out = []
    for p in sorted(paths, key=lambda s: (s.count("/"), s)):
        if not any(p == t or p.startswith(t + "/") for t in out):
            out.append(p)
    return out


def _where(path):
    try:
        from .spatial import bbox
        b = bbox(path)
        return {"center_m": b["center"], "size_m": b["size"]}
    except Exception:
        return {}


class Recorder:
    def __init__(self):
        import omni.usd
        self.stage = omni.usd.get_context().get_stage()
        self.resynced, self.info = set(), {}
        self.before = set()
        self._key = None
        if self.stage is None:
            return
        self.before = {str(p.GetPath()) for p in self.stage.Traverse()}
        self._key = Tf.Notice.Register(Usd.Notice.ObjectsChanged, self._on_change, self.stage)

    def _on_change(self, notice, sender):
        try:
            for p in notice.GetResyncedPaths():
                self.resynced.add(str(p.GetPrimPath()))
            for p in notice.GetChangedInfoOnlyPaths():
                prim = str(p.GetPrimPath())
                if p.IsPropertyPath():
                    self.info.setdefault(prim, set()).add(p.name)
                else:
                    self.info.setdefault(prim, set())
        except Exception:
            pass

    def finish(self):
        """Summary dict ({} when nothing changed)."""
        if self._key is not None:
            self._key.Revoke()
            self._key = None
        import omni.usd
        stage = omni.usd.get_context().get_stage()
        if stage is None:
            return {"stage": "no stage open"}
        if stage is not self.stage:
            return {"stage": f"a different stage is open now: {stage.GetRootLayer().identifier}"}
        after = {str(p.GetPath()) for p in stage.Traverse()}
        added = _tops(p for p in after - self.before if not _ignored(p))
        removed = _tops(p for p in self.before - after if not _ignored(p))
        added_set = set(added)
        changed = {}
        for prim, props in list(self.info.items()) + [(p, set()) for p in self.resynced]:
            if _ignored(prim) or prim == "/" or prim not in after:
                continue
            if any(prim == a or prim.startswith(a + "/") for a in added_set):
                continue
            changed.setdefault(prim, set()).update(props)
        out = {}
        if added:
            out["added"] = [{"path": p, "type": stage.GetPrimAtPath(p).GetTypeName(), **_where(p)}
                            for p in added[:MAX_ITEMS]]
            if len(added) > MAX_ITEMS:
                out["added_more"] = len(added) - MAX_ITEMS
        if removed:
            out["removed"] = removed[:MAX_ITEMS] + ([f"... +{len(removed) - MAX_ITEMS}"] if len(removed) > MAX_ITEMS else [])
        if changed:
            if len(changed) > 3 * MAX_ITEMS:
                out["changed"] = f"{len(changed)} prims changed (simulation running or bulk edit); not listed"
            else:
                items = []
                for prim in _tops(changed)[:MAX_ITEMS]:
                    props = sorted(changed[prim])
                    item = {"path": prim, "attrs": props[:8]}
                    if any(a.startswith("xformOp") for a in props):
                        item.update(_where(prim))
                    items.append(item)
                out["changed"] = items
        return out


def start():
    try:
        return Recorder()
    except Exception:
        return None
