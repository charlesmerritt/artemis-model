"""County improvement end to end on a synthetic region, and the run's orchestration.

The pure core (``improve_block``, the stitch, the summaries) is in test_county_improvement.py.
Here every raster a county run reads is written small, on a lattice of its own, so the
reads onto the county grid, the padding loop, the outputs and the CLI's stages are exercised
without the data drive.
"""

import json
import sys
from concurrent.futures import Future
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
import rasterio
from rasterio.transform import Affine
from shapely.geometry import Polygon, box

from pipeline.s1_initial_state import county_improvement as ci
from pipeline.s1_initial_state.add_back_methods import AddBackMethod
from pipeline.s1_initial_state.bookends import ACRES_PER_PIXEL, GatedScores
from pipeline.s1_initial_state.county_improvement import (
    OUTSIDE,
    DisturbanceWindow,
    Grid,
    Inputs,
    Recipe,
    Region,
    TreeMapProvenance as TP,
)
from pipeline.s1_initial_state.impute_establishment import EstablishmentMode as M
from pipeline.s1_initial_state.ownership_repair import OwnershipRepairScope

MODES = {1: M.SCALED_YOUNG, 2: M.DONOR_AS_IS, 3: M.SCALED_YOUNG, 4: M.SCALED_YOUNG,
         5: M.SCALED_YOUNG}

# The synthetic lattice: 300 x 300 px from (0, 9000). The county is source rows and
# columns 100-150, less its top-right 10 x 10 corner.
ORIGIN = Affine(30, 0, 0, 0, -30, 9000)
SIZE = 300
TM_NODATA = 65535
PINE, GRASS, WATER, QUARRY, PASTURE = 100, 9823, 11, 7295, 7997
FIPS = "12001"
COUNTY = Polygon([(3000, 6000), (4200, 6000), (4200, 5700), (4500, 5700), (4500, 4500),
                  (3000, 4500)])
# Holes, as (rows, cols) of the source lattice.
HOLE_S2 = (slice(110, 120), slice(110, 120))    # pine 2016 and 2024: added back as is
HOLE_S5 = (slice(130, 140), slice(110, 120))    # grass at both bookends: stays a hole
HOLE_S3 = (slice(110, 120), slice(130, 135))    # pine 2016, grass 2024: the model decides
HOLE_S3_HIGH = (slice(110, 120), slice(140, 145))   # the same, in a zone with a strict model
WATER_PX = (slice(140, 145), slice(130, 140))
STRIP = (slice(146, 148), slice(120, 250))      # an S2 strip running 100 px out of the county


def acres(px: int) -> float:
    return round(px * ACRES_PER_PIXEL, 1)


def _tif(path: Path, values: np.ndarray, nodata=None, transform: Affine = ORIGIN):
    values = np.asarray(values)
    bands = values if values.ndim == 3 else values[None]
    path.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(path, "w", driver="GTiff", height=bands.shape[1], width=bands.shape[2],
                       count=bands.shape[0], dtype=bands.dtype, crs="EPSG:5070",
                       transform=transform, nodata=nodata) as dst:
        dst.write(bands)


def _legend() -> pd.DataFrame:
    return pd.DataFrame({
        "VALUE": [PINE, GRASS, WATER, QUARRY, PASTURE],
        "EVT_NAME": ["Pine Forest", "Ruderal Grassland", "Open Water",
                     "Quarries-Strip Mines-Gravel Pits", "Eastern Warm Temperate Pasture and Hayland"],
        "EVT_LF": ["Tree", "Herb", "Water", "Sparse", "Agriculture"],
        "EVT_PHYS": ["Conifer", "Grassland", "Open Water", "Quarries-Strip Mines-Gravel Pits",
                     "Agricultural"]})


def _counties(path: Path, geometry=COUNTY):
    path.parent.mkdir(parents=True, exist_ok=True)
    gpd.GeoDataFrame({"ADMIN_FIPS": [FIPS, "12003"], "STATE": ["FL", "FL"]},
                     geometry=[geometry, box(60000, 60000, 61000, 61000)],
                     crs="EPSG:5070").to_file(path)


def _model(path: Path, sim: float, dec: float):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"similarity_threshold": sim, "decision_threshold": dec}))


