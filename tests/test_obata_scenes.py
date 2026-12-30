"""Statewide Obata: one geepipe run per Landsat WRS-2 scene, mosaicked nearest-centre.

geepipe calibrates each scene on its own forest samples and reference image. Where scenes
overlap, a pixel takes the covering scene whose centre is nearest: one calibration per
pixel, never a union of two (same-path overlaps in Florida agree on only 12-18% of the
pixels either scene flags, so a union would inflate the overlaps).
"""

import json
from pathlib import Path

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import box

from pipeline.s1_initial_state import obata_scenes as obs
from pipeline.s1_initial_state.county_improvement import Grid

NODATA = obs.NODATA


def _fp(path, row, x0, y0, x1, y1):
    return obs.SceneFootprint(obs.Scene(path, row), box(x0, y0, x1, y1))


def test_each_pixel_takes_the_nearest_centre_among_covering_scenes():
    # Two 6-px scenes overlapping on columns 3-5 of a 10 x 1 strip; centres at x=3 and x=6.
    got = obs.scene_assignment(from_origin(0, 1, 1, 1), (1, 10),
                               [_fp(1, 1, 0, 0, 6, 1), _fp(2, 1, 3, 0, 9, 1)])
    assert got.tolist() == [[0, 0, 0, 0, 0, 1, 1, 1, 1, obs.NO_SCENE]]


def test_a_pixel_outside_its_nearest_scene_falls_back_to_the_next_covering_scene():
    got = obs.scene_assignment(from_origin(0, 1, 1, 1), (1, 10),
                               [_fp(1, 1, 4, 0, 5, 1), _fp(2, 1, 0, 0, 10, 1)])
    assert got.tolist() == [[1, 1, 1, 1, 0, 1, 1, 1, 1, 1]]


def test_assignment_is_the_same_whatever_the_block_size():
    t = from_origin(0, 40, 1, 1)
    scenes = [_fp(1, 1, 0, 0, 25, 40), _fp(2, 1, 15, 10, 40, 40), _fp(3, 1, 5, 0, 30, 20)]
    np.testing.assert_array_equal(obs.scene_assignment(t, (40, 40), scenes, block_rows=40),
                                  obs.scene_assignment(t, (40, 40), scenes, block_rows=7))


def test_the_plan_keeps_only_scenes_that_are_nearest_for_some_land():
    # Land is x 0-10; scene 3 covers it too but every land pixel has a nearer centre.
    land = [box(0, 0, 10, 1)]
    scenes = [_fp(1, 1, 0, 0, 6, 1), _fp(2, 1, 4, 0, 10, 1), _fp(3, 1, -20, 0, 8, 1)]
    plan = obs.plan(Grid(from_origin(0, 1, 1, 1), (1, 10)), land, scenes)
    assert [s.scene for s in plan.scenes] == [obs.Scene(1, 1), obs.Scene(2, 1)]
    assert plan.assignment.tolist() == [[0, 0, 0, 0, 0, 1, 1, 1, 1, 1]]
    assert plan.uncovered_land_px == 0


def test_the_plan_counts_land_no_scene_covers():
    plan = obs.plan(Grid(from_origin(0, 1, 1, 1), (1, 10)), [box(0, 0, 10, 1)],
                    [_fp(1, 1, 0, 0, 6, 1)])
    assert plan.uncovered_land_px == 4


def _lastdist(path: Path, west: float, north: float, values) -> Path:
    values = np.asarray(values, dtype="float32")
    with rasterio.open(path, "w", driver="GTiff", width=values.shape[1], height=values.shape[0],
                       count=1, dtype="float32", crs="EPSG:5070", nodata=NODATA,
                       transform=from_origin(west, north, 30, 30)) as dst:
        dst.write(values, 1)
    return path


def test_mosaic_takes_each_pixel_from_its_assigned_scene_only(tmp_path):
    a = _lastdist(tmp_path / "a.tif", 0, 60, np.full((2, 4), 2014))
    b = _lastdist(tmp_path / "b.tif", 30, 60, np.full((2, 4), 2019))   # one px east of a
    grid = Grid(from_origin(0, 60, 30, 30), (2, 5))
    assignment = np.array([[0, 0, 1, 1, 1], [0, 1, 1, obs.NO_SCENE, 1]], dtype=np.uint8)
    got = obs.mosaic_block(grid, assignment, [a, b])
    assert got.tolist() == [[2014, 2014, 2019, 2019, 2019], [2014, 2019, 2019, NODATA, 2019]]


