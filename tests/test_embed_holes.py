"""AlphaEarth sampling: the region each year's mosaic is filtered to."""

import pandas as pd

from pipeline.s1_initial_state.embed_holes import points_bounds


def test_the_sample_mosaic_covers_the_points_not_the_florida_aoi():
    # Maine points: a mosaic filtered to the FL5 AOI holds none of them.
    points = pd.DataFrame({"lon": [-70.1, -68.5, -69.0], "lat": [44.0, 47.2, 45.5]})
    assert points_bounds(points) == (-70.1, 44.0, -68.5, 47.2)


# ── the leakage cap, the sampler and the AOI export, against a fake Earth Engine ────────

import json  # noqa: E402
from pathlib import Path  # noqa: E402
import sys  # noqa: E402

import numpy as np  # noqa: E402
import pytest  # noqa: E402
import rasterio  # noqa: E402
from rasterio.transform import Affine  # noqa: E402

from pipeline.s1_initial_state import embed_holes as eh  # noqa: E402


def test_feature_years_up_to_the_treemap_vintage_pass():
    eh.check_feature_years([2018, 2020, eh.MAX_FEATURE_YEAR])
    eh.check_feature_years([])


def test_a_feature_year_past_2022_is_refused_as_label_leakage():
    with pytest.raises(ValueError, match=r"\[2023, 2024\].*leak"):
        eh.check_feature_years([2022, 2023, 2024])


class FakeEE:
    """Enough of ``ee`` for :func:`sample_year`: each sampled point's band ``Ann`` is
    ``idx + nn / 100``; ``drop`` lists point ids the image has no pixel for."""

    def __init__(self, drop=()):
        self.drop, self.calls = set(drop), []
        ee = self

        class Geometry:
            @staticmethod
            def Rectangle(coords, *a, **k):
                ee.calls.append(("rectangle", coords))
                return ("rect", tuple(coords))

            @staticmethod
            def Point(xy):
                return ("point", tuple(xy))

        class Date:
            @staticmethod
            def fromYMD(y, m, d):
                return Date_(y)

        class Date_:
            def __init__(self, year):
                self.year = year

            def advance(self, n, unit):
                assert unit == "year"
                return Date_(self.year + n)

        class Image:
            def sampleRegions(self, collection, scale, geometries, tileScale):
                assert (scale, geometries) == (eh.EMBEDDING_SCALE_M, False)
                ee.calls.append(("chunk", len(collection)))
                ee.calls.append(("geoms", [f[0] for f in collection]))
                return Sampled([f for f in collection if f[1]["idx"] not in ee.drop])

        class Sampled:
            def __init__(self, features):
                self.features = features

            def getInfo(self):
                return {"features": [{"properties": {"idx": f[1]["idx"], **{
                    b: f[1]["idx"] + int(b[1:]) / 100 for b in eh.EMBEDDING_BANDS if b != "A63"}}}
                    for f in self.features]}

        class ImageCollection:
            def __init__(self, name):
                assert name == eh.EMBEDDING_COLLECTION

            def filterDate(self, start, end):
                ee.calls.append(("dates", start.year, end.year))
                return self

            def filterBounds(self, region):
                ee.calls.append(("bounds", region))
                return self

            def mosaic(self):
                return Image()

        self.Geometry, self.Date, self.ImageCollection = Geometry, Date, ImageCollection
        self.Feature = lambda geom, props: (geom, props)
        self.FeatureCollection = list


def test_sample_year_reads_every_point_in_chunks_index_aligned_and_named_by_year(monkeypatch):
    monkeypatch.setattr(eh, "CHUNK", 2)
    ee = FakeEE(drop={11})
    points = pd.DataFrame({"lon": [-82.0, -83.0, -82.5, -82.2, -82.9],
                           "lat": [30.0, 29.5, 30.5, 29.9, 30.1]}, index=[14, 10, 11, 12, 13])
    frame = eh.sample_year(ee, points, 2020)
    assert [c for c in ee.calls if c[0] == "chunk"] == [("chunk", 2)] * 2 + [("chunk", 1)]
    assert ("dates", 2020, 2021) in ee.calls
    assert ("bounds", ("rect", (-83.0, 29.5, -82.0, 30.5))) in ee.calls   # the points' own box
    assert frame.index.tolist() == [10, 12, 13, 14]                       # sorted; 11 had no pixel
    assert frame.columns[0] == "A00_2020" and len(frame.columns) == 64
    assert frame.loc[12, "A05_2020"] == pytest.approx(12.05)
    assert frame["A63_2020"].isna().all()                                  # a band EE left out


