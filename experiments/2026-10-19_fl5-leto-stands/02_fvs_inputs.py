"""Step 2 — the FVS input database for the LETO-stand landscape.

* A plot stand is 2026-09-14's `build_input_db` row, unchanged: the plot's own StandInit and
  TreeInit rows from `FIA_5county_consolidated.db`, anchored to INV_YEAR 2022. Plot stands
  shared with 2026-10-08 and 2026-10-12 therefore render the same keyfiles.
* An add-back stand `Y<TM_ID>` is #88's young plot at its dated age: the neighbour plot's
  StandInit row (location and site of the pixels it replaces) with `AGE = STAND_AGE_2022`, and
  the young plot's tree list from `treemap2022_improved_tree_extension.csv`. Those trees are
  per-acre (`TPA_UNADJ`), so the stand takes LETO v1's sampling design
  (`leto_database.SamplingDesign`: BAF -1, plot size 1, breakpoint 0, one plot) and
  `TREE_COUNT = TPA_UNADJ`, rather than the FIA subplot/microplot design.

Writes `work/FVS_Data.db` and `work/fvs_inputs.json`.

    uv run python experiments/2026-10-19_fl5-leto-stands/02_fvs_inputs.py
"""

from __future__ import annotations

import json
import sqlite3

import pandas as pd

import common as C
from pipeline.ids import as_id_series, read_id_csv

TL = C.load("timing_library_20260914", C.REPO / "weekly-artifact/2026-09-14/make_timing_library.py")

LETO_DESIGN = {"BASAL_AREA_FACTOR": -1.0, "INV_PLOT_SIZE": 1.0, "BRK_DBH": 0.0,
               "NUM_PLOTS": 1, "NONSTK_PLOTS": 0}


def young_inputs(stand_rows: pd.DataFrame, young: set[str]) -> tuple[pd.DataFrame, pd.DataFrame]:
    ext = read_id_csv(C.VAT_EXTENSION_CSV, id_columns=("TM_ID", "PLT_CN", "YOUNG_TM_ID",
                                                       "YOUNG_PLT_CN", "NEIGHBOUR_TM_ID",
                                                       "NEIGHBOUR_PLT_CN"))
    ext["STAND_CN"] = ext["TM_ID"].map(C.young_stand_cn)
    ext = ext[ext["STAND_CN"].isin(young)]
    if set(ext["STAND_CN"]) != young:
        raise AssertionError(f"add-back stands without a VAT extension row: {sorted(young - set(ext['STAND_CN']))[:5]}")
    site = stand_rows.set_index("STAND_CN")
    missing = set(ext["NEIGHBOUR_PLT_CN"]) - set(site.index)
    if missing:
        raise KeyError(f"neighbour plots without a StandInit row: {sorted(missing)[:5]}")
    stand = site.loc[ext["NEIGHBOUR_PLT_CN"]].reset_index(drop=True)
    stand["STAND_CN"] = ext["STAND_CN"].to_numpy()
    stand["STAND_ID"] = "S" + stand["STAND_CN"]
    stand["AGE"] = ext["STAND_AGE_2022"].astype(float).to_numpy()
    stand["INV_YEAR"] = TL.INV_YEAR
    for column, value in LETO_DESIGN.items():
        stand[column] = value

    trees = read_id_csv(C.TREE_EXTENSION_CSV, id_columns=("TM_ID", "PLT_CN"))
    trees["STAND_CN"] = trees["TM_ID"].map(C.young_stand_cn)
    trees = trees[trees["STAND_CN"].isin(young) & (trees["STATUSCD"] == 1)
                  & (trees["TPA_UNADJ"] > 0)].copy()
    trees = trees.sort_values(["STAND_CN", "SPCD", "DIA"], kind="stable")
    out = pd.DataFrame({
        "STAND_CN": trees["STAND_CN"],
        "STAND_ID": "S" + trees["STAND_CN"],
        "PLOT_ID": 1,
        "TREE_ID": trees.groupby("STAND_CN").cumcount() + 1,
        "TREE_COUNT": trees["TPA_UNADJ"],
        "HISTORY": 1,
        "SPECIES": trees["SPCD"].astype("int64").map(str),
        "DIAMETER": trees["DIA"],
        "HT": trees["HT"].where(trees["HT"].notna(), trees.get("ACTUALHT")),
        "CRRATIO": trees.get("CR"),
    }).reset_index(drop=True)
    if set(out["STAND_CN"]) != young:
        raise AssertionError(f"add-back stands without trees: {sorted(young - set(out['STAND_CN']))[:5]}")
    return stand, out


def main() -> None:
    stands = pd.read_csv(C.STANDS_CSV, dtype={"PLT_CN": str, "unit_id": str, "tm_id": str})
    cns = set(stands["PLT_CN"])
    young = {c for c in cns if c.startswith(C.YOUNG_PREFIX)}
    plots = cns - young
    ext = read_id_csv(C.VAT_EXTENSION_CSV, id_columns=("TM_ID", "PLT_CN", "NEIGHBOUR_PLT_CN",
                                                       "NEIGHBOUR_TM_ID", "YOUNG_TM_ID",
                                                       "YOUNG_PLT_CN"))
    neighbours = set(ext.loc[ext["TM_ID"].map(C.young_stand_cn).isin(young), "NEIGHBOUR_PLT_CN"])

    TL.WORK, TL.FVS_DATA_DB = C.WORK, C.FVS_DATA_DB
    _, fingerprint = TL.build_input_db(plots | neighbours)
    con = sqlite3.connect(C.FVS_DATA_DB)
    stand_rows = pd.read_sql("SELECT * FROM FVS_StandInit_Plot", con)
    stand_rows["STAND_CN"] = as_id_series(stand_rows["STAND_CN"], column="STAND_CN")
    y_stand, y_trees = young_inputs(stand_rows, young)
    tree_columns = [r[1] for r in con.execute("PRAGMA table_info(FVS_TreeInit_Plot)")]
    y_trees = y_trees[[c for c in y_trees.columns if c in tree_columns]]
    y_stand.to_sql("FVS_StandInit_Plot", con, if_exists="append", index=False)
    y_trees.to_sql("FVS_TreeInit_Plot", con, if_exists="append", index=False)
    con.commit()
    n_stand = con.execute("SELECT COUNT(*) FROM FVS_StandInit_Plot").fetchone()[0]
    con.close()
    report = {"plot_stands": len(plots), "neighbour_plots_only_for_site_rows": len(neighbours - plots),
              "young_stands": len(y_stand), "young_tree_rows": len(y_trees),
              "young_age_range": [float(y_stand["AGE"].min()), float(y_stand["AGE"].max())],
              "young_tpa_median": float(y_trees.groupby("STAND_CN")["TREE_COUNT"].sum().median()),
              "stand_rows": int(n_stand), "plot_tree_list_fingerprint": fingerprint,
              "tree_columns_written": list(y_trees.columns)}
    (C.WORK / "fvs_inputs.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
