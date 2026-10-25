"""FL5 open-menu schedule on LETO stands over the v4 repaired rasters: paths, shared pieces, record.

This docstring is the experiment's record (`scripts/check_docs.py` admits no new .md).

The 2026-10-08 open-menu deck (artifact "ARTEMIS · FL5 open menus") and its 2026-10-12 rerun
on the repaired rasters (`experiments/2026-10-12_raster-set-schedules`, PR #112) schedule
pixel classes: one unit per `TreeMap plot x county x Harris owner`, up to 17k ac, scattered
across a county. This experiment keeps that run's menu (`repeat_offsets_25`), FVS
enumeration, annealer, TPO targets, cooling and seeds, and changes three inputs:

| | 2026-10-12 (v4 row) | this run |
|---|---|---|
| Rasters | gate-v4 TreeMap + repaired NWOS | the same |
| Add-back | `Y<TM_ID>`: donor site, scaled establishment list, age 5 (ADR 0002) | #88 `add_back_ids`: new TreeMap ID, dated stand age, real young FIA plot (ADR 0003) |
| Stands | pixel classes, BMP buffers carved out | LETO v1 CA parents, vector riparian split, split at county lines |
| A stand's FVS run | its plot | its parent's largest donor (LETO's representative plot) |

## Steps

Run from the repo root of a checkout holding `pipeline/leto_{ca,attributes,riparian,donors}.py`
(LETO v1 parity, `research/leto_parity/README.md`) and #88 (`pipeline/s1_initial_state/add_back_ids.py`).

| Step | Script | Writes |
|---|---|---|
| 0 | `uv run python -m pipeline.s1_initial_state.add_back_ids <v4>/aoi_5county --obata-tif … --hansen-tif … --vat … --tree-table … --db …` | `<v4>/aoi_5county/young_plots/` |
| 1 | `01_stands.py` | `work/management_units.gpkg`, `work/parent_stands.tif`, `work/mu_donor_weights.csv`, `work/leto-v4/carved_stands.csv`, `outputs/stands_summary.json` |
| 2 | `02_fvs_inputs.py` | `work/FVS_Data.db`, `work/fvs_inputs.json` |
| 3 | `03_library.py --workers 10` | `work/leto-v4/library_repeat_offsets_25.csv`, `work/fvs_cycles.csv.gz` |
| 4 | `04_schedule.py --restarts 11` | `outputs/leto-v4/{summary.json,deviation_by_cycle.csv,capacity.csv,plan.csv.gz,seeds.csv}` |
| 5 | `05_frames.py` | `outputs/leto-v4/{events.csv.gz,landscape_by_cycle.csv,frames/,frames.json}` |

Inputs, all from R2 (`r2:artemis-r2/data/`):
- `raster_improvement_data/processed/improved-rasters-evt2022-gate-v4/`;
- the detectors for step 0, `gee_raster_correct_data/runs/disturbance-2010-2023-p17-r39-…/lastDist-….tif` and `raster_improvement_data/interim/aoi/hansen_aoi.tif` (the v4 manifest points at another machine's scratch);
- `SQLite_FIADB_ENTIRE/` (read through an rclone mount; keep its VFS cache off `/tmp`);
- `Artemis_data/interim/no_management_fl5co_fvs_output/fvs_trajectory.csv` (2026-08-17's plot ages);
- the 2026-08-24 staged FL5 inputs.

## Checks

- **Young plots (step 0).** Reproduce #88's v4 figures: 360,628 px (80,204 ac) under 3,152 new IDs, 410 young plots, 1,871 ac undated. Every `validation.json` check passes.
- **FVS.** Built from the 2026-09-14 recipe, pinned to open-main `1cdc1412` and NVEL `4fa39a0`. It reproduces 40 randomly drawn cached deck runs exactly (0 ft³/ac difference). The FS2026.3 build in the main checkout does too. The deck's run cache therefore seeds this one.
- **Acreage.** LETO units sum to 1,174,633 geodesic ac against 1,174,862 ac of v4 forest cells. Scheduled stands (Harris 3–8, as 2026-10-12) total 1,157,293 ac, against 2026-10-12's v4 1,157,493 ac.
- Tests: `tests/test_fl5_leto_stands.py`.

## Results

See `outputs/comparison.json` and the deck.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

EXP = Path(__file__).resolve().parent
REPO = EXP.parents[1]
WORK = EXP / "work"
OUTPUTS = EXP / "outputs"
RASTER_SETS = REPO / "experiments/2026-10-12_raster-set-schedules"
PERMISSIVE = REPO / "experiments/2026-10-08_permissive-menus"
sys.path[:0] = [str(EXP), str(RASTER_SETS), str(PERMISSIVE), str(REPO)]

V4 = REPO / "data/processed/improved-rasters-evt2022-gate-v4/aoi_5county"
YOUNG_PLOTS = V4 / "young_plots"
TREEMAP_TIF = YOUNG_PLOTS / "treemap2022_improved.tif"
PROVENANCE_TIF = YOUNG_PLOTS / "treemap2022_provenance.tif"
VAT_EXTENSION_CSV = YOUNG_PLOTS / "treemap2022_improved_vat_extension.csv"
TREE_EXTENSION_CSV = YOUNG_PLOTS / "treemap2022_improved_tree_extension.csv"
NWOS_TIF = V4 / "nwos2022_improved.tif"
PROVENANCE_ADDED_BACK = 4

STAGED = REPO / "experiments/2026-08-24_leto-ca-forest-viz/work/staged"
VAT_DBF = STAGED / "treemap_vat.dbf"
FIA_DB = STAGED / "FIA_5county_consolidated.db"
STREAMS_SHP = STAGED / "FL_5_Co_Streams/FL_5_Co_Streams.shp"
WATERBODY_GPKG = STAGED / "nhd_waterbody_fl5.gpkg"

TREEMAP_NODATA = 4294967295
CELL_ACRES = 900 * 0.000247105381
YOUNG_PREFIX = "Y"
SET_NAME = "leto-v4"

UNITS_GPKG = WORK / "management_units.gpkg"
SEG_TIF = WORK / "parent_stands.tif"
STANDS_CSV = WORK / SET_NAME / "carved_stands.csv"
FVS_DATA_DB = WORK / "FVS_Data.db"


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def young_stand_cn(tm_id) -> str:
    """The FVS stand of an add-back TreeMap ID: its young plot's trees at its dated age."""
    return f"{YOUNG_PREFIX}{tm_id}"


def raster_set():
    """2026-10-12's `raster_sets`, re-pointed at this experiment, plus this landscape as a set."""
    import raster_sets as RS

    RS.WORK, RS.OUTPUTS = WORK, OUTPUTS
    rs = RS.RasterSet(SET_NAME, "improved-rasters-evt2022-gate-v4", RS.RasterLayer.IMPROVED,
                      "v4 LETO stands")
    RS.BY_NAME[SET_NAME] = rs
    return RS, rs