def test_an_overlap_never_unions_two_scenes_detections(tmp_path):
    # Scene a saw no disturbance at pixel 0; b did. The pixel is a's, so it stays undisturbed.
    a = _lastdist(tmp_path / "a.tif", 0, 30, [[NODATA, 2016]])
    b = _lastdist(tmp_path / "b.tif", 0, 30, [[2018, 2018]])
    got = obs.mosaic_block(Grid(from_origin(0, 30, 30, 30), (1, 2)),
                           np.array([[0, 1]], dtype=np.uint8), [a, b])
    assert got.tolist() == [[NODATA, 2018]]


def test_run_names_follow_geepipe_overlay_runs():
    assert obs.run_name(obs.Scene(17, 39)) == "disturbance-2010-2023-p17-r39-MovAvgRange3-mif4-tol3"
    runs = Path("/g/data/runs")
    assert obs.lastdist_path(runs, obs.Scene(15, 42)) == runs / (
        "disturbance-2010-2023-p15-r42-MovAvgRange3-mif4-tol3/"
        "lastDist-2010-2023-p15-r42-MovAvgRange3-mif4-tol3.tif")


def test_missing_scenes_are_named_with_the_geepipe_command_that_makes_them(tmp_path):
    with pytest.raises(FileNotFoundError) as err:
        obs.require_runs(tmp_path, [obs.Scene(15, 42), obs.Scene(20, 39)])
    message = str(err.value)
    assert "p15r42" in message and "p20r39" in message
    assert "geepipe disturbance --path 15 --row 42 --snap-treemap" in message


def test_calibration_records_each_scenes_reference_images(tmp_path):
    run = tmp_path / obs.run_name(obs.Scene(15, 42))
    run.mkdir()
    (run / "manifest.json").write_text(json.dumps({
        "scene_count": 539, "repo_commit": "abc",
        "forest_stats": {"L7": {"reference_image": "LE07_015042_20120426",
                                "reference_window": "2012-04-01..2012-08-31",
                                "B3_mean": 1.0, "B3_count": 754, "B5_count": 754}}}))
    got = obs.calibration(tmp_path, obs.Scene(15, 42))
    assert got == {"scene_count": 539, "repo_commit": "abc",
                   "reference": {"L7": {"image": "LE07_015042_20120426",
                                        "window": "2012-04-01..2012-08-31", "samples": 754}}}


def test_write_obata_puts_the_mosaic_and_its_scene_map_in_the_region(tmp_path):
    from pipeline.s1_initial_state.county_improvement import Region
    from pipeline.s1_initial_state.region_inputs import write_obata

    runs = tmp_path / "runs"
    a, b = obs.Scene(1, 1), obs.Scene(2, 1)
    for scene, west, year in ((a, 0, 2014), (b, 90, 2019)):
        path = obs.lastdist_path(runs, scene)
        path.parent.mkdir(parents=True)
        _lastdist(path, west, 30, np.full((1, 4), year))
        (path.parent / "manifest.json").write_text(json.dumps({"scene_count": 1, "forest_stats": {}}))
    # a covers pixels 0-3 (centre 60 m), b pixels 3-7 (centre 165 m): pixel 3 is nearer a's.
    scenes = [obs.SceneFootprint(a, box(0, 0, 120, 30)), obs.SceneFootprint(b, box(90, 0, 240, 30))]
    region = Region(tmp_path / "fl")
    region.dir.mkdir()
    grid = Grid(from_origin(0, 30, 30, 30), (1, 7))
    record = write_obata(region, grid, [box(0, 0, 210, 30)], scenes, runs, block_rows=1)
    with rasterio.open(region.obata) as src:
        assert src.read(1).tolist() == [[2014, 2014, 2014, 2014, 2019, 2019, 2019]]
    with rasterio.open(region.obata_scenes) as src:
        assert src.read(1).tolist() == [[0, 0, 0, 0, 1, 1, 1]]
    assert [s["scene"] for s in record["scenes"]] == ["p1r1", "p2r1"]
    assert record["uncovered_land_px"] == 0
    assert json.loads(region.obata_record.read_text()) == record
    assert [s["off_raster_land_px"] for s in record["scenes"]] == [0, 0]
    assert not list(region.dir.glob("*.partial"))


