"""The QA suite (`pipeline.qa_suite`) on a run folder small enough to work out by hand: each
check passes on a good run, and catches the one thing it is there for."""

import json
import shutil
from pathlib import Path

import pandas as pd
import pytest

from pipeline import fia_evalid, qa_suite as qs
from pipeline.fia_evalid import Attribute
from pipeline.qa_checks import CHECKS, Status, load_limits

REPO = Path(__file__).resolve().parents[1]
FL5 = REPO / "experiments" / "2026-11-09_fl5-acceptance" / "outputs"
LONG_CN = "1234567890123456789"                  # 19 digits: a float64 would round it
CYCLES = 10                                      # so the horizon is 50 years
# unit: county, class, acres, prescription, removed per cycle, standing at the start and the end
UNITS = {"12001-1": ("12001", "managed", 100.0, "clearcut", 10.0, 1000.0, 1400.0),
         "12001-2": ("12001", "riparian", 50.0, "no_management", 0.0, 500.0, 600.0),
         "12003-1": ("12003", "managed", 50.0, "thin", 10.0, 500.0, 500.0)}
# FIA: the plan's own acres and stock, and the growth it implies: (2500 + 200 - 2000) / 50 a year
FIA = {Attribute.FOREST_AREA: (150.0, 50.0), Attribute.GROWING_STOCK: (1500.0, 500.0),
       Attribute.NET_GROWTH: (12.0, 2.0), Attribute.REMOVALS: (2.0, 2.0),
       Attribute.HARVEST_REMOVALS: (2.0, 2.0)}


@pytest.fixture
def run_dir(tmp_path, monkeypatch):
    d = tmp_path / "run"
    for sub in ("qa/leto", "qa/outputs", "outputs"):
        (d / sub).mkdir(parents=True)
    _stands().to_csv(d / qs.STANDS, index=False)
    options = [(u, p) for u, v in UNITS.items()
               for p in ("no_management", "thin") if p == "no_management" or v[1] == "managed"]
    pd.DataFrame([{"unit_id": u, "PLT_CN": LONG_CN, "prescription": p, "base_prescription": p,
                   "run_hash": f"{u}-{p}"} for u, p in options]).to_csv(d / qs.LIBRARY, index=False)
    pd.DataFrame([{"run_hash": f"{u}-{p}", "cycle": c} for u, p in options for c in range(2)]).to_csv(
        d / qs.CYCLES, index=False)
    pd.DataFrame(columns=["run_hash", "error"]).to_csv(d / qs.FAILURES, index=False)
    _plan().to_csv(d / qs.PLAN, index=False)
    _write_deviation(d, {})
    pd.DataFrame(columns=["dimension", "key"]).to_csv(d / qs.UNREACHABLE, index=False)
    _write_summary(d, scheduled=["1", "2"])
    _trajectories().to_csv(d / qs.TRAJECTORIES, index=False)
    pd.DataFrame({"county_fips": ["12001", "12003"], "drift_acres": [0.001, -0.002],
                  "deleted_speckle_acres": [1.0, 0.0], "parent_stand_acres": [151.0, 50.0]}).to_csv(
        d / qs.ACCOUNTING, index=False)
    pd.DataFrame({"scope": ["12001", "region"], "plots_missing_from_fia": [0, 0],
                  "acres_missing_from_fia": [0.0, 0.0], "acres_under_half_share": [9.0, 9.0],
                  "representative_share_acre_weighted": [0.7, 0.7]}).to_csv(d / qs.DONORS, index=False)
    _write_coverage(d, lost=0.0)
    monkeypatch.setattr(fia_evalid, "table_path", lambda state: tmp_path / f"fia_{state}.csv")
    _write_fia(tmp_path, FIA)
    return d


def _stands():
    return pd.DataFrame([{"unit_id": u, "PLT_CN": LONG_CN, "county_fips": v[0], "unit_class": v[1],
                          "acres": v[2], "stand_age": 30, "origin": "treemap", "tm_id": 500}
                         for u, v in UNITS.items()])


def _plan():
    return pd.DataFrame([{"stand_id": u, "PLT_CN": LONG_CN, "county_fips": v[0], "acres": v[2],
                          "survey_unit": "1", "total_removed_cuft": v[4] * CYCLES,
                          "ending_standing_cuft": v[6],
                          **{f"cuft_cycle_{c}": v[4] for c in range(1, CYCLES + 1)}}
                         for u, v in UNITS.items()])


def _trajectories():
    return pd.DataFrame([{"unit_id": u, "run_hash": u, "cycle": c, "owner_class": "family",
                          "unit_class": v[1], "acres": v[2], "Age": 30 + 5 * c, "activity": "none",
                          "standing_mcuft": v[5] if c == 0 else v[6],
                          "removed_cuft": 0.0 if c == 0 else v[4]}
                         for u, v in UNITS.items() for c in range(CYCLES + 1)])


