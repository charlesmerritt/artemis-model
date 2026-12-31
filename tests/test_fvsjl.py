"""The FVSjl engine: its worker's protocol, crashes and hangs, and its place in `run_fvs`.

A small Python script stands in for Julia; the last test runs the real one where it is installed.
"""

import os
import shutil
import sqlite3
import sys

import pandas as pd
import pytest

from pipeline import run
from pipeline.s4_fvs import fvsjl
from pipeline.s4_fvs import trajectory_library as tl
from pipeline.s4_fvs.fvsjl import FvsCannotRun, FvsEngineKind, FvsjlInstall

ROWS = ";".join(f"{2022 + 5 * c},0,{30 + 5 * c},90.123456789,1000.5,0.0" for c in range(12))

FAKE = """#!{python}
import os, signal, sys, time
from pathlib import Path
jobs, db, scratch = sys.argv[-3:]
state = Path({state!r})
open(state / "starts", "a").write("x")
print("noise for the log", file=sys.stderr)
def say(*parts):
    print(*parts, sep="\\t", flush=True)
for line in Path(jobs).read_text().splitlines():
    h, key = line.split("\\t")
    text = Path(key).read_text()
    say("S", h)
    if text == "crash" or (text == "crash once" and not (state / h).exists()):
        (state / h).touch()
        os.kill(os.getpid(), signal.SIGSEGV)
    if text == "hang":
        time.sleep(60)
    if text == "bad":
        say("E", h, "FVS stop code 20")
    elif text == "short":
        say("R", h, {rows!r}.rsplit(";", 1)[0])
    else:
        say("R", h, {rows!r})
"""


@pytest.fixture
def paths(tmp_path):
    project = tmp_path / "FVSjl"
    (project / "src").mkdir(parents=True)
    (project / "src/FVSjl.jl").touch()
    (project / "Project.toml").write_text('name = "FVSjl"\nversion = "0.4.1"\n')
    julia = tmp_path / "julia"
    julia.write_text(FAKE.format(python=sys.executable, state=str(tmp_path), rows=ROWS))
    julia.chmod(0o755)
    data_db = tmp_path / "FVS_Data.db"
    data_db.touch()
    (tmp_path / "work").mkdir()
    return tl.RunPaths(work=tmp_path / "work", data_db=data_db, engine=FvsEngineKind.FVSJL,
                       fvsjl=FvsjlInstall(project, str(julia)))


def _run(paths, keyfiles):
    tl.run_fvs(keyfiles, {h: "1234567890123456789" for h in keyfiles}, paths, workers=2)
    failed = pd.read_csv(paths.failures) if paths.failures.exists() else pd.DataFrame()
    return tl._read_cycles(paths.cycles), dict(failed.to_numpy())


def test_rows_become_the_same_cycle_table_and_failures_are_recorded(paths):
    cycles, failed = _run(paths, {"h1": "good", "h2": "bad", "h3": "short", "h4": "good"})

    assert list(cycles.columns) == tl.CYCLE_COLUMNS
    assert cycles.groupby("run_hash").size().to_dict() == {"h1": 12, "h4": 12}
    assert set(cycles["PLT_CN"]) == {"1234567890123456789"} and cycles["BA"].iloc[0] == 90.123456789
    assert failed == {"h2": "FVS stop code 20", "h3": "incomplete cycle grid"}
    assert "noise" in paths.fvsjl_log.read_text()


def test_a_crash_reruns_what_had_not_finished(paths, tmp_path):
    cycles, failed = _run(paths, {"h1": "good", "h2": "crash once", "h3": "good"})

    assert set(cycles["run_hash"]) == {"h1", "h2", "h3"} and not failed
    assert (tmp_path / "starts").read_text() == "xx"


def test_several_processes_share_the_runs_and_a_crash_costs_only_its_own(paths, tmp_path, monkeypatch):
    monkeypatch.setattr(fvsjl, "RUNS_PER_PROCESS", 3)
    monkeypatch.setattr(fvsjl, "THREADS_PER_PROCESS", 1)
    keyfiles = {f"h{i}": "good" for i in range(5)} | {"h5": "crash once"}

    cycles, failed = _run(paths, keyfiles)

    assert cycles.groupby("run_hash").size().to_dict() == {h: 12 for h in keyfiles} and not failed
    assert (tmp_path / "starts").read_text() == "xxx"        # two processes, one of them twice


def test_a_run_that_always_crashes_is_given_up_and_the_rest_finish(paths):
    cycles, failed = _run(paths, {"h1": "good", "h2": "crash", "h3": "good"})

    assert set(cycles["run_hash"]) == {"h1", "h3"}
    assert failed == {"h2": "FVSjl crashed 2 times while running it"}


def test_a_worker_that_falls_silent_is_stopped(paths, tmp_path):
    key = tmp_path / "h.key"
    key.write_text("hang")

    results = list(fvsjl.run_jobs([("h", key)], paths.data_db, paths.fvsjl, 1, tmp_path / "log",
                                  silence=0.5))

    assert results == [("h", "FVSjl crashed 2 times while running it", [])]


