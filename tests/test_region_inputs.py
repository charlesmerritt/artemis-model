"""One state's (or region's) prepared inputs: its grid, hole strata, Hansen, and hole model."""

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import rasterio
from rasterio.transform import Affine

from pipeline.s1_initial_state import region_inputs as ri
from pipeline.s1_initial_state.county_improvement import PIXEL, Grid, Inputs, Region

LATTICE = Affine(30, 0, -2361585.0, 0, -30, 3177435.0)   # TreeMap 2022's origin


def _counties(path: Path, boxes: dict[str, tuple[str, tuple]]):
    import geopandas as gpd
    from shapely.geometry import box

    gpd.GeoDataFrame({"ADMIN_FIPS": list(boxes), "STATE": [s for s, _ in boxes.values()],
                      "STATE_FIPS": [f[:2] for f in boxes], "NAME": list(boxes)},
                     geometry=[box(*b) for _, b in boxes.values()], crs=5070).to_file(path)


def _tif(path: Path, values: np.ndarray, transform: Affine, nodata=None, crs="EPSG:5070"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(path, "w", driver="GTiff", height=values.shape[-2], width=values.shape[-1],
                       count=1 if values.ndim == 2 else values.shape[0], dtype=values.dtype,
                       crs=crs, transform=transform, nodata=nodata) as dst:
        dst.write(values if values.ndim == 3 else values[None])


def test_a_region_keeps_every_prepared_input_under_one_folder_by_fixed_names():
    r = Region(Path("/in/me"))
    assert r.strata == Path("/in/me/treemap_strata.tif")
    assert r.hansen == Path("/in/me/hansen.tif")
    assert r.ownership == Path("/in/me/us_forest_ownership.tif")
    assert r.sample_points == Path("/in/me/hole_sample_points.csv")
    assert r.embeddings == Path("/in/me/hole_embeddings.csv")
    assert r.model == Path("/in/me/hole_model.json")
    assert r.scored == Path("/in/me/hole_prob_similarity.tif")


def test_a_region_lists_the_run_inputs_it_still_lacks(tmp_path):
    r = Region(tmp_path)
    assert r.missing_for_run() == ["hansen.tif", "hole_model.json", "hole_prob_similarity.tif",
                                   "us_forest_ownership.tif"]
    for p in (r.hansen, r.model, r.scored, r.ownership):
        p.write_text("x")
    assert r.missing_for_run() == []


def test_hansen_tiles_cover_the_bounds_and_are_named_by_their_top_left_corner():
    # Florida, as the 2026-10-12 run read it, plus the 80W column a padded grid reaches.
    assert ri.hansen_tiles((-87.7, 24.4, -79.9, 31.1)) == [
        "30N_080W", "30N_090W", "40N_080W", "40N_090W"]
    # Maine: the two tiles the 2026-10-19 run downloaded.
    assert ri.hansen_tiles((-71.1, 43.0, -66.9, 47.5)) == ["50N_070W", "50N_080W"]


def test_a_hansen_tile_url_names_the_gfc_release_layer_and_tile():
    assert ri.hansen_url("lossyear", "30N_090W") == (
        "https://storage.googleapis.com/earthenginepartners-hansen/GFC-2025-v1.13/"
        "Hansen_GFC-2025-v1.13_lossyear_30N_090W.tif")


def test_the_state_grid_is_its_counties_snapped_to_the_treemap_lattice_and_padded(tmp_path):
    shp = tmp_path / "counties.shp"
    _counties(shp, {"12001": ("FL", (1000, 2000, 4000, 5000)),
                    "12003": ("FL", (4000, 2000, 7010, 5000)),
                    "23001": ("ME", (90000, 90000, 99000, 99000))})
    treemap = tmp_path / "tm.tif"
    _tif(treemap, np.zeros((1, 1), dtype=np.uint32), LATTICE)
    grid = ri.state_grid(shp, "FL", treemap, pad_px=2)
    t = grid.transform
    assert ((t.c - LATTICE.c) / PIXEL) % 1 == 0 and ((LATTICE.f - t.f) / PIXEL) % 1 == 0
    west, north = t.c, t.f
    east, south = west + grid.shape[1] * PIXEL, north - grid.shape[0] * PIXEL
    assert west <= 1000 - 2 * PIXEL and east >= 7010 + 2 * PIXEL
    assert south <= 2000 - 2 * PIXEL and north >= 5000 + 2 * PIXEL
    assert east - west < 7010 - 1000 + 6 * PIXEL   # snapped, not padded twice


def test_warp_hansen_writes_lossyear_then_treecover_on_the_grid_from_every_tile(tmp_path):
    # Two adjacent 1-degree "tiles" in EPSG:4326, constant per layer and tile.
    tiles = {}
    for layer, values in (("lossyear", (12, 20)), ("treecover2000", (80, 40))):
        tiles[layer] = []
        for i, (west, v) in enumerate(zip((-84.0, -83.0), values)):
            p = tmp_path / f"{layer}_{i}.tif"
            _tif(p, np.full((400, 400), v, dtype=np.uint8),
                 Affine(0.0025, 0, west, 0, -0.0025, 31.0), crs="EPSG:4326")
            tiles[layer].append(p)
    from rasterio.warp import transform as warp_xy

    xs, ys = warp_xy("EPSG:4326", "EPSG:5070", [-83.5, -82.5], [30.5, 30.5])
    grid_west = LATTICE.c + np.floor((xs[0] - LATTICE.c) / PIXEL) * PIXEL
    grid_north = LATTICE.f - np.floor((LATTICE.f - ys[0]) / PIXEL) * PIXEL
    grid = Grid(Affine(PIXEL, 0, grid_west, 0, -PIXEL, grid_north),
                (4, int((xs[1] - xs[0]) // PIXEL)))
    out = tmp_path / "hansen.tif"
    ri.warp_hansen(tiles, out, grid)
    with rasterio.open(out) as src:
        assert src.count == 2 and src.transform == grid.transform
        loss, cover = src.read(1), src.read(2)
    assert set(np.unique(loss[:, :5])) == {12} and set(np.unique(loss[:, -5:])) == {20}
    assert set(np.unique(cover[:, :5])) == {80} and set(np.unique(cover[:, -5:])) == {40}


def _landfire(root: Path, year: int, values: np.ndarray, legend: pd.DataFrame, transform: Affine):
    base = root / f"LF{year}_EVT_CONUS" / f"LF{year}_EVT_CONUS"
    _tif(base / "Tif" / f"LF{year}_EVT_CONUS.tif", values.astype(np.int16), transform, nodata=-9999)
    (base / "CSV_Data").mkdir(parents=True, exist_ok=True)
    legend.to_csv(base / "CSV_Data" / f"LF{year}_EVT.csv", index=False)


def test_write_strata_marks_holes_inside_the_state_and_on_land_only(tmp_path):
    legend = pd.DataFrame({"VALUE": [100, 7193, 9823, 7292],
                           "EVT_NAME": ["Pine Forest", "Recently Logged Tree",
                                        "Southeastern Ruderal Grassland", "Open Water"],
                           "EVT_LF": ["Tree", "Tree", "Herbaceous", "NA"]})
    t = Affine(30, 0, LATTICE.c + 300, 0, -30, LATTICE.f - 300)
    tm = np.array([[0, 0, 0, 5]], dtype=np.uint32)              # 5 = a mapped plot
    evt16 = np.array([[7193, 100, 100, 100]])
    evt22 = np.array([[9823, 9823, 7292, 100]])                # pixel 3 is water
    evt24 = np.array([[100, 100, 100, 100]])
    _tif(tmp_path / "tm.tif", tm, t, nodata=0)
    for year, values in ((2016, evt16), (2022, evt22), (2024, evt24)):
        _landfire(tmp_path / "landfire", year, values, legend, t)
    inputs = Inputs(treemap=tmp_path / "tm.tif", landfire=tmp_path / "landfire")
    out = tmp_path / "strata.tif"
    from shapely.geometry import box

    inside = [box(t.c, t.f - 30, t.c + 90, t.f)]   # the first three pixels are in the state
    acres = ri.write_strata(out, Grid(t, (1, 4)), inputs, inside, band_rows=1)
    with rasterio.open(out) as src:
        strata = src.read(1)
    # S1 logged-then-tree, S2 tree-then-tree, water never a hole, a mapped plot never a hole.
    assert strata[0].tolist() == [1, 2, 0, 0]
    assert acres["S1_acres"] > 0 and acres["S2_acres"] > 0 and acres["S3_acres"] == 0


def test_the_model_refit_runs_sampling_embedding_fitting_and_scoring_on_the_region():
    r = Region(Path("/in/me"))
    commands = ri.model_commands(r)
    modules = [c[c.index("-m") + 1].rsplit(".", 1)[1] for c in commands]
    assert modules == ["sample_hole_points", "embed_holes", "classify_holes",
                       "score_holes_statewide"]
    assert all(c[0] == sys.executable for c in commands)
    sample, embed, classify, score = commands
    assert sample[-4:] == ["--strata-tif", "/in/me/treemap_strata.tif", "--out-dir", "/in/me"]
    assert embed[3:] == ["sample", "--points-csv", "/in/me/hole_sample_points.csv",
                         "--out-csv", "/in/me/hole_embeddings.csv"]
    assert classify[3:] == ["--embeddings", "/in/me/hole_embeddings.csv", "--out-dir", "/in/me"]
    assert score[3:] == ["--model-json", "/in/me/hole_model.json",
                         "--strata-tif", "/in/me/treemap_strata.tif",
                         "--out-tif", "/in/me/hole_prob_similarity.tif"]


def test_a_zone_model_samples_with_the_data_roots_landfire_and_scores_its_own_strata():
    r = Region(Path("/in/fl/models/l3_75"))
    sample, _, _, score = ri.model_commands(r, landfire=Path("/mirror/landfire"),
                                            score_strata=Path("/in/fl/models/l3_75/score_strata.tif"))
    assert sample[-2:] == ["--landfire", "/mirror/landfire"]
    assert score[score.index("--strata-tif") + 1] == "/in/fl/models/l3_75/score_strata.tif"


# ── zones: one hole model per EPA Level IV ecoregion ────────────────────────────────────


def _supply(rows):
    return pd.DataFrame(rows, columns=["l4_code", "l3_code", *ri.ROLES])


def test_a_zone_with_enough_points_for_every_role_keeps_its_own_model():
    zones = _supply([["75d", "75", 9000, 9000, 9000], ["75j", "75", 1500, 2000, 1500]])
    folded = ri.fold_zones(zones, l3_supply={}, per_role=1500)
    assert folded["model_scope"].tolist() == [ri.ModelScope.L4, ri.ModelScope.L4]
    assert folded["model"].tolist() == ["75d", "75j"]


def test_a_zone_short_on_any_role_folds_into_its_level_iii_parent():
    zones = _supply([["75d", "75", 9000, 9000, 9000], ["75k", "75", 9000, 1499, 9000]])
    folded = ri.fold_zones(zones, l3_supply={"75": dict.fromkeys(ri.ROLES, 50_000)}, per_role=1500)
    assert folded.loc[1, "model_scope"] is ri.ModelScope.L3
    assert folded.loc[1, "model"] == "l3_75"
    assert folded.loc[0, "model"] == "75d"


def test_a_zone_whose_parent_is_short_too_falls_back_to_the_region_model():
    zones = _supply([["65p", "65", 10, 10, 10]])
    folded = ri.fold_zones(zones, l3_supply={"65": dict.fromkeys(ri.ROLES, 1000)}, per_role=1500)
    assert folded.loc[0, "model_scope"] is ri.ModelScope.REGION
    assert folded.loc[0, "model"] == "region"


def test_role_supply_counts_interior_pixels_of_patches_past_the_minimum_area():
    strata = np.zeros((9, 9), dtype=np.uint8)
    strata[1:8, 1:8] = 1        # a 7x7 S1 block: 49 px, 10.9 ac; 25 px survive erosion
    strata[0, 8] = 3            # a one-pixel S3 speck: under 5 ac
    confuser = np.ones(strata.shape, dtype=bool)
    supply = ri.role_supply(strata, confuser, min_acres=5.0)
    assert supply == {"anchor_clearcut": 25, "anchor_nonforest": 0, "apply": 0}


def test_zones_are_level_iv_ecoregions_inside_the_state_numbered_by_code(tmp_path):
    import geopandas as gpd
    from shapely.geometry import box

    t = Affine(PIXEL, 0, 0, 0, -PIXEL, 4 * PIXEL)
    eco = gpd.GeoDataFrame({"US_L4CODE": ["75j", "75d", "65p"], "US_L4NAME": ["J", "D", "P"],
                            "US_L3CODE": ["75", "75", "65"], "US_L3NAME": ["SCP", "SCP", "SEP"]},
                           geometry=[box(0, 0, 60, 120), box(60, 0, 120, 120),
                                     box(1000, 1000, 2000, 2000)], crs="EPSG:5070")
    state = [box(0, 0, 120, 90)]       # the top row is outside the state
    zones = ri.zone_ids(eco, state)
    assert zones[["zone_id", "l4_code"]].values.tolist() == [[1, "75d"], [2, "75j"]]
    raster = ri.rasterize_zones(zones, state, Grid(t, (4, 4)))
    assert raster.tolist() == [[0, 0, 0, 0], [2, 2, 1, 1], [2, 2, 1, 1], [2, 2, 1, 1]]


def test_prepare_zones_writes_the_zone_raster_and_a_table_with_supply_and_models(tmp_path):
    import geopandas as gpd
    from shapely.geometry import box

    t = Affine(30, 0, LATTICE.c + 300, 0, -30, LATTICE.f - 300)
    x0, y0 = t.c, t.f - 30 * 40
    _counties(tmp_path / "counties.shp", {"12001": ("FL", (x0, y0, x0 + 30 * 40, t.f))})
    strata = np.zeros((40, 40), dtype=np.uint8)
    strata[2:12, 2:12] = 1                   # S1 10x10 in the west zone: 64 interior px
    strata[2:12, 22:32] = 3                  # S3 10x10 in the east zone
    strata[20:30, 2:12] = 5                  # S5 on herb, west zone
    _tif(tmp_path / "region/treemap_strata.tif", strata, t, nodata=0)
    legend = pd.DataFrame({"VALUE": [100, 9823, 7292], "EVT_NAME": ["Pine", "Grass", "Open Water"],
                           "EVT_LF": ["Tree", "Herb", "NA"]})
    _landfire(tmp_path / "landfire", 2022, np.full((40, 40), 9823), legend, t)
    gpd.GeoDataFrame({"US_L4CODE": ["75a", "75b"], "US_L4NAME": ["West", "East"],
                      "US_L3CODE": ["75", "75"], "US_L3NAME": ["SCP", "SCP"]},
                     geometry=[box(x0, y0, x0 + 600, t.f), box(x0 + 600, y0, x0 + 1200, t.f)],
                     crs=5070).to_file(tmp_path / "eco.shp")
    region = Region(tmp_path / "region")
    inputs = Inputs(counties=tmp_path / "counties.shp", landfire=tmp_path / "landfire")
    table = ri.prepare_zones("FL", region, inputs, tmp_path / "eco.shp", per_role=50, band_rows=7)

    with rasterio.open(region.zones) as src:
        zones = src.read(1)
    assert zones[0, 0] == 1 and zones[0, 39] == 2
    west, east = table.iloc[0], table.iloc[1]
    assert (west.l4_code, west.S1_acres, west.anchor_clearcut, west.anchor_nonforest) == (
        "75a", round(100 * 0.2224, 1), 64, 64)
    # East has 64 apply px but no anchors, so it folds; the parent holds both zones' supply.
    assert (east["anchor_clearcut"], east["apply"]) == (0, 64)
    assert east.model_scope is ri.ModelScope.L3
    assert east.model == "l3_75"
    assert pd.read_csv(region.zone_table)["model"].tolist() == [west.model, "l3_75"]


def _zone_table():
    return pd.DataFrame({"zone_id": [1, 2, 3, 4, 5], "l4_code": ["75a", "75g", "75i", "76a", "65p"],
                         "l3_code": ["75", "75", "75", "76", "65"],
                         "model": ["75a", "l3_75", "l3_75", "l3_76", "region"]})


def test_each_model_fits_on_its_zone_or_whole_parent_and_scores_only_its_own_zones():
    models = ri.zone_models(_zone_table())
    assert models == {"75a": ri.ZoneModel(fit=[1], score=[1]),
                      "l3_75": ri.ZoneModel(fit=[1, 2, 3], score=[2, 3]),
                      "l3_76": ri.ZoneModel(fit=[4], score=[4])}   # "region" is not refitted


def test_model_strata_are_the_region_strata_on_the_zones_cropped_to_their_box(tmp_path):
    t = Affine(30, 0, LATTICE.c + 300, 0, -30, LATTICE.f - 300)
    region = Region(tmp_path)
    zones = np.array([[1, 1, 2, 2], [0, 1, 2, 3], [0, 0, 3, 3]], dtype=np.uint16)
    _tif(region.zones, zones, t, nodata=0)
    _tif(region.strata, np.array([[1, 3, 4, 5], [3, 4, 1, 2], [5, 5, 3, 4]], dtype=np.uint8), t, nodata=0)
    out = tmp_path / "m" / "treemap_strata.tif"
    ri.write_model_strata(region, [2, 3], out)
    with rasterio.open(out) as src:
        assert src.transform == t * Affine.translation(2, 0)
        assert src.read(1).tolist() == [[4, 5], [1, 2], [3, 4]]
    ri.write_model_strata(region, [1], out)
    with rasterio.open(out) as src:
        assert src.read(1).tolist() == [[1, 3], [0, 4]]


def test_zone_scores_merge_each_zones_model_scores_onto_the_region_grid(tmp_path):
    t = Affine(30, 0, LATTICE.c + 300, 0, -30, LATTICE.f - 300)
    region = Region(tmp_path)
    _tif(region.zones, np.array([[1, 2, 5, 0]], dtype=np.uint16), t, nodata=0)
    _tif(region.scored, np.full((2, 1, 4), 9, dtype=np.uint16), t)                  # region model
    _tif(region.model_dir("75a") / "hole_prob_similarity.tif", np.full((2, 1, 1), 1, dtype=np.uint16), t)
    _tif(region.model_dir("l3_75") / "hole_prob_similarity.tif",
         np.full((2, 1, 2), 2, dtype=np.uint16), t)                                 # zones 1-2's box
    table = _zone_table().iloc[[0, 1, 4]]
    ri.merge_zone_scores(region, table, band_rows=1)
    with rasterio.open(region.zone_scored) as src:
        assert src.read().tolist() == [[[1, 2, 9, 0]], [[1, 2, 9, 0]]]
