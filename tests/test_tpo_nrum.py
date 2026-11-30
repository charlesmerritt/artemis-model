"""TPO targets from the NRUM data download, at the two levels Amendment A scores."""

import pandas as pd
import pytest

from pipeline.s3_management import tpo_nrum as tn


def production(rows):
    """County Production rows: (year, countycd, owncd, remclass, source, mcf)."""
    return pd.DataFrame(rows, columns=["YEAR", "COUNTYCD", "OWNCD", "REMCLASSCD", "SOURCECD",
                                       "MCFVOL"]).assign(STATECD=12)


UNITS = {"12001": "1", "12003": "1", "12005": "2"}


def test_roundwood_keeps_roundwood_from_counties_only():
    df = production([
        (2022, 1, 1, 1, 1, 1.0),    # roundwood, NF, Alachua
        (2022, 1, 1, 5, 11, 50.0),  # mill residue
        (2022, 0, 0, 4, 0, 99.0),   # DOE fuelwood, statewide only
        (2022, 1, 4, 1, 3, 2.0),    # non-growing stock
    ])
    all_src = tn.roundwood(df, tn.SourceSet.ALL_SOURCES)
    assert all_src["cuft"].sum() == pytest.approx(3000.0)   # MCFVOL is thousand cuft
    gs = tn.roundwood(df, tn.SourceSet.GROWING_STOCK)
    assert gs["cuft"].sum() == pytest.approx(1000.0)
    assert set(all_src["county_fips"]) == {"12001"}


def test_owner_codes_fold_onto_the_three_tpo_groups():
    assert tn.OWNER_GROUP == {1: "Federal (NF)", 2: "Other public", 3: "Private", 4: "Private"}


def test_period_mean_counts_a_survey_year_without_a_row_as_zero():
    df = production([
        (2013, 1, 4, 1, 1, 10.0), (2013, 5, 4, 1, 1, 4.0),
        (2015, 1, 4, 1, 1, 20.0),                           # Columbia (005) has no 2015 row
    ])
    t = tn.target_table(df, UNITS, tn.Period.Y2013_2024, tn.SourceSet.ALL_SOURCES,
                        survey_years=[2013, 2015])
    county = t[t["level"] == tn.Level.COUNTY.value].set_index("county_fips")["cuft_per_year"]
    assert county["12001"] == pytest.approx(15_000.0)
    assert county["12005"] == pytest.approx(2_000.0)
    assert county["12003"] == 0.0          # in a unit, never in TPO: a zero target, not missing


def test_survey_unit_rows_sum_the_units_counties_by_owner_group():
    df = production([
        (2022, 1, 1, 1, 1, 1.0), (2022, 3, 1, 1, 1, 2.0), (2022, 3, 4, 1, 1, 6.0),
        (2022, 5, 2, 1, 1, 5.0),
    ])
    t = tn.target_table(df, UNITS, tn.Period.Y2022, tn.SourceSet.ALL_SOURCES, survey_years=[2022])
    su = t[t["level"] == tn.Level.SURVEY_UNIT.value].set_index(["unitcd", "owner_group"])
    assert su.loc[("1", "Federal (NF)"), "cuft_per_year"] == pytest.approx(3000.0)
    assert su.loc[("1", "Private"), "cuft_per_year"] == pytest.approx(6000.0)
    assert su.loc[("1", "Other public"), "cuft_per_year"] == 0.0
    assert su.loc[("2", "Other public"), "cuft_per_year"] == pytest.approx(5000.0)
    state = t[t["level"] == tn.Level.STATE.value].set_index("owner_group")["cuft_per_year"]
    assert state["Federal (NF)"] == pytest.approx(3000.0)
    # Every level holds the same volume: the county and unit rows partition the state's.
    for level in tn.Level:
        assert t[t["level"] == level.value]["cuft_per_year"].sum() == pytest.approx(14_000.0)


def test_a_tpo_county_outside_the_unit_map_stops_the_build():
    df = production([(2022, 7, 4, 1, 1, 1.0)])
    with pytest.raises(ValueError, match="12007"):
        tn.target_table(df, UNITS, tn.Period.Y2022, tn.SourceSet.ALL_SOURCES, survey_years=[2022])


def test_load_keeps_fips_as_strings(tmp_path):
    df = production([(2022, 1, 4, 1, 1, 1.0)])
    t = tn.target_table(df, UNITS, tn.Period.Y2022, tn.SourceSet.ALL_SOURCES, survey_years=[2022])
    path = tmp_path / "t.csv"
    t.to_csv(path, index=False)
    back = tn.load_targets(path)
    assert back["county_fips"].dropna().str.len().eq(5).all()
    assert set(back["unitcd"].dropna()) == {"1", "2"}


def test_unit_caps_are_county_totals_and_the_units_owner_totals_per_cycle():
    df = production([
        (2022, 1, 1, 1, 1, 1.0), (2022, 3, 4, 1, 1, 6.0), (2022, 5, 2, 1, 1, 5.0),
    ])
    t = tn.target_table(df, UNITS, tn.Period.Y2022, tn.SourceSet.ALL_SOURCES, survey_years=[2022])
    caps = tn.unit_caps(t, "1", tn.Period.Y2022, cycle_years=5)
    assert caps["county"] == {"12001": 5000.0, "12003": 30000.0}
    assert caps["owner_group"] == {"Federal (NF)": 5000.0, "Other public": 0.0,
                                   "Private": 30000.0}
    assert caps["total"] == {"": 35000.0}


def test_dade_keys_on_miami_dades_current_fips():
    df = production([(2013, 25, 4, 1, 1, 1.0)])
    rw = tn.roundwood(df, tn.SourceSet.ALL_SOURCES)
    assert rw["county_fips"].tolist() == ["12086"]
