# Mesh Stats (training example)

Shows how many meshes and triangles each group or part type of the open stage has,
and what share of the scene it takes. Made for the CAD import and optimization exercise.

## Install

1. Copy the `training.mesh_stats` folder to a fixed place, for example the course folder.
2. Window → Extensions → settings (gear icon) → Extension Search Paths → add the folder that *contains* `training.mesh_stats`.
3. Search for "Mesh Stats" in the Extensions window and enable it. The "Mesh Stats" window opens.

## Use

- Root prim: leave empty to use the model under the default prim, or type a path such as `/World/Conveyor_Module`.
- By group: one row per direct child of the root (Frame, Rollers, Fasteners ...).
- By part type: one row per part type (Rollers/Bearing, Fasteners/Bolt_M8x20 ...). Number suffixes and _A/_B are removed from names.
- Analyze: recount. Hidden (eye icon), deactivated and unloaded prims are not counted, like the viewport.
- Print: prints the table to the Console.

## Columns

- Meshes / Triangles: what the viewport draws. Instanced geometry is counted once per instance.
- Unique meshes / Unique tris: each shared prototype counted once. After Deduplicate Geometry this drops while the drawn count stays the same.

## Files

- `config/extension.toml`: name, version, dependencies, Python module
- `training/mesh_stats/extension.py`: `on_startup` / `on_shutdown` and the `omni.ui` window
- `training/mesh_stats/stats.py`: the counting (pure `pxr`, testable outside Kit)
