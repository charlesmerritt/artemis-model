"""Step 8 — LETO v1 stages 4-5 on the FL5 v4 LETO units: one FVS stand per management unit.

Steps 2-4 gave each unit its parent's largest donor plot, so FVS runs could be shared per
plot. LETO v1 does not: every management unit is its own FVS stand
(`pipeline.leto_inventory.build_inventory`, `pipeline.leto_database.build_databases`):

* **Weights.** Each unit inherits its parent stand's TreeMap pixel shares by PLT_CN
  (`leto_donors.parent_weights` + `expand_to_units`, unfiltered). The 5% filter keeps the
  largest donor when all fall below it. An add-back ID's PLT_CN is its young FIA plot.
* **Trees.** Every live FIA TREE row on each retained donor plot, across all its conditions,
  `TREE_COUNT = TPA_UNADJ x WEIGHT`, species through `FVS_SpeciesCrosswalk.xls`. TREE rows come
  from `FIA_5county_consolidated.db`, plus `work/fia_trees_extra.csv` for the 304 donor plots
  it lacks (`00_extract_fia_trees.py`).
* **Imputation.** A unit with no usable live trees copies its nearest runnable unit's list.
* **Stand rows.** `AGE` = the parent's mean STDAGE (stage-1 grid, add-back pixels at their
  dated age), rounded half to even. `DB_GROUP` = Harris owner type, or Riparian. LETO's
  per-acre sampling design; one SQLite file per group.

Every unit is kept, Harris unknown included (LETO's "Unknown Forest" group).

Writes `work/leto_fvs/` (LETO's stage-4 CSVs, `FVS_Inventory_<group>.db`,
`FVS_Database_Group_Summary.csv`) and `outputs/leto_inventory_summary.json`.

    uv run python experiments/2026-10-19_fl5-leto-stands/08_leto_inventory.py
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio

import common as C
from pipeline import leto_database, leto_donors, leto_inventory
from pipeline.ids import as_id_series, read_id_csv
from pipeline.s1_initial_state.data_sources import FIA_TREE_COLUMNS, SPECIES_CROSSWALK_SHEET
from pipeline.s1_initial_state.leto_initial_state import load_species_lookup
from pipeline.s1_initial_state.segmentation.leto import OWNERSHIP_LOOKUP

STANDS = C.load("fl5_leto_stands", C.EXP / "01_stands.py")
OUT = C.WORK / "leto_fvs"
SPECIES_XLS = C.REPO / "data/raw/FVS_SpeciesCrosswalk.xls"
EXTRA_TREES = C.WORK / "fia_trees_extra.csv"


def stage1() -> tuple[np.ndarray, np.ndarray, pd.DataFrame]:
    """The parent labels, the TreeMap values and stage 1's per-value records, as step 1 made them."""
    with rasterio.open(C.TREEMAP_TIF) as src:
        tm = src.read(1).astype(np.int64)
    with rasterio.open(C.SEG_TIF) as src:
        seg = src.read(1)
    valid = tm != C.TREEMAP_NODATA
    grids, _, records, _ = STANDS.attributes(tm, valid)
    ids = seg[seg > 0].astype(np.int64)
    counts = np.bincount(ids)
    stdage = np.bincount(ids, weights=np.nan_to_num(grids["STDAGE"], nan=0.0)[seg > 0])
    parents = pd.DataFrame({"SEG_ID": np.flatnonzero(counts)})
    parents["STDAGE_MEAN"] = stdage[parents["SEG_ID"]] / counts[parents["SEG_ID"]]
    return seg, tm, records, parents


