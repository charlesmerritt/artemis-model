"""Figures D and E of the ``outputs`` stage: county harvest and county deviation from TPO.

Run through the stage on the outputs-stage fixture (`tests/test_outputs_stage.py`), whose
configured county layer holds two counties: Baker (12003) and Miami-Dade under its old code
(12025). ``two_counties`` splits the fixture's plan between Baker and Miami-Dade, keyed 12086.
"""

import pandas as pd
import pytest
import shapely
from pyproj import Transformer
from shapely.geometry import Point

from pipeline import outputs_stage as os_
from pipeline import run
from pipeline.s1_initial_state.run_counties import UnknownCounty
from pipeline.spatial_ref import project_crs
from tests import test_outputs_stage as fixture

run_dir = fixture.run_dir
HARVEST = "d_county_harvest"
DEVIATION = "e_county_deviation"
BAKER, MIAMI_DADE = "12003", "12086"
HORIZON_YEARS = fixture.N_CYCLES * 5              # ten five-year cycles


@pytest.fixture
def two_counties(run_dir):
    """The fixture run with its Private units in Baker and its Other public ones in Miami-Dade."""
    plan = pd.read_csv(run_dir / run.PLAN, dtype=str)
    plan["county_fips"] = plan["owner_group"].map({"Private": BAKER, "Other public": MIAMI_DADE})
    plan.to_csv(run_dir / run.PLAN, index=False)
    return run_dir


def _csv(d, stem: str) -> pd.DataFrame:
    return pd.read_csv(d / os_.FIGURES_DIR / f"{stem}.csv", dtype={"county_fips": str})


def _canonical(d):
    os_.run_outputs(d, rasters=os_.RasterSet.VEGETATION, qa=os_.QaLevel.NONE,
                    figures=os_.FigureSet.CANONICAL)


def test_figure_d_gives_each_countys_mean_annual_harvest_summing_to_the_plans(two_counties):
    _canonical(two_counties)

    d = _csv(two_counties, HARVEST).set_index("county_fips")["harvest_mcuft_per_yr"]
    # Baker: 3 ac of h-thin take 150 + 1200 ft³; Miami-Dade: 3 ac of h-cut take 900 ft³.
    assert d.to_dict() == pytest.approx({BAKER: 1350 / HORIZON_YEARS / 1e6,
                                         MIAMI_DADE: 900 / HORIZON_YEARS / 1e6})
    assert d.sum() * HORIZON_YEARS * 1e6 == pytest.approx(2250.0)     # the plan's total


def test_only_the_runs_counties_are_drawn_in_the_runs_crs(run_dir):
    _canonical(run_dir)                       # every unit is in Baker (``12003-*``)

    d = _csv(run_dir, HARVEST)
    assert d[["county_fips", "county"]].values.tolist() == [[BAKER, "Baker"]]
    outline = shapely.from_wkt(d.loc[0, "geometry_wkt"])
    lon, lat = -82.25, 30.34                  # inside the fixture's Baker, in NAD83 degrees
    x, y = Transformer.from_crs("EPSG:4269", project_crs(), always_xy=True).transform(lon, lat)
    assert outline.contains(Point(x, y))


def test_miami_dade_keyed_12025_in_the_layer_joins_a_plan_keyed_12086(two_counties):
    _canonical(two_counties)

    d = _csv(two_counties, HARVEST).set_index("county_fips")
    assert d.loc[MIAMI_DADE, "county"] == "Dade"
    assert shapely.from_wkt(d.loc[MIAMI_DADE, "geometry_wkt"]).area > 0


def test_a_run_county_missing_from_the_layer_stops_the_figures(two_counties):
    plan = pd.read_csv(two_counties / run.PLAN, dtype=str)
    plan["county_fips"] = plan["county_fips"].replace(MIAMI_DADE, "12001")
    plan.to_csv(two_counties / run.PLAN, index=False)

    with pytest.raises(UnknownCounty, match="12001"):
        _canonical(two_counties)