def make_region(root: Path, *, strip: bool = False, zoned: bool = False, plot: int = 7,
                s2: bool = True, s2_holes=(), evt22_at=(), nwos_at=(),
                region_scores=(0, 0), region_model=(0.95, 0.95), zone_scores=(9000, 19000),
                zones_width: int = SIZE) -> Inputs:
    """Every input a county run reads, under ``root``: shared sources and a region folder.

    ``plot`` is the TM_ID of every mapped pixel. ``s2_holes`` adds holes with pine at both
    bookends; ``evt22_at`` and ``nwos_at`` are ``(rows, cols), value`` overrides. The score
    pairs are (probability, cosine + 1) x 10,000; ``zones_width`` crops the zones raster.
    """
    tm = np.full((SIZE, SIZE), plot, dtype=np.uint32)
    evt16 = np.full((SIZE, SIZE), PINE, dtype=np.int16)
    evt24 = evt16.copy()
    evt22 = evt16.copy()
    holes = ([HOLE_S2] if s2 else []) + [HOLE_S5, HOLE_S3, HOLE_S3_HIGH, WATER_PX] \
        + ([STRIP] if strip else []) + list(s2_holes)
    for hole in holes:
        tm[hole] = TM_NODATA
    for hole in (HOLE_S5,):
        evt16[hole] = evt24[hole] = GRASS
    for hole in (HOLE_S3, HOLE_S3_HIGH):
        evt24[hole] = GRASS
    evt22[WATER_PX] = WATER
    for at, value in evt22_at:
        evt22[at] = value
    shared = Inputs.at(root / "data")
    _tif(shared.treemap, tm, nodata=TM_NODATA)
    for year, values in ((2016, evt16), (2022, evt22), (2024, evt24)):
        tif, csv = shared.evt(year)
        _tif(tif, values, nodata=-9999)
        csv.parent.mkdir(parents=True, exist_ok=True)
        _legend().to_csv(csv, index=False)
    _counties(shared.counties)

    region = Region(root / "region")
    zeros16 = np.zeros((2, SIZE, SIZE), dtype=np.uint16)
    _tif(region.scored, zeros16 + np.array(region_scores, dtype=np.uint16)[:, None, None])
    _model(region.model, *region_model)                  # by default strict on any score
    nwos = np.full((SIZE, SIZE), 3, dtype=np.uint8)
    for at, value in nwos_at:
        nwos[at] = value
    _tif(region.ownership, nwos, nodata=15)
    _tif(region.hansen, np.zeros((2, SIZE, SIZE), dtype=np.uint8))
    obata = root / "obata.tif"
    _tif(obata, np.zeros((SIZE, SIZE), dtype=np.uint16))
    _tif(region.obata, np.zeros((SIZE, SIZE), dtype=np.uint16))   # v5's statewide mosaic
    if zoned:
        zones = np.ones((SIZE, SIZE), dtype=np.uint16)
        zones[HOLE_S3_HIGH] = 2
        _tif(region.zones, zones[:, :zones_width], nodata=0)
        pd.DataFrame({"zone_id": [1, 2], "l4_code": ["75a", "75b"],
                      "model": ["75a", "region"]}).to_csv(region.zone_table, index=False)
        _model(region.model_dir("75a") / "hole_model.json", 0.1, 0.1)
        scored = np.stack([np.full((SIZE, SIZE), zone_scores[0], dtype=np.uint16),   # p = 0.9
                           np.full((SIZE, SIZE), zone_scores[1], dtype=np.uint16)])  # cos = 0.9
        _tif(region.zone_scored, scored)
    return Inputs.for_region(region.dir, obata=obata,
                             **{k: getattr(shared, k) for k in ci.SHARED_SOURCES})


def _read(path: Path) -> np.ndarray:
    with rasterio.open(path) as src:
        return src.read(1)


def _county_px(rows: slice, cols: slice) -> tuple[slice, slice]:
    """Source rows and columns as rows and columns of the county's 50 x 50 output."""
    return slice(rows.start - 100, rows.stop - 100), slice(cols.start - 100, cols.stop - 100)


def _size(hole) -> int:
    return (hole[0].stop - hole[0].start) * (hole[1].stop - hole[1].start)


# ── one county ──────────────────────────────────────────────────────────────────────────


def test_load_county_is_the_fips_polygon_in_the_project_crs(tmp_path):
    shp = tmp_path / "c.shp"
    gpd.GeoDataFrame({"ADMIN_FIPS": [FIPS]}, geometry=[box(-83, 29, -82, 30)],
                     crs="EPSG:4326").to_file(shp)
    geom = ci.load_county(shp, FIPS)
    assert geom.bounds[0] > 1e5   # metres in EPSG:5070, not degrees
    with pytest.raises(ValueError, match="12999"):
        ci.load_county(shp, "12999")


def test_improve_county_writes_every_output_cropped_and_masked_to_the_county(tmp_path):
    inputs = make_region(tmp_path)
    summary = ci.improve_county(FIPS, inputs, tmp_path / "out", stratum_modes=MODES)

    out = ci.county_dir(tmp_path / "out", FIPS)
    expected = {"treemap2022_published.tif", "treemap2022_improved.tif",
                "treemap2022_provenance.tif", "add_back_method_bits.tif",
                "add_back_method_bits_raw.tif", "evt2022_add_back_eligible.tif",
                "evt2022_gate_rejected.tif", "evt2022_patch_rejected.tif", "bookend_strata.tif",
                "nwos2022_published.tif", "nwos2022_improved.tif", "nwos2022_provenance.tif"}
    assert {p.name for p in out.glob("*.tif")} == expected
    with rasterio.open(out / "treemap2022_provenance.tif") as src:
        assert src.transform == Affine(30, 0, 3000, 0, -30, 6000)
        assert src.shape == (50, 50) and src.nodata == OUTSIDE
        assert src.tags()["description"] == ci.PROVENANCE_DESCRIPTION
        prov = src.read(1)
    assert (prov[0:10, 40:50] == OUTSIDE).all()           # the corner the county lacks
    assert (prov[_county_px(*HOLE_S2)] == TP.ADDED_BACK).all()
    assert (prov[_county_px(*HOLE_S5)] == TP.UNMAPPED_LAND).all()
    assert (prov[_county_px(*HOLE_S3)] == TP.UNMAPPED_LAND).all()
    assert (prov[_county_px(*WATER_PX)] == TP.WATER).all()
    assert (prov[40:50, 0:10] == TP.PUBLISHED).all()

    improved, published = _read(out / "treemap2022_improved.tif"), _read(out / "treemap2022_published.tif")
    assert (improved[_county_px(*HOLE_S2)] == 7).all()            # the neighbour plot
    assert (published[_county_px(*HOLE_S2)] == TM_NODATA).all()
    assert (improved[0:10, 40:50] == TM_NODATA).all()
    strata = _read(out / "bookend_strata.tif")
    assert (strata[_county_px(*HOLE_S2)] == 2).all() and (strata[_county_px(*HOLE_S5)] == 5).all()
    assert (strata[_county_px(*HOLE_S3)] == 3).all() and (strata[40:50, 0:10] == 0).all()
    assert (_read(out / "nwos2022_improved.tif")[_county_px(*HOLE_S2)] == 3).all()
    bits = _read(out / "add_back_method_bits.tif")
    assert (bits[_county_px(*HOLE_S2)] == 1).all() and (bits[_county_px(*HOLE_S3)] == 0).all()

    hole_px = _size(HOLE_S2) + _size(HOLE_S5) + _size(HOLE_S3) + _size(HOLE_S3_HIGH)
    assert summary["recipe"] == "v4" and summary["pad_px"] == ci.PAD_PX
    assert summary["county_acres"] == acres(2500 - 100)
    assert summary["land_acres"] == acres(2500 - 100 - _size(WATER_PX))
    assert summary["hole_acres"] == acres(hole_px)
    assert summary["added_back_acres"] == acres(_size(HOLE_S2))
    assert summary["added_back_acres_by_mode"] == {"scaled_young": 0.0,
                                                   "donor_as_is": acres(_size(HOLE_S2))}
    assert summary["strata_acres"]["S2"] == acres(_size(HOLE_S2))
    assert summary["strata_acres"]["S3"] == acres(_size(HOLE_S3) + _size(HOLE_S3_HIGH))
    assert summary["patches"] == 1 and summary["unique_donors"] == 1
    assert {m: v["status"] for m, v in summary["methods"].items()} == dict.fromkeys(
        ("bookends", "obata_disturbance", "hansen_loss"), "run")
    assert json.loads((out / "summary.json").read_text()) == summary

    patches = pd.read_csv(out / "establishment_patches.csv", dtype={"county_fips": str})
    assert patches["county_fips"].tolist() == [FIPS]
    assert patches["donor_tm_id"].tolist() == [7]
    assert patches["county_pixels"].tolist() == [_size(HOLE_S2)]
    assert patches["establishment_mode"].tolist() == ["donor_as_is"]
    assert list(pd.read_csv(out / ci.GATE_REJECTIONS_CSV).columns) == ci.REJECTION_COLUMNS


