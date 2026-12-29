"""Preparing a region folder: the Hansen download, the refit chain, the zone models and the CLI.

The rasters each stage writes are tested in test_region_inputs.py; here the network, the
subprocesses and the heavy writers are replaced by recorders, so what runs, in what order,
and what a resumed stage skips are pinned down.
"""

import io
import json
import sys
import urllib.error
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import rasterio
from rasterio.transform import Affine

from pipeline.s1_initial_state import region_inputs as ri
from pipeline.s1_initial_state.county_improvement import Grid, Inputs, Region

LATTICE = Affine(30, 0, -2361585.0, 0, -30, 3177435.0)


def _tif(path: Path, values: np.ndarray, transform: Affine, nodata=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    bands = values if values.ndim == 3 else values[None]
    with rasterio.open(path, "w", driver="GTiff", height=bands.shape[1], width=bands.shape[2],
                       count=bands.shape[0], dtype=bands.dtype, crs="EPSG:5070",
                       transform=transform, nodata=nodata) as dst:
        dst.write(bands)


# ── the Hansen tiles ────────────────────────────────────────────────────────────────────


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://gfc", code, "status", {}, io.BytesIO())


@pytest.fixture
def downloads(monkeypatch):
    """``urlretrieve`` replaced: a tile name mapped to an HTTP status fails with it."""
    fetched, failing = [], {}

    def urlretrieve(url, dest):
        fetched.append(url)
        for tile, code in failing.items():
            if tile in url:
                raise _http_error(code)
        Path(dest).write_bytes(b"tif")

    monkeypatch.setattr(ri.urllib.request, "urlretrieve", urlretrieve)
    return fetched, failing


def test_fetch_hansen_downloads_each_layers_missing_tiles_and_keeps_the_ones_there(tmp_path,
                                                                                    downloads):
    fetched, _ = downloads
    tiles_dir = tmp_path / "gfc"
    tiles_dir.mkdir()
    kept = tiles_dir / f"Hansen_{ri.GFC_RELEASE}_lossyear_30N_090W.tif"
    kept.write_bytes(b"old")
    out = ri.fetch_hansen(tiles_dir, ["30N_090W", "30N_080W"])
    assert list(out) == ["lossyear", "treecover2000"]
    assert [p.name for p in out["lossyear"]] == [
        f"Hansen_{ri.GFC_RELEASE}_lossyear_30N_090W.tif",
        f"Hansen_{ri.GFC_RELEASE}_lossyear_30N_080W.tif"]
    assert fetched == [ri.hansen_url("lossyear", "30N_080W"),
                       ri.hansen_url("treecover2000", "30N_090W"),
                       ri.hansen_url("treecover2000", "30N_080W")]
    assert kept.read_bytes() == b"old"
    assert all(p.exists() for paths in out.values() for p in paths)
    assert not list(tiles_dir.glob("*.part"))          # each download renamed into place


def test_fetch_hansen_creates_the_tiles_folder(tmp_path, downloads):
    out = ri.fetch_hansen(tmp_path / "a" / "gfc", ["30N_090W"])
    assert out["treecover2000"][0].parent == tmp_path / "a" / "gfc"


def test_a_tile_gfc_does_not_publish_is_skipped(tmp_path, downloads, capsys):
    _, failing = downloads
    failing["20N_070W"] = 404
    out = ri.fetch_hansen(tmp_path, ["20N_070W", "30N_080W"])
    assert [p.name.rsplit("_", 2)[-2] for p in out["lossyear"]] == ["30N"]
    assert not (tmp_path / f"Hansen_{ri.GFC_RELEASE}_lossyear_20N_070W.tif").exists()
    assert "no GFC tile lossyear 20N_070W: skipped" in capsys.readouterr().out


@pytest.mark.parametrize("code", [403, 500])
def test_any_other_download_failure_is_raised(tmp_path, downloads, code):
    downloads[1]["30N_080W"] = code
    with pytest.raises(urllib.error.HTTPError) as err:
        ri.fetch_hansen(tmp_path, ["30N_080W"])
    assert err.value.code == code
    assert not list(tmp_path.glob("*.tif"))


# ── the refit chain ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def ran(monkeypatch):
    commands = []
    monkeypatch.setattr(ri.subprocess, "run", lambda cmd, check: commands.append((cmd, check)))
    return commands


def test_run_chain_runs_each_step_whose_output_is_missing_in_order(tmp_path, ran, capsys):
    region = Region(tmp_path)
    region.embeddings.write_text("x")
    commands = [["sample"], ["embed"], ["fit"], ["score"]]
    ri.run_chain(region, commands)
    assert ran == [(["sample"], True), (["fit"], True), (["score"], True)]
    assert capsys.readouterr().out.splitlines() == ["sample", "fit", "score"]


def test_run_chain_runs_nothing_once_every_output_is_there(tmp_path, ran):
    region = Region(tmp_path)
    for p in (region.sample_points, region.embeddings, region.model, region.scored):
        p.write_text("x")
    ri.run_chain(region, [["a"], ["b"], ["c"], ["d"]])
    assert ran == []


def test_run_chain_refuses_a_chain_that_is_not_one_command_per_output(tmp_path, ran):
    with pytest.raises(ValueError):
        ri.run_chain(Region(tmp_path), [["a"], ["b"]])


# ── the zone models ─────────────────────────────────────────────────────────────────────


def _zone_table(region: Region):
    pd.DataFrame({"zone_id": [1, 2, 3, 4], "l4_code": ["75a", "75b", "75c", "65p"],
                  "l3_code": ["75", "75", "75", "65"],
                  "model": ["75a", "l3_75", "l3_75", "region"]}).to_csv(region.zone_table,
                                                                         index=False)


@pytest.fixture
def zone_fit(tmp_path, monkeypatch):
    region = Region(tmp_path)
    _zone_table(region)
    calls = []

    def write_model_strata(reg, ids, out):
        assert reg == region                       # always the region's own strata and zones
        calls.append(("strata", ids, out))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("x")

    monkeypatch.setattr(ri, "write_model_strata", write_model_strata)
    monkeypatch.setattr(ri, "run_chain", lambda model, commands: calls.append(
        ("chain", model, commands)))
    monkeypatch.setattr(ri, "merge_zone_scores", lambda reg, table: calls.append(
        ("merge", reg, table)))
    return region, calls


def test_each_zone_model_fits_on_its_zones_scores_its_own_then_the_scores_merge(zone_fit):
    region, calls = zone_fit
    ri.fit_zone_models(region, Path("/data/landfire"))
    own, parent = region.model_dir("75a"), region.model_dir("l3_75")
    assert [c[:3] for c in calls[:2]] == [("strata", [1], own / "treemap_strata.tif"),
                                         ("chain", Region(own), calls[1][2])]
    assert calls[1][2] == ri.model_commands(Region(own), Path("/data/landfire"),
                                            own / "treemap_strata.tif")
    # The parent fits on all three of its zones and scores only the two folded into it.
    assert calls[2] == ("strata", [1, 2, 3], parent / "treemap_strata.tif")
    assert calls[3] == ("strata", [2, 3], parent / "score_strata.tif")
    assert calls[4][:2] == ("chain", Region(parent))
    assert calls[4][2] == ri.model_commands(Region(parent), Path("/data/landfire"),
                                            parent / "score_strata.tif")
    assert calls[5][0] == "merge" and calls[5][1] == region
    assert calls[5][2]["l4_code"].tolist() == ["75a", "75b", "75c", "65p"]
    assert len(calls) == 6                                  # the region's model is not refitted


def test_a_resumed_zone_fit_keeps_the_strata_it_wrote(zone_fit):
    region, calls = zone_fit
    for path in (region.model_dir("75a") / "treemap_strata.tif",
                 region.model_dir("l3_75") / "treemap_strata.tif",
                 region.model_dir("l3_75") / "score_strata.tif"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    ri.fit_zone_models(region, Path("/data/landfire"))
    assert [c[0] for c in calls] == ["chain", "chain", "merge"]


def test_zone_codes_read_as_text_so_a_numeric_code_keeps_its_zeros(zone_fit):
    region, calls = zone_fit
    pd.DataFrame({"zone_id": [1], "l4_code": ["08a"], "l3_code": ["08"],
                  "model": ["l3_08"]}).to_csv(region.zone_table, index=False)
    ri.fit_zone_models(region, Path("/lf"))
    assert calls[0] == ("strata", [1], region.model_dir("l3_08") / "treemap_strata.tif")
    assert calls[-1][2]["l3_code"].tolist() == ["08"]


def test_a_band_without_a_models_zones_reads_nothing_from_it(tmp_path):
    t = Affine(30, 0, LATTICE.c + 300, 0, -30, LATTICE.f - 300)
    region = Region(tmp_path)
    _tif(region.zones, np.array([[1, 4], [4, 4]], dtype=np.uint16), t, nodata=0)
    _tif(region.scored, np.full((2, 2, 2), 9, dtype=np.uint16), t)
    _tif(region.model_dir("75a") / ri.SCORED_TIF, np.full((2, 2, 2), 1, dtype=np.uint16), t)
    table = pd.DataFrame({"zone_id": [1, 4], "l3_code": ["75", "65"], "model": ["75a", "region"]})
    ri.merge_zone_scores(region, table, band_rows=1)
    with rasterio.open(region.zone_scored) as src:
        assert src.read().tolist() == [[[1, 9], [9, 9]], [[1, 9], [9, 9]]]


# ── the grid stage ──────────────────────────────────────────────────────────────────────


@pytest.fixture
def grid_stage(tmp_path, monkeypatch):
    # The FL5 AOI's top-left corner (about 30.3 N, 83.3 W), on TreeMap's lattice: 10 x 20 px.
    grid = Grid(Affine(30, 0, 1210125.0, 0, -30, 937605.0), (10, 20))
    calls = []
    monkeypatch.setattr(ri, "state_grid", lambda counties, state, treemap: (
        calls.append(("grid", counties, state, treemap)) or grid))
    monkeypatch.setattr(ri, "state_geometries", lambda counties, state: ["geoms", counties, state])
    real_tiles = ri.hansen_tiles
    monkeypatch.setattr(ri, "hansen_tiles", lambda lonlat: (
        calls.append(("lonlat", lonlat)) or real_tiles(lonlat)))

    def write_strata(out, g, inputs, inside):
        calls.append(("strata", out, g, inside, inputs))
        out.write_text("x")
        return {"S1_acres": 1.0}

    monkeypatch.setattr(ri, "write_strata", write_strata)
    monkeypatch.setattr(ri, "fetch_hansen", lambda tiles_dir, tiles: (
        calls.append(("fetch", tiles_dir, tiles)) or {"lossyear": []}))
    monkeypatch.setattr(ri, "warp_hansen", lambda tiles, dst, g: calls.append(("warp", tiles, dst, g)))
    monkeypatch.setattr(ri.subprocess, "run", lambda cmd, check: calls.append(("run", cmd, check)))
    region = Region(tmp_path / "fl")
    region.dir.mkdir()
    return region, grid, calls


def test_prepare_grid_writes_strata_hansen_and_ownership_on_the_state_grid(tmp_path, grid_stage):
    region, grid, calls = grid_stage
    inputs = Inputs.at(tmp_path / "data")
    record = ri.prepare_grid("FL", region, inputs, tmp_path / "gfc", tmp_path / "own.tif")
    assert calls[0] == ("grid", inputs.counties, "FL", inputs.treemap)
    assert calls[1] == ("strata", region.strata, grid, ["geoms", inputs.counties, "FL"], inputs)
    from rasterio.warp import transform_bounds

    west, north = grid.transform.c, grid.transform.f   # the grid's own box, 20 px by 10 px
    assert calls[2] == ("lonlat", transform_bounds("EPSG:5070", "EPSG:4326", west, north - 300,
                                                   west + 600, north))
    assert calls[3] == ("fetch", tmp_path / "gfc", ["40N_090W"])   # GFC names a tile by its top-left
    assert calls[4] == ("warp", {"lossyear": []}, region.hansen, grid)
    assert calls[5] == ("run", [sys.executable, "-m", "pipeline.s1_initial_state.prepare_ownership_fl",
                                "--ownership-tif", str(tmp_path / "own.tif"),
                                "--ownership-vat", f"{tmp_path / 'own.tif'}.vat.dbf",
                                "--grid-tif", str(region.strata), "--out", str(region.ownership)],
                        True)
    assert record == {"state": "FL", "grid": {"transform": list(grid.transform)[:6],
                                              "shape": [10, 20]},
                      "strata_acres": {"S1_acres": 1.0}, "hansen_tiles": ["40N_090W"]}
    assert json.loads((region.dir / "region.json").read_text()) == record


def test_a_resumed_grid_stage_keeps_every_raster_already_there(tmp_path, grid_stage):
    region, _, calls = grid_stage
    for p in (region.strata, region.hansen, region.ownership):
        p.write_text("x")
    record = ri.prepare_grid("FL", region, Inputs.at(tmp_path), tmp_path / "gfc", tmp_path / "o.tif")
    assert [c[0] for c in calls] == ["grid"]
    assert set(record) == {"state", "grid"}


# ── the command line ────────────────────────────────────────────────────────────────────


@pytest.fixture
def cli(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(ri, "prepare_grid", lambda *a: calls.append(("grid", *a)) or {"ok": 1})
    monkeypatch.setattr(ri, "prepare_zones", lambda *a: calls.append(("zones", *a)) or pd.DataFrame(
        {"zone_id": [1], "l4_code": ["75a"], "l4_name": ["n"], "l3_name": ["m"]}))
    monkeypatch.setattr(ri, "fit_zone_models", lambda *a: calls.append(("fit_zones", *a)))
    monkeypatch.setattr(ri, "run_chain", lambda *a: calls.append(("chain", *a)))
    region = Region(tmp_path / "fl")

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["region_inputs", *argv, "--region-dir", str(region.dir),
                                          "--data-root", str(tmp_path / "data")])
        calls.clear()
        ri.main()
        return calls

    run.region, run.tmp = region, tmp_path
    return run


def test_the_grid_stage_needs_a_state_and_creates_the_region_folder(cli, capsys):
    with pytest.raises(SystemExit):
        cli("grid")
    assert "grid needs --state" in capsys.readouterr().err
    assert cli.region.dir.is_dir()
    (call,) = cli("grid", "--state", "FL")
    data = cli.tmp / "data"
    assert call[:3] == ("grid", "FL", cli.region)
    assert call[3].treemap == Inputs.at(data).treemap
    assert call[4:] == (cli.region.dir / "gfc", data / ri.OWNERSHIP_CONUS)
    assert json.loads(capsys.readouterr().out) == {"ok": 1}


def test_the_grid_stage_takes_a_shared_tiles_folder(cli):
    (call,) = cli("grid", "--state", "FL", "--hansen-tiles-dir", str(cli.tmp / "tiles"))
    assert call[4] == cli.tmp / "tiles"


@pytest.mark.parametrize("stage", ["zones", "model"])
def test_the_later_stages_need_the_strata_first(cli, capsys, stage):
    with pytest.raises(SystemExit):
        cli(stage, "--state", "FL")
    assert "run grid first" in capsys.readouterr().err


def test_the_zones_stage_needs_a_state_and_prints_the_table(cli, capsys):
    cli.region.dir.mkdir()
    cli.region.strata.write_text("x")
    with pytest.raises(SystemExit):
        cli("zones")
    assert "zones needs --state" in capsys.readouterr().err
    (call,) = cli("zones", "--state", "FL", "--per-role", "50")
    assert call[1:3] == ("FL", cli.region)
    assert call[4:] == (cli.tmp / "data" / ri.ECOREGIONS_L4, 50)
    printed = capsys.readouterr().out
    assert "75a" in printed and "l4_name" not in printed


def test_the_model_stage_refits_the_region_or_every_zone(cli, capsys):
    cli.region.dir.mkdir()
    cli.region.strata.write_text("x")
    (call,) = cli("model")
    assert call == ("chain", cli.region,
                    ri.model_commands(cli.region, cli.tmp / "data" / "landfire"))
    with pytest.raises(SystemExit):
        cli("model", "--hole-model", "zones")
    assert "run zones first" in capsys.readouterr().err
    cli.region.zone_table.write_text("x")
    assert cli("model", "--hole-model", "zones") == [
        ("fit_zones", cli.region, cli.tmp / "data" / "landfire")]


def test_a_numeric_looking_zone_code_names_its_model_folder_as_written(zone_fit):
    region, calls = zone_fit
    pd.DataFrame({"zone_id": [1], "l4_code": ["075"], "l3_code": ["07"],
                  "model": ["075"]}).to_csv(region.zone_table, index=False)
    ri.fit_zone_models(region, Path("/lf"))
    assert calls[0] == ("strata", [1], region.model_dir("075") / "treemap_strata.tif")
    assert calls[-1][2]["l4_code"].tolist() == ["075"]


# ── the strata and merged scores, band by band ─────────────────────────────────────────

LEGEND = pd.DataFrame({"VALUE": [100, 7193, 9823, 7292],
                       "EVT_NAME": ["Pine Forest", "Recently Logged Tree",
                                    "Southeastern Ruderal Grassland", "Open Water"],
                       "EVT_LF": ["Tree", "Tree", "Herbaceous", "NA"]})


def _landfire(root: Path, year: int, values, transform: Affine):
    base = root / f"LF{year}_EVT_CONUS" / f"LF{year}_EVT_CONUS"
    _tif(base / "Tif" / f"LF{year}_EVT_CONUS.tif", np.asarray(values, dtype=np.int16), transform,
         nodata=-9999)
    (base / "CSV_Data").mkdir()
    LEGEND.to_csv(base / "CSV_Data" / f"LF{year}_EVT.csv", index=False)


def test_write_strata_band_by_band_counts_every_band_once_inside_the_state(tmp_path):
    from shapely.geometry import Polygon

    t = Affine(30, 0, LATTICE.c + 300, 0, -30, LATTICE.f - 300)
    H, P = 99, 5                                    # TreeMap nodata (not 0) and a mapped plot
    _tif(tmp_path / "tm.tif", np.array([[H, H, H, P], [H, H, P, H], [H, H, P, P]], dtype=np.uint32),
         t, nodata=H)
    _landfire(tmp_path / "landfire", 2016, [[7193, 100, 100, 100], [100, 100, 100, 7193],
                                            [100, 100, 100, 100]], t)
    _landfire(tmp_path / "landfire", 2022, [[9823, 9823, 7292, 9823]] + [[9823] * 4] * 2, t)
    _landfire(tmp_path / "landfire", 2024, [[100] * 4] * 3, t)
    inputs = Inputs(treemap=tmp_path / "tm.tif", landfire=tmp_path / "landfire")
    x, y = t.c, t.f                                  # the state: all but the bottom-left pixel
    state = Polygon([(x, y), (x + 120, y), (x + 120, y - 90), (x + 30, y - 90), (x + 30, y - 60),
                     (x, y - 60)])
    out = tmp_path / "strata.tif"
    acres = ri.write_strata(out, Grid(t, (3, 4)), inputs, iter([state]), band_rows=2)
    with rasterio.open(out) as src:
        assert src.read(1).tolist() == [[1, 2, 0, 0], [2, 2, 0, 1], [0, 2, 0, 0]]
        assert src.crs.to_epsg() == 5070 and src.transform == t and src.nodata == 0
        assert src.dtypes[0] == "uint8" and src.compression.value == "DEFLATE"
        assert src.profile["tiled"] and src.block_shapes == [(512, 512)]
    from pipeline.s1_initial_state.bookends import ACRES_PER_PIXEL

    assert acres == {"S1_acres": round(2 * ACRES_PER_PIXEL, 1), "S2_acres": round(4 * ACRES_PER_PIXEL, 1),
                     "S3_acres": 0.0, "S4_acres": 0.0, "S5_acres": 0.0}


def test_merged_scores_keep_each_models_bands_in_order_and_0_past_its_raster(tmp_path):
    t = Affine(30, 0, LATTICE.c + 300, 0, -30, LATTICE.f - 300)
    region = Region(tmp_path)
    _tif(region.zones, np.array([[1, 4], [1, 4], [1, 4]], dtype=np.uint16), t, nodata=0)
    _tif(region.scored, np.stack([np.full((3, 2), 9), np.full((3, 2), 8)]).astype(np.uint16), t)
    _tif(region.model_dir("75a") / ri.SCORED_TIF,      # two rows only: row 3 is past its edge
         np.stack([np.full((2, 2), 1), np.full((2, 2), 2)]).astype(np.uint16), t)
    table = pd.DataFrame({"zone_id": [1, 4], "l3_code": ["75", "65"], "model": ["75a", "region"]})
    ri.merge_zone_scores(region, table, band_rows=2)
    with rasterio.open(region.zone_scored) as src:
        assert src.read().tolist() == [[[1, 9], [1, 9], [0, 9]], [[2, 8], [2, 8], [0, 8]]]
        assert src.crs.to_epsg() == 5070 and src.transform == t and src.dtypes[0] == "uint16"


# ── the command line's defaults and refusals ────────────────────────────────────────────


def test_the_zones_stage_reads_the_data_root_and_defaults_to_1500_points_per_role(cli):
    cli.region.dir.mkdir()
    cli.region.strata.write_text("x")
    (call,) = cli("zones", "--state", "FL")
    assert call[3].counties == Inputs.at(cli.tmp / "data").counties
    assert call[5] == ri.PER_ROLE == 1500


def test_the_shared_sources_default_to_the_data_drive(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(ri, "prepare_grid", lambda *a: calls.append(a) or {})
    monkeypatch.setattr(sys, "argv", ["region_inputs", "grid", "--state", "FL",
                                      "--region-dir", str(tmp_path)])
    ri.main()
    assert calls[0][2].treemap == Inputs().treemap and calls[0][4] == ri.DATA_ROOT / ri.OWNERSHIP_CONUS


@pytest.mark.parametrize("argv", [["fit", "--region-dir", "r"], ["grid", "--state", "FL"],
                                  ["grid", "--state", "FL", "--region", "r"]])
def test_an_unknown_stage_a_missing_folder_or_an_abbreviated_flag_is_refused(monkeypatch, argv):
    monkeypatch.setattr(sys, "argv", ["region_inputs", *argv])
    monkeypatch.setattr(ri, "prepare_grid", lambda *a: pytest.fail("ran"))
    with pytest.raises(SystemExit) as exit_:
        ri.main()
    assert exit_.value.code == 2
