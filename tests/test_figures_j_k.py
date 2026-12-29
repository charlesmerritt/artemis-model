"""Figures J and K of the ``outputs`` stage: the plan against FIA EVALID, by county and state.

Run through the stage on the outputs-stage fixture (`tests/test_outputs_stage.py`), split as
in `tests/test_county_figures.py`: the Private units (3 ac, h-thin) in Baker, the Other public
ones (3.5 ac, h-cut and a riparian unit) in Miami-Dade. EVALID tables are written to a
stand-in config folder, never the committed ones, and their county rows never sum to their
state row, so a state figure taken from county rows would show.
"""

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import box

from pipeline import fia_evalid
from pipeline import outputs_stage as os_
from pipeline import run
from tests import test_outputs_stage as fixture

outputs_run_dir = fixture.run_dir
INITIAL = "j_initial_state"
HARVEST_GROWTH = "k_harvest_vs_growth"
BAKER, MIAMI_DADE, BROWARD, ALACHUA = "12003", "12086", "12011", "12001"
HORIZON_YEARS = fixture.N_CYCLES * 5
COUNTIES = {BAKER: "Baker", MIAMI_DADE: "Dade", ALACHUA: "Alachua"}

# FIA per county: attribute -> (estimate, se %). Baker's net growth is positive, Miami-Dade's
# negative; ft³ and ft³/yr.
FIA = {BAKER: {"forest_area_acres": (4.0, 10.0), "growing_stock_cuft": (5000.0, 20.0),
               "net_growth_cuft_per_year": (54.0, 30.0), "removals_cuft_per_year": (40.0, 35.0),
               "harvest_removals_cuft_per_year": (36.0, 40.0)},
       MIAMI_DADE: {"forest_area_acres": (2.0, 15.0), "growing_stock_cuft": (2500.0, 25.0),
                    "net_growth_cuft_per_year": (-6.0, 90.0),
                    "removals_cuft_per_year": (12.0, 50.0),
                    "harvest_removals_cuft_per_year": (10.0, 55.0)}}
# The state rows: nothing like the county rows' sums.
STATE = {"forest_area_acres": (100.0, 1.0), "growing_stock_cuft": (90_000.0, 2.0),
         "net_growth_cuft_per_year": (900.0, 4.0), "removals_cuft_per_year": (700.0, 6.0),
         "harvest_removals_cuft_per_year": (600.0, 7.0)}


def _evalid(counties: dict[str, dict], state: dict = STATE, state_fips: str = "12",
            eval_grp: str = "122025") -> pd.DataFrame:
    """An EVALID table (`fia_evalid.COLUMNS`) with ``counties``' rows and the state rows."""
    snum = {a.value: a.snum for a in fia_evalid.Attribute}
    rows = [{"geography": "county", "state_fips": state_fips, "county_fips": fips,
             "county_name": COUNTIES.get(fips, fips), "attribute": attr, "snum": snum[attr],
             "estimate": est, "se_pct": se, "plots": 10}
            for fips, attrs in counties.items() for attr, (est, se) in attrs.items()]
    rows += [{"geography": "state", "state_fips": state_fips, "county_fips": None,
              "county_name": None, "attribute": attr, "snum": snum[attr], "estimate": est,
              "se_pct": se, "plots": 900} for attr, (est, se) in state.items()]
    table = pd.DataFrame(rows).assign(eval_grp=eval_grp, query="{}", fetched_on="2026-12-15",
                                      source="fixture")
    return table[list(fia_evalid.COLUMNS)]


def _write_evalid(counties: dict[str, dict], **kwargs) -> None:
    _evalid(counties, **kwargs).to_csv(fia_evalid.table_path(kwargs.get("state_fips", "12")),
                                       index=False)


@pytest.fixture
def run_dir(outputs_run_dir, tmp_path, monkeypatch):
    """The outputs-stage run split between Baker and Miami-Dade, with a stand-in config
    holding an EVALID table for exactly those two counties, and a county layer that also has
    Broward and Alachua."""
    folder = tmp_path / "config"
    folder.mkdir()
    monkeypatch.setattr(fia_evalid, "CONFIG", folder)
    _write_evalid(FIA)
    plan = pd.read_csv(outputs_run_dir / run.PLAN, dtype=str)
    plan["county_fips"] = plan["owner_group"].map({"Private": BAKER, "Other public": MIAMI_DADE})
    plan.to_csv(outputs_run_dir / run.PLAN, index=False)
    layer = gpd.read_file(tmp_path / "counties.gpkg")
    extra = gpd.GeoDataFrame(
        [{"ADMIN_FIPS": BROWARD, "NAME": "Broward", "geometry": box(-80.9, 26.0, -80.1, 26.4)},
         {"ADMIN_FIPS": ALACHUA, "NAME": "Alachua", "geometry": box(-82.6, 29.4, -82.0, 29.9)}],
        crs=layer.crs)
    pd.concat([layer, extra]).to_file(tmp_path / "counties.gpkg", driver="GPKG")
    return outputs_run_dir