def test_a_patch_running_past_the_padding_grows_it_until_the_patch_fits(tmp_path):
    inputs = make_region(tmp_path, strip=True)
    summary = ci.improve_county(FIPS, inputs, tmp_path / "out", stratum_modes=MODES)
    # 64 px reaches the edge; 64 + 64 + 64 = 192 leaves the strip 92 px inside the grid.
    assert summary["pad_px"] == 192
    patches = pd.read_csv(ci.county_dir(tmp_path / "out", FIPS) / "establishment_patches.csv")
    strip = patches[patches["pixels"] == _size(STRIP)]
    assert strip["county_pixels"].tolist() == [2 * 30]   # only its pixels inside this county
    assert summary["patches"] == 2
    with rasterio.open(ci.county_dir(tmp_path / "out", FIPS) / "treemap2022_provenance.tif") as src:
        assert src.shape == (50, 50)                       # the padding is cropped whatever its width


def test_improve_county_reads_the_establishment_policy_when_given_no_modes(tmp_path):
    inputs = make_region(tmp_path)
    summary = ci.improve_county(FIPS, inputs, tmp_path / "out")
    # config/establishment.yaml: S2 standing forest is taken as is.
    assert summary["added_back_acres_by_mode"]["donor_as_is"] == acres(_size(HOLE_S2))


def _decide(inputs: Inputs, recipe: Recipe) -> ci.GridDecision:
    grid = Grid(Affine(30, 0, 3000, 0, -30, 6000), (50, 50))
    return ci.decide_on_grid(inputs, grid, TM_NODATA, recipe=recipe, stratum_modes=MODES,
                             scope=OwnershipRepairScope.ALL_FOREST, reach=ci.MAX_DISTANCE_PX)


def test_a_zoned_recipe_gates_each_s3_pixel_by_its_zones_model(tmp_path):
    inputs = make_region(tmp_path, zoned=True)
    v5 = _decide(inputs, Recipe.V5).result.provenance
    assert (v5[_county_px(*HOLE_S3)] == TP.ADDED_BACK_YOUNG).all()   # zone 1: its own lax model
    assert (v5[_county_px(*HOLE_S3_HIGH)] == TP.UNMAPPED_LAND).all()  # zone 2: the region's
    v4 = _decide(inputs, Recipe.V4).result.provenance                 # the region's scores: 0
    assert (v4[_county_px(*HOLE_S3)] == TP.UNMAPPED_LAND).all()
    assert (v4[_county_px(*HOLE_S2)] == TP.ADDED_BACK).all()


def test_decide_on_grid_reads_holes_land_and_the_gate_onto_the_grid(tmp_path):
    d = _decide(make_region(tmp_path), Recipe.V4)
    assert d.tm_ids.dtype == np.uint32
    assert (d.tm_ids[_county_px(*HOLE_S2)] == 0).all() and d.tm_ids[45, 5] == 7
    assert not d.land[_county_px(*WATER_PX)].any() and d.land[_county_px(*HOLE_S2)].all()
    assert (d.evt2022[_county_px(*WATER_PX)] == WATER).all()
    assert not d.eligible[_county_px(*WATER_PX)].any() and d.eligible[_county_px(*HOLE_S2)].all()
    assert (d.nwos == 3).all()
    assert list(d.legend2022["VALUE"]) == [PINE, GRASS, WATER, QUARRY, PASTURE]


# ── the methods on a grid ───────────────────────────────────────────────────────────────


def _masks_inputs(tmp_path, *, obata=None, hansen=None) -> tuple[Inputs, Grid]:
    t = Affine(30, 0, 0, 0, -30, 30)
    if obata is not None:
        _tif(tmp_path / "obata.tif", np.array([obata], dtype=np.uint16), transform=t)
    if hansen is not None:
        _tif(tmp_path / "hansen.tif", np.array(hansen, dtype=np.uint8)[:, None, :], transform=t)
    return Inputs(obata=None if obata is None else tmp_path / "obata.tif",
                  hansen=None if hansen is None else tmp_path / "hansen.tif"), Grid(t, (1, 4))


def _bookends_args():
    strata = np.array([[2, 0, 0, 0]], dtype=np.uint8)
    hole = np.array([[True, True, True, False]])
    scored = np.zeros((2, 1, 4), dtype=np.uint16)
    return strata, hole, scored, GatedScores(0.5, 0.5)


