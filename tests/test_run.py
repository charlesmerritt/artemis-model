"""The ARTEMIS runner: a run directory's stands, through the library, to a scheduled plan."""

import json
import sqlite3
import stat

import pandas as pd
import pytest

from pipeline import run
from pipeline.s3_management import annealer
from pipeline.s4_fvs import trajectory_library as tl

CUT = "pine_plantation_short_rotation"


@pytest.fixture(autouse=True)
def _fresh_stand_lookups():
    """The annealer's cache outlives a test's frames, and a new frame can reuse an old one's id (#126)."""
    annealer._LOOKUPS.clear()


def _stands():
    return pd.DataFrame({
        "unit_id": ["a", "b", "r"], "PLT_CN": ["1234567890123456789", "2", "2"],
        "county": ["Baker"] * 3, "owner_class": ["corporate"] * 3, "OWN_CODE": [4, 4, 4],
        "FORTYPCD": [161, 161, 161], "forest_branch": ["pine"] * 3, "stand_age": [30, 30, 30],
        "acres": [1.0, 1.0, 1.0], "unit_class": ["managed", "managed", "riparian"],
    })


def _write_scheduled_run_dir(d, counties=None):
    """A run directory after the library stage: two options per managed stand."""
    stands = _stands()
    if counties:                       # one stand per county: two more like b
        more = stands.iloc[[1, 1]].assign(unit_id=["s", "u"])
        stands = pd.concat([stands, more], ignore_index=True).assign(county=counties)
    stands.to_csv(d / run.STANDS, index=False)
    rows, cycles = [], []
    for unit, plt in zip(stands["unit_id"], stands["PLT_CN"]):
        options = ["no_management"] if unit == "r" else ["no_management", CUT]
        for presc in options:
            rows.append({"unit_id": unit, "PLT_CN": plt, "prescription": presc,
                         "base_prescription": presc, "run_hash": f"{plt}-{presc}"})
    for plt, cut_cycle in [("1234567890123456789", 1), ("2", 2)]:
        for presc in ["no_management", CUT]:
            for cycle in range(0, 12):
                removed = 100.0 if presc == CUT and cycle == cut_cycle else 0.0
                cycles.append({"run_hash": f"{plt}-{presc}", "PLT_CN": plt, "cycle": cycle,
                               "calendar_year": 2022 + 5 * cycle, "Age": 30, "BA": 100.0,
                               "MCuFt": 1000.0, "removed_merch_cuft_per_ac": removed})
    pd.DataFrame(rows).to_csv(d / run.LIBRARY, index=False)
    pd.DataFrame(cycles).to_csv(d / run.CYCLES, index=False)


def test_read_stands_rejects_a_run_dir_missing_a_contract_column(tmp_path):
    _stands().drop(columns="forest_branch").to_csv(tmp_path / run.STANDS, index=False)

    with pytest.raises(ValueError, match="forest_branch"):
        run.read_stands(tmp_path)


def test_read_stands_keeps_control_numbers_exact(tmp_path):
    _stands().to_csv(tmp_path / run.STANDS, index=False)

    assert run.read_stands(tmp_path)["PLT_CN"].tolist()[0] == "1234567890123456789"


def test_the_library_stage_writes_the_library_and_records_failed_runs(tmp_path):
    _stands().to_csv(tmp_path / run.STANDS, index=False)
    _write_plot_inventory(tmp_path, diameter=6.0)
    fake = working_fvs(tmp_path, fails_on="1234567890123456789")

    run.main(["library", str(tmp_path), "--workers", "1", "--fvs-bin", str(fake)])

    lib = pd.read_csv(tmp_path / run.LIBRARY, dtype={"PLT_CN": str})
    assert lib.loc[lib["unit_id"] == "r", "prescription"].tolist() == ["no_management"]
    failures = pd.read_csv(tmp_path / run.FAILURES)
    failed = lib["PLT_CN"] == "1234567890123456789"
    assert set(failures["run_hash"]) == set(lib.loc[failed, "run_hash"])
    assert set(pd.read_csv(tmp_path / run.CYCLES)["run_hash"]) == set(lib.loc[~failed, "run_hash"])


def test_the_library_stage_exits_with_an_error_when_every_fvs_run_fails(tmp_path):
    _stands().to_csv(tmp_path / run.STANDS, index=False)
    _write_plot_inventory(tmp_path, diameter=6.0)

    with pytest.raises(SystemExit) as stop:
        run.main(["library", str(tmp_path), "--workers", "1",
                  "--fvs-bin", str(_failing_fvs(tmp_path))])

    assert str(stop.value).startswith("error: FVS is not working")   # a message exits with 1


def test_the_library_stage_names_a_missing_fvs_program_before_enumerating(tmp_path):
    _stands().to_csv(tmp_path / run.STANDS, index=False)
    _write_plot_inventory(tmp_path, diameter=6.0)

    with pytest.raises(SystemExit) as stop:
        run.main(["library", str(tmp_path), "--fvs-bin", str(tmp_path / "nowhere")])

    assert str(stop.value).startswith(f"error: no FVS program at {tmp_path / 'nowhere'}")
    assert not (tmp_path / run.LIBRARY).exists()


