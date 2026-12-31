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
    pd.DataFrame({"owner_group": ["Private"], "cycle": [1], "plan_cuft": [20.0],
                  "difference_cuft": [0.0]}).to_csv(d / qs.HARVEST_QA, index=False)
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
                          "standing_mcuft": v[5] if c == 0 else v[6], "removed_cuft": 0.0}
                         for u, v in UNITS.items() for c in range(2)])


def _write_deviation(d, volumes):
    """Ten cycles on target, but for ``volumes``: ``{(level, key, cycle): volume}``."""
    rows = [{"level": level, "county_fips": key if level == "county" else None,
             "owner_group": key if level != "county" else None, "survey_unit": None, "cycle": c,
             "target_cuft": 100.0, "volume_cuft": volumes.get((level, key, c), 100.0)}
            for level, key in (("county", "12001"), ("county", "12003"),
                               ("state_owner_group", "Private"), ("survey_unit_owner_group", "x"))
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
                                     "county_fips": str, "scope": str})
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


def test_a_state_without_an_fia_table_fails_and_names_the_command(run_dir, tmp_path):
    (tmp_path / "fia_12.csv").unlink()

    found = _check(run_dir, "growth_to_fia")

    assert found.status is Status.FAIL and "fia-evalid --state 12" in found.note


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
    qs.main([str(run_dir), "--strict"])
    _edit(run_dir / qs.STANDS, lambda f: f.__setitem__("stand_age", None))

    with pytest.raises(SystemExit) as stopped:
        qs.main([str(run_dir), "--strict"])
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


def test_a_repeated_unit_id_is_named(run_dir):
    _edit(run_dir / qs.STANDS, lambda f: f.__setitem__("unit_id", ["12001-1", "12001-1", "12003-1"]))

    found = _check(run_dir, "repeated_unit_ids")

    assert (found.status, found.value, found.note) == (Status.FAIL, 1, "12001-1")


@pytest.mark.parametrize("change", [{"origin": ["young_plot", "treemap", "treemap"]},
                                    {"tm_id": [1_000_000, 500, 500]}])
def test_a_young_plot_and_a_new_id_go_together(run_dir, change):
    _edit(run_dir / qs.STANDS, lambda f: f.update(change))

    found = _check(run_dir, "young_plot_id_mismatches")

    assert (found.status, found.note) == (Status.FAIL, "12001-1")


def test_library_checks_catch_a_stand_without_options_and_a_cut_on_grow_only_land(run_dir):
    _edit(run_dir / qs.LIBRARY, lambda f: f.update(
        {"unit_id": f["unit_id"].replace({"12003-1": "12001-2"})}))

    assert _check(run_dir, "stands_without_options").note == "12003-1"
    assert _check(run_dir, "grow_only_cutting_options").note == "12001-2"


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


def test_a_county_missing_from_the_plan_is_caught_unless_it_was_not_asked_for(run_dir):
    _edit(run_dir / qs.PLAN, lambda f: f.drop(index=2, inplace=True))
    assert _check(run_dir, "stands_not_planned").status is Status.FAIL

    _write_summary(run_dir, scheduled=["1", "2"], counties_reported=["12001"])
    assert _check(run_dir, "stands_not_planned").status is Status.PASS


def test_one_bad_cycle_shows_for_its_owner_group_and_a_county_only_over_the_horizon(run_dir):
    _write_deviation(run_dir, {("state_owner_group", "Private", 3): 70.0, ("county", "12003", 3): 0.0})

    group = _check(run_dir, "owner_group_cycle_deviation_pct")
    county = _check(run_dir, "county_horizon_deviation_pct")

    assert (group.status, group.note) == (Status.FAIL, "Private, cycle 3: -30.0%")
    assert (county.status, county.note) == (Status.WARN, "12003: -10.0%")
    assert _check(run_dir, "horizon_deviation_pct").value == pytest.approx(5.0)


def test_a_county_with_no_target_is_not_a_gap(run_dir):
    _edit(run_dir / qs.DEVIATION, lambda f: f.loc.__setitem__(
        (f["county_fips"] == "12003", "target_cuft"), 0.0))

    assert _check(run_dir, "county_horizon_deviation_pct").status is Status.PASS


def test_an_unreachable_target_is_named(run_dir):
    pd.DataFrame({"dimension": ["county"], "key": ["12003"]}).to_csv(run_dir / qs.UNREACHABLE, index=False)

    found = _check(run_dir, "unreachable_targets")

    assert (found.status, found.note) == (Status.WARN, "county 12003")


def test_outputs_that_disagree_with_the_plan_or_miss_the_map_show(run_dir):
    _edit(run_dir / qs.HARVEST_QA, lambda f: f.update({"difference_cuft": [-1.0]}))
    _write_coverage(run_dir, lost=4.0)

    assert (_check(run_dir, "plan_mismatch_pct").value, _check(run_dir, "plan_mismatch_pct").status) == (
        5.0, Status.FAIL)
    assert _check(run_dir, "acres_off_the_maps_pct").status is Status.WARN


# ── against FIA ────────────────────────────────────────────────────────────────────────


def test_a_plan_that_grows_twice_what_fia_measures_fails(run_dir, tmp_path):
    _write_fia(tmp_path, {**FIA, Attribute.NET_GROWTH: (6.0, 1.0)})

    found = _check(run_dir, "growth_to_fia")

    assert found.status is Status.FAIL and found.value == pytest.approx(2.0)
    assert "sampling error is 1.0%" in found.note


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