def test_without_detector_rasters_only_bookends_run_and_the_detectors_are_pending(tmp_path):
    inputs, grid = _masks_inputs(tmp_path)
    masks = ci._method_masks(inputs, grid, *_bookends_args(), DisturbanceWindow.Y2012_2022,
                             inputs.obata).masks
    assert masks[AddBackMethod.BOOKENDS].tolist() == [[True, False, False, False]]
    assert masks[AddBackMethod.OBATA_DISTURBANCE] is None
    assert masks[AddBackMethod.HANSEN_LOSS] is None


def test_detectors_propose_holes_inside_the_recipe_window(tmp_path):
    inputs, grid = _masks_inputs(tmp_path, obata=[2015, 2011, 2015, 2015],
                                 hansen=[[15, 15, 11, 15], [50, 50, 50, 50]])
    window = DisturbanceWindow.Y2012_2022
    masks = ci._method_masks(inputs, grid, *_bookends_args(), window, inputs.obata).masks
    # The last pixel is no hole; the second is cut before the window for Obata, the third for Hansen.
    assert masks[AddBackMethod.OBATA_DISTURBANCE].tolist() == [[True, False, True, False]]
    assert masks[AddBackMethod.HANSEN_LOSS].tolist() == [[True, True, False, False]]
    published = ci._method_masks(inputs, grid, *_bookends_args(), DisturbanceWindow.PUBLISHED,
                                 inputs.obata).masks
    assert published[AddBackMethod.OBATA_DISTURBANCE].tolist() == [[True, True, True, False]]
    assert published[AddBackMethod.HANSEN_LOSS].tolist() == [[True, True, True, False]]


# ── reading onto a grid ─────────────────────────────────────────────────────────────────


def test_read_on_grid_refuses_a_source_that_is_not_30_m(tmp_path):
    _tif(tmp_path / "s.tif", np.ones((2, 2), dtype=np.uint8), transform=Affine(10, 0, 0, 0, -10, 20))
    with pytest.raises(ValueError, match="not a 30 m raster"):
        ci.read_on_grid(tmp_path / "s.tif", Grid(Affine(30, 0, 0, 0, -30, 60), (2, 2)), fill=0)


def test_read_on_grid_off_the_source_is_all_fill(tmp_path):
    _tif(tmp_path / "s.tif", np.ones((2, 2), dtype=np.uint8), transform=Affine(30, 0, 0, 0, -30, 60))
    far = Grid(Affine(30, 0, 3000, 0, -30, 60), (2, 3))
    assert ci.read_on_grid(tmp_path / "s.tif", far, fill=9).tolist() == [[9, 9, 9]] * 2
    above = Grid(Affine(30, 0, 0, 0, -30, 6000), (2, 2))
    assert ci.read_on_grid(tmp_path / "s.tif", above, fill=9).tolist() == [[9, 9]] * 2


def test_read_on_grid_reads_a_band_list_as_a_stack_and_an_index_as_a_plane(tmp_path):
    values = np.array([[[1, 2], [3, 4]], [[5, 6], [7, 8]]], dtype=np.uint8)
    _tif(tmp_path / "s.tif", values, transform=Affine(30, 0, 0, 0, -30, 60))
    grid = Grid(Affine(30, 0, -30, 0, -30, 60), (2, 2))   # one column left of the source
    assert ci.read_on_grid(tmp_path / "s.tif", grid, fill=0, indexes=[2, 1]).tolist() == [
        [[0, 5], [0, 7]], [[0, 1], [0, 3]]]
    assert ci.read_on_grid(tmp_path / "s.tif", grid, fill=0, indexes=2).tolist() == [[0, 5], [0, 7]]


# ── resuming a run ──────────────────────────────────────────────────────────────────────


def test_a_run_with_no_log_has_done_nothing(tmp_path):
    assert ci.done_counties(tmp_path, Recipe.V4, Path("o.tif")) == set()


def test_done_counties_skips_blank_lines_and_records_without_a_recipe(tmp_path):
    out = tmp_path
    (out / ci.RUN_LOG).write_text(
        json.dumps({"fips": "12001", "status": "ok"}) + "\n\n   \n"
        + json.dumps({"fips": "12003", "status": "ok", "recipe": "v4", "obata": "o.tif"}) + "\n")
    for fips in ("12001", "12003"):
        ci.county_dir(out, fips).mkdir(parents=True)
        (ci.county_dir(out, fips) / "summary.json").write_text("{}")
    assert ci.done_counties(out, Recipe.V4, Path("o.tif")) == {"12003"}


class FakePool:
    """A ProcessPoolExecutor stand-in that runs each task as it is submitted."""
    opened: list = []

    def __init__(self, max_workers, max_tasks_per_child):
        self.max_workers, self.submitted = max_workers, []
        assert max_tasks_per_child == 1   # every county in a fresh process
        FakePool.opened.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def submit(self, fn, *args, **kwargs):
        self.submitted.append(args[0])
        future = Future()
        future.set_result(fn(*args, **kwargs))
        return future


@pytest.fixture
def pool(monkeypatch):
    FakePool.opened = []
    monkeypatch.setattr(ci, "ProcessPoolExecutor", FakePool)
    return FakePool


def test_run_counties_runs_the_big_ones_alone_then_the_rest_and_logs_each(tmp_path, monkeypatch,
                                                                         pool, capsys):
    calls = []

    def run(fips, recipe, inputs, out_root, **options):
        calls.append((fips, recipe, options))
        return {"fips": fips, "recipe": str(recipe), "status": "ok" if fips != "12005" else "error",
                "seconds": 1.0, "peak_rss_gb": 0.5}

    monkeypatch.setattr(ci, "run_county", run)
    sizes = {"12001": 30_000_000, "12003": 1_000, "12005": 2_000, "12007": 25_000_000}
    records = ci.run_counties(list(sizes), Recipe.V5, Inputs(), tmp_path, workers=3, sizes=sizes,
                              scope="all_forest")
    assert [(p.max_workers, p.submitted) for p in pool.opened] == [
        (1, ["12001", "12007"]), (3, ["12005", "12003"])]
    assert {c[1] for c in calls} == {Recipe.V5} and calls[0][2] == {"scope": "all_forest"}
    assert sorted((r["fips"], r["grid_px"]) for r in records) == sorted(sizes.items())
    logged = [json.loads(line) for line in (tmp_path / ci.RUN_LOG).read_text().splitlines()]
    assert logged == records   # each logged as it completes
    assert "12005 error" in capsys.readouterr().out


