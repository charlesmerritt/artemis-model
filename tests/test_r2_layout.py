"""The bucket is grouped by role (ADR 0007): every drive path resolves into one of six groups.

`r2.renames` in config/data_paths.yaml is the complete map from drive to bucket. A drive folder
without an entry would resolve to `data/<folder>`, outside every group, and miss in the bucket.
"""

import pytest

from pipeline import data_access

GROUPS = ("sources", "repair", "Artemis_data", "legacy", "reference", "other-projects")


def _declared() -> list[str]:
    drive = data_access.data_paths()["drive"].rstrip("/") + "/"
    found = []

    def walk(node):
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, str) and node.startswith(drive):
            found.append(node)

    walk(data_access.data_paths()["raw"])
    return sorted(set(found))


DECLARED = _declared()


def _in_bucket(path) -> str:
    cfg = data_access.data_paths()["r2"]
    base = f"{cfg['remote']}:{cfg['bucket']}/{cfg['prefix']}/"
    url = data_access.remote_url(path)
    assert url is not None and url.startswith(base), url
    return url.removeprefix(base)


@pytest.mark.parametrize("path", DECLARED)
def test_every_declared_drive_path_resolves_into_a_group(path):
    assert _in_bucket(path).split("/")[0] in GROUPS


@pytest.mark.parametrize("path,remote", [
    # Named in code but not declared: the R prototype, renamed in the bucket.
    ("/mnt/d/TreeMap_Chaz/output2020/crosswalk.csv", "legacy/Lowe_TreeMap_Chaz/output2020/crosswalk.csv"),
    ("/mnt/d/improved-rasters/inputs/hole_model.json", "repair/improved-rasters/inputs/hole_model.json"),
    ("/mnt/d/gee_raster_correct_data/runs/a.tif", "repair/gee_raster_correct_data/runs/a.tif"),
    # LANDFIRE products sit at the drive root but are grouped in the bucket.
    ("/mnt/d/LF2016_EVT_CONUS/a.tif", "sources/landfire/LF2016_EVT_CONUS/a.tif"),
    ("/mnt/d/landfire/LF2001_Dist01_CONUS/a.tif", "sources/landfire/LF2001_Dist01_CONUS/a.tif"),
    # Single files at the drive root.
    ("/mnt/d/FVS_SpeciesCrosswalk.xls", "sources/fvs/FVS_SpeciesCrosswalk.xls"),
])
def test_drive_paths_named_in_code_resolve_into_their_group(path, remote):
    assert _in_bucket(path) == remote


def test_no_retired_paths_remain():
    # The pre-ADR-0007 copies were deleted on 2026-12-09, so nothing may point at them.
    assert "retired" not in data_access.data_paths()["r2"]


@pytest.mark.parametrize("path,remote", [
    # Moved out of the repo-data mirror into legacy/ on 2026-12-09.
    ("data/interim/clearcut_ag/feature_table.csv", "legacy/clearcut_ag/feature_table.csv"),
    ("data/interim/management_units_pilot/pilot_aoi.gpkg", "legacy/management_units_pilot/pilot_aoi.gpkg"),
    ("data/interim/similarity_finder/similarity_Marion_2023_thr86.gpkg",
     "legacy/similarity_finder/similarity_Marion_2023_thr86.gpkg"),
    # The interim FVS output was a copy of the FVS project in legacy/.
    ("data/interim/no_management_fl5co_fvs_output/fvs_trajectory.csv",
     "legacy/Artemis_project_fvs_copy_no_management/fvs_trajectory.csv"),
    # Its two files that differed from that copy were kept beside it, renamed.
    ("data/interim/no_management_fl5co_fvs_output/FVSProject.db",
     "legacy/Artemis_project_fvs_copy_no_management/FVSProject.interim.db"),
    ("data/interim/no_management_fl5co_fvs_output/FVSOnline.log",
     "legacy/Artemis_project_fvs_copy_no_management/FVSOnline.interim.log"),
    # Everything else in the repo's data/ tree is still mirrored under Artemis_data/.
    ("data/interim/treemap_county_summary/treemap_southeast_state_summary.csv",
     "Artemis_data/interim/treemap_county_summary/treemap_southeast_state_summary.csv"),
    ("data/runs/fl_v4_statewide_leto/leto.json", "Artemis_data/runs/fl_v4_statewide_leto/leto.json"),
])
def test_repo_data_paths_resolve_through_repo_data_renames(path, remote):
    assert _in_bucket(data_access.repo_root() / path) == remote


def test_every_repo_data_rename_lands_inside_a_group():
    for source, target in data_access.data_paths()["r2"]["repo_data_renames"].items():
        assert not source.startswith("data/"), source  # keys are relative to <repo>/data
        assert target.split("/")[0] in GROUPS, target


@pytest.mark.production_data
@pytest.mark.skipif(not data_access.r2_available(), reason="no R2 credentials in the environment")
@pytest.mark.parametrize("path", DECLARED)
def test_every_declared_path_is_in_the_bucket(path):
    assert data_access.stat(path) is not None or data_access.list_remote(path), \
        data_access.remote_url(path)
