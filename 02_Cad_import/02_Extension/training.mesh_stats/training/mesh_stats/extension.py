"""Mesh Stats: a small training extension.

Shows, for the open stage, how many meshes and triangles each group (or part
type) has and what share of the scene it takes. Built for the CAD import /
optimization exercise: press Analyze before and after each optimization step.

Three things to point out when you show this extension to the class:
1. config/extension.toml  - name, version, dependencies, which Python module to load
2. this file              - on_startup / on_shutdown, called when the extension is enabled / disabled
3. omni.ui                - the window, buttons and table below
"""
import omni.ext
import omni.ui as ui
import omni.usd

from .stats import MODE_GROUP, collect_stats, format_table, stage_info

_BAR_COLOR = 0xFF2F6A8C   # omni.ui colors are 0xAABBGGRR
_HEAD_COLOR = 0xFFBBBBBB


class MeshStatsExtension(omni.ext.IExt):
    def on_startup(self, ext_id):
        self._last_text = ""
        self._rows, self._total = [], None
        self._window = ui.Window("Mesh Stats", width=760, height=520)
        with self._window.frame:
            with ui.VStack(spacing=6):
                with ui.HStack(height=26, spacing=6):
                    ui.Label("Root prim", width=70)
                    self._root_field = ui.StringField()
                    self._root_field.model.set_value("")  # empty = model under the default prim
                    self._mode_combo = ui.ComboBox(MODE_GROUP, "By group", "By part type", width=130)
                    ui.Button("Analyze", width=90, clicked_fn=self._analyze)
                    ui.Button("Print", width=60, clicked_fn=self._print,
                              tooltip="Print the table to the Console (copy it into the record sheet)")
                self._info_label = ui.Label("Open a stage and press Analyze.", height=22, word_wrap=True)
                with ui.ScrollingFrame():
                    self._table = ui.Frame(build_fn=self._build_table)

    def on_shutdown(self):
        if self._window:
            self._window.destroy()
            self._window = None

    # ------------------------------------------------------------------
    def _analyze(self):
        stage = omni.usd.get_context().get_stage()
        if stage is None:
            self._info_label.text = "No stage is open."
            return
        root = self._root_field.model.get_value_as_string().strip() or None
        mode = self._mode_combo.model.get_item_value_model().as_int
        try:
            info = stage_info(stage, root)
            rows, total = collect_stats(stage, root, mode)
        except Exception as e:  # show the problem in the window instead of failing silently
            self._info_label.text = f"Error: {e}"
            return

        sx, sy, sz = info["size_m"]
        self._info_label.text = (f"Root {info['root']}   |   metersPerUnit {info['meters_per_unit']:g}"
                                 f"   |   upAxis {info['up_axis']}   |   size {sx:.2f} x {sy:.2f} x {sz:.2f} m")
        self._last_text = format_table(rows, total, info)
        self._rows, self._total = rows, total
        self._table.rebuild()

    def _print(self):
        if not self._last_text:
            self._analyze()
        print(self._last_text)

    def _build_table(self):
        rows, total = self._rows, self._total
        if total is None:
            return
        with ui.VStack(spacing=2, height=0):
            self._row(["Name", "Meshes", "Triangles", "Share", "Unique meshes", "Unique tris"], None, header=True)
            for r in rows:
                self._row([r["name"], f"{r['meshes']:,}", f"{r['triangles']:,}", f"{r['share']:.1f}%",
                           f"{r['unique_meshes']:,}", f"{r['unique_triangles']:,}"], r["share"])
            ui.Separator(height=6)
            self._row(["TOTAL", f"{total['meshes']:,}", f"{total['triangles']:,}", "100%",
                       f"{total['unique_meshes']:,}", f"{total['unique_triangles']:,}"], None, header=True)

    @staticmethod
    def _row(cells, share, header=False):
        style = {"color": _HEAD_COLOR} if header else {}
        with ui.HStack(height=22, spacing=8):
            ui.Label(cells[0], width=ui.Fraction(3), style=style, elided_text=True)
            for c in cells[1:]:
                ui.Label(c, width=ui.Fraction(1), alignment=ui.Alignment.RIGHT, style=style)
            with ui.HStack(width=120):
                if share:
                    ui.Rectangle(width=ui.Percent(max(1.0, share)), style={"background_color": _BAR_COLOR})
                ui.Spacer()