def test_run_counties_skips_done_counties_and_opens_no_pool_for_an_empty_batch(tmp_path,
                                                                               monkeypatch, pool):
    ci.log_run(tmp_path, {"fips": "12001", "status": "ok", "recipe": "v4", "obata": None})
    ci.county_dir(tmp_path, "12001").mkdir(parents=True)
    (ci.county_dir(tmp_path, "12001") / "summary.json").write_text("{}")
    monkeypatch.setattr(ci, "run_county", lambda fips, *a, **k: {
        "fips": fips, "status": "ok", "seconds": 0.0, "peak_rss_gb": 0.1})
    records = ci.run_counties(["12001", "12003"], Recipe.V4, Inputs(), tmp_path, workers=2,
                              sizes={"12001": 10, "12003": 20})
    assert [r["fips"] for r in records] == ["12003"]
    assert [(p.max_workers, p.submitted) for p in pool.opened] == [(2, ["12003"])]
    pool.opened.clear()
    assert ci.run_counties(["12001"], Recipe.V4, Inputs(), tmp_path, workers=2,
                           sizes={"12001": 10}) == []
    assert pool.opened == []


# ── the stitch ──────────────────────────────────────────────────────────────────────────


def _county_outputs(out_root: Path, fips: str, x0: float, prov: list, recipe: str = "v4"):
    d = ci.county_dir(out_root, fips)
    t = Affine(30, 0, x0, 0, -30, 60)
    prov = np.array(prov, dtype=np.uint8)
    _tif(d / "treemap2022_provenance.tif", prov, nodata=OUTSIDE, transform=t)
    _tif(d / "bookend_strata.tif", np.where(prov == OUTSIDE, OUTSIDE, 2).astype(np.uint8),
         nodata=OUTSIDE, transform=t)
    acres_ = float(np.isin(prov, (2, 4)).sum())
    summary = {k: acres_ for k in ci.SUM_KEYS}
    summary.update(county_fips=fips, county=fips, recipe=recipe, rule="r", disturbance_window="w",
                   added_back_credit_acres={"bookends": acres_},
                   added_back_acres_by_mode={"donor_as_is": acres_},
                   methods={"bookends": {"status": "run"}},
                   evt_gate={"policy": "g", "rejected_acres": 1.0}, patches=1)
    (d / "summary.json").write_text(json.dumps(summary))
    pd.DataFrame({"patch_id": [1], "county_fips": [fips], "donor_tm_id": ["7"],
                  "establishment_mode": ["donor_as_is"], "county_pixels": [1]}).to_csv(
        d / "establishment_patches.csv", index=False)
    pd.DataFrame({"evt_value": [7997], "rejected_pixels": [2], "rejected_acres": [0.4448],
                  "EVT_NAME": ["Pasture"]}).to_csv(d / ci.GATE_REJECTIONS_CSV, index=False)


def test_stitch_mosaics_the_counties_and_writes_their_tables_summary_and_manifest(tmp_path,
                                                                                  monkeypatch):
    out = tmp_path / "v4"
    # A patch crossing the county line: the right edge of 12001 and the left of 12003.
    _county_outputs(out, "12001", 0, [[1, 2], [1, 1]])
    _county_outputs(out, "12003", 60, [[2, 1], [OUTSIDE, 1]])
    seen = {}

    def establishment(patches, inputs, out_dir):
        seen["patches"] = patches
        return {"donors": 1}

    monkeypatch.setattr(ci, "stitch_establishment", establishment)
    total = ci.stitch(["12001", "12003"], out, Inputs(), name="aoi_2county")

    stitched = out / "aoi_2county"
    assert _read(stitched / "treemap2022_provenance.tif").tolist() == [[1, 2, 2, 1],
                                                                        [1, 1, OUTSIDE, 1]]
    assert total["patches"] == 1                          # once, not once per county
    assert total["stitch_overlap_pixels"] == {"bookend_strata.tif": 0,
                                              "treemap2022_provenance.tif": 0}
    assert total["added_back_acres"] == 2.0 and total["recipe"] == "v4"
    assert total["establishment"] == {"donors": 1}
    assert seen["patches"]["county_fips"].astype(str).tolist() == ["12001", "12003"]
    assert json.loads((stitched / "summary.json").read_text()) == total
    manifest = json.loads((stitched / "manifest.json").read_text())
    assert manifest["counties"] == ["12001 12001", "12003 12003"] and manifest["recipe"] == "v4"
    assert len(pd.read_csv(stitched / "county_summaries.csv")) == 2
    assert len(pd.read_csv(stitched / "establishment_patches.csv")) == 2
    assert pd.read_csv(stitched / ci.GATE_REJECTIONS_CSV)["rejected_pixels"].tolist() == [4]


# ── the command line ────────────────────────────────────────────────────────────────────


