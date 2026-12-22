"""The hole point sampler: roles and the LANDFIRE it reads."""


import numpy as np
import pandas as pd
import rasterio
from rasterio.transform import Affine

from pipeline.s1_initial_state import sample_hole_points as shp


def test_lifeforms_come_from_the_landfire_under_a_data_root(tmp_path):
    t = Affine(30, 0, -2361585.0 + 300, 0, -30, 3177435.0 - 300)
    base = tmp_path / "landfire/LF2022_EVT_CONUS/LF2022_EVT_CONUS"
    (base / "Tif").mkdir(parents=True)
    (base / "CSV_Data").mkdir()
    with rasterio.open(base / "Tif/LF2022_EVT_CONUS.tif", "w", driver="GTiff", height=1, width=3,
                       count=1, dtype="int16", crs="EPSG:5070", transform=t, nodata=-9999) as dst:
        dst.write(np.array([[[100, 9823, -9999]]], dtype=np.int16))
    pd.DataFrame({"VALUE": [100, 9823], "EVT_NAME": ["Pine", "Grass"],
                  "EVT_LF": ["Tree", "Herb"]}).to_csv(base / "CSV_Data/LF2022_EVT.csv", index=False)
    lifeform = shp.evt2022_lifeform((1, 2), None, t, landfire=tmp_path / "landfire")
    assert lifeform.tolist() == [["Tree", "Herb"]]


def test_role_masks_split_the_strata_into_anchors_and_the_holes_to_decide():
    roles = shp.role_masks(np.array([[1, 2, 3, 4, 5, 5]], dtype=np.uint8),
                           np.array([[1, 1, 1, 1, 1, 0]], dtype=bool))
    assert roles["anchor_clearcut"].tolist() == [[True, True, False, False, False, False]]
    assert roles["apply"].tolist() == [[False, False, True, True, False, False]]
    assert roles["anchor_nonforest"].tolist() == [[False, False, False, False, True, False]]


# ── drawing the points ──────────────────────────────────────────────────────────────────


def test_no_interior_pixels_draw_no_points():
    idx = shp.draw_points(np.zeros((3, 3), dtype=bool), np.zeros((3, 3), dtype=int), 5,
                          np.random.default_rng(0))
    assert idx.shape == (0, 2)


def test_points_spread_over_every_patch_before_any_patch_gets_a_second():
    interior = np.zeros((4, 10), dtype=bool)
    labels = np.zeros((4, 10), dtype=int)
    interior[:, :6], labels[:, :6] = True, 1          # a big patch: 24 px
    interior[0, 8], labels[0, 8] = True, 2            # two one-pixel patches
    interior[3, 9], labels[3, 9] = True, 3
    for seed in range(5):
        idx = shp.draw_points(interior, labels, 3, np.random.default_rng(seed))
        assert sorted(labels[idx[:, 0], idx[:, 1]].tolist()) == [1, 2, 3]
    idx = shp.draw_points(interior, labels, 5, np.random.default_rng(0))
    assert sorted(labels[idx[:, 0], idx[:, 1]].tolist()) == [1, 1, 1, 2, 3]
    assert len({tuple(p) for p in idx.tolist()}) == 5    # never the same pixel twice


def test_asking_for_more_points_than_pixels_gives_every_pixel_once():
    interior = np.array([[True, True, False]])
    idx = shp.draw_points(interior, interior.astype(int), 10, np.random.default_rng(1))
    assert sorted(map(tuple, idx.tolist())) == [(0, 0), (0, 1)]


def test_the_draw_is_reproducible_from_the_seed():
    interior = np.ones((6, 6), dtype=bool)
    a = shp.draw_points(interior, interior.astype(int), 4, np.random.default_rng(7))
    b = shp.draw_points(interior, interior.astype(int), 4, np.random.default_rng(7))
    assert a.tolist() == b.tolist()


