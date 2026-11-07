"""LETO stages 1-3 over all of Florida, one county at a time, on the statewide repaired TreeMap.

Each county is its own LETO study area, as LETO clips to its study area: the attribute
rasters, the CA, the riparian split and the parent donor weights all run inside the county
mask, so county lines are hard stand edges. The pipeline is the FL5 deck's
(``experiments/2026-10-05_fl5-harvest-deck/02_segment.py``) with three input changes:

- **Vegetation:** ``data/processed/statewide_repair/treemap2022_fl_repaired.tif``, not v4
  (v4 exists only for the five-county AOI). Its added-back pixels (provenance 1) carry their
  donor's ``TM_ID`` as-is; no young-plot re-plotting is applied. ``ADD_BACK_SHARE`` marks them.
  Value 0 is not a TreeMap ID and is treated as nodata.
- **Ownership:** the raw Harris raster warped to the grid (``us_forest_ownership_fl.tif``),
  not an improved NWOS. Codes 1, 2 and nodata become Unknown, as LETO maps them.
- **FIA:** COND and TREE rows for every referenced plot, pulled from the full FIADB by
  ``00_extract_fia.py``; the FL5 database holds 693 of the 3,250.

Hydrography: NHDPlus 2022 flowlines (``nhd_fl.gdb``) and NHD waterbodies
(``NHDWaterbody_DissolveBoundaries1`` clipped to Florida). FCode 55800 stands in for NHDArea
at 75 ft, the FL5 deck's one deviation from LETO.

Outputs per county under work/counties/: <fips>.gpkg (management units), <fips>_seg.tif
(parent labels), <fips>_weights.csv, <fips>_qa.json. Finished counties are skipped.

    uv run python experiments/2026-10-19_fl-statewide-leto/01_segment_counties.py [--workers 4] [FIPS ...]
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio
from rasterio.features import geometry_mask, shapes
from rasterio.windows import Window, from_bounds
from shapely.geometry import box, shape

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO))
from pipeline import leto_attributes as la  # noqa: E402
from pipeline import leto_ca, leto_donors, leto_riparian  # noqa: E402
from pipeline.ids import as_id_series  # noqa: E402

REPAIR = REPO / "data/processed/statewide_repair"
TREEMAP_TIF = REPAIR / "treemap2022_fl_repaired.tif"
PROVENANCE_TIF = REPAIR / "treemap_provenance_fl.tif"
OWNERSHIP_TIF = REPAIR / "us_forest_ownership_fl.tif"
STAGED = REPO / "experiments/2026-08-24_leto-ca-forest-viz/work/staged"
VAT_DBF = STAGED / "treemap_vat.dbf"
COUNTIES_SHP = STAGED / "counties/countyp010g.shp"
FLOWLINES = (STAGED / "nhd_fl.gdb", "nhdflowline_fl")
WORK = HERE / "work"
FIA_COND_CSV = WORK / "fia_cond.csv"
FIA_TREE_CSV = WORK / "fia_tree.csv"
WATERBODY_GPKG = WORK / "nhd_waterbody_fl.gpkg"
HYDRO_GPKG = WORK / "hydro_5070.gpkg"
COUNTY_DIR = WORK / "counties"

TREEMAP_NODATA = 4294967295
NOT_A_TREEMAP_ID = 0
PROVENANCE_ADDED_BACK = 1
CELL_ACRES = 900 * 0.000247105381
CONTINUOUS = ["STDAGE", "BALIVE", "QMD", "TPA"]
HARRIS_TO_OWNER_CLASS = {0: "unknown", 3: "private_family", 4: "private_industrial",
                         5: "tribal", 6: "federal", 7: "state", 8: "local"}
ARTIFICIAL_PATH_PROXY = {55800: ("Artificial Path (NHDArea proxy)", 75.0)}
HYDRO_PAD_M = 100.0
FL_STATE_FIPS = "12"


def florida_counties() -> gpd.GeoDataFrame:
    counties = gpd.read_file(COUNTIES_SHP)
    fl = counties[counties["STATE_FIPS"] == FL_STATE_FIPS].to_crs(5070)
    return fl.dissolve("ADMIN_FIPS", aggfunc={"NAME": "first"}).reset_index()


def value_records() -> pd.DataFrame:
    """LETO stage-1 attributes per TreeMap VALUE: FIA dominant condition first, RAT fallback."""
    vat = gpd.read_file(VAT_DBF, ignore_geometry=True)
    vat["PLT_CN"] = as_id_series(vat["PLT_CN"], column="PLT_CN")
    vat["Value"] = vat["Value"].astype(np.int64)
    cond = pd.read_csv(FIA_COND_CSV, dtype={"PLT_CN": str})
    trees = pd.read_csv(FIA_TREE_CSV, dtype={"PLT_CN": str})
    return la.value_records(vat, la.plot_lookup(cond, trees))


def stage_hydro() -> None:
    """Flowlines and waterbodies reprojected once to the TreeMap CRS, for bbox reads per county."""
    if HYDRO_GPKG.exists():
        return
    flow = gpd.read_file(FLOWLINES[0], layer=FLOWLINES[1])[["fcode", "geometry"]].to_crs(5070)
    water = gpd.read_file(WATERBODY_GPKG)[["fcode", "geometry"]].to_crs(5070)
    flow.to_file(HYDRO_GPKG, layer="flowline")
    water.to_file(HYDRO_GPKG, layer="waterbody")


def parent_polygons(seg: np.ndarray, transform, crs) -> gpd.GeoDataFrame:
    records = [{"SEG_ID": int(v), "geometry": shape(g)}
               for g, v in shapes(seg.astype(np.int32), mask=seg > 0, transform=transform)]
    return gpd.GeoDataFrame(records, crs=crs).dissolve(by="SEG_ID", as_index=False)


def parent_summary(seg, grids, ownership, forest_type, added_back) -> pd.DataFrame:
    ids = seg[seg > 0].astype(np.int64)
    counts = np.bincount(ids)
    seg_ids = np.flatnonzero(counts)
    rows = {"SEG_ID": seg_ids,
            "OWN_CODE": leto_ca.segment_categorical_mode(seg, np.maximum(ownership, 0))[seg_ids],
            "FORTYPCD_DOM": leto_ca.segment_categorical_mode(seg, forest_type)[seg_ids],
            "ADD_BACK_SHARE": (np.bincount(ids, weights=added_back[seg > 0]) / counts)[seg_ids]}
    for name in CONTINUOUS:
        values = np.nan_to_num(grids[name], nan=0.0)[seg > 0]
        rows[f"{name}_MEAN"] = (np.bincount(ids, weights=values) / counts)[seg_ids]
    out = pd.DataFrame(rows)
    out["OWNER_CLASS"] = [HARRIS_TO_OWNER_CLASS.get(int(c), "unknown") for c in out["OWN_CODE"]]
    # LETO stage3.read_stand_polygons: Series.round(), half to even
    out["AGE"] = out["STDAGE_MEAN"].round().astype(int)
    return out


def split_riparian(parents: gpd.GeoDataFrame, bounds) -> gpd.GeoDataFrame:
    pad = box(*bounds).buffer(HYDRO_PAD_M).bounds
    flow = gpd.read_file(HYDRO_GPKG, layer="flowline", bbox=pad)
    water = gpd.read_file(HYDRO_GPKG, layer="waterbody", bbox=pad)
    rules = leto_riparian.FLORIDA_FIRST_PASS_RULES
    rules = leto_riparian.BufferRules(flowline={**rules.flowline, **ARTIFICIAL_PATH_PROXY},
                                      waterbody=rules.waterbody, area=rules.area)
    try:
        footprint = leto_riparian.riparian_footprint(rules, flowlines=flow, waterbodies=water)
    except ValueError:  # no buffered hydrography in this county
        units = parents.explode(ignore_index=True)
        units["RIPARIAN"] = leto_riparian.UPLAND
        units["Acres"] = leto_riparian.geodesic_acres(units)
        return units
    return leto_riparian.split_stands(parents, footprint)


def run_county(fips: str, name: str, geometry, records: pd.DataFrame) -> dict:
    out_gpkg = COUNTY_DIR / f"{fips}.gpkg"
    qa_json = COUNTY_DIR / f"{fips}_qa.json"
    if qa_json.exists():
        return json.loads(qa_json.read_text())
    log_path = COUNTY_DIR / f"{fips}.log"
    with open(log_path, "w") as log_fh, contextlib.redirect_stdout(log_fh):
        timings = {}
        t0 = time.time()
        with rasterio.open(TREEMAP_TIF) as src:
            raw = from_bounds(*geometry.bounds, transform=src.transform)
            col, row = int(np.floor(raw.col_off)), int(np.floor(raw.row_off))
            window = Window(col, row, int(np.ceil(raw.col_off + raw.width)) - col,
                            int(np.ceil(raw.row_off + raw.height)) - row
                            ).intersection(Window(0, 0, src.width, src.height))
            transform, crs = src.window_transform(window), src.crs
            tm = src.read(1, window=window).astype(np.int64)
        with rasterio.open(PROVENANCE_TIF) as src:
            provenance = src.read(1, window=window)
        with rasterio.open(OWNERSHIP_TIF) as src:
            harris = src.read(1, window=window)
        inside = geometry_mask([geometry], out_shape=tm.shape, transform=transform, invert=True)
        valid = inside & (tm != TREEMAP_NODATA) & (tm != NOT_A_TREEMAP_ID)
        qa = {"fips": fips, "county": name, "valid_cells": int(valid.sum()),
              "value_zero_cells": int((inside & (tm == NOT_A_TREEMAP_ID)).sum())}
        if not valid.any():
            qa["status"] = "no_forest"
            qa_json.write_text(json.dumps(qa, indent=2))
            return qa

        grids, sources = la.attribute_rasters(tm, valid, records)
        forest_type = np.where(valid, np.nan_to_num(grids["FORTYPCD"], nan=0), 0).astype(np.int32)
        ownership = np.where(np.isin(harris, list(HARRIS_TO_OWNER_CLASS)), harris, 0).astype(np.int16)
        ownership[~valid] = -1
        added_back = (valid & (provenance == PROVENANCE_ADDED_BACK)).astype(np.float64)
        timings["stage1_s"] = round(time.time() - t0, 1)

        t0 = time.time()
        seg = leto_ca.segment({n: grids[n] for n in CONTINUOUS}, forest_type, ownership, valid,
                              CELL_ACRES,
                              similarity_raw={"STDAGE": np.nan_to_num(grids["STDAGE"], nan=0.0)})
        timings["ca_s"] = round(time.time() - t0, 1)
        with rasterio.open(COUNTY_DIR / f"{fips}_seg.tif", "w", driver="GTiff", height=seg.shape[0],
                           width=seg.shape[1], count=1, dtype="int32", crs=crs,
                           transform=transform, nodata=0, compress="deflate") as dst:
            dst.write(seg.astype(np.int32), 1)

        t0 = time.time()
        parents = parent_polygons(seg, transform, crs)
        units = split_riparian(parents, geometry.bounds)
        timings["riparian_s"] = round(time.time() - t0, 1)
        units = units.merge(parent_summary(seg, grids, ownership, forest_type, added_back),
                            on="SEG_ID", how="left", validate="many_to_one")
        units.insert(0, "COUNTY_FIPS", fips)
        units.insert(1, "MU_ID", np.arange(1, len(units) + 1))
        units.to_file(out_gpkg, layer="management_units")

        value_to_plt = dict(zip(records.index.to_numpy(np.int64), records["PLT_CN"]))
        weights = leto_donors.parent_weights(seg, tm, value_to_plt)
        expanded = leto_donors.expand_to_units(
            weights, units[["MU_ID", "SEG_ID"]].rename(columns={"SEG_ID": "PARENT_SEG"}))
        leto_donors.filter_weights(expanded, key="MU_ID").assign(COUNTY_FIPS=fips).to_csv(
            COUNTY_DIR / f"{fips}_weights.csv", index=False)

        upland = units["RIPARIAN"] == leto_riparian.UPLAND
        seg_acres = np.bincount(seg[seg > 0])[1:] * CELL_ACRES
        seg_acres = seg_acres[seg_acres > 0]
        qa.update({
            "status": "ok",
            "forest_acres_cells": round(float(valid.sum() * CELL_ACRES), 1),
            "management_unit_acres_geodesic": round(float(units["Acres"].sum()), 1),
            "parent_stands": int(seg.max()),
            "parent_stands_under_5_ac": int((seg_acres < 5).sum()),
            "parent_acre_median": round(float(np.median(seg_acres)), 1),
            "management_units": int(len(units)),
            "riparian_units": int((~upland).sum()),
            "riparian_acres": round(float(units.loc[~upland, "Acres"].sum()), 1),
            "added_back_acres": round(float(added_back.sum() * CELL_ACRES), 1),
            "unknown_owner_acres": round(float((valid & (ownership == 0)).sum() * CELL_ACRES), 1),
            "harris_nonforest_or_water_acres": round(
                float((valid & np.isin(harris, (1, 2))).sum() * CELL_ACRES), 1),
            "attribute_provenance_share": {
                f: {la.Provenance(k).name: round(float((s[valid] == k).mean()), 4)
                    for k in np.unique(s[valid])} for f, s in sources.items()},
            "acres_by_owner_class": units.groupby("OWNER_CLASS")["Acres"].sum().round(0).to_dict(),
            "timings": timings,
        })
        qa_json.write_text(json.dumps(qa, indent=2))
        return qa


def _run(args):
    fips, name, geometry, records = args
    try:
        return run_county(fips, name, geometry, records)
    except Exception:
        return {"fips": fips, "county": name, "status": "error", "error": traceback.format_exc()}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("fips", nargs="*", help="county FIPS to run (default: all 67)")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    COUNTY_DIR.mkdir(parents=True, exist_ok=True)
    stage_hydro()
    records = value_records()
    counties = florida_counties()
    if args.fips:
        counties = counties[counties["ADMIN_FIPS"].isin(args.fips)]
    # Largest windows first so the long counties do not start last.
    counties = counties.assign(_area=counties.geometry.envelope.area).sort_values("_area",
                                                                                  ascending=False)
    jobs = [(r.ADMIN_FIPS, r.NAME, r.geometry, records) for r in counties.itertuples()]
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(_run, job) for job in jobs]
        for future in as_completed(futures):
            qa = future.result()
            line = {k: qa.get(k) for k in ("fips", "county", "status", "valid_cells",
                                           "parent_stands", "management_units", "timings")}
            print(json.dumps(line), flush=True)
            if qa.get("status") == "error":
                print(qa["error"], flush=True)


if __name__ == "__main__":
    main()