FL5 = ("12003", "12023", "12047", "12121", "12125")


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """``main`` with the stages replaced by recorders, the region's inputs present."""
    region = Region(tmp_path / "region")
    region.dir.mkdir()
    for p in (region.scored, region.model, region.ownership, region.hansen, region.obata,
              tmp_path / "obata.tif"):
        p.write_text("x")
    calls = []

    def recorder(name, result):
        def record(*args, **kwargs):
            calls.append((name, args, kwargs))
            return result(*args, **kwargs) if callable(result) else result
        return record

    ok = [{"fips": "12001", "status": "ok"}]
    monkeypatch.setattr(ci, "run_counties", recorder("counties", ok))
    monkeypatch.setattr(ci, "county_grid_pixels", recorder("sizes", {"12001": 1}))
    monkeypatch.setattr(ci, "state_counties", recorder("state", ["12001", "12003"]))
    monkeypatch.setattr(ci, "stitch", recorder("stitch", {
        "recipe": "v4", "added_back_acres": 1, "improved_forest_acres": 2,
        "published_forest_acres": 3, "patches": 4, "other": 5}))
    monkeypatch.setattr(ci, "check_stitched", recorder("check", {"ok": True}))
    monkeypatch.setattr(ci, "compare_runs", recorder("compare", {"v4": {}}))

    def run(*argv, area=("--counties", *FL5)):
        area = () if {"--state", "--counties"} & set(argv) else area
        argv = (*area, *argv)
        monkeypatch.setattr(sys, "argv", ["county_improvement", "--region-dir", str(region.dir),
                                          "--obata-tif", str(tmp_path / "obata.tif"),
                                          "--out-root", str(tmp_path / "out"), *argv])
        calls.clear()
        ci.main()
        return calls

    run.region, run.tmp, run.out = region, tmp_path, tmp_path / "out"
    return run


def test_main_runs_counties_stitch_check_and_compare_for_each_recipe(cli, capsys):
    calls = cli("--recipe", "v4", "v1", "--workers", "7")
    assert [c[0] for c in calls] == ["sizes", "counties", "stitch", "check",
                                     "sizes", "counties", "stitch", "check", "compare"]
    out = cli.tmp / "out"
    counties = [c for c in calls if c[0] == "counties"]
    assert [c[1][1] for c in counties] == [Recipe.V4, Recipe.V1]
    assert counties[0][1][0] == list(ci.AOI_COUNTIES)                     # the FL5 pilot
    assert counties[0][1][3] == out / "v4" and counties[1][1][3] == out / "v1"
    assert counties[0][2] == {"workers": 7, "sizes": {"12001": 1},
                              "scope": OwnershipRepairScope.ALL_FOREST}
    stitch = next(c for c in calls if c[0] == "stitch")
    assert stitch[1][1:] == (out / "v4", stitch[1][2], "aoi_5county")
    inputs = stitch[1][2]
    assert inputs.scored == cli.region.scored and inputs.obata == cli.tmp / "obata.tif"
    check = next(c for c in calls if c[0] == "check")
    assert check[1][0] == out / "v4" / "aoi_5county"
    compare = calls[-1]
    assert compare[1][0] == {Recipe.V4: out / "v4" / "aoi_5county",
                             Recipe.V1: out / "v1" / "aoi_5county"}
    assert compare[1][3] == out / "compare" / "aoi_5county"
    assert compare[2] == {"zones": None, "zone_labels": {}}
    printed = capsys.readouterr().out
    assert '"patches": 4' in printed and '"other"' not in printed and '"ok": true' in printed


@pytest.mark.parametrize("stage, expected", [
    ("counties", ["sizes", "counties"]), ("stitch", ["stitch"]), ("check", ["check"]),
    ("compare", ["compare"])])
def test_main_runs_only_the_stage_asked_for(cli, stage, expected):
    assert [c[0] for c in cli("--stage", stage)] == expected


def test_main_runs_a_states_counties_into_a_statewide_mosaic(cli):
    calls = cli("--state", "FL", "--stage", "stitch")
    assert calls[0][0] == "state" and calls[0][1][1] == "FL"
    assert calls[1][1][0] == ["12001", "12003"] and calls[1][1][3] == "fl_statewide"


def test_main_takes_a_county_list_and_a_stitch_name(cli):
    calls = cli("--counties", "12121", "12125", "--stitch-name", "pair", "--stage", "stitch")
    assert calls[0][1][0] == ["12121", "12125"] and calls[0][1][3] == "pair"


def test_main_has_no_default_area(cli):
    with pytest.raises(SystemExit, match="name the area to repair"):
        cli(area=())


def test_main_compares_by_zone_when_the_region_has_zones(cli):
    region = cli.region
    region.zones.write_text("x")
    pd.DataFrame({"zone_id": [1], "l4_code": ["75a"]}).to_csv(region.zone_table, index=False)
    compare = cli("--stage", "compare")[0]
    assert compare[2] == {"zones": region.zones, "zone_labels": {1: "75a"}}


def test_main_refuses_to_start_without_the_region_inputs(cli):
    cli.region.model.unlink()
    with pytest.raises(SystemExit, match="hole_model.json"):
        cli()


def test_main_needs_the_zone_inputs_only_for_a_zoned_recipe(cli):
    cli("--recipe", "v4", "--stage", "check")   # no zones: fine for v4
    with pytest.raises(SystemExit, match="zones.tif"):
        cli("--recipe", "v5")
    for p in (cli.region.zones, cli.region.zone_table, cli.region.zone_scored):
        p.write_text("x")
    assert [c[0] for c in cli("--recipe", "v5", "--stage", "check")] == ["check"]


def test_main_stops_before_the_stitch_when_a_county_fails(cli, monkeypatch):
    monkeypatch.setattr(ci, "run_counties", lambda *a, **k: [
        {"fips": "12001", "status": "ok"}, {"fips": "12003", "status": "error"}])
    stitched = []
    monkeypatch.setattr(ci, "stitch", lambda *a, **k: stitched.append(a))
    with pytest.raises(SystemExit, match=r"1 counties failed.*'12003'"):
        cli()
    assert stitched == []


# ── hardening: what the outputs carry, edge patches, the gate, ownership, the scores ────


