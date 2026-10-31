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