def _canonical(d):
    os_.run_outputs(d, rasters=os_.RasterSet.VEGETATION, qa=os_.QaLevel.NONE,
                    figures=os_.FigureSet.CANONICAL)


def _csv(d, stem: str) -> pd.DataFrame:
    return pd.read_csv(d / os_.FIGURES_DIR / f"{stem}.csv",
                       dtype={"county_fips": str, "state_fips": str, "fia_eval_grp": str})


def _county(frame: pd.DataFrame) -> pd.DataFrame:
    return frame[frame["geography"] == "county"].set_index("county_fips")


def _state(frame: pd.DataFrame) -> pd.DataFrame:
    return frame[frame["geography"] == "state"].set_index("state_fips")


def test_figure_j_compares_each_countys_model_area_and_growing_stock_with_fia(run_dir):
    _canonical(run_dir)

    j = _county(_csv(run_dir, INITIAL))
    assert j.loc[BAKER, "model_forest_area_acres"] == pytest.approx(3.0)
    assert j.loc[MIAMI_DADE, "model_forest_area_acres"] == pytest.approx(3.5)
    # Every fixture run stands at 1000 ft³/ac in 2022.
    assert j.loc[BAKER, "model_growing_stock_mcuft"] == pytest.approx(3000 / 1e6)
    assert j.loc[MIAMI_DADE, "model_growing_stock_mcuft"] == pytest.approx(3500 / 1e6)
    assert j.loc[BAKER, "fia_forest_area_acres"] == pytest.approx(4.0)
    assert j.loc[BAKER, "fia_forest_area_se_acres"] == pytest.approx(0.4)
    assert j.loc[BAKER, "fia_forest_area_se_pct"] == pytest.approx(10.0)
    assert j.loc[MIAMI_DADE, "fia_growing_stock_mcuft"] == pytest.approx(2500 / 1e6)
    assert j.loc[MIAMI_DADE, "fia_growing_stock_se_mcuft"] == pytest.approx(625 / 1e6)
    assert set(j["fia_status"]) == {"fia_estimate"}
    assert j.loc[BAKER, "fia_eval_grp"] == "122025"


def test_figure_j_takes_the_states_row_never_a_sum_of_counties_when_the_run_covers_the_state(
        run_dir):
    _canonical(run_dir)                       # the table's counties are exactly the run's

    j = _csv(run_dir, INITIAL)
    state = _state(j)
    assert list(state.index) == ["12"]
    assert state.loc["12", "model_forest_area_acres"] == pytest.approx(6.5)
    assert state.loc["12", "model_growing_stock_mcuft"] == pytest.approx(6500 / 1e6)
    assert state.loc["12", "fia_forest_area_acres"] == pytest.approx(100.0)     # not 4 + 2
    assert state.loc["12", "fia_forest_area_se_acres"] == pytest.approx(1.0)
    assert state.loc["12", "fia_growing_stock_mcuft"] == pytest.approx(0.09)    # not 7500 ft³
    assert state.loc["12", "fia_growing_stock_se_pct"] == pytest.approx(2.0)
    assert set(j["state_scope"]) == {"whole_state"}


def test_a_part_state_run_has_no_state_comparison_and_says_so(run_dir):
    _write_evalid({**FIA, ALACHUA: FIA[BAKER]})          # a county the run does not cover

    _canonical(run_dir)

    j = _csv(run_dir, INITIAL)
    assert _state(j).empty
    assert set(j["state_scope"]) == {"part_state"}
    assert len(_county(j)) == 2                          # Alachua is not drawn either
    page = (run_dir / os_.FIGURES_DIR / "index.html").read_text()
    assert "part of a state" in page


def _broward(d) -> None:
    """Move the riparian unit to Broward, which has no EVALID row (no forest plot)."""
    plan = pd.read_csv(d / run.PLAN, dtype=str)
    plan.loc[plan["stand_id"] == "12003-4", "county_fips"] = BROWARD
    plan.to_csv(d / run.PLAN, index=False)


def test_a_county_without_an_evalid_row_has_no_fia_estimate_never_0(run_dir):
    _broward(run_dir)

    _canonical(run_dir)

    j = _csv(run_dir, INITIAL)
    broward = _county(j).loc[BROWARD]
    assert broward["fia_status"] == "no_fia_estimate"
    assert broward["model_forest_area_acres"] == pytest.approx(0.5)
    assert pd.isna(broward["fia_forest_area_acres"]) and pd.isna(broward["fia_growing_stock_mcuft"])
    # Broward needs no row for the run to cover the state.
    assert _state(j).loc["12", "fia_forest_area_acres"] == pytest.approx(100.0)


