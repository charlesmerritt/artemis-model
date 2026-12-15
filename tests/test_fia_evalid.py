"""The ``fia-evalid`` step: EVALIDator estimates for a state, by county and for the state.

Every test feeds recorded EVALIDator JSON (Florida, evaluation group 122025, fetched
2026-12-15, trimmed to Alachua, Dade and Suwannee) through a fake transport. No network.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

from pipeline import fia_evalid
from pipeline import run

FIXTURES = Path(__file__).parent / "fixtures" / "evalidator"
ATTRIBUTES = {"forest_area_acres", "growing_stock_cuft", "net_growth_cuft_per_year",
              "removals_cuft_per_year", "harvest_removals_cuft_per_year"}


def recorded(calls: list | None = None):
    """A transport that answers from the recorded responses and logs each call."""
    def transport(endpoint: str, params: dict):
        if calls is not None:
            calls.append((endpoint, dict(params)))
        if endpoint == "fullreport/parameters/wc":
            return json.loads((FIXTURES / "wc_fl_ga.json").read_text())
        assert endpoint == "fullreport"
        kind = "county" if params["rselected"] == "County code and name" else "state"
        return json.loads((FIXTURES / f"fl_122025_{kind}_snum{params['snum']}.json").read_text())
    return transport


def test_one_row_per_county_and_attribute_plus_a_state_row_per_attribute():
    table = fia_evalid.fetch_evalid("12", query=recorded())
    keys = set(zip(table["geography"], table["county_fips"].fillna(""), table["attribute"]))
    assert keys == {(g, c, a) for g, c in [("county", "12001"), ("county", "12086"),
                                           ("county", "12121"), ("state", "")]
                    for a in ATTRIBUTES}
    assert len(table) == 20


def _row(table: pd.DataFrame, county: str | None, attribute: str) -> pd.Series:
    geography = table["geography"] == ("state" if county is None else "county")
    match = table[geography & (table["attribute"] == attribute)]
    if county is not None:
        match = match[match["county_fips"] == county]
    assert len(match) == 1
    return match.iloc[0]


def test_rows_carry_the_estimate_sampling_error_and_plots_of_their_cell():
    table = fia_evalid.fetch_evalid("12", query=recorded())
    suwannee = _row(table, "12121", "forest_area_acres")
    assert (suwannee.estimate, suwannee.se_pct, suwannee.plots) == (
        233789.3867018287, 15.5441921328, 44)
    assert suwannee.county_name == "Suwannee"
    assert suwannee.snum == 2
    state = _row(table, None, "harvest_removals_cuft_per_year")
    assert (state.estimate, state.se_pct, state.plots) == (395861796.19368446, 6.5657226733, 416)
    assert state.snum == 238


def test_the_state_row_comes_from_its_own_whole_state_query():
    table = fia_evalid.fetch_evalid("12", query=recorded())
    state = json.loads(_row(table, None, "forest_area_acres").query)
    county = json.loads(_row(table, "12001", "forest_area_acres").query)
    assert state["rselected"] == "All live stocking"
    assert county["rselected"] == "County code and name"
    assert pd.isna(_row(table, None, "forest_area_acres").county_fips)


def test_miami_dade_is_keyed_by_its_current_fips():
    table = fia_evalid.fetch_evalid("12", query=recorded())
    dade = _row(table, "12086", "forest_area_acres")
    assert dade.county_name == "Dade"
    assert "12025" not in set(table["county_fips"].dropna())
    assert _row(table, "12086", "removals_cuft_per_year").estimate == 0.0


def test_without_a_pinned_group_the_states_latest_growth_group_is_queried():
    calls: list = []
    table = fia_evalid.fetch_evalid("12", query=recorded(calls))
    reports = [params for endpoint, params in calls if endpoint == "fullreport"]
    assert {params["wc"] for params in reports} == {"122025"}
    assert set(table["eval_grp"]) == {"122025"}


def test_the_latest_group_is_the_states_own():
    calls: list = []
    fia_evalid.fetch_evalid("13", query=recorded(calls))
    assert {params["wc"] for endpoint, params in calls if endpoint == "fullreport"} == {"132025"}


def test_a_pinned_group_is_used_as_given_and_the_group_list_is_not_fetched():
    calls: list = []
    table = fia_evalid.fetch_evalid("12", eval_grp="122022", query=recorded(calls))
    assert {endpoint for endpoint, _ in calls} == {"fullreport"}
    assert {params["wc"] for _, params in calls} == {"122022"}
    assert set(table["eval_grp"]) == {"122022"}


def test_rows_record_the_fetch_date_and_source():
    table = fia_evalid.fetch_evalid("12", query=recorded())
    assert set(table["fetched_on"]) == {"2026-12-15"}
    assert set(table["source"]) == {"https://apps.fs.usda.gov/fiadb-api/fullreport"}
    assert set(table["state_fips"]) == {"12"}


def test_main_fia_evalid_writes_the_states_table(tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(fia_evalid, "live", recorded(calls))
    out = tmp_path / "fl.csv"
    run.main(["fia-evalid", "--state", "12", "--out", str(out)])
    table = pd.read_csv(out, dtype={"state_fips": str, "county_fips": str, "eval_grp": str})
    assert list(table.columns) == list(fia_evalid.COLUMNS)
    assert len(table) == 20
    assert set(table["county_fips"].dropna()) == {"12001", "12086", "12121"}
    assert set(table["eval_grp"]) == {"122025"}


def test_main_fia_evalid_pins_a_group_and_defaults_to_the_config_table(tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(fia_evalid, "live", recorded(calls))
    monkeypatch.setattr(fia_evalid, "CONFIG", tmp_path)
    run.main(["fia-evalid", "--state", "12", "--eval-grp", "122022"])
    table = pd.read_csv(tmp_path / "fia_evalid_12.csv", dtype={"eval_grp": str})
    assert set(table["eval_grp"]) == {"122022"}
    assert {params["wc"] for _, params in calls} == {"122022"}
