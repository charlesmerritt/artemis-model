"""A failed or interrupted R2 fetch never leaves a copy that looks complete."""

import os
import stat

import pytest

from pipeline import data_access as da

FAKE_RCLONE = """#!/bin/sh
case "$1" in
  listremotes) echo "r2:" ;;
  lsf) echo "a00000001.gdbtable" ;;
  size) echo '{"count": 2, "bytes": 1000}' ;;
  lsjson) echo '{"IsDir": false, "Size": 10, "Name": "f"}' ;;
  copy) mkdir -p "$3"; echo part > "$3/a00000001.gdbtable"; [ -z "$FAIL" ] || exit 1 ;;
  copyto) echo part > "$3"; [ -z "$FAIL" ] || exit 1 ;;
esac
"""


@pytest.fixture
def fake_rclone(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "rclone"
    exe.write_text(FAKE_RCLONE)
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    for name in da.REQUIRED_ENV_VARS:
        monkeypatch.setenv(name, "stand-in")
    monkeypatch.delenv("ARTEMIS_R2_FALLBACK", raising=False)
    monkeypatch.delenv("FAIL", raising=False)
    da.r2_available.cache_clear()      # cached per process; another test may have filled it
    yield monkeypatch
    da.r2_available.cache_clear()


DECLARED_DIR = "/mnt/d/BdyAdm_LSRS_AdministrativeForest.gdb"
DECLARED_FILE = "/mnt/d/county_p010g.shp_nt00934/countyp010g.dbf"


def test_a_directory_mirror_lands_whole(fake_rclone, tmp_path):
    dest = tmp_path / "cache" / "x.gdb"
    assert da.ensure_local_dir(DECLARED_DIR, dest=dest) == dest
    assert (dest / "a00000001.gdbtable").exists()
    assert not list(dest.parent.glob("*.partial-*"))


def test_a_failed_directory_mirror_leaves_nothing_that_looks_complete(fake_rclone, tmp_path):
    fake_rclone.setenv("FAIL", "1")
    dest = tmp_path / "cache" / "x.gdb"
    assert da.ensure_local_dir(DECLARED_DIR, dest=dest) is None
    assert not dest.exists()
    assert not list(dest.parent.glob("*.partial-*"))
    fake_rclone.delenv("FAIL")
    assert da.ensure_local_dir(DECLARED_DIR, dest=dest) == dest     # the retry fetches it


def test_a_failed_file_fetch_leaves_no_file(fake_rclone, tmp_path):
    fake_rclone.setenv("FAIL", "1")
    dest = tmp_path / "cache" / "f.dbf"
    assert da.ensure_local(DECLARED_FILE, dest=dest) is None
    assert not dest.exists()
    assert not list(dest.parent.glob("*.partial-*"))


def test_a_file_fetch_lands_whole(fake_rclone, tmp_path):
    dest = tmp_path / "cache" / "f.dbf"
    assert da.ensure_local(DECLARED_FILE, dest=dest) == dest
    assert dest.read_text() == "part\n"


def test_a_dataset_one_same_named_level_down_is_found(tmp_path):
    outer = tmp_path / "x.gdb"
    (outer / "x.gdb").mkdir(parents=True)
    assert da.nested_candidates(outer)[1] == outer / "x.gdb"