SHARE = {"county": 10.0, "state_owner_group": 20.0, "survey_unit_owner_group": 10.0}


def _write_deviation(d, volumes):
    """Ten cycles on target, but for ``volumes``: ``{(level, key, cycle): volume}``. A cycle cuts 20."""
    rows = [{"level": level, "county_fips": key if level == "county" else None,
             "owner_group": None if level == "county" else "Private",
             "survey_unit": key if level == "survey_unit_owner_group" else None, "cycle": c,
             "target_cuft": SHARE[level], "volume_cuft": volumes.get((level, key, c), SHARE[level])}
            for level, key in (("county", "12001"), ("county", "12003"),
                               ("state_owner_group", "Private"), ("survey_unit_owner_group", "1"),
                               ("survey_unit_owner_group", "2"))
            for c in range(1, CYCLES + 1)]
    pd.DataFrame(rows).to_csv(d / qs.DEVIATION, index=False)


def _write_summary(d, scheduled, **more):
    (d / qs.SUMMARY).write_text(json.dumps(
        {"units_expected": ["1", "2"], "units_scheduled": scheduled, **more}))


def _write_coverage(d, lost):
    pd.DataFrame({"measure": ["planned_acres", "acres_without_a_cell", "units_without_a_cell"],
                  "value": [200.0, lost, 1.0]}).to_csv(d / qs.COVERAGE_QA, index=False)


def _write_fia(folder, by_attribute, state_scale=1.0):
    rows = []
    for attribute, values in by_attribute.items():
        rows += [{"geography": "county", "state_fips": "12", "county_fips": fips,
                  "attribute": attribute.value, "estimate": v, "se_pct": 9.0}
                 for fips, v in zip(("12001", "12003"), values)]
        rows.append({"geography": "state", "state_fips": "12", "county_fips": "",
                     "attribute": attribute.value, "estimate": sum(values) * state_scale, "se_pct": 1.0})
    pd.DataFrame(rows).to_csv(folder / "fia_12.csv", index=False)


def _edit(path, change):
    frame = pd.read_csv(path, dtype={"unit_id": str, "stand_id": str, "PLT_CN": str,
                                     "county_fips": str, "scope": str, "survey_unit": str})
    change(frame)
    frame.to_csv(path, index=False)


def _check(run_dir, name):
    spec = next(s for s in qs.SPECS if s.name == name)
    return next(c for c in qs.evaluate(qs.Run(run_dir), spec.stage, load_limits()) if c.check == name)


# ── the suite as a whole ───────────────────────────────────────────────────────────────


def test_every_check_has_limits_and_every_limit_a_check():
    limits = {(stage, name) for stage, checks in load_limits().items() for name in checks}

    assert limits == {(s.stage.value, s.name) for s in qs.SPECS}


def test_every_check_asks_a_question():
    assert all(qs.question(s).endswith(".") for s in qs.SPECS)


def test_a_good_run_passes_every_check(run_dir):
    found = {c.check: (c.status, c.note) for c in qs.write(run_dir)}

    assert len(found) == len(qs.SPECS)
    assert {n: s for n, s in found.items() if s[0] is not Status.PASS} == {
        "harvest_where_fia_has_none_pct": (Status.INFO, "")}


def test_an_empty_run_is_not_checked_never_a_pass(tmp_path):
    (tmp_path / "run").mkdir()

    checks = qs.write(tmp_path / "run")

    assert {c.status for c in checks} == {Status.NOT_CHECKED}
    assert all(c.note.startswith("needs ") for c in checks)


def test_a_check_that_cannot_run_fails_and_says_why(run_dir):
    _edit(run_dir / qs.ACCOUNTING, lambda f: f.drop(columns="drift_acres", inplace=True))

    found = _check(run_dir, "acre_drift")

    assert found.status is Status.FAIL and "drift_acres" in found.note


def test_a_state_without_an_fia_table_is_not_checked_and_the_command_is_named(run_dir, tmp_path):
    (tmp_path / "fia_12.csv").unlink()

    for name in ("growth_to_fia", "harvest_where_fia_has_none_pct"):
        found = _check(run_dir, name)
        assert found.status is Status.NOT_CHECKED and "fia-evalid --state 12" in found.note


def test_a_check_that_only_reports_cannot_fail_even_when_it_breaks(run_dir):
    _edit(run_dir / qs.TRAJECTORIES, lambda f: f.drop(columns="Age", inplace=True))

    assert _check(run_dir, "harvest_where_fia_has_none_pct").status is Status.NOT_CHECKED
    assert _check(run_dir, "growth_to_fia").status is Status.FAIL


@pytest.mark.parametrize("missing", [qs.STANDS, qs.LIBRARY])
def test_a_check_needs_every_one_of_its_files(run_dir, missing):
    (run_dir / missing).unlink()

    assert _check(run_dir, "stands_without_options").note == f"needs {missing}"


