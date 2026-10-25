"""LETO stands on the v4 rasters, for experiments/2026-10-19_fl5-leto-stands.

Three pieces are new against 2026-10-12's pixel classes: an add-back ID's LETO attributes
come from its own young-plot tree list and dated age, every unit is split at county lines
without losing area, and an add-back FVS stand is written per acre under LETO's sampling
design on its neighbour plot's site row.
"""

import importlib.util
import sys
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from shapely.geometry import box

EXP = Path(__file__).resolve().parents[1] / "experiments/2026-10-19_fl5-leto-stands"
sys.path.insert(0, str(EXP))


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, EXP / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


STANDS = load("fl5_leto_stands", "01_stands.py")
FVS_INPUTS = load("fl5_leto_fvs_inputs", "02_fvs_inputs.py")


def ext_row(tm_id, plt_cn="900000000000000001", age=7, fortypcd=161,
            neighbour="900000000000000002"):
    return {"TM_ID": str(tm_id), "PLT_CN": plt_cn, "STAND_AGE_2022": age, "FORTYPCD": fortypcd,
            "NEIGHBOUR_PLT_CN": neighbour}


def test_young_records_take_dated_age_and_their_own_live_trees():
    ext = pd.DataFrame([ext_row(1_000_000, age=7)])
    trees = pd.DataFrame({"TM_ID": ["1000000"] * 3, "STATUSCD": [1, 1, 2],
                          "DIA": [2.0, 4.0, 6.0], "TPA_UNADJ": [300.0, 100.0, 50.0]})
    rec = STANDS.young_records(ext, trees).loc[1_000_000]
    assert rec["STDAGE"] == 7          # the dated age, not the young plot's FIA age
    assert rec["FORTYPCD"] == 161
    assert rec["TPA"] == pytest.approx(400.0)                     # the dead tree is excluded
    assert rec["QMD"] == pytest.approx(np.sqrt((300 * 4 + 100 * 16) / 400))
    assert rec["BALIVE"] == pytest.approx(STANDS.BA_FACTOR * (300 * 4 + 100 * 16))
    assert rec["PLT_CN"] == "900000000000000001"


def test_young_records_refuse_an_id_without_live_trees():
    ext = pd.DataFrame([ext_row(1_000_000), ext_row(1_000_001)])
    trees = pd.DataFrame({"TM_ID": ["1000000"], "STATUSCD": [1], "DIA": [3.0], "TPA_UNADJ": [10.0]})
    with pytest.raises(AssertionError, match="no live trees"):
        STANDS.young_records(ext, trees)


def test_county_split_keeps_every_acre_and_names_one_county_per_piece():
    crs = "EPSG:5070"
    units = gpd.GeoDataFrame({"SEG_ID": [1, 2], "RIPARIAN": [0, 1]},
                             geometry=[box(0, 0, 200, 100), box(200, 0, 300, 100)], crs=crs)
    counties = gpd.GeoDataFrame({"NAME": ["Baker", "Union"]},
                                geometry=[box(-10, -10, 150, 110), box(150, -10, 310, 110)], crs=crs)
    pieces = STANDS.split_by_county(units, counties)
    assert sorted(zip(pieces["SEG_ID"], pieces["county"])) == [(1, "Baker"), (1, "Union"), (2, "Union")]
    assert pieces.geometry.area.sum() == pytest.approx(units.geometry.area.sum())
    assert (pieces.groupby("SEG_ID")["RIPARIAN"].nunique() == 1).all()


def test_young_fvs_stand_is_per_acre_on_the_neighbour_site_row(tmp_path, monkeypatch):
    ext = pd.DataFrame([ext_row(1_000_000, age=4, neighbour="222")])
    trees = pd.DataFrame({"TM_ID": ["1000000", "1000000", "1000000"], "PLT_CN": ["1"] * 3,
                          "STATUSCD": [1, 1, 2], "TPA_UNADJ": [450.0, 75.0, 30.0],
                          "SPCD": [131, 611, 131], "DIA": [0.1, 6.2, 3.0],
                          "HT": [1.0, 30.0, 12.0], "ACTUALHT": [1.0, 30.0, 12.0], "CR": [40, 35, 20]})
    ext.to_csv(tmp_path / "vat.csv", index=False)
    trees.to_csv(tmp_path / "trees.csv", index=False)
    monkeypatch.setattr(FVS_INPUTS.C, "VAT_EXTENSION_CSV", tmp_path / "vat.csv")
    monkeypatch.setattr(FVS_INPUTS.C, "TREE_EXTENSION_CSV", tmp_path / "trees.csv")
    site = pd.DataFrame({"STAND_CN": ["222"], "STAND_ID": ["S222"], "AGE": [38.0],
                         "SITE_INDEX": [70.0], "BASAL_AREA_FACTOR": [-24.0],
                         "INV_PLOT_SIZE": [300.0], "BRK_DBH": [5.0], "NUM_PLOTS": [4],
                         "NONSTK_PLOTS": [0]})
    stand, out = FVS_INPUTS.young_inputs(site, {"Y1000000"})
    s = stand.iloc[0]
    assert (s["STAND_CN"], s["STAND_ID"], s["AGE"], s["SITE_INDEX"]) == ("Y1000000", "SY1000000", 4.0, 70.0)
    assert {k: s[k] for k in FVS_INPUTS.LETO_DESIGN} == FVS_INPUTS.LETO_DESIGN
    assert out["TREE_COUNT"].tolist() == [450.0, 75.0]          # live rows only, TPA as-is
    assert out["TREE_ID"].tolist() == [1, 2]
    assert set(out["STAND_ID"]) == {"SY1000000"}