def test_every_county_raster_has_its_type_and_the_summary_names_the_run(tmp_path):
    inputs = make_region(tmp_path)
    out = ci.county_dir(tmp_path / "out", FIPS)
    out.mkdir(parents=True)                       # a resumed county writes into its folder
    summary = ci.improve_county(FIPS, inputs, tmp_path / "out", stratum_modes=MODES)
    for path in out.glob("*.tif"):
        with rasterio.open(path) as src:
            assert src.dtypes[0] == ("uint32" if path.name.startswith("treemap2022_p")
                                     and "provenance" not in path.name
                                     or path.name == "treemap2022_improved.tif" else "uint8"), path.name
    assert (summary["county_fips"], summary["min_acres"]) == (FIPS, 5.0)
    assert summary["ownership"]["scope"] == "all_forest"
    assert summary["ownership"]["reach_px"] == ci.MAX_DISTANCE_PX
    patches = pd.read_csv(out / "establishment_patches.csv")
    assert list(patches.columns) == ["patch_id", "county_fips", *ci.PATCH_COLUMNS, "county_pixels"]


def test_a_plot_numbered_1_is_published_kept_and_lent_as_a_donor(tmp_path):
    inputs = make_region(tmp_path, plot=1)
    ci.improve_county(FIPS, inputs, tmp_path / "out", stratum_modes=MODES)
    out = ci.county_dir(tmp_path / "out", FIPS)
    published, improved = _read(out / "treemap2022_published.tif"), _read(out / "treemap2022_improved.tif")
    assert published[45, 5] == 1 and improved[45, 5] == 1
    assert (improved[_county_px(*HOLE_S2)] == 1).all()
    assert (improved[_county_px(*HOLE_S5)] == TM_NODATA).all()      # a hole left is nodata, not 0
    patches = pd.read_csv(out / "establishment_patches.csv")
    assert patches["donor_tm_id"].tolist() == [1]


def test_the_padding_grows_for_the_first_patch_too(tmp_path):
    inputs = make_region(tmp_path, strip=True, s2=False)   # the strip is patch 1
    assert ci.improve_county(FIPS, inputs, tmp_path / "out", stratum_modes=MODES)["pad_px"] == 192


# A patch with one pixel in the county (its top-left corner), and one wholly below it.
ONE_IN = [(slice(149, 150), slice(112, 113)), (slice(150, 160), slice(110, 120))]
BELOW = (slice(165, 175), slice(110, 120))


def test_patches_list_those_with_a_pixel_in_the_county_however_few(tmp_path):
    inputs = make_region(tmp_path, s2_holes=[*ONE_IN, BELOW])
    summary = ci.improve_county(FIPS, inputs, tmp_path / "out", stratum_modes=MODES)
    patches = pd.read_csv(ci.county_dir(tmp_path / "out", FIPS) / "establishment_patches.csv")
    assert sorted(patches["county_pixels"].tolist()) == [1, _size(HOLE_S2)]
    assert sorted(patches["pixels"].tolist()) == [_size(HOLE_S2), 101]   # the whole patch
    assert summary["patches"] == 2                                       # not the one below


PASTURE_HOLE = (slice(122, 127), slice(140, 148))   # pine at both bookends, pasture in 2022
VETOED_HOLE = (slice(135, 140), slice(141, 149))    # a quarry pixel touches its top edge
QUARRY_PX = (slice(134, 135), slice(144, 145))


def test_the_gate_rejects_pasture_and_the_quarry_veto_rejects_a_patch_whole(tmp_path):
    inputs = make_region(tmp_path, s2_holes=[PASTURE_HOLE, VETOED_HOLE],
                         evt22_at=[(PASTURE_HOLE, PASTURE), (QUARRY_PX, QUARRY)])
    summary = ci.improve_county(FIPS, inputs, tmp_path / "out", stratum_modes=MODES)
    out = ci.county_dir(tmp_path / "out", FIPS)
    prov = _read(out / "treemap2022_provenance.tif")
    assert (prov[_county_px(*PASTURE_HOLE)] == TP.UNMAPPED_LAND).all()
    assert (prov[_county_px(*VETOED_HOLE)] == TP.UNMAPPED_LAND).all()
    assert (prov[_county_px(*HOLE_S2)] == TP.ADDED_BACK).all()
    assert (_read(out / "evt2022_gate_rejected.tif")[_county_px(*PASTURE_HOLE)] == 1).all()
    assert (_read(out / "evt2022_patch_rejected.tif")[_county_px(*VETOED_HOLE)] == 1).all()
    rejections = pd.read_csv(out / ci.GATE_REJECTIONS_CSV)
    assert rejections[["evt_value", "rejected_pixels"]].values.tolist() == [[PASTURE, 40]]
    assert summary["evt_gate"]["rejected_acres"] == acres(40)
    assert summary["evt_gate"]["patch_rejected_acres"] == acres(_size(VETOED_HOLE))


NON_FOREST = (slice(100, 130), slice(100, 130))   # NWOS 1 around and over HOLE_S2


def test_only_added_back_pixels_are_re_owned_under_the_added_back_scope(tmp_path):
    inputs = make_region(tmp_path, nwos_at=[(NON_FOREST, 1), ((slice(100, 101), slice(130, 131)), 4)])
    summary = ci.improve_county(FIPS, inputs, tmp_path / "out", stratum_modes=MODES,
                                scope=OwnershipRepairScope.ADDED_BACK)
    owners = _read(ci.county_dir(tmp_path / "out", FIPS) / "nwos2022_improved.tif")
    assert owners[0, 0] == 1                                        # a published plot: kept
    assert set(np.unique(owners[_county_px(*HOLE_S2)])) <= {3, 4}   # added back: an owner
    assert summary["ownership"]["scope"] == "added_back"


def test_an_owner_beyond_the_reach_leaves_the_pixel_unresolved(tmp_path):
    inputs = make_region(tmp_path, nwos_at=[(NON_FOREST, 1)])
    near = ci.improve_county(FIPS, inputs, tmp_path / "a", stratum_modes=MODES)
    far = ci.improve_county(FIPS, inputs, tmp_path / "b", stratum_modes=MODES, reach=2)
    assert near["ownership"]["unresolved_acres"] == 0.0
    assert far["ownership"]["unresolved_acres"] > 0 and far["ownership"]["reach_px"] == 2