def test_a_run_folder_built_by_hand_is_not_checked_for_what_only_leto_writes(run_dir):
    _edit(run_dir / qs.STANDS, lambda f: f.drop(columns=["tm_id", "origin"], inplace=True))

    found = _check(run_dir, "young_plot_id_mismatches")

    assert (found.status, found.note) == (Status.NOT_CHECKED, "stands.csv has no tm_id, origin")


def test_an_empty_stands_table_never_passes(run_dir):
    _stands().iloc[:0].to_csv(run_dir / qs.STANDS, index=False)

    for name in ("repeated_unit_ids", "stands_without_age", "young_plot_id_mismatches",
                 "stands_without_options", "grow_only_cutting_options", "stands_not_planned"):
        assert _check(run_dir, name).status is Status.FAIL, name


def test_tables_read_in_pieces_count_every_piece(run_dir, monkeypatch):
    monkeypatch.setattr(qs, "CHUNK", 2)

    assert {c.status for c in qs.write(run_dir)} == {Status.PASS, Status.INFO}


@pytest.mark.parametrize("name", [s.value for s in qs.Stage])
def test_a_report_never_lands_on_a_run_named_like_a_stage(run_dir, name):
    run = run_dir.rename(run_dir.with_name(name))
    before = {p: p.read_bytes() for p in run.rglob("*") if p.is_file()}

    with pytest.raises(ValueError, match="already holds files"):
        qs.write(run, run.parent)

    assert {p: p.read_bytes() for p in run.rglob("*") if p.is_file()} == before


def test_a_link_from_a_report_folder_into_the_run_is_refused(run_dir, tmp_path):
    qs.write(run_dir, tmp_path / "out")
    shutil.rmtree(tmp_path / "out" / "schedule")
    (tmp_path / "out" / "schedule").symlink_to(run_dir)

    with pytest.raises(ValueError, match="holds a link"):
        qs.write(run_dir, tmp_path / "out")
    assert (run_dir / qs.DEVIATION).exists()


def test_a_report_elsewhere_still_shows_the_young_plot_checks(run_dir, tmp_path):
    (run_dir / "qa" / "young_plots").mkdir()
    pd.DataFrame({"check": ["ids_join"], "passed": [False]}).to_csv(
        run_dir / "qa" / "young_plots" / CHECKS, index=False)

    checks = qs.write(run_dir, tmp_path / "out")

    assert [c.check for c in checks if c.status is Status.FAIL] == ["ids_join"]


def test_a_suite_that_breaks_leaves_no_old_verdict_behind(run_dir, monkeypatch):
    qs.write(run_dir)
    monkeypatch.setattr(qs, "load_limits", lambda: 1 / 0)

    qs.after_stage(run_dir, qs.Stage.LIBRARY)

    left = {str(p.relative_to(run_dir / "qa")) for p in (run_dir / "qa").rglob(CHECKS)}
    assert left == {f"leto/{CHECKS}"}
    assert not list((run_dir / "qa").rglob("index.html"))


def test_a_shortened_checks_file_is_not_a_full_set(run_dir):
    qs.write(run_dir)
    _edit(run_dir / "qa" / "leto" / CHECKS, lambda f: f.drop(index=range(1, len(f)), inplace=True))

    checks = qs.write(run_dir, stages=[qs.Stage.OUTPUTS])

    leto = [c.status for c in checks if c.stage == "leto"]
    assert leto.count(Status.PASS) == 1 and set(leto) == {Status.PASS, Status.NOT_CHECKED}
    assert len(leto) == sum(s.stage is qs.Stage.LETO for s in qs.SPECS)


def test_a_table_that_is_gone_leaves_the_stages_report(run_dir):
    qs.write(run_dir)
    (run_dir / qs.UNREACHABLE).unlink()

    qs.write(run_dir)

    assert not (run_dir / "qa" / "schedule" / qs.UNREACHABLE).exists()


@pytest.mark.parametrize("inside", ["", "outputs", "qa/schedule"])
def test_reports_are_refused_inside_the_run_folder(run_dir, inside):
    before = {p: p.read_bytes() for p in run_dir.rglob("*") if p.is_file()}

    with pytest.raises(SystemExit, match="inside the run folder"):
        qs.main([str(run_dir), "--out", str(run_dir / inside)])

    assert {p: p.read_bytes() for p in run_dir.rglob("*") if p.is_file()} == before


def test_a_report_folder_used_again_drops_the_other_runs_checks(run_dir, tmp_path):
    other = shutil.copytree(run_dir, tmp_path / "other")
    qs.write(run_dir, tmp_path / "out")

    checks = qs.write(other, tmp_path / "out", stages=[qs.Stage.LETO])

    assert {c.stage for c in checks} == {"leto"}