def test_build_table_samples_each_role_with_its_place_and_block(tmp_path, monkeypatch):
    # The FL5 AOI's top-left corner, about 30.3 N, 83.3 W.
    t = Affine(30, 0, 1210125.0, 0, -30, 937605.0)
    strata = np.zeros((12, 24), dtype=np.uint8)
    strata[1:11, 1:7] = 1        # anchor_clearcut: 60 px, 13 ac
    strata[1:11, 9:15] = 5       # anchor_nonforest where the lifeform confuses
    strata[1:11, 17:23] = 3      # apply
    path = tmp_path / "strata.tif"
    with rasterio.open(path, "w", driver="GTiff", height=12, width=24, count=1, dtype="uint8",
                       crs="EPSG:5070", transform=t, nodata=0) as dst:
        dst.write(strata, 1)
    lifeform = np.full((12, 24), "Tree", dtype=object)
    lifeform[:, 8:16] = "Herb"
    seen = {}

    def lifeforms(shape, bounds, transform, landfire=None):
        seen.update(shape=shape, transform=transform, landfire=landfire)
        return lifeform

    monkeypatch.setattr(shp, "evt2022_lifeform", lifeforms)
    table = shp.build_table(path, per_role=4, min_acres=5.0, seed=0, landfire=tmp_path / "lf")
    assert seen == {"shape": (12, 24), "transform": t, "landfire": tmp_path / "lf"}
    assert table.groupby("role").size().to_dict() == {"anchor_clearcut": 4,
                                                      "anchor_nonforest": 4, "apply": 4}
    by_role = table.groupby("role")["stratum"].unique().map(list).to_dict()
    assert by_role == {"anchor_clearcut": [1], "anchor_nonforest": [5], "apply": [3]}
    assert set(table.loc[table.role == "anchor_nonforest", "evt2022_lifeform"]) == {"Herb"}
    assert (strata[table["row"], table["col"]] == table["stratum"]).all()
    assert table["lon"].between(-84, -83).all() and table["lat"].between(30, 31).all()
    assert (table["block"] == (np.floor(table.lon / 0.25).astype(int).astype(str) + "_"
                               + np.floor(table.lat / 0.25).astype(int).astype(str))).all()
    assert (table["patch_id"] > 0).all()


def test_a_role_with_no_patch_past_the_minimum_area_is_left_out(tmp_path, monkeypatch):
    t = Affine(30, 0, 1210125.0, 0, -30, 937605.0)
    strata = np.zeros((12, 12), dtype=np.uint8)
    strata[1:11, 1:11] = 3
    strata[0, 0] = 1             # one anchor pixel: under the minimum area
    path = tmp_path / "strata.tif"
    with rasterio.open(path, "w", driver="GTiff", height=12, width=12, count=1, dtype="uint8",
                       crs="EPSG:5070", transform=t, nodata=0) as dst:
        dst.write(strata, 1)
    monkeypatch.setattr(shp, "evt2022_lifeform",
                        lambda shape, *a, **k: np.full(shape, "Tree", dtype=object))
    table = shp.build_table(path, per_role=3, min_acres=5.0, seed=1)
    assert table["role"].unique().tolist() == ["apply"]


def test_a_single_interior_pixel_is_drawn_and_no_pixels_give_integer_indices():
    one = np.zeros((3, 3), dtype=bool)
    one[1, 2] = True
    assert shp.draw_points(one, one.astype(int), 1, np.random.default_rng(0)).tolist() == [[1, 2]]
    empty = shp.draw_points(np.zeros((2, 2), dtype=bool), np.zeros((2, 2), dtype=int), 3,
                            np.random.default_rng(0))
    assert empty.dtype.kind == "i"


def _strata_tif(tmp_path):
    t = Affine(30, 0, 1210125.0, 0, -30, 937605.0)
    strata = np.zeros((12, 24), dtype=np.uint8)
    strata[1:11, 1:7], strata[1:11, 9:15], strata[1:11, 17:23] = 1, 5, 3
    path = tmp_path / "strata.tif"
    with rasterio.open(path, "w", driver="GTiff", height=12, width=24, count=1, dtype="uint8",
                       crs="EPSG:5070", transform=t, nodata=0) as dst:
        dst.write(strata, 1)
    return path


def test_build_table_reads_lifeforms_over_the_strata_bounds_and_is_seeded(tmp_path, monkeypatch):
    path = _strata_tif(tmp_path)
    seen = []
    monkeypatch.setattr(shp, "evt2022_lifeform", lambda shape, bounds, transform, landfire=None: (
        seen.append(bounds) or np.full(shape, "Herb", dtype=object)))
    a = shp.build_table(path, per_role=5, min_acres=5.0, seed=3)
    with rasterio.open(path) as src:
        assert seen[0] == src.bounds
    assert a.equals(shp.build_table(path, per_role=5, min_acres=5.0, seed=3))
    assert not a.equals(shp.build_table(path, per_role=5, min_acres=5.0, seed=4))
    assert a.index.tolist() == list(range(15))
    assert ((a["lon"] * 1e6).round() == a["lon"] * 1e6).all()        # six decimals
    assert ((a["lat"] * 1e6).round() == a["lat"] * 1e6).all()
    assert not ((a["lon"] * 1e5).round() == a["lon"] * 1e5).all()    # and not fewer


def test_one_point_per_role_is_still_sampled(tmp_path, monkeypatch):
    monkeypatch.setattr(shp, "evt2022_lifeform",
                        lambda shape, *a, **k: np.full(shape, "Herb", dtype=object))
    table = shp.build_table(_strata_tif(tmp_path), per_role=1, min_acres=5.0, seed=0)
    assert sorted(table["role"]) == ["anchor_clearcut", "anchor_nonforest", "apply"]
