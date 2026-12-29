"""Stratifying the FL5 AOI's TreeMap holes by LANDFIRE 2016/2024 evidence: the windowed EVT
reads, the FIA tree test and the hole universe, on synthetic LANDFIRE."""

import numpy as np
import pandas as pd
import pytest
import rasterio
from rasterio.transform import Affine

from pipeline.s1_initial_state import stratify_treemap_holes as sth

EVT_ORIGIN = Affine(30, 0, 0, 0, -30, 300)    # a 10 x 10 px EVT "CONUS"
LEGEND = pd.DataFrame({
    "VALUE": [-9999, 1, 100, 9823, 7193, 9001],
    "EVT_NAME": ["Fill-NoData", "Class One", "Pine Forest", "Ruderal Grassland",
                 "Recently Logged-Tree Cover", "Developed-Deciduous Forest"],
    "EVT_LF": ["NA", "Shrub", "Tree", "Herb", "Tree", "Tree"]})   # 1: nodata must not read as it


@pytest.fixture
def landfire(tmp_path, monkeypatch):
    """``evt_paths`` answering from ``tmp_path``; ``write(year, values)`` lays down a vintage."""
    def write(year, values):
        tif, csv = tmp_path / f"LF{year}.tif", tmp_path / f"LF{year}.csv"
        values = np.asarray(values, dtype=np.int16)
        with rasterio.open(tif, "w", driver="GTiff", height=values.shape[0], width=values.shape[1],
                           count=1, dtype="int16", crs="EPSG:5070", transform=EVT_ORIGIN,
                           nodata=-9999) as dst:
            dst.write(values, 1)
        LEGEND.to_csv(csv, index=False)

    monkeypatch.setattr(sth, "evt_paths", lambda year: (tmp_path / f"LF{year}.tif",
                                                        tmp_path / f"LF{year}.csv"))
    return write


def _evt(fill, **cells):
    values = np.full((10, 10), fill, dtype=np.int16)
    for key, v in cells.items():
        r, c = map(int, key[1:].split("_"))
        values[r, c] = v
    return values


# The AOI window: rows 2-3, columns 4-6 of the EVT lattice.
BOUNDS = (120.0, 180.0, 210.0, 240.0)
AOI_T = Affine(30, 0, 120, 0, -30, 240)


def test_read_evt_window_names_each_pixel_of_the_aoi_window(landfire):
    landfire(2016, _evt(100, r2_4=9823, r2_5=-9999, r3_6=555))
    names, lifeforms = sth.read_evt_window(2016, BOUNDS, (2, 3), AOI_T)
    assert names.tolist() == [["Ruderal Grassland", "NA", "Pine Forest"],
                              ["Pine Forest", "Pine Forest", "NA"]]   # nodata and an unlisted code
    assert lifeforms.tolist() == [["Herb", "NA", "Tree"], ["Tree", "Tree", "NA"]]


def test_read_evt_window_refuses_a_window_of_another_shape(landfire):
    landfire(2024, _evt(100))
    with pytest.raises(ValueError, match=r"LF2024 window \(2, 3\) != AOI \(3, 3\)"):
        sth.read_evt_window(2024, BOUNDS, (3, 3), AOI_T)


def test_read_evt_window_refuses_an_aoi_off_the_evt_origin(landfire):
    landfire(2024, _evt(100))
    with pytest.raises(ValueError, match="origin"):
        sth.read_evt_window(2024, BOUNDS, (2, 3), Affine(30, 0, 135, 0, -30, 240))
    with pytest.raises(ValueError, match="origin"):
        sth.read_evt_window(2024, BOUNDS, (2, 3), Affine(30, 0, 120, 0, -30, 255))


def test_fia_tree_is_tree_lifeform_without_the_classes_treemap_drops():
    names = np.array(["Pine Forest", "Developed-Deciduous Forest",
                      "Eastern Warm Temperate Urban Forest", "Eastern Warm Temperate Orchard",
                      "Eastern Warm Temperate Developed Shrub", "Ruderal Grassland"], dtype=object)
    lifeforms = np.array(["Tree", "Tree", "Tree", "Tree", "Tree", "Herb"], dtype=object)
    assert sth.fia_tree(names, lifeforms).tolist() == [True, False, False, False, False, False]


def test_stratify_labels_each_hole_by_its_2016_and_2024_evidence(landfire):
    # Columns 4-6 of rows 2-3:   S1      S2     S3   /   S4     S5    not a hole
    landfire(2016, _evt(100, r2_4=7193, r2_5=100, r2_6=100, r3_4=9823, r3_5=9001, r3_6=100))
    landfire(2024, _evt(100, r2_4=100, r2_5=100, r2_6=9823, r3_4=100, r3_5=9823, r3_6=100))
    aoi = np.array([[True, True, True], [True, True, False]])
    strata = sth.stratify(aoi, BOUNDS, AOI_T)
    assert strata.tolist() == [[1, 2, 3], [4, 5, 0]]
    table = sth.summarize(strata).set_index("code")
    assert table["pixels"].tolist() == [1, 1, 1, 1, 1]
    assert table["frac_of_holes"].tolist() == [0.2] * 5


def test_the_hole_universe_is_the_sources_valid_data():
    band = np.array([[0, 5], [5, 0]])
    assert sth.hole_universe(band, 0).tolist() == [[False, True], [True, False]]
    assert sth.hole_universe(band.astype(float), 5.0).tolist() == [[True, False], [False, True]]


@pytest.mark.parametrize("nodata", [None, float("nan"), float("inf")])
def test_a_source_without_a_finite_nodata_is_refused_not_read_as_all_holes(nodata):
    with pytest.raises(ValueError, match="finite NoData"):
        sth.hole_universe(np.zeros((2, 2)), nodata)
