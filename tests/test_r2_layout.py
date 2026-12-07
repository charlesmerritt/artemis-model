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


def test_every_retired_path_names_a_home_inside_a_group():
    retired = data_access.data_paths()["r2"]["retired"]
    assert retired["delete_after"]
    for old, new in retired["moves"].items():
        assert old.split("/")[0] not in GROUPS, old
        assert new.split("/")[0] in GROUPS, new


@pytest.mark.production_data
@pytest.mark.skipif(not data_access.r2_available(), reason="no R2 credentials in the environment")
@pytest.mark.parametrize("path", DECLARED)
def test_every_declared_path_is_in_the_bucket(path):
    assert data_access.stat(path) is not None or data_access.list_remote(path), \
        data_access.remote_url(path)