def fia_trees(extra_path: Path) -> pd.DataFrame:
    con = sqlite3.connect(f"file:{C.FIA_DB}?mode=ro", uri=True)
    cols = ", ".join(f"CAST({c} AS TEXT) AS {c}" if c in ("CN", "PLT_CN") else c
                     for c in FIA_TREE_COLUMNS)
    staged = pd.read_sql(f"SELECT {cols} FROM TREE", con)
    con.close()
    extra = read_id_csv(extra_path, id_columns=("CN", "PLT_CN"))
    trees = pd.concat([staged, extra[list(FIA_TREE_COLUMNS)]], ignore_index=True)
    for c in ("CN", "PLT_CN"):
        trees[c] = as_id_series(trees[c], column=c)
    return trees.drop_duplicates("CN")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--extra-trees", type=Path, default=EXTRA_TREES)
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args()
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    seg, tm, records, parents = stage1()
    units = gpd.read_file(C.UNITS_GPKG, layer="management_units")
    units = units.merge(parents, on="SEG_ID", how="left", validate="many_to_one")
    units["OWN_TYPE"] = units["OWN_CODE"].map(OWNERSHIP_LOOKUP).fillna("Unknown Forest")
    units["DB_GROUP"] = leto_database.database_groups(units["OWN_TYPE"], units["RIPARIAN"])

    value_to_plt = dict(zip(records.index.to_numpy(np.int64), records["PLT_CN"]))
    parent = leto_donors.parent_weights(seg, tm, value_to_plt)
    # Two raster values can share a plot (a young plot that is also a TreeMap plot): LETO's
    # weights are per PLT_CN, so they add.
    parent = parent.groupby(["SEG_ID", "PLT_CN"], as_index=False)["WEIGHT"].sum()
    weights = leto_donors.expand_to_units(
        parent, units[["MU_ID", "SEG_ID"]].rename(columns={"SEG_ID": "PARENT_SEG"}))

    trees = fia_trees(args.extra_trees)
    missing = set(weights["PLT_CN"]) - set(trees["PLT_CN"])
    species = load_species_lookup(SPECIES_XLS, SPECIES_CROSSWALK_SHEET)
    inventory = leto_inventory.build_inventory(units, weights[["MU_ID", "PLT_CN", "WEIGHT"]],
                                               trees, species)
    leto_inventory.write_inventory(inventory, out)
    groups = leto_database.build_databases(inventory.final_stands, inventory.trees, out)
    groups.to_csv(out / "FVS_Database_Group_Summary.csv", index=False)

    per_stand = inventory.trees.groupby("STAND_ID").size()
    imputed = inventory.trees.loc[inventory.trees["TREE_SOURCE"] == leto_inventory.TreeSource.IMPUTED_NEAREST,
                                  "STAND_ID"].nunique()
    summary = {
        "management_units": int(len(units)),
        "fvs_stands": int(len(inventory.final_stands)),
        "direct_stands": int(inventory.tree_list.metrics["direct_stands"]),
        "imputed_stands": int(imputed),
        "stands_without_trees": int(len(inventory.still_missing)),
        "donor_plots": int(weights["PLT_CN"].nunique()),
        "donor_plots_without_fia_trees": sorted(missing),
        "retained_donors_per_stand_mean": round(float(inventory.weights.groupby("SEG_ID").size().mean()), 2),
        "tree_records": int(len(inventory.trees)),
        "tree_records_per_stand": {"median": float(per_stand.median()), "p90": float(per_stand.quantile(0.9)),
                                   "max": int(per_stand.max())},
        "age": {"min": int(inventory.final_stands["AGE"].min()), "median": float(inventory.final_stands["AGE"].median()),
                "max": int(inventory.final_stands["AGE"].max())},
        "species_qa": {k: inventory.tree_list.metrics[k] for k in
                       ("untranslated_fia_species", "missing_weighted_tpa_percent")},
        "groups": groups[["DB_GROUP", "STANDS", "ACRES", "TREE_RECORDS"]].round(1).to_dict("records"),
    }
    (out / "leto_inventory_summary.json").write_text(json.dumps(summary, indent=2, default=str))
    print(json.dumps(summary, indent=2, default=str))


if __name__ == "__main__":
    main()