class FakeImage:
    """An Earth Engine image as the expression that built it; downloads record it too."""

    def __init__(self, urls, text):
        self.urls, self.text = urls, text

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)

        def op(*args):
            shown = ", ".join(a.text if isinstance(a, FakeImage) else repr(a) for a in args)
            return FakeImage(self.urls, f"{self.text}.{name}({shown})")
        return op

    def getDownloadURL(self, params):
        self.urls.append(dict(params, expression=self.text))
        return f"fake://tile/{len(self.urls)}"


@pytest.fixture
def apply(tmp_path, monkeypatch):
    """``run_apply`` over a 4 x 3 px AOI; ``tile`` shapes each downloaded tile."""
    monkeypatch.setattr(eh, "AOI_BOUNDS_5070", (300.0, 600.0, 420.0, 690.0))
    params = []
    monkeypatch.setattr(eh, "init_ee", lambda: "ee")
    monkeypatch.setattr(eh, "probability_image", lambda ee, model: FakeImage(
        params, f"prob({ee}, {model['feature_year']})"))
    monkeypatch.setattr(eh, "similarity_image", lambda ee, model: FakeImage(
        params, f"sim({ee}, {model['feature_year']})"))
    tile = {"crs": "EPSG:5070", "shifts": {}, "size": None}

    def urlretrieve(url, dest):
        n = int(url.rsplit("/", 1)[1])
        p = params[n - 1]
        width, height = tile["size"] or p["dimensions"]
        a, _, left, _, e, top = p["crs_transform"]
        dr, dc = tile["shifts"].get(n, (0, 0))
        values = (n * 100 + np.arange(height)[:, None] * 10 + np.arange(width)).astype(np.uint16)
        with rasterio.open(dest, "w", driver="GTiff", height=height, width=width, count=2,
                           dtype="uint16", crs=tile["crs"],
                           transform=Affine(a, 0, left + dc * a, 0, e, top + dr * e)) as dst:
            dst.write(np.stack([values, values + 1]))

    monkeypatch.setattr("urllib.request.urlretrieve", urlretrieve)
    model = tmp_path / "model.json"
    model.write_text(json.dumps({"feature_year": 2022}))
    return model, tmp_path / "out" / "scores.tif", tile, params


def test_run_apply_downloads_each_strip_onto_the_aoi_canvas(apply, capsys):
    model, out, _, params = apply
    eh.run_apply(model, out, n_tiles=2)
    assert [p["dimensions"] for p in params] == [[4, 2], [4, 1]]
    assert [p["crs_transform"][5] for p in params] == [690.0, 630.0]
    with rasterio.open(out) as src:
        assert src.transform == Affine(30, 0, 300, 0, -30, 690)
        assert src.count == 2 and src.shape == (3, 4)
        prob = src.read(1)
        assert src.read(2).tolist() == (prob + 1).tolist()
    assert prob.tolist() == [[100, 101, 102, 103], [110, 111, 112, 113], [200, 201, 202, 203]]
    assert not list(out.parent.glob(".tile_*"))            # each tile removed once placed
    assert "tile 2/2" in capsys.readouterr().out


def test_a_tile_overhanging_the_canvas_is_clipped_to_it(apply):
    model, out, tile, _ = apply
    tile["shifts"][1] = (-1, -1)      # the first tile one row up and one column left
    eh.run_apply(model, out, n_tiles=2)
    with rasterio.open(out) as src:
        assert src.read(1).tolist() == [[111, 112, 113, 0], [0, 0, 0, 0], [200, 201, 202, 203]]


def test_run_apply_refuses_a_model_fitted_on_a_leaking_year(apply):
    model, out, _, params = apply
    model.write_text(json.dumps({"feature_year": 2024}))
    with pytest.raises(ValueError, match="2024"):
        eh.run_apply(model, out, n_tiles=1)
    assert params == [] and not out.exists()


def test_run_apply_refuses_a_tile_in_another_crs(apply):
    model, out, tile, _ = apply
    tile["crs"] = "EPSG:3857"
    with pytest.raises(ValueError, match="CRS"):
        eh.run_apply(model, out, n_tiles=1)


def test_run_apply_refuses_a_tile_of_the_wrong_size(apply):
    model, out, tile, _ = apply
    tile["size"] = (4, 2)
    with pytest.raises(ValueError, match=r"tile size \(4, 2\) != expected \(4, 3\)"):
        eh.run_apply(model, out, n_tiles=1)


@pytest.mark.parametrize("stage, called", [("sample", "run_sample"), ("apply", "run_apply"),
                                           ("snippet", "run_snippet")])
