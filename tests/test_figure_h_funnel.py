"""Figure H, the pipeline funnel, through the ``outputs`` stage seam."""

import json

import pandas as pd
import pytest

from pipeline import outputs_stage as os_
from pipeline import run
from tests.test_outputs_stage import _canonical, _figure_csv, run_dir  # noqa: F401

FUNNEL = "h_pipeline_funnel"
# The repair covers two counties; the run (Baker, 12003) is one of them. Its statewide
# summary.json carries decoy totals a figure reading the wrong record would pick up.
REPAIR_COUNTIES = [
    {"county_fips": "12003", "county": "Baker", "published_forest_acres": 100.0,
     "added_back_acres": 6.5, "improved_forest_acres": 106.5},
    {"county_fips": "12005", "county": "Bay", "published_forest_acres": 900.0,
     "added_back_acres": 40.0, "improved_forest_acres": 940.0},
]
REPAIR_SUMMARY = {"published_forest_acres": 99999.0, "added_back_acres": 5555.0,
                  "improved_forest_acres": 105554.0, "counties": ["12003 Baker", "12005 Bay"]}


def _write_repair(d, *, county_table: bool = True):
    repair = d.parent / "repair"
    repair.mkdir()
    (repair / run.SUMMARY).write_text(json.dumps(REPAIR_SUMMARY))
    if county_table:
        pd.DataFrame(REPAIR_COUNTIES).to_csv(repair / "county_summaries.csv", index=False)
    return repair


def _write_leto_record(d, repair=None):
    record = {"stage": "leto", "layout": "plot",
              "counties": {"12003": {"name": "Baker", "status": "done", "units": 4}}}
    if repair is not None:
        record["repair"] = {"path": str(repair), "young_plots": True}
    (d / run.LETO_RECORD).write_text(json.dumps(record))


@pytest.fixture
def repaired_run(run_dir):  # noqa: F811
    """The outputs-stage run folder, built by ``leto`` from a two-county repair."""
    _write_leto_record(run_dir, _write_repair(run_dir))
    return run_dir


def _funnel(d) -> pd.DataFrame:
    _canonical(d)
    return _figure_csv(d, FUNNEL).set_index(["step", "measure"])


def test_the_repair_step_counts_only_the_runs_counties(repaired_run):
    h = _funnel(repaired_run)

    assert h.loc[("raster_repair", "added_back_acres"), "value"] == 6.5
    assert h.loc[("raster_repair", "improved_forest_acres"), "value"] == 106.5
    assert h.loc[("raster_repair", "added_back_acres"), "scope"] == "run counties (1 of 2)"


def test_a_repair_without_a_county_table_gives_its_whole_summary_labelled_as_such(run_dir):  # noqa: F811
    _write_leto_record(run_dir, _write_repair(run_dir, county_table=False))

    h = _funnel(run_dir)

    assert h.loc[("raster_repair", "added_back_acres"), "value"] == 5555.0
    assert h.loc[("raster_repair", "improved_forest_acres"), "value"] == 105554.0
    assert h.loc[("raster_repair", "added_back_acres"), "scope"] == "whole repair (2 counties)"


def test_the_leto_step_counts_the_planned_units_their_acres_and_riparian_share(repaired_run):
    h = _funnel(repaired_run)

    # Four planned units: 2 + 1 + 3 managed acres and a 0.5-acre riparian unit.
    assert h.loc[("leto", "management_units"), "value"] == 4
    assert h.loc[("leto", "unit_acres"), "value"] == pytest.approx(6.5)
    assert h.loc[("leto", "riparian_acres_pct"), "value"] == pytest.approx(100 * 0.5 / 6.5)


def test_the_library_step_counts_distinct_fvs_runs_and_the_plans_options_per_unit(repaired_run):
    plan = pd.read_csv(repaired_run / run.PLAN, dtype=str)
    plan["library_size"] = [5, 3, 4, 1]                      # the annealer's options per unit
    plan.to_csv(repaired_run / run.PLAN, index=False)

    h = _funnel(repaired_run)

    assert h.loc[("trajectory_library", "fvs_runs"), "value"] == 4    # h-thin/none/cut/none2
    assert h.loc[("trajectory_library", "options_per_unit_mean"), "value"] == 3.25


def test_without_library_sizes_in_the_plan_options_per_unit_come_from_the_library(repaired_run):
    h = _funnel(repaired_run)

    # Each unit's plot has two prescriptions in the fixture library.
    assert h.loc[("trajectory_library", "options_per_unit_mean"), "value"] == 2.0


def test_the_schedule_step_gives_the_horizon_harvest_against_the_target(repaired_run):
    h = _funnel(repaired_run)

    # Plan: 3 ac x (50 + 400) Private + 3 ac x 300 Other public; targets 1500 ft³ x 10 cycles.
    assert h.loc[("schedule", "horizon_harvest_mcuft"), "value"] == pytest.approx(2250 / 1e6)
    assert h.loc[("schedule", "horizon_target_mcuft"), "value"] == pytest.approx(15000 / 1e6)


def test_without_a_repair_the_step_is_absent_and_the_rest_still_draw(run_dir):  # noqa: F811
    _write_leto_record(run_dir)                                # leto.json names no repair

    _canonical(run_dir)

    h = _figure_csv(run_dir, FUNNEL)
    assert list(dict.fromkeys(h["step"])) == ["leto", "trajectory_library", "schedule"]
    assert (run_dir / os_.FIGURES_DIR / f"{FUNNEL}.png").exists()


def test_a_run_folder_without_a_leto_record_has_no_repair_step(run_dir):  # noqa: F811
    h = _funnel(run_dir)

    assert "raster_repair" not in h.index.get_level_values("step")


def test_a_repair_that_does_not_cover_the_runs_counties_stops_the_figures(run_dir):  # noqa: F811
    repair = _write_repair(run_dir)
    pd.DataFrame(REPAIR_COUNTIES[1:]).to_csv(repair / "county_summaries.csv", index=False)
    _write_leto_record(run_dir, repair)

    with pytest.raises(FileNotFoundError, match="12003"):
        _canonical(run_dir)