def test_the_page_names_the_stages_without_checks_and_does_not_call_them_a_pass(run_dir):
    qs.write(run_dir, stages=[qs.Stage.LIBRARY])

    page = (run_dir / "qa" / "index.html").read_text()

    assert "run: not checked (4 pass). No checks yet: leto, schedule, outputs" in page


def test_the_pages_verdict_is_its_worst_check_and_a_stages_worst_come_first(run_dir):
    _edit(run_dir / qs.STANDS, lambda f: f.__setitem__("stand_age", None))

    checks = qs.write(run_dir)

    assert "run: fail (1 fail, " in (run_dir / "qa" / "index.html").read_text()
    assert next(c for c in checks if c.stage == "leto").check == "stands_without_age"


def test_checks_set_aside_by_a_failed_rerun_stay_off_the_page_and_young_plots_go_on_it(run_dir):
    for name in ("outputs.previous", "young_plots"):
        (run_dir / "qa" / name).mkdir()
        pd.DataFrame({"check": [name], "passed": [True]}).to_csv(run_dir / "qa" / name / CHECKS,
                                                                 index=False)

    assert {c.check for c in qs.write(run_dir)} - {s.name for s in qs.SPECS} == {"young_plots"}


def test_damaged_files_cost_their_own_check_and_not_the_page(run_dir):
    (run_dir / qs.RECONCILIATION).write_text("")
    (run_dir / "qa" / "young_plots").mkdir()
    (run_dir / "qa" / "young_plots" / CHECKS).write_text("")

    checks = qs.write(run_dir)

    assert [(c.stage, c.check) for c in checks if c.status is Status.FAIL] == [("young_plots", CHECKS)]
    assert (run_dir / "qa" / "schedule" / CHECKS).exists()
    assert {c.stage for c in checks} == {"young_plots", *(s.value for s in qs.Stage)}


def test_the_log_names_what_warns_and_what_was_not_checked(run_dir, caplog):
    _write_summary(run_dir, scheduled=["1"])
    (run_dir / qs.UNREACHABLE).unlink()

    with caplog.at_level("INFO"):
        qs.report(qs.write(run_dir))

    assert "WARN schedule survey_units_without_a_plan = 1 (warn above 0) 2" in caplog.text
    assert "not checked: schedule unreachable_targets" in caplog.text


def test_the_reports_go_where_asked_and_the_run_is_left_alone(run_dir, tmp_path):
    before = {p: p.read_bytes() for p in run_dir.rglob("*") if p.is_file()}

    qs.write(run_dir, tmp_path / "out")

    assert {p: p.read_bytes() for p in run_dir.rglob("*") if p.is_file()} == before
    page = (tmp_path / "out" / "index.html").read_text()
    assert "growth_to_fia" in page and 'href="schedule/index.html"' in page


def test_checking_one_stage_keeps_the_others_on_the_page(run_dir):
    qs.write(run_dir)
    _write_summary(run_dir, scheduled=["1"])

    checks = qs.write(run_dir, stages=[qs.Stage.SCHEDULE])

    assert {c.stage for c in checks} == {s.value for s in qs.Stage}
    assert [c.check for c in checks if c.status is Status.WARN] == ["survey_units_without_a_plan"]


def test_a_stage_that_ends_drops_the_checks_of_the_stages_after_it(run_dir):
    qs.write(run_dir)

    qs.after_stage(run_dir, qs.Stage.LIBRARY)

    kept = {p.parent.name for p in (run_dir / "qa").glob(f"*/{CHECKS}")}
    assert kept == {"leto", "library"}


def test_a_broken_suite_never_loses_a_finished_stage(run_dir, monkeypatch):
    monkeypatch.setattr(qs, "load_limits", lambda: 1 / 0)

    qs.after_stage(run_dir, qs.Stage.SCHEDULE)


def test_strict_exits_1_only_when_a_check_fails(run_dir):
    _write_summary(run_dir, scheduled=["1"])             # a warning
    qs.main([str(run_dir), "--strict"])
    _edit(run_dir / qs.STANDS, lambda f: f.__setitem__("stand_age", None))

    with pytest.raises(SystemExit) as stopped:
        qs.main([str(run_dir), "--strict"])
    assert stopped.value.code == 1


def test_strict_does_not_accept_a_run_with_nothing_to_check(tmp_path):
    (tmp_path / "run").mkdir()

    with pytest.raises(SystemExit) as stopped:
        qs.main([str(tmp_path / "run"), "--strict"])
    assert stopped.value.code == 1


# ── what each check is there to catch ──────────────────────────────────────────────────


def test_leto_checks_catch_lost_acres_and_poor_donors(run_dir):
    _edit(run_dir / qs.ACCOUNTING, lambda f: f.update(
        {"drift_acres": [0.0, -0.5], "deleted_speckle_acres": [10.0, 0.0]}))
    _edit(run_dir / qs.DONORS, lambda f: f.update(
        {"plots_missing_from_fia": [0, 2], "representative_share_acre_weighted": [0.7, 0.4]}))

    drift = _check(run_dir, "acre_drift")

    assert (drift.status, drift.value) == (Status.FAIL, 0.5) and "12003" in drift.note
    assert _check(run_dir, "deleted_speckle_pct").status is Status.WARN
    assert _check(run_dir, "donor_plots_missing").status is Status.WARN
    assert _check(run_dir, "representative_share").status is Status.WARN


