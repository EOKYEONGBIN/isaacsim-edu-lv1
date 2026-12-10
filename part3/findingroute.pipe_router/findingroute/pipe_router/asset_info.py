"""'설비 정보' window: the equipment-schedule properties of whatever is picked in the viewport.

Picking selects the leaf piece (a cylinder of the boiler, a mesh inside a referenced model, an
instance proxy of a rack), while tools/asset_properties.py writes the full property set (asset:*,
loc:*, perf:*, ...) on the asset group above it. Kit's Property window only shows the picked prim,
so this window resolves the owner: the part:asset relationship if the piece has one, otherwise the
nearest ancestor carrying asset:tag or space:* (rooms). It shows the picked piece's own grouped
properties (part:*, port:*) and then the owner's, grouped by their displayGroup and labelled with
their displayName, in the prim's propertyOrder. Relationship targets (feeder, nozzles) are buttons
that select the target.
"""
import unicodedata

import carb.eventdispatcher
import omni.kit.app
import omni.ui as ui
import omni.usd
from pxr import Sdf, Usd

from .prop_docs import describe

WINDOW_TITLE = "설비 정보"
OWNER_ATTRS = ("asset:tag",)
OWNER_NAMESPACES = ("space:",)
FONT = 28
# Key/value rows: omni.ui's word_wrap is not used there. In a height=0 HStack a wrapped label can be
# drawn on two lines while its row keeps a one-line height, so the second line lands on the next row.
# Instead the text is broken with explicit newlines (_wrap) for pixel column widths taken from the
# window width (key 40 %, value the rest), and the rows are rebuilt when the window width changes.
KEY_SHARE = 0.4
ROW_SPACING = 6
CONTENT_MARGIN = 48  # scrollbar + collapsable frame padding + a safety margin [px]
BUTTON_HEIGHT = 42
STYLE = {
    "Label": {"font_size": FONT},
    "Button.Label": {"font_size": 26},
    "CollapsableFrame": {"font_size": 28},
    "Label::head": {"font_size": 33, "color": 0xFFFFD27A},
    "Label::path": {"font_size": 22, "color": 0xFF9A9A9A},
    "Label::key": {"color": 0xFFB8B8B8},
    "Label::hint": {"font_size": 26, "color": 0xFFA0A0A0},
    # property tooltip (_build_tooltip): dark box, variable name on top, description below
    "Tooltip": {"background_color": 0xFF262626, "border_color": 0xFF5A5A5A, "border_width": 1},
    "Rectangle::tip": {"background_color": 0xFF262626},
    "Label::tip_name": {"font_size": 22, "color": 0xFF7AD2FF},
    "Label::tip_label": {"font_size": 24, "color": 0xFFFFFFFF},
    "Label::tip_doc": {"font_size": 22, "color": 0xFFD0D0D0},
}
TOOLTIP_WIDTH = 520  # wrap width of the tooltip description [px]


def _is_owner(prim):
    if any(prim.HasAttribute(name) for name in OWNER_ATTRS):
        return True
    return any(name.startswith(OWNER_NAMESPACES) for name in prim.GetPropertyNames())


def find_owner(prim):
    """The prim holding the asset's property set for a picked prim (itself, its part:asset target or
    the nearest owner ancestor), or None."""
    rel = prim.GetRelationship("part:asset")
    if rel:
        for target in rel.GetTargets():
            owner = prim.GetStage().GetPrimAtPath(target)
            if owner and owner.IsValid():
                return owner
    q = prim
    while q and q.IsValid() and not q.IsPseudoRoot():
        if _is_owner(q):
            return q
        q = q.GetParent()
    return None


def grouped_props(prim):
    """[(display group, [property, ...]), ...] of the prim's custom properties that carry a display
    group (the ones written by tools/asset_properties.py), groups in first-seen propertyOrder."""
    groups = {}
    for prop in prim.GetAuthoredProperties():
        if not prop.IsCustom():
            continue
        group = prop.GetDisplayGroup()
        if group:
            groups.setdefault(group, []).append(prop)
    return list(groups.items())


def _fmt(value):
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "예" if value else "아니오"
    if isinstance(value, float):
        if value.is_integer():
            return f"{int(value):,}"
        return f"{value:,.3f}".rstrip("0").rstrip(".")
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, (str, Sdf.AssetPath)):
        return str(value.path if isinstance(value, Sdf.AssetPath) else value)
    try:  # arrays / vectors
        return ", ".join(_fmt(v) for v in value)
    except TypeError:
        return str(value)


def _char_width(ch, font_size):
    """Estimated advance of one character [px], on the wide side so a line never overflows."""
    if ch == " ":
        return 0.3 * font_size
    if unicodedata.east_asian_width(ch) in ("W", "F"):  # Hangul, CJK
        return 1.0 * font_size
    return 0.62 * font_size