def test_the_overlay_is_fl5s_p17r39_window_with_path_and_row_left_to_the_command():
    import yaml

    ours = yaml.safe_load(obs.OVERLAY.read_text())["disturbance"]
    assert "path" not in ours and "row" not in ours
    assert (ours["start"], ours["end"]) == ("2007-01-01", "2025-12-31")
    assert ours["ifz"] == {"min_reference_samples": 500}
    assert {s: c["sample_cloud_cover_lt"] for s, c in ours["sensors"].items()} == {
        "L5": 100, "L7": 100, "L8": 100}
    assert str(obs.OVERLAY) in obs.geepipe_command(obs.Scene(15, 42))


def test_write_obata_writes_nothing_when_a_scenes_manifest_is_missing(tmp_path):
    from pipeline.s1_initial_state.county_improvement import Region
    from pipeline.s1_initial_state.region_inputs import write_obata

    runs, a = tmp_path / "runs", obs.Scene(1, 1)
    path = obs.lastdist_path(runs, a)
    path.parent.mkdir(parents=True)
    _lastdist(path, 0, 30, np.full((1, 4), 2014))          # no manifest.json beside it
    region = Region(tmp_path / "fl")
    region.dir.mkdir()
    with pytest.raises(Exception):
        write_obata(region, Grid(from_origin(0, 30, 30, 30), (1, 4)), [box(0, 0, 120, 30)],
                    [obs.SceneFootprint(a, box(0, 0, 120, 30))], runs)
    assert not region.obata.exists() and not region.obata_scenes.exists()


def test_off_raster_land_px_counts_assigned_land_past_the_raster(tmp_path):
    # The raster covers columns 0-2 of a 5-px strip; the scene is assigned 0-3, land is 1-4.
    grid = Grid(from_origin(0, 30, 30, 30), (1, 5))
    assignment = np.array([[0, 0, 0, 0, obs.NO_SCENE]], dtype=np.uint8)
    land = np.array([[False, True, True, True, True]])
    raster = _lastdist(tmp_path / "a.tif", 0, 30, np.full((1, 3), 2014))
    assert obs.off_raster_land_px(grid, assignment, land, [raster]) == [1]


def test_a_dropped_scenes_off_land_pixels_go_to_no_scene():
    # Land is x 0-4; scene 2 is nearest only off land (x 8-9) and is dropped.
    land = [box(0, 0, 4, 1)]
    scenes = [_fp(1, 1, 0, 0, 10, 1), _fp(2, 1, 6, 0, 10, 1)]
    plan = obs.plan(Grid(from_origin(0, 1, 1, 1), (1, 10)), land, scenes)
    assert [s.scene for s in plan.scenes] == [obs.Scene(1, 1)]
    assert plan.assignment[0, :4].tolist() == [0, 0, 0, 0]
    assert plan.land_px == [4]



def test_a_mosaic_that_dies_part_way_leaves_no_obata_tif(tmp_path, monkeypatch):
    from pipeline.s1_initial_state.county_improvement import Region
    from pipeline.s1_initial_state.region_inputs import write_obata

    runs, a = tmp_path / "runs", obs.Scene(1, 1)
    path = obs.lastdist_path(runs, a)
    path.parent.mkdir(parents=True)
    _lastdist(path, 0, 30, np.full((2, 4), 2014))
    (path.parent / "manifest.json").write_text(json.dumps({"scene_count": 1, "forest_stats": {}}))
    calls = []

    def dies_on_the_second_block(*args):
        calls.append(1)
        if len(calls) == 2:
            raise MemoryError
        return np.full(args[0].shape, 2014, dtype=np.float32)

    monkeypatch.setattr(obs, "mosaic_block", dies_on_the_second_block)
    region = Region(tmp_path / "fl")
    region.dir.mkdir()
    with pytest.raises(MemoryError):
        write_obata(region, Grid(from_origin(0, 60, 30, 30), (2, 4)), [box(0, 0, 120, 60)],
                    [obs.SceneFootprint(a, box(0, 0, 120, 60))], runs, block_rows=1)
    assert not region.obata.exists() and not region.obata_scenes.exists()
    assert not region.obata_record.exists() and not list(region.dir.glob("*.partial"))