def test_a_drift_over_the_stages_own_stop_fails_and_a_blank_one_is_not_skipped(run_dir):
    _edit(run_dir / qs.ACCOUNTING, lambda f: f.update({"drift_acres": [0.0, 0.2]}))
    assert _check(run_dir, "acre_drift").status is Status.FAIL

    _edit(run_dir / qs.ACCOUNTING, lambda f: f.__setitem__("drift_acres", [0.0, None]))
    found = _check(run_dir, "acre_drift")
    assert found.status is Status.FAIL and "1 of 2 drift_acres" in found.note


@pytest.mark.parametrize("name, file, column", [
    ("deleted_speckle_pct", qs.ACCOUNTING, "deleted_speckle_acres"),
    ("young_plot_id_mismatches", qs.STANDS, "origin"),
    ("grow_only_cutting_options", qs.STANDS, "unit_class"),
    ("grow_only_cutting_options", qs.LIBRARY, "base_prescription"),
    ("failed_run_pct", qs.LIBRARY, "run_hash"),
    ("county_horizon_deviation_pct", qs.DEVIATION, "volume_cuft"),
    ("owner_group_cycle_deviation_pct", qs.DEVIATION, "target_cuft"),
    ("county_horizon_deviation_pct", qs.DEVIATION, "county_fips"),
    ("plan_mismatch_pct", qs.PLAN, "total_removed_cuft"),
    ("plan_mismatch_pct", qs.PLAN, "cuft_cycle_1"),
    ("plan_mismatch_pct", qs.TRAJECTORIES, "removed_cuft")])
def test_one_blank_value_is_never_skipped(run_dir, name, file, column):
    def blank(frame):
        row = 1 if file == qs.TRAJECTORIES else 0            # its row 0 is the inventory year
        frame[column] = frame[column].astype(object).where(frame.index != row, None)
    _edit(run_dir / file, blank)

    found = _check(run_dir, name)

    assert found.status is Status.FAIL and "blank" in found.note


def test_a_value_that_is_no_number_fails_its_check_and_not_the_suite(run_dir):
    _edit(run_dir / qs.DONORS, lambda f: f.__setitem__("plots_missing_from_fia", ["0", "unknown"]))

    checks = qs.write(run_dir)

    assert [c.check for c in checks if c.status is Status.FAIL] == ["donor_plots_missing"]


def test_a_repeated_unit_id_is_named(run_dir):
    _edit(run_dir / qs.STANDS, lambda f: f.__setitem__("unit_id", ["12001-1", "12001-1", "12003-1"]))

    found = _check(run_dir, "repeated_unit_ids")

    assert (found.status, found.value, found.note) == (Status.FAIL, 1, "12001-1")


@pytest.mark.parametrize("change", [{"origin": ["young_plot", "treemap", "treemap"]},
                                    {"tm_id": [1_000_000, 500, 500]},
                                    {"tm_id": [None, 500, 500]}])
def test_a_young_plot_and_a_new_id_go_together(run_dir, change):
    _edit(run_dir / qs.STANDS, lambda f: [f.__setitem__(k, v) for k, v in change.items()])

    found = _check(run_dir, "young_plot_id_mismatches")

    assert (found.status, found.note) == (Status.FAIL, "12001-1")


def test_library_checks_catch_a_stand_without_options_and_a_cut_on_grow_only_land(run_dir):
    _edit(run_dir / qs.LIBRARY, lambda f: f.update(
        {"unit_id": f["unit_id"].replace({"12003-1": "12001-2"})}))

    assert _check(run_dir, "stands_without_options").note == "12003-1"
    assert _check(run_dir, "grow_only_cutting_options").note == "12001-2"


def test_non_timberland_is_grow_only_too(run_dir):
    _edit(run_dir / qs.STANDS, lambda f: f.__setitem__(
        "unit_class", ["non_timberland", "riparian", "managed"]))

    assert _check(run_dir, "grow_only_cutting_options").note == "12001-1"


def test_a_stand_whose_every_run_failed_has_no_option(run_dir):
    _edit(run_dir / qs.CYCLES, lambda f: f.drop(f.index[f["run_hash"].str.startswith("12003")],
                                                inplace=True))

    assert _check(run_dir, "stands_without_options").note == "12003-1"


def test_a_library_whose_every_run_failed_fails(run_dir):
    (run_dir / qs.CYCLES).unlink()
    runs = pd.read_csv(run_dir / qs.LIBRARY)["run_hash"]
    pd.DataFrame({"run_hash": runs, "error": "stop code 20"}).to_csv(run_dir / qs.FAILURES, index=False)

    assert (_check(run_dir, "failed_run_pct").status, _check(run_dir, "failed_run_pct").value) == (
        Status.FAIL, 100.0)
    assert _check(run_dir, "stands_without_options").value == 3


