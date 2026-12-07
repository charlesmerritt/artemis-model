"""#183: route federal units to Federal (NF) or Other public by the USFS land they sit on."""

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import box

from pipeline.s3_management import federal_split as fs

CRS = "EPSG:5070"


def units(rows):
    return gpd.GeoDataFrame(pd.DataFrame(rows, columns=["unit_id", "OWN_CODE", "geometry"]),
                            crs=CRS)


NF = gpd.GeoDataFrame({"FORESTNAME": ["National Forests in Florida"]},
                      geometry=[box(0, 0, 100, 100)], crs=CRS)


def test_a_federal_unit_mostly_inside_a_national_forest_is_nf():
    u = units([("a", 6, box(10, 10, 20, 20)),        # wholly inside
               ("b", 6, box(90, 0, 120, 10)),        # one third inside
               ("c", 6, box(200, 200, 210, 210))])   # outside: Eglin, a refuge
    out = fs.split_federal(u, NF).set_index("unit_id")
    assert out.loc["a", "tpo_owner_group"] == "Federal (NF)"
    assert out.loc["b", "tpo_owner_group"] == "Other public"
    assert out.loc["c", "tpo_owner_group"] == "Other public"
    assert out.loc["a", "nf_share"] == pytest.approx(1.0)
    assert out.loc["b", "nf_share"] == pytest.approx(1 / 3)


def test_only_federal_units_are_routed():
    u = units([("a", 3, box(10, 10, 20, 20)), ("b", 6, box(10, 10, 20, 20))])
    out = fs.split_federal(u, NF)
    assert list(out["unit_id"]) == ["b"]


def test_boundaries_are_reprojected_to_the_units_crs():
    nf = NF.to_crs("EPSG:4326")
    u = units([("a", 6, box(10, 10, 20, 20))])
    assert fs.split_federal(u, nf)["tpo_owner_group"].iloc[0] == "Federal (NF)"


def test_apply_overrides_sets_the_group_for_routed_units_and_policy_for_the_rest():
    stands = pd.DataFrame({"unit_id": ["a", "b", "c"],
                           "owner_class": ["federal", "federal", "family"]})
    routed = pd.DataFrame({"unit_id": ["a", "b"],
                           "tpo_owner_group": ["Federal (NF)", "Other public"]})
    out = fs.apply_overrides(stands, routed)
    assert list(out["tpo_owner_group"]) == ["Federal (NF)", "Other public", "Private"]


def test_a_federal_stand_the_split_missed_stops_the_run():
    stands = pd.DataFrame({"unit_id": ["a"], "owner_class": ["federal"]})
    with pytest.raises(ValueError, match="a"):
        fs.apply_overrides(stands, pd.DataFrame({"unit_id": [], "tpo_owner_group": []}))