def test_the_region_model_reads_probability_from_band_1_and_similarity_from_band_2(tmp_path):
    # p = 0.2 fails a 0.5 decision threshold; cos = 0.9 passes the similarity one.
    inputs = make_region(tmp_path, region_scores=(2000, 19000), region_model=(0.5, 0.5))
    assert (_decide(inputs, Recipe.V4).result.provenance[_county_px(*HOLE_S3)]
            == TP.UNMAPPED_LAND).all()
    passing = make_region(tmp_path / "b", region_scores=(6000, 19000), region_model=(0.5, 0.5))
    assert (_decide(passing, Recipe.V4).result.provenance[_county_px(*HOLE_S3)]
            == TP.ADDED_BACK_YOUNG).all()


def test_a_zone_model_reads_probability_from_band_1_and_similarity_from_band_2(tmp_path):
    inputs = make_region(tmp_path, zoned=True, zone_scores=(500, 19000))   # p = 0.05 < 0.1
    assert (_decide(inputs, Recipe.V5).result.provenance[_county_px(*HOLE_S3)]
            == TP.UNMAPPED_LAND).all()


def test_a_pixel_past_the_zones_raster_is_in_no_zone_and_passes_nothing(tmp_path):
    inputs = make_region(tmp_path, zoned=True, zones_width=125)   # HOLE_S3 is past column 125
    assert (_decide(inputs, Recipe.V5).result.provenance[_county_px(*HOLE_S3)]
            == TP.UNMAPPED_LAND).all()


def test_read_on_grid_says_how_far_off_the_lattice_a_source_is(tmp_path):
    _tif(tmp_path / "s.tif", np.ones((2, 2), dtype=np.uint8), transform=Affine(30, 0, 0, 0, -30, 60))
    grid = Grid(Affine(30, 0, 30 * 11.5, 0, -30, 60 - 30 * 5.25), (2, 2))
    with pytest.raises(ValueError, match=r"off the grid by \(0\.500, 0\.250\) px"):
        ci.read_on_grid(tmp_path / "s.tif", grid, fill=0)


def test_run_counties_hands_each_county_the_inputs_and_out_root_and_prints_its_grid(
        tmp_path, monkeypatch, pool, capsys):
    inputs = Inputs(scored=tmp_path / "s.tif")
    seen = []
    monkeypatch.setattr(ci, "run_county", lambda fips, recipe, inp, out_root, **o: (
        seen.append((inp, out_root)) or {"fips": fips, "status": "ok", "seconds": 2.5,
                                          "peak_rss_gb": 1.25}))
    ci.run_counties(["12001"], Recipe.V4, inputs, tmp_path, workers=1, sizes={"12001": 3_500_000})
    assert seen == [(inputs, tmp_path)]
    assert "12001 ok        2.5 s   1.25 GB    3.5M px" in capsys.readouterr().out


def test_the_stitch_takes_the_first_countys_rasters_and_donors_as_text_and_reruns(tmp_path,
                                                                                  monkeypatch):
    out = tmp_path / "v4"
    _county_outputs(out, "12001", 0, [[1, 2], [1, 1]])
    _county_outputs(out, "12003", 60, [[2, 1], [OUTSIDE, 1]])
    _tif(ci.county_dir(out, "12003") / "extra.tif", np.ones((2, 2), dtype=np.uint8),
         transform=Affine(30, 0, 60, 0, -30, 60))     # only the second county has it
    inputs, seen = Inputs(scored=tmp_path / "s.tif"), []
    monkeypatch.setattr(ci, "stitch_establishment",
                        lambda patches, inp, out_dir: seen.append((patches, inp, out_dir)) or {})
    for _ in range(2):                                 # a second stitch overwrites the first
        total = ci.stitch(["12001", "12003"], out, inputs, name="aoi")
    assert set(total["stitch_overlap_pixels"]) == {"bookend_strata.tif", "treemap2022_provenance.tif"}
    patches, inp, out_dir = seen[-1]
    assert inp is inputs and out_dir == out / "aoi"
    assert patches["donor_tm_id"].tolist() == ["7", "7"] and patches.index.tolist() == [0, 1]
    assert str(patches["donor_tm_id"].dtype) == "string"
    assert str(patches["establishment_mode"].dtype) == "string"
    for table in ("county_summaries.csv", "establishment_patches.csv", ci.GATE_REJECTIONS_CSV):
        assert not any(c.startswith("Unnamed") for c in pd.read_csv(out / "aoi" / table).columns)


def test_main_hands_every_stage_the_region_and_shared_inputs(cli, capsys, monkeypatch):
    monkeypatch.setattr(ci, "compare_runs", lambda *a, **k: (
        cli_calls.append(("compare", a, k)) or {"v4": {"before_acres": 9.5}}))
    cli_calls = []
    data = cli.tmp / "data"
    (cli.tmp / "h.tif").write_text("x")       # an override must exist like the region's own
    calls = cli("--state", "FL", "--data-root", str(data), "--hansen-tif", str(cli.tmp / "h.tif"))
    state, sizes, counties, stitch, check = calls
    inputs = stitch[1][2]
    assert inputs.treemap == Inputs.at(data).treemap and inputs.counties == Inputs.at(data).counties
    assert inputs.hansen == cli.tmp / "h.tif" and inputs.zones == cli.region.zones
    assert state[1] == (inputs.counties, "FL")
    assert sizes[1] == (inputs.counties, ["12001", "12003"])
    assert counties[1][2] is inputs and check[1] == (cli.out / "v4" / "fl_statewide", inputs)
    (compare,) = cli_calls
    assert compare[1][1:3] == (inputs.counties, ["12001", "12003"])
    assert '"before_acres": 9.5' in capsys.readouterr().out


def test_main_reads_the_shared_sources_from_the_drive_by_default(cli):
    stitch = cli("--stage", "stitch")[0]
    assert stitch[1][2].treemap == Inputs().treemap and stitch[1][2].hansen == cli.region.hansen