def test_a_failed_run_is_counted_once_and_an_unexplained_one_apart(run_dir):
    _edit(run_dir / qs.CYCLES, lambda f: f.drop(f.index[f["run_hash"].str.startswith("12003")],
                                                inplace=True))
    pd.DataFrame({"run_hash": ["12003-1-thin", "12001-1-thin", "an-older-librarys"],
                  "error": ["stop code -8"] * 3}).to_csv(run_dir / qs.FAILURES, index=False)

    failed, lost = _check(run_dir, "failed_run_pct"), _check(run_dir, "runs_unaccounted")

    assert (failed.status, failed.note) == (Status.FAIL, "1 of 5 runs")   # 12001-1-thin ran later
    assert (lost.status, lost.note) == (Status.FAIL, "12003-1-no_management")


def test_a_stand_left_out_of_the_plan_or_planned_twice_is_named(run_dir):
    _edit(run_dir / qs.PLAN, lambda f: f.__setitem__("stand_id", ["12001-1", "12001-2", "12001-2"]))

    assert _check(run_dir, "stands_not_planned").note == "12001-2, 12003-1"


def test_a_county_missing_from_the_plan_is_caught_unless_leto_was_not_asked_for_it(run_dir):
    _edit(run_dir / qs.PLAN, lambda f: f.drop(index=2, inplace=True))
    _write_summary(run_dir, scheduled=["1", "2"], counties_reported=["12001"])   # what is in the plan
    assert _check(run_dir, "stands_not_planned").status is Status.FAIL

    (run_dir / qs.LETO_RECORD).write_text(json.dumps({"report_counties": ["12001"]}))
    assert _check(run_dir, "stands_not_planned").status is Status.PASS


def test_a_planned_unit_that_is_no_stand_is_named(run_dir):
    _edit(run_dir / qs.STANDS, lambda f: f.drop(index=2, inplace=True))

    assert _check(run_dir, "stands_not_planned").note == "12003-1"


def test_a_survey_unit_without_stands_needs_no_plan(run_dir):
    _write_summary(run_dir, scheduled=["1"], units_without_stands=["2"])

    assert _check(run_dir, "survey_units_without_a_plan").status is Status.PASS


def test_a_single_landscapes_files_are_read_too(run_dir):
    (run_dir / qs.SUMMARY).write_text(json.dumps({"stands": 3}))
    pd.DataFrame({"dimension": ["county", "owner_group"], "key": ["Baker", "Private"], "cycle": [1, 1],
                  "volume_cuft": [90.0, 100.0], "target_cuft": [100.0, 100.0]}).to_csv(
        run_dir / qs.DEVIATION, index=False)
    _edit(run_dir / qs.PLAN, lambda f: f.drop(columns="county_fips", inplace=True))

    assert _check(run_dir, "survey_units_without_a_plan").status is Status.NOT_CHECKED
    assert _check(run_dir, "county_horizon_deviation_pct").note == "Baker: -10.0%"
    assert _check(run_dir, "survey_unit_horizon_deviation_pct").status is Status.NOT_CHECKED
    assert _check(run_dir, "growth_to_fia").status is Status.PASS


def test_a_run_that_reports_part_of_a_survey_unit_has_counties_only(run_dir):
    _edit(run_dir / qs.DEVIATION, lambda f: (f.drop(f.index[f["level"] != "county"], inplace=True),
                                             f.drop(columns=["owner_group", "survey_unit"], inplace=True)))

    assert _check(run_dir, "county_horizon_deviation_pct").status is Status.PASS
    assert _check(run_dir, "owner_group_cycle_deviation_pct").status is Status.NOT_CHECKED


def test_a_target_comparison_of_another_plan_or_short_of_land_is_caught(run_dir):
    _edit(run_dir / qs.DEVIATION, lambda f: f.drop(f.index[f["survey_unit"] == "2"], inplace=True))

    found = _check(run_dir, "deviation_file_mismatch_pct")

    assert (found.status, found.value, found.note) == (Status.FAIL, 50.0, "by survey_unit")


def test_a_target_file_without_a_row_is_no_pass(run_dir):
    _edit(run_dir / qs.DEVIATION, lambda f: f.drop(index=f.index, inplace=True))

    for spec in (s for s in qs.SPECS if qs.DEVIATION in s.needs):
        assert _check(run_dir, spec.name).status is Status.FAIL, spec.name


