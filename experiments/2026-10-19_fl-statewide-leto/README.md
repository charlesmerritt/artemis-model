# Florida statewide LETO stands layer

LETO stages 1–3 for all 67 Florida counties on the statewide repaired TreeMap: v1 CA, vector
riparian split, and parent donor weights. The code path is the FL5 deck's
(`experiments/2026-10-05_fl5-harvest-deck/02_segment.py`), run per county.

| Step | Script | Reads | Writes |
|---|---|---|---|
| 0 | `00_extract_fia.py <db> work/plt_cns.txt {COND,TREE} <out.csv>` | FIADB (`r2:artemis-r2/data/SQLite_FIADB_ENTIRE/`, rclone-mounted read-only) | `work/fia_cond.csv`, `work/fia_tree.csv` |
| 1 | `01_segment_counties.py [--workers N] [FIPS ...]` | step 0, `data/processed/statewide_repair/`, staged VAT, counties, `nhd_fl.gdb`, `work/nhd_waterbody_fl.gpkg` | `work/counties/<fips>{.gpkg,_seg.tif,_weights.csv,_qa.json,.log}` |
| 2 | `02_merge_state.py` | step 1 | `outputs/fl_management_units.gpkg`, `outputs/fl_mu_donor_weights.csv.gz`, `outputs/fl_statewide_qa.json` |

`work/plt_cns.txt` lists the 3,250 FIA plots behind the repaired raster's VAT values.
`work/nhd_waterbody_fl.gpkg` is `NHDWaterbody_DissolveBoundaries1` from
`US SE Waterbodies Final/US SE Streams 10.20.2023/US SE Streams/US SE Streams.gdb`, read with
the bbox (-87.7, 24.4, -79.9, 31.1). Its schema matches the FL5 deck's `nhd_waterbody_fl5.gpkg`.

## Choices

- **Study area = county.** The full grid is 23,633 × 27,077 cells (640M). LETO's float rasters
  do not fit in this machine's 31 GB at that size. Each county is a separate LETO study area,
  so county lines are hard stand edges.
- **Raster:** `statewide_repair`, not gate-v4. On R2, v4 exists only for `aoi_5county/`.
  Rebuilding v4 statewide needs Obata scenes beyond p17-r39 and statewide Hansen.
- **Add-back** pixels (provenance 1) keep the donor's attributes; no young-plot re-plot is
  applied. `ADD_BACK_SHARE` flags them per stand.
- **Ownership** is raw Harris. Codes 1, 2 and nodata become Unknown, as LETO maps them.
