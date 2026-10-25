"""Step 1 — LETO stands over FL5 on the v4 rasters, written as a schedulable landscape.

Prerequisite: #88's young plots for v4, written once into the run folder:

    uv run python -m pipeline.s1_initial_state.add_back_ids \
        data/processed/improved-rasters-evt2022-gate-v4/aoi_5county \
        --obata-tif <lastDist-...-p17-r39-...tif> --hansen-tif <hansen_aoi.tif> \
        --vat <treemap_vat.dbf> --tree-table <TreeMap2022_CONUS_Tree_Table.csv> --db <FIADB>

LETO stage 1 (`leto_attributes`): a TreeMap ID's attributes come from its plot's dominant FIA
condition and live trees (`FIA_5county_consolidated.db`), the RAT as fallback. An add-back ID
takes its dated `STAND_AGE_2022` and FORTYPCD from the VAT extension, and BALIVE/TPA/QMD from its
own tree list, the trees FVS will grow.

Stages 2-3 are the FL5 deck's (`experiments/2026-10-05_fl5-harvest-deck/02_segment.py`): the CA
at `DEFAULT_CFG` with the repaired NWOS classes as hard edges, the vector riparian split
(Florida first-pass rules, FCode 55800 as the NHDArea proxy), parent donor weights. Then:

* every unit is split at county lines (TPO targets are per county; the CA does not know them);
* a unit's FVS stand is its parent's largest donor (LETO `build_final_stands`' representative
  plot), `Y<TM_ID>` when that donor is an add-back ID;
* owner class, forest branch and stand age follow 2026-10-12's `attribute`: Harris codes 0-2
  are masked out of scheduling, the branch is the plot's FORTYPCD, a plot's age is its 2022 FVS
  baseline age and an add-back ID's is its dated age;
* riparian units are `unit_class = riparian` (no management).

Writes `work/management_units.gpkg`, `work/parent_stands.tif`, `work/mu_donor_weights.csv`,
`work/leto-v4/carved_stands.csv` and `outputs/stands_summary.json`.

    uv run python experiments/2026-10-19_fl5-leto-stands/01_stands.py
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time

import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio
from rasterio.features import shapes
from shapely.geometry import shape

import common as C
from pipeline import leto_attributes as la
from pipeline import leto_ca, leto_donors, leto_riparian
from pipeline.ids import as_id_series, read_id_csv
from pipeline.s3_management.owner_classes import MASKED, classify_owner
from pipeline.s3_management.regime_assignment import forest_type_branch

log = logging.getLogger("leto_stands")

CONTINUOUS = ["STDAGE", "BALIVE", "QMD", "TPA"]
ARTIFICIAL_PATH_PROXY = {55800: ("Artificial Path (NHDArea proxy)", 75.0)}
BA_FACTOR = 0.005454154        # ft2 per in2 of DBH
OWNED_CODES = (3, 4, 5, 6, 7, 8)   # Harris classes with an owner; 0-2 become LETO's Unknown


def read_fia() -> tuple[pd.DataFrame, pd.DataFrame]:
    con = sqlite3.connect(f"file:{C.FIA_DB}?mode=ro", uri=True)
    cond = pd.read_sql("""SELECT CAST(PLT_CN AS TEXT) AS PLT_CN, CONDID, COND_STATUS_CD,
                                 CONDPROP_UNADJ, STDAGE, FORTYPCD, BALIVE FROM COND""", con)
    trees = pd.read_sql("""SELECT CAST(PLT_CN AS TEXT) AS PLT_CN, CONDID, STATUSCD, DIA,
                                  TPA_UNADJ FROM TREE""", con)
    con.close()
    return cond, trees


def young_records(ext: pd.DataFrame, trees: pd.DataFrame) -> pd.DataFrame:
    """Stage-1 attributes of the add-back IDs: dated age, VAT forest type, own tree list."""
    live = trees[(trees["STATUSCD"] == 1) & (trees["DIA"] > 0) & (trees["TPA_UNADJ"] > 0)]
    live = live.assign(TPA_D2=live["TPA_UNADJ"] * live["DIA"] ** 2)
    per_id = live.groupby("TM_ID").agg(TPA=("TPA_UNADJ", "sum"), TPA_D2=("TPA_D2", "sum"))
    per_id["QMD"] = np.sqrt(per_id["TPA_D2"] / per_id["TPA"])
    per_id["BALIVE"] = BA_FACTOR * per_id["TPA_D2"]
    rows = ext.set_index("TM_ID")
    out = pd.DataFrame({"PLT_CN": rows["PLT_CN"],
                        "STDAGE": rows["STAND_AGE_2022"].astype(float),
                        "FORTYPCD": rows["FORTYPCD"].astype(float)})
    out = out.join(per_id[["BALIVE", "TPA", "QMD"]])
    if out[["BALIVE", "TPA", "QMD"]].isna().any(axis=None):
        raise AssertionError("an add-back ID has no live trees")
    out.index = out.index.astype(np.int64)
    out.index.name = "Value"
    for field in la.FIELDS:
        out[f"SOURCE_{field}"] = la.Provenance.FIA
    return out


def attributes(tm: np.ndarray, valid: np.ndarray):
    vat = gpd.read_file(C.VAT_DBF, ignore_geometry=True)
    vat["PLT_CN"] = as_id_series(vat["PLT_CN"], column="PLT_CN")
    vat["Value"] = vat["Value"].astype(np.int64)
    cond, trees = read_fia()
    records = la.value_records(vat[vat["Value"].isin(np.unique(tm[valid]))],
                               la.plot_lookup(cond, trees))
    ext = read_id_csv(C.VAT_EXTENSION_CSV, id_columns=("TM_ID", "PLT_CN", "YOUNG_TM_ID",
                                                       "YOUNG_PLT_CN", "NEIGHBOUR_TM_ID",
                                                       "NEIGHBOUR_PLT_CN"))
    ext_trees = read_id_csv(C.TREE_EXTENSION_CSV, id_columns=("TM_ID", "PLT_CN"))
    young = young_records(ext, ext_trees)
    overlap = set(young.index) & set(records.index)
    if overlap:
        raise AssertionError(f"add-back IDs collide with TreeMap values: {sorted(overlap)[:5]}")
    all_records = pd.concat([records, young])
    grids, sources = la.attribute_rasters(tm, valid, all_records)
    return grids, sources, all_records, ext


def parent_polygons(seg: np.ndarray, transform, crs) -> gpd.GeoDataFrame:
    records = [{"SEG_ID": int(v), "geometry": shape(g)}
               for g, v in shapes(seg.astype(np.int32), mask=seg > 0, transform=transform)]
    return gpd.GeoDataFrame(records, crs=crs).dissolve(by="SEG_ID", as_index=False)


def split_by_county(units: gpd.GeoDataFrame, counties: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Each unit's single-part pieces per county, with geodesic acres; nothing is dropped."""
    pieces = gpd.overlay(units, counties[["NAME", "geometry"]].rename(columns={"NAME": "county"}),
                         how="intersection", keep_geom_type=True).explode(ignore_index=True)
    pieces = pieces[pieces.geometry.area > 0].reset_index(drop=True)
    pieces["Acres"] = leto_riparian.geodesic_acres(pieces)
    return pieces


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    C.WORK.mkdir(exist_ok=True)
    C.OUTPUTS.mkdir(exist_ok=True)
    with rasterio.open(C.TREEMAP_TIF) as src:
        tm = src.read(1).astype(np.int64)
        transform, crs, profile = src.transform, src.crs, src.profile
    with rasterio.open(C.PROVENANCE_TIF) as src:
        provenance = src.read(1)
    with rasterio.open(C.NWOS_TIF) as src:
        harris = src.read(1)
    valid = tm != C.TREEMAP_NODATA
    added_back = valid & (provenance == C.PROVENANCE_ADDED_BACK)

    t0 = time.time()
    grids, sources, records, ext = attributes(tm, valid)
    forest_type = np.where(valid, np.nan_to_num(grids["FORTYPCD"], nan=0), 0).astype(np.int32)
    ownership = np.where(np.isin(harris, OWNED_CODES), harris, 0).astype(np.int16)
    ownership[~valid] = -1
    log.info("stage 1: %.0f s", time.time() - t0)

    t0 = time.time()
    seg = leto_ca.segment({n: grids[n] for n in CONTINUOUS}, forest_type, ownership, valid,
                          C.CELL_ACRES,
                          similarity_raw={"STDAGE": np.nan_to_num(grids["STDAGE"], nan=0.0)},
                          log=log.info)
    ca_seconds = time.time() - t0
    with rasterio.open(C.SEG_TIF, "w", **{**profile, "dtype": "int32", "nodata": 0,
                                          "compress": "deflate"}) as dst:
        dst.write(seg.astype(np.int32), 1)

    t0 = time.time()
    parents = parent_polygons(seg, transform, crs)
    rules = leto_riparian.FLORIDA_FIRST_PASS_RULES
    rules = leto_riparian.BufferRules(flowline={**rules.flowline, **ARTIFICIAL_PATH_PROXY},
                                      waterbody=rules.waterbody, area=rules.area)
    footprint = leto_riparian.riparian_footprint(
        rules, flowlines=gpd.read_file(C.STREAMS_SHP).to_crs(crs),
        waterbodies=gpd.read_file(C.WATERBODY_GPKG).to_crs(crs))
    units = leto_riparian.split_stands(parents, footprint)
    overlay = C.load("overlay_20260824", C.REPO / "weekly-artifact/2026-08-24/make_riparian_overlay.py")
    units = split_by_county(units, overlay.aoi_counties().to_crs(crs))
    units.insert(0, "MU_ID", np.arange(1, len(units) + 1))
    log.info("riparian and county split: %.0f s; %d units", time.time() - t0, len(units))

    # Parent donors (LETO stage 3) and each parent's representative plot.
    value_to_plt = dict(zip(records.index.to_numpy(np.int64), records["PLT_CN"]))
    weights = leto_donors.parent_weights(seg, tm, value_to_plt)
    leto_donors.filter_weights(
        leto_donors.expand_to_units(weights, units[["MU_ID", "SEG_ID"]]
                                    .rename(columns={"SEG_ID": "PARENT_SEG"})),
        key="MU_ID").to_csv(C.WORK / "mu_donor_weights.csv", index=False)
    top = (leto_donors.filter_weights(weights, key="SEG_ID")
           .sort_values(["SEG_ID", "WEIGHT", "TREEMAP_VALUE"], ascending=[True, False, True])
           .drop_duplicates("SEG_ID").set_index("SEG_ID"))
    young_ids = set(records.index[records.index.isin(ext["TM_ID"].astype(np.int64))])
    rep_value = units["SEG_ID"].map(top["TREEMAP_VALUE"]).astype(np.int64)
    is_young = rep_value.isin(young_ids)
    units["tm_id"] = rep_value
    units["origin"] = np.where(is_young, "young_plot", "treemap")
    units["PLT_CN"] = np.where(is_young, rep_value.map(C.young_stand_cn),
                               units["SEG_ID"].map(top["PLT_CN"]))
    units["ADD_BACK_SHARE"] = units["SEG_ID"].map(
        pd.Series(np.bincount(seg[seg > 0], weights=added_back[seg > 0]))
        / pd.Series(np.bincount(seg[seg > 0])))
    units["OWN_CODE"] = units["SEG_ID"].map(
        pd.Series(leto_ca.segment_categorical_mode(seg, np.maximum(ownership, 0))))
    units.to_file(C.UNITS_GPKG, layer="management_units")

    # The schedulable landscape, in 2026-10-12's `carved_stands.csv` schema.
    xw_fortyp = records["FORTYPCD"]
    lib17 = C.load("library_20260817", C.REPO / "weekly-artifact/2026-08-17/make_trajectory_library.py")
    ages = lib17.stand_ages()[["PLT_CN", "stand_age"]]
    ages = ages.assign(PLT_CN=as_id_series(ages["PLT_CN"], column="PLT_CN")).set_index("PLT_CN")
    young_age = ext.assign(TM_ID=ext["TM_ID"].astype(np.int64)).set_index("TM_ID")["STAND_AGE_2022"]
    stands = pd.DataFrame({
        "unit_id": "MU" + units["MU_ID"].astype(str),
        "tm_id": units["tm_id"].astype(str),
        "origin": units["origin"],
        "PLT_CN": units["PLT_CN"],
        "county": units["county"],
        "acres": units["Acres"],
        "OWN_CODE": units["OWN_CODE"].astype(int),
        "FORTYPCD": units["tm_id"].map(xw_fortyp).astype("Int64"),
        "unit_class": np.where(units["RIPARIAN"] == leto_riparian.RIPARIAN, "riparian", "managed"),
    })
    stands["stand_age"] = np.where(is_young, units["tm_id"].map(young_age),
                                   stands["PLT_CN"].map(ages["stand_age"]))
    stands["owner_class"] = [classify_owner({"OWN_CODE": o, "FORTYPCD": f, "SMZ_Pct": 0.0}).owner_class
                             for o, f in zip(stands["OWN_CODE"], stands["FORTYPCD"])]
    # 2026-10-12 schedules Harris 3-8 only (`landscape.OWNER_CODES`); 0 unknown goes with 1-2.
    masked = (stands["owner_class"] == MASKED) | ~stands["OWN_CODE"].isin(OWNED_CODES)
    no_age = stands["stand_age"].isna()
    dropped = {"acres_on_masked_owners": round(float(stands.loc[masked, "acres"].sum()), 1),
               "masked_acres_by_county": stands[masked].groupby("county")["acres"].sum().round(1).to_dict(),
               "acres_without_a_baseline_age": round(float(stands.loc[~masked & no_age, "acres"].sum()), 1)}
    stands = stands[~masked & ~no_age].copy()
    stands["forest_branch"] = [forest_type_branch({"OWN_CODE": o, "FORTYPCD": f})
                               for o, f in zip(stands["OWN_CODE"], stands["FORTYPCD"])]
    stands["FORTYPCD"] = stands["FORTYPCD"].where(stands["unit_class"] == "managed")
    stands["OWN_CODE"] = stands["OWN_CODE"].where(stands["unit_class"] == "managed")
    C.STANDS_CSV.parent.mkdir(parents=True, exist_ok=True)
    stands[["unit_id", "tm_id", "origin", "PLT_CN", "county", "owner_class", "forest_branch",
            "acres", "stand_age", "OWN_CODE", "FORTYPCD", "unit_class"]].to_csv(C.STANDS_CSV, index=False)

    seg_acres = np.bincount(seg[seg > 0])[1:] * C.CELL_ACRES
    seg_acres = seg_acres[seg_acres > 0]
    riparian = stands["unit_class"] == "riparian"
    summary = {
        "inputs": {"treemap": str(C.TREEMAP_TIF.relative_to(C.REPO)),
                   "ownership": str(C.NWOS_TIF.relative_to(C.REPO)),
                   "leto_cfg": "DEFAULT_CFG (LETO v1 Maine baseline)"},
        "valid_cells": int(valid.sum()),
        "forest_acres_cells": round(float(valid.sum() * C.CELL_ACRES), 1),
        "add_back_acres_cells": round(float(added_back.sum() * C.CELL_ACRES), 1),
        "ca_seconds": round(ca_seconds, 1),
        "parent_stands": int(seg.max()),
        "parent_acre_median": round(float(np.median(seg_acres)), 2),
        "parent_stands_under_5_ac": int((seg_acres < 5).sum()),
        "management_units": int(len(units)),
        "management_unit_acres_geodesic": round(float(units["Acres"].sum()), 1),
        "scheduled_stands": int(len(stands)),
        "scheduled_acres": round(float(stands["acres"].sum()), 1),
        "riparian_stands": int(riparian.sum()),
        "riparian_acres": round(float(stands.loc[riparian, "acres"].sum()), 1),
        "young_plot_stands": int((stands["origin"] == "young_plot").sum()),
        "young_plot_acres": round(float(stands.loc[stands["origin"] == "young_plot", "acres"].sum()), 1),
        "distinct_fvs_stands": int(stands["PLT_CN"].nunique()),
        "dropped": dropped,
        "acres_by_county": stands.groupby("county")["acres"].sum().round(1).to_dict(),
        "managed_acres_by_county": stands[~riparian].groupby("county")["acres"].sum().round(1).to_dict(),
        "acres_by_owner_class": stands.groupby("owner_class")["acres"].sum().round(1).to_dict(),
        "attribute_provenance_share": {
            f: {la.Provenance(k).name: round(float((s[valid] == k).mean()), 4)
                for k in np.unique(s[valid])} for f, s in sources.items()},
    }
    (C.OUTPUTS / "stands_summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