def test_errors_that_cancel_between_survey_units_are_caught(run_dir):
    _write_deviation(run_dir, {("survey_unit_owner_group", u, c): v for u, v in (("1", 20.0), ("2", 0.0))
                               for c in range(1, CYCLES + 1)})

    assert _check(run_dir, "owner_group_cycle_deviation_pct").status is Status.PASS
    found = _check(run_dir, "survey_unit_horizon_deviation_pct")
    assert (found.status, found.value) == (Status.FAIL, 100.0) and "Private" in found.note


def test_one_bad_cycle_shows_for_its_owner_group_and_a_county_only_over_the_horizon(run_dir):
    _write_deviation(run_dir, {("state_owner_group", "Private", 3): 14.0, ("county", "12003", 3): 0.0})

    group = _check(run_dir, "owner_group_cycle_deviation_pct")
    county = _check(run_dir, "county_horizon_deviation_pct")

    assert (group.status, group.note) == (Status.FAIL, "Private, cycle 3: -30.0%")
    assert (county.status, county.note) == (Status.WARN, "12003: -10.0%")
    assert _check(run_dir, "horizon_deviation_pct").value == pytest.approx(5.0)


def test_a_county_with_no_target_is_not_a_gap(run_dir):
    _edit(run_dir / qs.DEVIATION, lambda f: f.loc.__setitem__(
        (f["county_fips"] == "12003", "target_cuft"), 0.0))

    assert _check(run_dir, "county_horizon_deviation_pct").status is Status.PASS
    untargeted = _check(run_dir, "harvest_without_target_pct")
    assert (untargeted.status, untargeted.value, untargeted.note) == (Status.FAIL, 50.0, "county 12003")


def test_unreachable_targets_are_counted_by_cell_and_named_once(run_dir):
    pd.DataFrame({"dimension": ["county"] * 2, "key": ["12003"] * 2}).to_csv(
        run_dir / qs.UNREACHABLE, index=False)

    found = _check(run_dir, "unreachable_targets")

    assert (found.status, found.value, found.note) == (Status.WARN, 2, "county 12003")


def test_a_plan_made_after_the_outputs_does_not_match_them(run_dir):
    _edit(run_dir / qs.PLAN, lambda f: f.__setitem__("total_removed_cuft", f["total_removed_cuft"] * 2))

    found = _check(run_dir, "plan_mismatch_pct")

    assert (found.status, found.value) == (Status.FAIL, 50.0)


def test_a_plan_without_counties_is_still_checked_against_its_trajectories(run_dir):
    for name in (qs.PLAN, qs.STANDS):
        _edit(run_dir / name, lambda f: f.drop(columns="county_fips", inplace=True))

    assert _check(run_dir, "plan_mismatch_pct").status is Status.PASS
    assert _check(run_dir, "stands_not_planned").status is Status.PASS
    assert _check(run_dir, "growth_to_fia").note == "stands.csv has no county_fips"


def test_two_units_errors_do_not_cancel(run_dir):
    _edit(run_dir / qs.PLAN, lambda f: f.__setitem__("total_removed_cuft", [150.0, 0.0, 50.0]))

    assert _check(run_dir, "plan_mismatch_pct").value == pytest.approx(50.0)


def test_harvest_moved_between_cycles_does_not_match(run_dir):
    _edit(run_dir / qs.PLAN, lambda f: f.update({"cuft_cycle_1": f["cuft_cycle_1"] * 0,
                                                 "cuft_cycle_2": f["cuft_cycle_2"] * 2}))

    found = _check(run_dir, "plan_mismatch_pct")

    assert (found.status, found.value, found.note) == (Status.FAIL, 20.0, "by cycle")


def test_trajectories_that_cut_where_the_plan_does_not_never_match(run_dir):
    _edit(run_dir / qs.PLAN, lambda f: f.update({c: f[c] * 0 for c in f if "cuft_" in c or "_cuft" in c}))

    assert _check(run_dir, "plan_mismatch_pct").status is Status.FAIL


def test_a_unit_only_in_the_trajectories_is_named(run_dir):
    _edit(run_dir / qs.PLAN, lambda f: f.drop(index=1, inplace=True))

    assert "12001-2" in _check(run_dir, "plan_mismatch_pct").note


def test_a_planned_unit_without_a_trajectory_is_named(run_dir):
    _edit(run_dir / qs.TRAJECTORIES, lambda f: f.drop(f.index[f["unit_id"] == "12001-2"], inplace=True))

    found = _check(run_dir, "plan_mismatch_pct")

    assert found.status is Status.FAIL and "12001-2" in found.note


def test_acres_too_small_for_the_maps_are_a_share_of_the_planned_acres(run_dir):
    _write_coverage(run_dir, lost=4.0)

    found = _check(run_dir, "acres_off_the_maps_pct")

    assert (found.status, found.value) == (Status.WARN, 2.0)


# ── against FIA ────────────────────────────────────────────────────────────────────────