def _wrap(text, width, font_size=FONT):
    """The text with newlines inserted so no line is wider than width [px]: greedy by words, and a word
    longer than a whole line (a path, an identifier) is broken between characters."""
    lines = []
    for para in str(text).split("\n"):
        line, line_w = "", 0.0
        for word in para.split(" "):
            word_w = sum(_char_width(c, font_size) for c in word)
            gap = _char_width(" ", font_size) if line else 0.0
            if line and line_w + gap + word_w > width:
                lines.append(line)
                line, line_w, gap = "", 0.0, 0.0
            if word_w > width:  # break the long word itself
                for c in word:
                    cw = _char_width(c, font_size)
                    if line and line_w + gap + cw > width:
                        lines.append(line)
                        line, line_w, gap = "", 0.0, 0.0
                    line, line_w, gap = line + (" " if gap else "") + c, line_w + gap + cw, 0.0
            else:
                line, line_w = line + (" " if gap else "") + word, line_w + gap + word_w
        lines.append(line)
    return "\n".join(lines)


def _target_label(stage, path):
    prim = stage.GetPrimAtPath(path)
    if prim and prim.IsValid():
        tag = prim.GetAttribute("asset:tag")
        if tag and tag.HasAuthoredValue():
            name = prim.GetAttribute("asset:name")
            return f"{tag.Get()} {name.Get()}" if name and name.HasAuthoredValue() else str(tag.Get())
    return path.name


def _build_tooltip(label, name, doc):
    """Tooltip of a property row: the Korean label, the USD variable name and what the property means.
    Lines are broken with _wrap (no word_wrap), for the same reason as the rows."""
    with ui.ZStack(width=0, height=0, style=STYLE):
        ui.Rectangle(name="tip")
        with ui.HStack(width=0, height=0):
            ui.Spacer(width=10)
            with ui.VStack(width=0, height=0, spacing=4):
                ui.Spacer(height=6)
                ui.Label(_wrap(label, TOOLTIP_WIDTH, 24), name="tip_label")
                ui.Label(_wrap(name, TOOLTIP_WIDTH, 22), name="tip_name")
                ui.Label(_wrap(doc or "설명이 아직 없는 속성입니다.", TOOLTIP_WIDTH, 22), name="tip_doc")
                ui.Spacer(height=6)
            ui.Spacer(width=10)


def _select(path):
    omni.usd.get_context().get_selection().set_selected_prim_paths([str(path)], True)