def test_main_dispatches_each_stage(monkeypatch, tmp_path, stage, called):
    calls = []
    for name in ("run_sample", "run_apply", "run_snippet"):
        monkeypatch.setattr(eh, name, lambda *a, _n=name: calls.append((_n, a)))
    monkeypatch.setattr(sys, "argv", ["embed_holes", stage, "--years", "2018", "2022",
                                      "--tiles", "5", "--model-json", str(tmp_path / "m.json")])
    eh.main()
    ((name, args),) = calls
    assert name == called
    if stage == "sample":
        assert args == ([2018, 2022], eh.DATA_DIR / "hole_sample_points.csv",
                        eh.DATA_DIR / "hole_embeddings.csv")
    elif stage == "apply":
        assert args == (tmp_path / "m.json", eh.DATA_DIR / "hole_prob_similarity.tif", 5)
    else:
        assert args[0] == tmp_path / "m.json"


def test_sample_year_sends_each_point_at_its_own_lon_lat(monkeypatch):
    ee = FakeEE()
    points = pd.DataFrame({"lon": [-82.0, -83.0], "lat": [30.0, 29.5]}, index=[4, 9])
    eh.sample_year(ee, points, 2018)
    geoms = [c[1] for c in ee.calls if c[0] == "geoms"]
    assert geoms == [[("point", (-82.0, 30.0)), ("point", (-83.0, 29.5))]]


def test_run_apply_encodes_probability_and_cosine_plus_one_at_the_score_scale(apply):
    model, out, _, params = apply
    eh.run_apply(model, out, n_tiles=1)
    assert params[0]["expression"] == (
        "prob(ee, 2022).multiply(10000).round()"
        ".addBands(sim(ee, 2022).add(1).multiply(10000).round()).toUint16()")


def test_one_tile_writes_both_bands_on_the_aoi_grid_lzw_compressed(apply, capsys):
    model, out, _, _ = apply
    eh.run_apply(model, out, n_tiles=1)
    with rasterio.open(out) as src:
        assert (src.count, src.shape, src.dtypes) == (2, (3, 4), ("uint16", "uint16"))
        assert src.compression.value == "LZW"
    assert "tile 1/1 (2, 3, 4)" in capsys.readouterr().out


def test_tiles_overhanging_the_bottom_or_right_edge_are_clipped_and_the_grid_is_the_aois(apply, capsys):
    model, out, tile, _ = apply
    # Tile 1 two rows down (only its top row lands), tile 2 one column right over it.
    tile["shifts"].update({1: (2, 0), 2: (0, 1)})
    eh.run_apply(model, out, n_tiles=2)
    with rasterio.open(out) as src:
        assert src.transform == Affine(30, 0, 300, 0, -30, 690)   # not the first tile's own
        assert src.read(1).tolist() == [[0, 0, 0, 0], [0, 0, 0, 0], [100, 200, 201, 202]]
    printed = capsys.readouterr().out
    assert "tile 1/2" in printed and "tile 2/2" in printed and "tile 3/2" not in printed


def test_main_defaults_to_the_fl5_files_three_years_and_three_tiles(monkeypatch):
    calls = []
    for name in ("run_sample", "run_apply", "run_snippet"):
        monkeypatch.setattr(eh, name, lambda *a, _n=name: calls.append((_n, a)))
    for stage in ("sample", "apply", "snippet"):
        monkeypatch.setattr(sys, "argv", ["embed_holes", stage])
        eh.main()
    assert calls == [
        ("run_sample", ([2018, 2020, 2022], eh.DATA_DIR / "hole_sample_points.csv",
                        eh.DATA_DIR / "hole_embeddings.csv")),
        ("run_apply", (eh.DATA_DIR / "hole_model.json", eh.DATA_DIR / "hole_prob_similarity.tif", 3)),
        ("run_snippet", (eh.DATA_DIR / "hole_model.json",
                         eh.REPO / "docs/treemap_holes/inspect_mask_gee.js"))]


def test_main_takes_every_path_as_a_path(monkeypatch, tmp_path):
    calls = []
    for name in ("run_sample", "run_apply", "run_snippet"):
        monkeypatch.setattr(eh, name, lambda *a, _n=name: calls.append(a))
    for argv in (["sample", "--points-csv", "p.csv", "--out-csv", "o.csv"],
                 ["apply", "--out-tif", "o.tif"], ["snippet", "--out-js", "o.js"]):
        monkeypatch.setattr(sys, "argv", ["embed_holes", *argv])
        eh.main()
    assert calls[0][1:] == (Path("p.csv"), Path("o.csv"))
    assert calls[1][1] == Path("o.tif") and calls[2][1] == Path("o.js")
    assert all(isinstance(a, Path) for a in (*calls[0][1:], calls[1][1], calls[2][1]))


@pytest.mark.parametrize("stage", ["fit", ""])
def test_main_refuses_an_unknown_stage(monkeypatch, stage):
    monkeypatch.setattr(sys, "argv", ["embed_holes", stage])
    with pytest.raises(SystemExit):
        eh.main()