def test_a_plan_that_grows_twice_what_fia_measures_fails(run_dir, tmp_path):
    _write_fia(tmp_path, {**FIA, Attribute.NET_GROWTH: (6.0, 1.0)})

    found = _check(run_dir, "growth_to_fia")

    assert found.status is Status.FAIL and found.value == pytest.approx(2.0)
    assert "sampling error is 1.0%" in found.note


def test_a_plan_that_cuts_more_than_grows_fails_and_one_that_grows_too_little_does(run_dir, tmp_path):
    _write_fia(tmp_path, {**FIA, Attribute.NET_GROWTH: (2.0, 0.0)})          # 4 a year is cut
    assert (_check(run_dir, "harvest_to_fia_growth").status,
            _check(run_dir, "harvest_to_fia_growth").value) == (Status.FAIL, 2.0)

    _write_fia(tmp_path, {**FIA, Attribute.NET_GROWTH: (28.0, 7.0)})         # 14 a year grows
    assert (_check(run_dir, "growth_to_fia").status, _check(run_dir, "growth_to_fia").value) == (
        Status.FAIL, pytest.approx(0.4))


def test_a_plan_missing_half_the_forest_fails(run_dir, tmp_path):
    _write_fia(tmp_path, {**FIA, Attribute.FOREST_AREA: (300.0, 100.0)})

    found = _check(run_dir, "forest_area_vs_fia_pct")

    assert (found.status, found.value) == (Status.FAIL, 50.0)


def test_growth_fia_does_not_find_leaves_no_ratio_to_judge(run_dir, tmp_path):
    _write_fia(tmp_path, {**FIA, Attribute.NET_GROWTH: (-1.0, 0.0)})

    assert _check(run_dir, "growth_to_fia").status is Status.NOT_CHECKED


def test_the_worse_of_two_states_is_the_verdict(run_dir, tmp_path):
    rename = {"12003-1": "13001-1"}
    for name, column in ((qs.PLAN, "stand_id"), (qs.STANDS, "unit_id"), (qs.TRAJECTORIES, "unit_id")):
        _edit(run_dir / name, lambda f, c=column: f.__setitem__(c, f[c].replace(rename)))
    for name in (qs.PLAN, qs.STANDS):
        _edit(run_dir / name, lambda f: f.__setitem__("county_fips", ["12001", "12001", "13001"]))
    for state, growth in (("12", 20.0), ("13", 1.0)):       # each cuts 2 a year: 0.1 and 2 times
        rows = [{"geography": g, "state_fips": state, "county_fips": f, "attribute": a.value,
                 "estimate": growth if a is Attribute.NET_GROWTH else 100.0, "se_pct": 1.0}
                for a in Attribute for g, f in (("county", f"{state}001"), ("state", ""))]
        pd.DataFrame(rows).to_csv(tmp_path / f"fia_{state}.csv", index=False)

    found = _check(run_dir, "harvest_to_fia_growth")

    assert (found.status, found.value) == (Status.FAIL, 2.0) and "state 13" in found.note


def test_the_state_is_judged_by_fias_own_row_not_a_sum_of_counties(run_dir, tmp_path):
    _write_fia(tmp_path, FIA, state_scale=0.5)

    assert _check(run_dir, "forest_area_vs_fia_pct").value == pytest.approx(100.0)
    assert _check(run_dir, "growing_stock_to_fia").value == pytest.approx(2.0)


def test_part_of_a_state_is_not_compared_with_all_of_it(run_dir):
    _edit(run_dir / qs.PLAN, lambda f: f.drop(index=2, inplace=True))
    _edit(run_dir / qs.TRAJECTORIES, lambda f: f.drop(f.index[f["unit_id"] == "12003-1"], inplace=True))

    assert _check(run_dir, "growth_to_fia").status is Status.NOT_CHECKED


def test_harvest_where_fia_measures_none_is_reported_not_judged(run_dir, tmp_path):
    _write_fia(tmp_path, {**FIA, Attribute.HARVEST_REMOVALS: (2.0, 0.0)})

    found = _check(run_dir, "harvest_where_fia_has_none_pct")

    assert (found.status, found.value, found.note) == (Status.INFO, 50.0, "counties 12003")


# ── a real run's record ────────────────────────────────────────────────────────────────


def test_the_fl5_acceptance_record_reads_as_its_readme_reports(tmp_path):
    shutil.copytree(FL5 / "qa_leto", tmp_path / "qa" / "leto")
    for name in (qs.DEVIATION, qs.FAILURES, qs.SUMMARY):
        shutil.copy2(FL5 / name, tmp_path / name)

    found = {c.check: c for c in qs.write(tmp_path)}

    assert found["acre_drift"].value == pytest.approx(0.0018)
    assert found["deleted_speckle_pct"].value == pytest.approx(0.83, abs=0.005)
    assert found["owner_group_cycle_deviation_pct"].note.startswith("Private")
    assert found["owner_group_cycle_deviation_pct"].value == pytest.approx(3.6, abs=0.05)
    assert found["stands_not_planned"].status is Status.NOT_CHECKED