def test_a_worker_that_never_starts_a_run_stops_the_library(paths, tmp_path):
    (tmp_path / "julia").write_text("#!/bin/sh\nexit 1\n")

    with pytest.raises(FvsCannotRun, match="before its first run"):
        _run(paths, {"h1": "good"})


def test_an_engine_that_fails_every_trial_run_stops_the_library(paths):
    with pytest.raises(FvsCannotRun, match="first 5 of 9"):
        _run(paths, {f"h{i}": "bad" for i in range(9)})


def test_a_missing_install_names_the_settings(tmp_path, monkeypatch):
    monkeypatch.delenv("FVSJL_PROJECT", raising=False)
    with pytest.raises(FvsCannotRun, match="FVSJL_PROJECT"):
        FvsjlInstall.from_environment().check()


def test_the_engines_never_share_a_run_hash_and_fvssn_keeps_its_own(paths):
    stands = pd.DataFrame([{"unit_id": "u", "PLT_CN": "1", "stand_age": 30, "unit_class":
                            "riparian", "owner_class": "corporate", "forest_branch": "pine"}])

    def run_hash(**kw):
        return tl.enumerate_library(tl.OPEN_LIBRARY, stands, {}, {}, **kw)["run_hash"].item()

    assert paths.engine_tag() == "fvsjl 0.4.1"
    assert tl.RunPaths(paths.work, paths.data_db).engine_tag() == ""
    assert run_hash(engine_tag="") == run_hash()
    assert run_hash(engine_tag=paths.engine_tag()) != run_hash()


@pytest.mark.parametrize("options, engine", [
    ([], FvsEngineKind.FVSJL),
    (["--engine", "fvssn_fortran"], FvsEngineKind.FVSSN_FORTRAN),
    (["--fvs-bin", "FVSsn"], FvsEngineKind.FVSSN_FORTRAN)])
def test_fvsjl_is_the_default_unless_an_fvssn_is_named(monkeypatch, options, engine):
    used = []
    monkeypatch.setattr(run, "build_library", lambda *args: used.append(args[-1]))

    run.main(["library", "somewhere", *options])

    assert used == [engine]


def test_an_fvssn_program_is_refused_for_fvsjl(capsys):
    with pytest.raises(SystemExit):
        run.main(["library", "somewhere", "--engine", "fvsjl", "--fvs-bin", "FVSsn"])

    assert "does not run it" in capsys.readouterr().err


@pytest.mark.skipif(not os.environ.get("FVSJL_PROJECT") or
                    shutil.which(os.environ.get("JULIA", "julia")) is None,
                    reason="FVSjl is not installed (FVSJL_PROJECT, JULIA)")
def test_the_real_worker_grows_and_cuts_a_stand(tmp_path):
    data_db = tmp_path / "FVS_Data.db"
    with sqlite3.connect(data_db) as con:
        pd.DataFrame([{"STAND_CN": "77", "STAND_ID": "77", "VARIANT": "SN", "INV_YEAR": 2022,
                       "LOCATION": 80500, "PV_CODE": "232BC", "AGE": 20, "ASPECT": 0, "SLOPE": 0,
                       "ELEVFT": 100, "BASAL_AREA_FACTOR": 0, "INV_PLOT_SIZE": 1,
                       "BRK_DBH": 999, "NUM_PLOTS": 1, "SITE_SPECIES": "131", "SITE_INDEX": 80,
                       "STATE": 12, "COUNTY": 3}]).to_sql("FVS_StandInit", con, index=False)
        pd.DataFrame([{"STAND_CN": "77", "STAND_ID": "77", "PLOT_ID": 1, "TREE_ID": i,
                       "TREE_COUNT": 40.0, "HISTORY": 1, "SPECIES": "131", "DIAMETER": 6.0 + i,
                       "HT": 45.0 + i, "CRRATIO": 40} for i in range(6)]
                     ).to_sql("FVS_TreeInit", con, index=False)
    cut = tl.render("77", "thin", [tl.Entry(tl.ThinDBH(2032, 1.0))], tables=tl.LETO_TABLES)
    grow = tl.render("77", "none", [], tables=tl.LETO_TABLES)
    paths = tl.RunPaths(work=tmp_path, data_db=data_db, engine=FvsEngineKind.FVSJL)

    tl.run_fvs({"cut": cut, "grow": grow}, {"cut": "77", "grow": "77"}, paths, workers=2)

    c = tl._read_cycles(paths.cycles).set_index(["run_hash", "calendar_year"])
    assert c.loc[("grow", 2072), "BA"] > c.loc[("grow", 2022), "BA"] > 0
    assert c.loc[("cut", 2032), "removed_merch_cuft_per_ac"] > 0
    assert c.loc[("cut", 2032), "BA"] == 0
