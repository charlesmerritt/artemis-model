# The R2 bucket is organized by role, not as a mirror of the drive

**Status:** accepted, 2026-12-04. The old paths are retired, not deleted, until 2027-01-03.

## Context

`r2:artemis-r2/data/` began as a 1:1 copy of the work laptop's `/mnt/d` drive, so its top
level was 40-odd folders and loose files in no order. Raw sources sat beside ARTEMIS outputs,
side projects and stray files. Since then, groups had been added one at a time (`landfire/`,
`treemap/`, `reference/`, `other-projects/`), and raster-repair outputs had been added from
`<artemis-data>/`, which is not on the drive. Some problems that existed:

- `/mnt/d/TreeMap_Chaz` (14 references in code) had no `r2.renames` entry. The bucket calls it
  `Lowe_TreeMap_Chaz`, so the fallback missed.
- `landfire/` held 2 of the 27 Annual Disturbance years that `raw.landfire.dist_dir` expects.
  All 27 were local, at `<artemis-data>/mnt_d/landfire/`.

## Decision

**Six groups under `data/`. Every folder keeps its name and only gains a group prefix**, so
an old path is found by adding the prefix, and the renames table stays mechanical.

| Group | Holds |
|---|---|
| `sources/<theme>/` | External datasets, as published. Themes: `fia`, `treemap`, `ownership`, `landfire`, `hydrography`, `parcels`, `roads`, `boundaries`, `ecoregions`, `terrain`, `osm`, `soils`, `tpo`, `fvs` |
| `repair/` | ARTEMIS raster repair. `<artemis-data>/regions/X` is `repair/regions/X`, and `<artemis-data>/runs/X` is `repair/runs/X` |
| `Artemis_data/` | The repo's `data/` tree (unchanged, `r2.repo_data_prefix`) |
| `legacy/` | Earlier workflows, kept because code or records cite them. Some are still declared inputs |
| `reference/` | Papers, figures, survey results |
| `other-projects/` | Data from other projects |

- **`r2.renames` is the complete map from drive to bucket**, with one entry per drive folder
  or root file. Declared paths stay `/mnt/d/...`, and the caches stay drive-shaped, because
  `cache_path` is relative to the drive. `tests/test_r2_layout.py` fails for a declared
  drive path that resolves outside a group.
- **The bucket is not a mirror.** Syncing the drive to R2 would re-upload everything at the
  old paths, so that sync must stop or follow `renames`. Its owner handles this.
- **Other projects' data stays where those projects put it.** That covers bark-id-experiment's
  `Bark Images (UGA V1)/` and `BarkNet 1.0` zips, and the bucket-root `DINOv3/` and
  `sets-result.zip`. The index lists them under "Not in a group".
- **Nothing is deleted.** `legacy/` gets moved items. The pre-move paths are kept until
  `r2.retired.delete_after`. That block in `config/data_paths.yaml` lists each old path and
  its new home, and the index lists them too.
- **LANDFIRE is complete.** The 25 missing Disturbance years were restored from local.

## Considered options

- **Group only what isn't on the drive.** This keeps the mirror 1:1, but it leaves 30 drive
  folders flat at the top level, which is the incoherence being fixed.
- **Rename leaves as well** (for example `SQLite_FIADB_ENTIRE` to `fiadb`). This would read
  better, but every historical reference would become a lookup instead of adding a prefix.
- **Move the bark-id data into `other-projects/bark-id/`.** That project reads its own paths,
  so the move is its decision.

## Consequences

- `/mnt/d/X` is no longer `data/X`; `r2.renames` answers where it is. Each new drive folder
  needs a renames entry before it is uploaded.
- Worktrees on branches without this change still resolve the old paths, and keep working
  until 2027-01-03. They must be rebased before then.
- `weekly-artifact/` records keep their old paths. To read one, add the prefix from the
  "Drive to bucket" table in `data/index.md`.
- After 2027-01-03: `rclone purge` each `r2.retired.moves` key, drop the block, and
  regenerate the index.
