"""Tests for the statewide S3/S4 scoring path.

Offline: the grid/tile maths and the threshold gate are pure NumPy; the
Earth Engine download itself is the CLI's job.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest
import rasterio.transform
from affine import Affine

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pipeline.s1_initial_state import bookends, embed_holes, score_holes_statewide


# ---- the threshold gate -------------------------------------------------------------------


def _grid(rows, cols):
    transform = rasterio.transform.from_origin(1_000_000.0, 2_000_000.0, 30.0, 30.0)
    return rows, cols, transform


def test_gated_add_back_keeps_unconditional_strata_regardless_of_scores():
    rows, cols, transform = _grid(12, 12)
    strata = np.zeros((rows, cols), dtype=np.uint8)
    strata[:4] = 1  # S1, 4x12 = 48 px = 10.7 ac: above the 5 ac MMU
    strata[4:8] = 3  # S3
    scored = np.full((2, rows, cols), 0, dtype=np.uint16)  # prob 0, sim -1 everywhere
    hole = strata > 0
    gate = bookends.GatedScores(
        similarity_threshold=0.9, decision_threshold=0.5)
    add_back = bookends.scored_add_back(strata, hole, scored, gate)
    assert add_back[:4].all()          # S1: unconditional, low scores cannot veto
    assert not add_back[4:8].any()     # S3: below both thresholds stays a hole


def test_gated_add_back_accepts_conditional_strata_only_on_both_thresholds():
    rows, cols, transform = _grid(9, 12)
    strata = np.zeros((rows, cols), dtype=np.uint8)
    strata[0:3] = 3   # S3, 36 px = 8 ac
    strata[3:6] = 4   # S4
    strata[6:9] = 2   # S2

    def scored_for(prob, sim):
        out = np.full((2, rows, cols), 0, dtype=np.uint16)
        out[0] = round(prob * embed_holes.SCORE_SCALE)
        out[1] = round((sim + 1) * embed_holes.SCORE_SCALE)
        return out

    gate = bookends.GatedScores(
        similarity_threshold=0.9, decision_threshold=0.5)

    pass_both = bookends.scored_add_back(
        strata, np.ones((rows, cols), bool), scored_for(0.8, 0.95), gate)
    assert pass_both[0:3].all() and pass_both[3:6].all()

    sim_only = bookends.scored_add_back(
        strata, np.ones((rows, cols), bool), scored_for(0.2, 0.95), gate)
    assert not sim_only[0:3].any() and not sim_only[3:6].any()

    # S2 stays unconditional whatever the scores say.
    assert bookends.scored_add_back(
        strata, np.ones((rows, cols), bool), scored_for(0.0, 0.0), gate)[6:9].all()


def test_gated_add_back_applies_the_mmu_and_respects_the_hole_mask():
    rows, cols, transform = _grid(16, 16)
    strata = np.full((rows, cols), 4, dtype=np.uint8)
    prob = np.full((rows, cols), 0.9)
    sim = np.full((rows, cols), 0.95)
    scored = np.stack([np.round(prob * embed_holes.SCORE_SCALE),
                       np.round((sim + 1) * embed_holes.SCORE_SCALE)]).astype(np.uint16)
    gate = bookends.GatedScores(
        similarity_threshold=0.9, decision_threshold=0.5)

    # An isolated pixel passes both thresholds but falls to the 5 ac MMU;
    # a 6x6 block (8 ac) and a 7x7 block (10.9 ac) survive.
    hole_masked = np.zeros((rows, cols), bool)
    hole_masked[7, 0] = True
    hole_masked[0:6, 0:6] = True
    hole_masked[8:15, 8:15] = True
    out = bookends.scored_add_back(
        strata, hole_masked, scored, gate, min_acres=5.0)
    assert out[0:6, 0:6].all() and out[8:15, 8:15].all()
    assert out.sum() == 36 + 49  # both blocks survive, the lone pixel does not


# ---- the S3/S4 skip -----------------------------------------------------------------------


def test_needed_tiles_keeps_only_windows_with_s3_or_s4_pixels(tmp_path):
    import rasterio

    transform = rasterio.transform.from_origin(1_000_000.0, 2_000_000.0, 30.0, 30.0)
    rows, cols = 100, 200
    tiles = score_holes_statewide.grid_tiles(transform, rows, cols,
                                             max_tile_pixels=10_000, max_tile_width=100)
    strata = np.zeros((rows, cols), dtype=np.uint8)
    strata[0:5, 0:5] = 3      # inside the first tile
    strata[95, 195] = 4       # inside the last tile
    strata[50, 50] = 2        # S2: unconditional, does NOT need scores
    path = tmp_path / "strata.tif"
    with rasterio.open(path, "w", driver="GTiff", height=rows, width=cols, count=1,
                       dtype="uint8", crs="EPSG:5070", transform=transform) as dst:
        dst.write(strata, 1)
    kept = score_holes_statewide.needed_tiles(tiles, path)
    offsets = {(w.row_off, w.col_off) for w, _ in kept}
    assert (0, 0) in offsets and (0, 100) in offsets
    assert (50, 0) not in offsets and (50, 100) not in offsets


# ---- the statewide tile maths --------------------------------------------------------------


def test_strata_grid_tiles_split_into_2d_tiles_within_budget_and_width():
    transform = rasterio.transform.from_origin(1_000_000.0, 2_000_000.0, 30.0, 30.0)
    rows, cols = 500, 300
    tiles = score_holes_statewide.grid_tiles(transform, rows, cols, max_tile_pixels=60_000,
                                   max_tile_width=200)
    # Four hand-specified rectangles cover the 500 by 300 raster in reading
    # order. The last row and column are partial tiles.
    actual = [
        ((w.row_off, w.col_off, w.height, w.width), bounds)
        for w, bounds in tiles
    ]
    assert actual == [
        ((0, 0, 300, 200), (1_000_000.0, 1_991_000.0, 1_006_000.0, 2_000_000.0)),
        ((0, 200, 300, 100), (1_006_000.0, 1_991_000.0, 1_009_000.0, 2_000_000.0)),
        ((300, 0, 200, 200), (1_000_000.0, 1_985_000.0, 1_006_000.0, 1_991_000.0)),
        ((300, 200, 200, 100), (1_006_000.0, 1_985_000.0, 1_009_000.0, 1_991_000.0)),
    ]
    assert all(w.width <= 200 and w.height * w.width <= 60_000 for w, _ in tiles)


def test_strata_grid_tiles_cover_the_whole_grid_exactly_once():
    transform = rasterio.transform.from_origin(1_000_000.0, 2_000_000.0, 30.0, 30.0)
    rows, cols = 130, 450
    tiles = score_holes_statewide.grid_tiles(transform, rows, cols, max_tile_pixels=10_000,
                                   max_tile_width=200)
    canvas = np.zeros((rows, cols), dtype=int)
    for window, _ in tiles:
        canvas[window.row_off:window.row_off + window.height,
               window.col_off:window.col_off + window.width] += 1
    assert (canvas == 1).all()


def test_tile_download_params_carry_the_tile_transform():
    bounds = (1_000_000.0, 1_999_910.0, 1_000_900.0, 2_000_000.0)
    params = embed_holes.tile_download_params(bounds)
    assert params["crs"] == "EPSG:5070"
    assert params["crs_transform"][0] == 30.0
    assert params["crs_transform"][2] == 1_000_000.0
    assert params["dimensions"] == [30, 3]


def test_canvas_offsets_reject_an_off_grid_tile():
    good = Affine(30.0, 0, 1_000_000.0, 0, -30.0, 2_000_000.0 - 60 * 30.0)
    row0, col0 = embed_holes.canvas_offsets(good, (1_000_000.0, 2_000_000.0))
    assert (row0, col0) == (60, 0)
    bad = Affine(30.0, 0, 1_000_000.0 + 7.5, 0, -30.0, 2_000_000.0 - 60 * 30.0)
    with pytest.raises(ValueError, match="not aligned"):
        embed_holes.canvas_offsets(bad, (1_000_000.0, 2_000_000.0))


# ---- the statewide run's edges ------------------------------------------------------------


def _strata_tif(path, strata):
    import rasterio

    transform = rasterio.transform.from_origin(1_000_000.0, 2_000_000.0, 30.0, 30.0)
    with rasterio.open(path, "w", driver="GTiff", height=strata.shape[0], width=strata.shape[1],
                       count=1, dtype="uint8", crs="EPSG:5070", transform=transform) as dst:
        dst.write(strata, 1)
    return path


def _offline(monkeypatch, tmp_path):
    model = tmp_path / "model.json"
    model.write_text('{"feature_year": 2022}')
    monkeypatch.setattr(score_holes_statewide, "check_feature_years", lambda years: None)
    return model


def test_no_s3_s4_pixels_writes_zero_bands_into_a_new_directory(tmp_path, monkeypatch):
    import rasterio

    model = _offline(monkeypatch, tmp_path)
    monkeypatch.setattr(score_holes_statewide, "init_ee", lambda: None)
    strata = _strata_tif(tmp_path / "strata.tif", np.full((20, 30), 2, dtype=np.uint8))
    out = tmp_path / "new" / "dir" / "scores.tif"
    score_holes_statewide.score_statewide(model, strata, out)
    with rasterio.open(out) as src:
        assert src.count == 2 and (src.read() == 0).all()


def test_first_tile_downloads_into_a_new_output_directory(tmp_path, monkeypatch):
    import rasterio

    class Image:
        def __getattr__(self, name):
            return lambda *args, **kwargs: self if name != "getDownloadURL" else "fake://tile"

    class Geometry:
        @staticmethod
        def Rectangle(*args, **kwargs):
            return None

    class EE:
        pass

    EE.Geometry = Geometry
    fetched = {}

    def fake_fetch(url, dest):
        left, bottom, right, top = fetched["bounds"]
        width, height = round((right - left) / 30), round((top - bottom) / 30)
        with rasterio.open(dest, "w", driver="GTiff", height=height, width=width, count=2,
                           dtype="uint16", crs="EPSG:5070",
                           transform=rasterio.transform.from_origin(left, top, 30.0, 30.0)) as dst:
            dst.write(np.full((2, height, width), 7, dtype=np.uint16))

    def fake_params(bounds):
        fetched["bounds"] = bounds
        return {}

    model = _offline(monkeypatch, tmp_path)
    monkeypatch.setattr(score_holes_statewide, "init_ee", lambda: EE)
    monkeypatch.setattr(score_holes_statewide, "probability_image", lambda *a: Image())
    monkeypatch.setattr(score_holes_statewide, "similarity_image", lambda *a: Image())
    monkeypatch.setattr(score_holes_statewide, "tile_download_params", fake_params)
    monkeypatch.setattr(score_holes_statewide, "_fetch", fake_fetch)
    strata = _strata_tif(tmp_path / "strata.tif", np.full((20, 30), 3, dtype=np.uint8))
    out = tmp_path / "fresh" / "scores.tif"
    score_holes_statewide.score_statewide(model, strata, out)
    with rasterio.open(out) as src:
        assert (src.read() == 7).all()


class _Response:
    """A fake HTTP response whose every read waits ``pause`` seconds, then yields one byte."""

    def __init__(self, pause):
        self.pause = pause

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read1(self, n=-1):
        import time

        time.sleep(self.pause)
        return b"x"  # never EOF

    read = read1


@pytest.mark.parametrize("pause", [0.01, 5.0], ids=["slow_drip", "blocked_read"])
def test_tile_fetch_holds_its_deadline(tmp_path, monkeypatch, pause):
    # A slow drip resets the socket timeout on every byte; a read that blocks
    # near the deadline would otherwise run a full socket timeout past it.
    import time

    monkeypatch.setattr("urllib.request.urlopen", lambda url, timeout: _Response(pause))
    dest = tmp_path / "tile.tif"
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        score_holes_statewide._fetch("fake://tile", dest, attempts=1, timeout_s=0.3)
    assert time.monotonic() - start < 2.0
    assert not dest.exists()


# ── retrying a tile download ────────────────────────────────────────────────────────────

import urllib.error  # noqa: E402


@pytest.fixture
def flaky(monkeypatch):
    """``_download`` answers from a script: an exception to raise or bytes to return."""
    script, sleeps, calls = [], [], []

    def download(url, timeout_s):
        calls.append((url, timeout_s))
        step = script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step

    monkeypatch.setattr(score_holes_statewide, "_download", download)
    monkeypatch.setattr(score_holes_statewide.time, "sleep", sleeps.append)
    return script, sleeps, calls


def _http(code):
    return urllib.error.HTTPError("fake://tile", code, "status", {}, None)


def test_transient_failures_retry_with_a_doubling_backoff_then_write_the_tile(tmp_path, flaky, capsys):
    script, sleeps, calls = flaky
    script += [_http(503), _http(429), urllib.error.URLError("reset"), TimeoutError("slow"), b"tif"]
    dest = tmp_path / "tile.tif"
    score_holes_statewide._fetch("fake://tile", dest, attempts=5, timeout_s=7)
    assert dest.read_bytes() == b"tif"
    assert sleeps == [5.0, 10.0, 20.0, 40.0]
    assert calls == [("fake://tile", 7)] * 5               # every attempt gets the full deadline
    assert "attempt 1 failed" in capsys.readouterr().out


@pytest.mark.parametrize("code", [400, 403, 404])
def test_a_client_error_other_than_429_is_raised_at_once(tmp_path, flaky, code):
    script, sleeps, _ = flaky
    script += [_http(code), b"never"]
    with pytest.raises(urllib.error.HTTPError) as err:
        score_holes_statewide._fetch("fake://tile", tmp_path / "t.tif")
    assert err.value.code == code and sleeps == []
    assert not (tmp_path / "t.tif").exists()


def test_the_last_attempts_failure_is_raised_and_the_backoff_caps_at_two_minutes(tmp_path, flaky):
    script, sleeps, calls = flaky
    script += [_http(500)] * 8
    with pytest.raises(urllib.error.HTTPError):
        score_holes_statewide._fetch("fake://tile", tmp_path / "t.tif", attempts=8)
    assert sleeps == [5.0, 10.0, 20.0, 40.0, 80.0, 120.0, 120.0]
    assert len(calls) == 8 and not (tmp_path / "t.tif").exists()


def test_a_single_attempt_never_sleeps(tmp_path, flaky):
    script, sleeps, _ = flaky
    script += [_http(503)]
    with pytest.raises(urllib.error.HTTPError):
        score_holes_statewide._fetch("fake://tile", tmp_path / "t.tif", attempts=1)
    assert sleeps == []
