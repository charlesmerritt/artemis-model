"""The ARTEMIS runner: a run directory's stands, through the library, to a scheduled plan."""

import json
import sqlite3
import stat

import pandas as pd
import pytest

from pipeline import run
from pipeline.s4_fvs import trajectory_library as tl

CUT = "pine_plantation_short_rotation"


def _stands():
    return pd.DataFrame({
        "unit_id": ["a", "b", "r"], "PLT_CN": ["1234567890123456789", "2", "2"],
        "county": ["Baker"] * 3, "owner_class": ["corporate"] * 3, "OWN_CODE": [4, 4, 4],
        "FORTYPCD": [161, 161, 161], "forest_branch": ["pine"] * 3, "stand_age": [30, 30, 30],
        "acres": [1.0, 1.0, 1.0], "unit_class": ["managed", "managed", "riparian"],
    })


def _write_scheduled_run_dir(d):
    """A run directory after the library stage: two options per managed stand."""
    stands = _stands()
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
    fake = _failing_fvs(tmp_path)

    run.main(["library", str(tmp_path), "--workers", "1", "--fvs-bin", str(fake)])

    lib = pd.read_csv(tmp_path / run.LIBRARY, dtype={"PLT_CN": str})
    assert lib.loc[lib["unit_id"] == "r", "prescription"].tolist() == ["no_management"]
    failures = pd.read_csv(tmp_path / run.FAILURES)
    assert set(failures["run_hash"]) == set(lib["run_hash"])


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


def _failing_fvs(d):
    fake = d / "FVSsn"
    fake.write_text("#!/bin/sh\nexit 2\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    return fake


def test_rebuilding_the_inventory_gives_only_the_changed_plots_new_fvs_runs(tmp_path):
    _stands().to_csv(tmp_path / run.STANDS, index=False)
    fake = _failing_fvs(tmp_path)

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


def test_the_schedule_stage_writes_the_best_plan_and_its_summary(tmp_path):
    _write_scheduled_run_dir(tmp_path)

    run.main(["schedule", str(tmp_path), "--restarts", "2", "--workers", "1"])

    plan = pd.read_csv(tmp_path / run.PLAN, dtype={"PLT_CN": str})
    summary = json.loads((tmp_path / run.SUMMARY).read_text())
    assert set(plan["stand_id"]) == {"a", "b", "r"}
    assert plan.loc[plan["stand_id"] == "r", "prescription"].item() == "no_management"
    assert summary["stands"] == 3 and summary["restarts"] == 2
    assert summary["objective_best"] <= summary["objective_greedy"]
    assert (tmp_path / run.DEVIATION).exists() and (tmp_path / run.SEEDS).exists()


def test_the_inventory_layout_picks_the_keyfile_tables():
    assert run.InventoryLayout.PLOT.tables is tl.PLOT_TABLES
    assert run.InventoryLayout.LETO.tables is tl.LETO_TABLES


# ── the QA suite, from the runner ───────────────────────────────────────────────────────


def test_a_library_that_ends_checks_itself(tmp_path):
    _stands().to_csv(tmp_path / run.STANDS, index=False)
    _write_plot_inventory(tmp_path, diameter=6.0)

    run.main(["library", str(tmp_path), "--workers", "1", "--fvs-bin", str(_failing_fvs(tmp_path))])

    checks = pd.read_csv(tmp_path / "qa" / "library" / "checks.csv").set_index("check")
    assert checks.loc["failed_run_pct", ["status", "value"]].tolist() == ["fail", 100.0]
    assert checks.loc["grow_only_cutting_options", "status"] == "pass"
    assert not (tmp_path / "qa" / "schedule").exists()


def test_the_qa_command_checks_every_stage(tmp_path):
    _write_scheduled_run_dir(tmp_path)

    run.main(["qa", str(tmp_path)])

    checks = pd.read_csv(tmp_path / "qa" / "checks.csv").set_index("check")
    assert set(checks["stage"]) == {"leto", "library", "schedule", "outputs"}
    assert checks.loc["grow_only_cutting_options", "status"] == "pass"
    assert checks.loc["growth_to_fia", "status"] == "not_checked"


def test_a_schedule_that_writes_a_plan_checks_itself_and_drops_the_old_outputs_checks(
        tmp_path, monkeypatch):
    _write_scheduled_run_dir(tmp_path)
    old = tmp_path / "qa" / "outputs" / "checks.csv"
    old.parent.mkdir(parents=True)
    old.write_text("check,passed\nold,True\n")
    monkeypatch.setattr(run, "schedule", lambda run_dir, *_a, **_k: pd.DataFrame(
        {"stand_id": ["a", "b"]}).to_csv(run_dir / run.PLAN, index=False))

    run.main(["schedule", str(tmp_path)])

    checks = pd.read_csv(tmp_path / "qa" / "schedule" / "checks.csv").set_index("check")
    assert checks.loc["stands_not_planned", ["status", "note"]].tolist() == ["fail", "r"]
    assert not old.exists()


def test_a_schedule_that_leaves_the_plan_alone_leaves_its_checks_alone(tmp_path, monkeypatch):
    _write_scheduled_run_dir(tmp_path)
    monkeypatch.setattr(run, "schedule", lambda *_a, **_k: None)

    run.main(["schedule", str(tmp_path)])

    assert not (tmp_path / "qa").exists()


def test_a_suite_that_breaks_does_not_break_the_stage(tmp_path, monkeypatch):
    from pipeline import qa_suite
    _write_scheduled_run_dir(tmp_path)
    monkeypatch.setattr(run, "build_library", lambda *_a, **_k: None)
    monkeypatch.setattr(qa_suite, "write", lambda *_a, **_k: 1 / 0)

    run.main(["library", str(tmp_path)])


def test_leto_checks_itself_when_it_ends(tmp_path, monkeypatch):
    _write_scheduled_run_dir(tmp_path)
    monkeypatch.setattr(run, "run_leto_stage", lambda args: None)

    run.main(["leto", str(tmp_path), "--repair", str(tmp_path)])

    checks = pd.read_csv(tmp_path / "qa" / "leto" / "checks.csv").set_index("check")
    assert checks.loc["repeated_unit_ids", "status"] == "pass"