def _write_plot_inventory(d, diameter):
    with sqlite3.connect(d / run.FVS_DATA) as con:
        con.execute("drop table if exists FVS_StandInit_Plot")
        con.execute("drop table if exists FVS_TreeInit_Plot")
        con.execute("create table FVS_StandInit_Plot (STAND_CN text, AGE int)")
        con.execute("create table FVS_TreeInit_Plot (STAND_CN text, SPECIES text, HISTORY int, "
                    "TREE_COUNT real, DIAMETER real)")
        con.executemany("insert into FVS_StandInit_Plot values (?, 30)", [("1234567890123456789",), ("2",)])
        con.executemany("insert into FVS_TreeInit_Plot values (?, '131', 1, 100.0, ?)",
                        [("1234567890123456789", 8.0), ("2", diameter)])


def working_fvs(d, fails_on="no keyfile says this"):
    """A stand-in FVSsn that writes a complete summary, but stops on keyfiles naming ``fails_on``."""
    fake = d / "FVSsn"
    fake.write_text(f"""#!/usr/bin/env python3
import sqlite3, sys
if {fails_on!r} in open("run.key").read():
    sys.exit(2)
con = sqlite3.connect("FVS_Out.db")
con.execute("CREATE TABLE FVS_Summary2 (Year INT, RmvCode INT, Age INT, BA REAL, MCuFt REAL,"
            " RTpa REAL, RTCuFt REAL, RMCuFt REAL, RBdFt REAL)")
for c in range({tl.NUM_CYCLE + 1}):
    con.execute("INSERT INTO FVS_Summary2 VALUES (?,0,30,50,1000,0,0,0,0)", ({tl.INV_YEAR} + 5 * c,))
con.commit()
""")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    return fake


def _failing_fvs(d):
    fake = d / "FVSsn"
    fake.write_text("#!/bin/sh\nexit 2\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    return fake


def test_rebuilding_the_inventory_gives_only_the_changed_plots_new_fvs_runs(tmp_path):
    _stands().to_csv(tmp_path / run.STANDS, index=False)
    fake = working_fvs(tmp_path)

    def run_hashes():
        run.main(["library", str(tmp_path), "--workers", "1", "--fvs-bin", str(fake)])
        lib = pd.read_csv(tmp_path / run.LIBRARY, dtype={"PLT_CN": str})
        return {plt: set(g["run_hash"]) for plt, g in lib.groupby("PLT_CN")}

    _write_plot_inventory(tmp_path, diameter=6.0)
    before = run_hashes()
    _write_plot_inventory(tmp_path, diameter=7.0)     # plot 2's trees change, its keyfiles don't
    after = run_hashes()

    assert after["1234567890123456789"] == before["1234567890123456789"]
    assert after["2"].isdisjoint(before["2"])


def test_the_pilot_landscape_writes_the_best_plan_and_its_summary(tmp_path):
    pilot = ["Baker", "Columbia", "Hamilton", "Suwannee", "Union"]
    _write_scheduled_run_dir(tmp_path, pilot)

    run.main(["schedule", str(tmp_path), "--partition", "none", "--restarts", "2", "--workers", "1"])

    plan = pd.read_csv(tmp_path / run.PLAN, dtype={"PLT_CN": str})
    summary = json.loads((tmp_path / run.SUMMARY).read_text())
    assert set(plan["stand_id"]) == {"a", "b", "r", "s", "u"}
    assert plan.loc[plan["stand_id"] == "r", "prescription"].item() == "no_management"
    assert summary["stands"] == 5 and summary["restarts"] == 2
    assert summary["objective_best"] <= summary["objective_greedy"]
    assert (tmp_path / run.DEVIATION).exists() and (tmp_path / run.SEEDS).exists()


def _pilot(d, counties, fips):
    """Give the three stands of a run directory these counties."""
    stands = pd.read_csv(d / run.STANDS, dtype=run.ID_DTYPES)
    stands.assign(county=counties, county_fips=fips).to_csv(d / run.STANDS, index=False)


@pytest.mark.parametrize("counties, fips", [
    (["Liberty"] * 3, ["12077"] * 3),                                   # outside the pilot
    (["Baker"] * 3, ["12003"] * 3),                                     # part of it
    (["Baker", "Columbia", "Union"], ["13007", "13069", "13291"])])     # Georgia's namesakes
def test_the_pilot_landscape_refuses_any_other_area(tmp_path, counties, fips):
    _write_scheduled_run_dir(tmp_path)
    _pilot(tmp_path, counties, fips)

    with pytest.raises(SystemExit) as stop:
        run.main(["schedule", str(tmp_path), "--partition", "none", "--restarts", "1"])

    assert str(stop.value).startswith("error: --partition none only reproduces the five-county")
    assert not (tmp_path / run.PLAN).exists()


@pytest.mark.parametrize("flag", [["--targets", "t.csv"], ["--unit", "1"],
                                  ["--target-period", "2022"]])
def test_the_pilot_landscape_takes_no_other_targets(tmp_path, capsys, flag):
    with pytest.raises(SystemExit) as stop:
        run.main(["schedule", str(tmp_path), "--partition", "none", *flag])

    assert stop.value.code == 2
    assert "against its own targets" in capsys.readouterr().err


def test_the_inventory_layout_picks_the_keyfile_tables():
    assert run.InventoryLayout.PLOT.tables is tl.PLOT_TABLES
    assert run.InventoryLayout.LETO.tables is tl.LETO_TABLES
