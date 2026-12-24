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


def test_overlapping_boundary_features_count_once():
    nf = gpd.GeoDataFrame({"FORESTNAME": ["a", "b"]},
                          geometry=[box(0, 0, 100, 100), box(50, 0, 150, 100)], crs=CRS)
    u = units([("a", 6, box(40, 0, 60, 10)),     # inside both: share 1, not 2
               ("b", 6, box(140, 0, 160, 10))])  # half inside the second
    out = fs.split_federal(u, nf).set_index("unit_id")
    assert out.loc["a", "nf_share"] == pytest.approx(1.0)
    assert out.loc["b", "nf_share"] == pytest.approx(0.5)
    assert out.loc["b", "tpo_owner_group"] == "Federal (NF)"


def test_a_unit_crossing_two_forest_parts_sums_both():
    nf = gpd.GeoDataFrame({"FORESTNAME": ["a", "b"]},
                          geometry=[box(0, 0, 10, 10), box(20, 0, 30, 10)], crs=CRS)
    u = units([("a", 6, box(5, 0, 25, 10))])     # 5 + 5 of 20 inside
    assert fs.split_federal(u, nf)["nf_share"].iloc[0] == pytest.approx(0.5)


def test_no_boundary_routes_every_federal_unit_to_other_public():
    u = units([("a", 6, box(10, 10, 20, 20))])
    out = fs.split_federal(u, NF.iloc[0:0])
    assert out["tpo_owner_group"].tolist() == ["Other public"]


@pytest.mark.parametrize("boundary_crs", ["EPSG:4269", "EPSG:3857", "EPSG:5070"])
def test_the_cli_reads_the_boundary_in_its_own_crs(tmp_path, boundary_crs):
    # Units near Liberty County, FL, in the project CRS; the forest covers unit "nf".
    x0, y0 = 950_000.0, 800_000.0
    run = tmp_path / "run"
    run.mkdir()
    u = units([("nf", 6, box(x0, y0, x0 + 300, y0 + 300)),
               ("off", 6, box(x0 + 5_000, y0, x0 + 5_300, y0 + 300)),
               ("fam", 3, box(x0, y0 + 5_000, x0 + 300, y0 + 5_300))]).assign(Acres=22.2)
    u.to_file(run / "management_units.gpkg", layer="units", driver="GPKG")
    forest = gpd.GeoDataFrame({"FORESTNAME": ["Apalachicola"]},
                              geometry=[box(x0 - 1_000, y0 - 1_000, x0 + 1_000, y0 + 1_000)],
                              crs=CRS).to_crs(boundary_crs)
    forest.to_file(tmp_path / "forest.gpkg", driver="GPKG")
    fs.main([str(run), "--boundary", str(tmp_path / "forest.gpkg")])
    out = pd.read_csv(run / fs.OVERRIDES).set_index("unit_id")
    assert sorted(out.index) == ["nf", "off"]
    assert out.loc["nf", "tpo_owner_group"] == "Federal (NF)"
    assert out.loc["off", "tpo_owner_group"] == "Other public"


def test_a_federal_stand_missing_from_the_units_layer_stops_the_split():
    stands = pd.DataFrame({"unit_id": ["a", "b", "c"],
                           "owner_class": ["federal", "federal", "family"]})
    fs.check_coverage(pd.DataFrame({"unit_id": ["a", "b"]}), stands)
    with pytest.raises(ValueError, match="1 federal stands"):
        fs.check_coverage(pd.DataFrame({"unit_id": ["a"]}), stands)


def test_a_gdb_stored_one_level_deeper_is_opened_from_its_inner_folder(tmp_path):
    outer = tmp_path / "BdyAdm.gdb"
    outer.mkdir()
    NF.to_file(outer / "BdyAdm.gdb", driver="OpenFileGDB")
    assert fs.openable_gdb(outer) == outer / "BdyAdm.gdb"
    assert fs.openable_gdb(outer / "BdyAdm.gdb") == outer / "BdyAdm.gdb"
    with pytest.raises(FileNotFoundError, match="does not open"):
        fs.openable_gdb(tmp_path)