def test_figure_k_gives_each_countys_harvest_fia_growth_and_removals_and_their_ratio(run_dir):
    _canonical(run_dir)

    k = _county(_csv(run_dir, HARVEST_GROWTH))
    # Baker: 3 ac of h-thin take 150 + 1200 ft³ over 50 years, none in the first cycle.
    assert k.loc[BAKER, "harvest_mcuft_per_yr"] == pytest.approx(27 / 1e6)
    assert k.loc[BAKER, "first_cycle_harvest_mcuft_per_yr"] == 0.0
    # Miami-Dade: 3 ac of h-cut take 900 ft³ in the first five-year cycle.
    assert k.loc[MIAMI_DADE, "harvest_mcuft_per_yr"] == pytest.approx(18 / 1e6)
    assert k.loc[MIAMI_DADE, "first_cycle_harvest_mcuft_per_yr"] == pytest.approx(180 / 1e6)
    assert k.loc[BAKER, "fia_net_growth_mcuft_per_yr"] == pytest.approx(54 / 1e6)
    assert k.loc[BAKER, "fia_net_growth_se_pct"] == pytest.approx(30.0)
    assert k.loc[BAKER, "fia_removals_mcuft_per_yr"] == pytest.approx(40 / 1e6)
    assert k.loc[BAKER, "fia_harvest_removals_mcuft_per_yr"] == pytest.approx(36 / 1e6)
    assert k.loc[BAKER, "harvest_to_growth_ratio"] == pytest.approx(0.5)          # 27 / 54
    assert k.loc[BAKER, "ratio_status"] == "ratio"
    assert k.loc[BAKER, "county"] == "Baker" and k.loc[BAKER, "geometry_wkt"].startswith("POLY")


def test_figure_k_leaves_the_ratio_empty_where_fia_net_growth_is_not_positive(run_dir):
    _write_evalid({**FIA, BAKER: {**FIA[BAKER], "net_growth_cuft_per_year": (0.0, 0.0)}})

    _canonical(run_dir)

    k = _county(_csv(run_dir, HARVEST_GROWTH))
    assert k.loc[MIAMI_DADE, "fia_net_growth_mcuft_per_yr"] == pytest.approx(-6 / 1e6)
    for county in (BAKER, MIAMI_DADE):                  # growth 0 and growth −6 ft³/yr
        assert k.loc[county, "ratio_status"] == "net_growth_not_positive"
        assert pd.isna(k.loc[county, "harvest_to_growth_ratio"])


def test_figure_k_flags_a_county_without_an_evalid_row_as_no_fia_estimate(run_dir):
    _broward(run_dir)

    _canonical(run_dir)

    broward = _county(_csv(run_dir, HARVEST_GROWTH)).loc[BROWARD]
    assert broward["ratio_status"] == "no_fia_estimate"
    assert pd.isna(broward["harvest_to_growth_ratio"])
    assert pd.isna(broward["fia_net_growth_mcuft_per_yr"])
    assert pd.isna(broward["fia_removals_mcuft_per_yr"])
    assert broward["county"] == "Broward"                # still outlined on the map


def test_figure_k_compares_the_whole_states_harvest_with_its_state_row(run_dir):
    _canonical(run_dir)

    state = _state(_csv(run_dir, HARVEST_GROWTH)).loc["12"]
    assert state["harvest_mcuft_per_yr"] == pytest.approx(45 / 1e6)                 # 27 + 18
    assert state["first_cycle_harvest_mcuft_per_yr"] == pytest.approx(180 / 1e6)
    assert state["fia_net_growth_mcuft_per_yr"] == pytest.approx(900 / 1e6)          # not 48
    assert state["fia_net_growth_se_mcuft_per_yr"] == pytest.approx(36 / 1e6)
    assert state["fia_removals_mcuft_per_yr"] == pytest.approx(700 / 1e6)
    assert state["fia_harvest_removals_mcuft_per_yr"] == pytest.approx(600 / 1e6)
    assert state["harvest_to_growth_ratio"] == pytest.approx(0.05)
    assert state["ratio_status"] == "ratio" and state["state_scope"] == "whole_state"


def test_figure_k_has_no_state_row_for_a_part_state_run(run_dir):
    _write_evalid({**FIA, ALACHUA: FIA[BAKER]})

    _canonical(run_dir)

    k = _csv(run_dir, HARVEST_GROWTH)
    assert _state(k).empty and set(k["state_scope"]) == {"part_state"}
    assert set(k["county_fips"]) == {BAKER, MIAMI_DADE}


def test_an_evalid_row_keyed_12025_joins_miami_dade_keyed_12086_in_the_plan(run_dir):
    _write_evalid({BAKER: FIA[BAKER], "12025": FIA[BAKER]})

    _canonical(run_dir)

    k = _county(_csv(run_dir, HARVEST_GROWTH))
    assert k.loc[MIAMI_DADE, "harvest_to_growth_ratio"] == pytest.approx(18 / 54)
    assert k.loc[MIAMI_DADE, "county"] == "Dade"
    assert set(_csv(run_dir, INITIAL)["state_scope"]) == {"whole_state"}