class AssetInfoWindow:
    def __init__(self):
        # Always on screen: no close button, and re-shown if something hides it.
        self._window = ui.Window(WINDOW_TITLE, width=560, height=700,
                                 flags=ui.WINDOW_FLAGS_NO_CLOSE,
                                 dockPreference=ui.DockPreference.RIGHT_BOTTOM)
        self._window.set_visibility_changed_fn(self._on_visibility_changed)
        self._window.set_width_changed_fn(self._on_width_changed)
        self._window.frame.set_style(STYLE)
        self._frame = None
        self._built_width = None
        with self._window.frame:
            # Vertical scrollbar always on, so the content width (what _wrap breaks for) does not change
            # when the content grows past the window height.
            with ui.ScrollingFrame(horizontal_scrollbar_policy=ui.ScrollBarPolicy.SCROLLBAR_ALWAYS_OFF,
                                   vertical_scrollbar_policy=ui.ScrollBarPolicy.SCROLLBAR_ALWAYS_ON):
                self._frame = ui.Frame(build_fn=self._build)
        ctx = omni.usd.get_context()
        dispatcher = carb.eventdispatcher.get_eventdispatcher()
        self._subs = [
            dispatcher.observe_event(observer_name=f"findingroute asset info {kind}",
                                     event_name=ctx.stage_event_name(kind),
                                     on_event=lambda _e: self.refresh())
            for kind in (omni.usd.StageEventType.SELECTION_CHANGED, omni.usd.StageEventType.OPENED,
                         omni.usd.StageEventType.CLOSED)
        ]
        self._dock_task = None

    def _on_visibility_changed(self, visible):
        if not visible and self._window:
            self._window.visible = True

    async def dock(self):
        """Dock as a tab next to the Property window (the window the user looks at after picking)."""
        app = omni.kit.app.get_app()
        for _ in range(10):
            await app.next_update_async()
            if not self._window:
                return
            target = ui.Workspace.get_window("Property")
            if target and target.visible:
                self._window.dock_in(target, ui.DockPosition.SAME)
                await app.next_update_async()
                if self._window:
                    self._window.focus()
                return

    def _on_width_changed(self, _width):
        # Rebuild only when the wrap width really moved (dragging a splitter fires this every frame).
        if self._built_width is not None and abs(self._content_width() - self._built_width) >= 8:
            self.refresh()

    def destroy(self):
        self._subs = []
        self._frame = None
        window, self._window = self._window, None
        if window:
            window.set_visibility_changed_fn(None)
            window.set_width_changed_fn(None)
            window.destroy()

    def refresh(self):
        if self._frame:
            self._frame.rebuild()

    def _content_width(self):
        return max(160.0, (self._window.width if self._window else 560) - CONTENT_MARGIN)

    # ---------------------------------------------------------------- build
    def _build(self):
        width = self._built_width = self._content_width()
        key_w = int(width * KEY_SHARE)
        value_w = int(width - key_w - ROW_SPACING)
        ctx = omni.usd.get_context()
        stage = ctx.get_stage()
        paths = ctx.get_selection().get_selected_prim_paths() if stage else []
        with ui.VStack(spacing=4, height=0):
            if not paths:
                ui.Label(_wrap("뷰포트나 Stage 창에서 설비를 클릭하면\n설비번호, 위치, 치수, 성능, 전기, 유지관리 정보가 "
                               "여기 표시됩니다.", width, 26), name="hint")
                return
            prim = stage.GetPrimAtPath(paths[-1])
            if not prim or not prim.IsValid():
                ui.Label(_wrap(f"선택한 프림을 찾을 수 없습니다: {paths[-1]}", width, 26), name="hint")
                return
            owner = find_owner(prim)
            if owner is None or owner.GetPath() != prim.GetPath():
                own = grouped_props(prim)
                ui.Label(_wrap(f"선택: {prim.GetName()}", width, 33), name="head")
                ui.Label(str(prim.GetPath()), name="path", elided_text=True, tooltip=str(prim.GetPath()))
                if own:
                    self._build_groups(stage, own, key_w, value_w)
                elif owner is None:
                    ui.Label(_wrap("이 프림과 그 상위에는 설비 속성이 없습니다.", width, 26), name="hint")
                ui.Spacer(height=8)
            if owner is None:
                return
            ui.Label(_wrap(self._owner_title(owner), width, 33), name="head")
            with ui.HStack(height=0, spacing=6):
                # Prim paths have no spaces to wrap at, so elide them (full path in the tooltip).
                ui.Label(str(owner.GetPath()), name="path", width=ui.Fraction(1), elided_text=True,
                         tooltip=str(owner.GetPath()))
                if owner.GetPath() != prim.GetPath():
                    ui.Button("설비 선택", width=0, height=BUTTON_HEIGHT, clicked_fn=lambda p=owner.GetPath(): _select(p),
                              tooltip="이 설비 프림을 선택합니다 (Property 창에도 같은 속성이 표시됨)")
            self._build_groups(stage, grouped_props(owner), key_w, value_w)

    @staticmethod
    def _owner_title(owner):
        tag = owner.GetAttribute("asset:tag")
        name = owner.GetAttribute("asset:name")
        if tag and tag.HasAuthoredValue():
            return f"{tag.Get()}  {name.Get() if name and name.HasAuthoredValue() else ''}".strip()
        use = owner.GetAttribute("space:use")
        return f"실: {owner.GetName()}" + (f" ({use.Get()})" if use and use.HasAuthoredValue() else "")

    def _build_groups(self, stage, groups, key_w, value_w):
        for group, props in groups:
            with ui.CollapsableFrame(group, collapsed=False, height=0):
                with ui.VStack(spacing=2, height=0):
                    for prop in props:
                        self._build_row(stage, prop, key_w, value_w)

    @staticmethod
    def _build_row(stage, prop, key_w, value_w):
        label = prop.GetDisplayName() or prop.GetName()
        tip = lambda l=label, n=prop.GetName(), d=describe(prop): _build_tooltip(l, n, d)  # noqa: E731
        with ui.HStack(height=0, spacing=ROW_SPACING):
            ui.Label(_wrap(label, key_w), name="key", width=key_w, tooltip_fn=tip)
            if isinstance(prop, Usd.Relationship):
                targets = prop.GetTargets()
                with ui.VStack(width=ui.Fraction(1), height=0, spacing=2):
                    if not targets:
                        ui.Label("-")
                    for path in targets:
                        ui.Button(_target_label(stage, path), height=BUTTON_HEIGHT, tooltip=str(path),
                                  clicked_fn=lambda p=path: _select(p))
            else:
                ui.Label(_wrap(_fmt(prop.Get()), value_w), width=ui.Fraction(1), tooltip_fn=tip)
