"""The review's questions of a finished plan (`pipeline.plan_review`), on a landscape small
enough to work out by hand."""

import json

import pandas as pd
import pytest

from pipeline import plan_review as pr
from pipeline.fia_evalid import Attribute

LONG_CN = "1234567890123456789"          # 19 digits: a float64 would round it
FAMILIES = {"no_management": "no_management", "thin": "commercial_thin",
            "clearcut": "regeneration_harvest"}
# unit: county, owner class, owner group, unit class, acres, prescription, removed, end, FORTYPCD, age
UNITS = {
    "12021-1": ("12021", "Collier", "federal", "Other public", "managed", 40.0, "clearcut", 400.0, 60.0, 609, 80),
    "12021-2": ("12021", "Collier", "federal", "Other public", "non_timberland", 60.0, "no_management", 0.0, 90.0, 982, 40),
    "12021-3": ("12021", "Collier", "state", "Other public", "managed", 10.0, "thin", 0.0, 30.0, 142, 30),
    "12003-1": ("12003", "Baker", "corporate", "Private", "managed", 100.0, "clearcut", 5000.0, 700.0, 161, 22),
    "12003-2": ("12003", "Baker", "family", "Private", "managed", 50.0, "no_management", 0.0, 900.0, 161, 5),
    "12003-3": ("12003", "Baker", "family", "Private", "riparian", 20.0, "no_management", 0.0, 800.0, 602, 70),
}


def _plan() -> pd.DataFrame:
    rows = []
    for unit, (fips, county, owner, group, cls, acres, presc, removed, end, _t, _a) in UNITS.items():
        rows.append({"stand_id": unit, "PLT_CN": LONG_CN, "prescription": presc,
                     "base_prescription": presc, "county": county, "county_fips": fips,
                     "survey_unit": "4" if fips == "12021" else "1", "owner_class": owner,
                     "owner_group": group, "unit_class": cls, "acres": acres,
                     "total_removed_cuft": removed, "ending_standing_cuft": end,
                     "cuft_cycle_1": removed, "cuft_cycle_2": 0.0, "cuft_cycle_10": 0.0})
    return pd.DataFrame(rows)


def _stands() -> pd.DataFrame:
    return pd.DataFrame([{"unit_id": u, "FORTYPCD": v[9], "forest_branch": "pine",
                          "stand_age": v[10], "origin": "leto"} for u, v in UNITS.items()])


def _land() -> pd.DataFrame:
    return pr.landscape(_plan(), _stands(), FAMILIES)


# ── what may be cut, and what is ────────────────────────────────────────────────────────


def test_only_managed_units_may_be_cut():
    land = _land().set_index("unit_id")

    assert land["eligible"].to_dict() == {
        "12021-1": True, "12021-2": False, "12021-3": True,
        "12003-1": True, "12003-2": True, "12003-3": False}


def test_a_grow_only_unit_counts_as_no_management_whatever_its_prescription():
    plan = _plan()
    plan.loc[plan["stand_id"] == "12003-3", "base_prescription"] = "clearcut"

    land = pr.landscape(plan, _stands(), FAMILIES).set_index("unit_id")

    assert land.loc["12003-3", "family"] == "no_management"


def test_a_planned_unit_missing_from_the_stands_stops_the_review_and_is_named():
    with pytest.raises(pr.ReviewInputError, match="12003-1"):
        pr.landscape(_plan(), _stands().query("unit_id != '12003-1'"), FAMILIES)


def test_a_prescription_without_a_family_stops_the_review():
    with pytest.raises(pr.ReviewInputError, match="thin"):
        pr.landscape(_plan(), _stands(), {k: v for k, v in FAMILIES.items() if k != "thin"})


def test_control_numbers_stay_exact():
    assert set(_land()["PLT_CN"]) == {LONG_CN}


def test_eligibility_separates_land_that_may_be_cut_from_land_that_is():
    got = pr.eligibility(_land(), ["owner_class"]).set_index("owner_class")

    federal = got.loc["federal"]
    assert (federal["acres"], federal["eligible_acres"], federal["clearcut_acres"]) == (100, 40, 40)
    family = got.loc["family"]
    assert (family["eligible_acres"], family["cutting_acres"]) == (50, 0)
    assert family["cutting_share_of_eligible"] == 0


def test_a_cut_that_removes_no_wood_is_counted_apart():
    got = pr.eligibility(_land(), ["owner_class"]).set_index("owner_class")

    assert got.loc["state", "cutting_acres"] == 10
    assert got.loc["state", "cut_without_volume_acres"] == 10
    assert got.loc["federal", "cut_without_volume_acres"] == 0


def test_a_group_with_no_eligible_land_has_no_share_not_zero():
    got = pr.eligibility(_land(), ["unit_class"]).set_index("unit_class")

    assert pd.isna(got.loc["riparian", "cutting_share_of_eligible"])


def test_eligibility_acres_and_volume_add_up_however_they_are_cut():
    land = _land()
    for by in (["owner_class"], ["county_fips", "county"], ["owner_group", "forest_type_group"]):
        got = pr.eligibility(land, by)
        assert got["acres"].sum() == land["acres"].sum() == 280
        assert got["removed_cuft"].sum() == land["total_removed_cuft"].sum() == 5400


@pytest.mark.parametrize("first,second", [(a, b) for i, a in enumerate(pr.FOREST_TYPE_GROUPS)
                                          for b in pr.FOREST_TYPE_GROUPS[i + 1:]])
def test_forest_type_groups_never_overlap(first, second):
    assert first[1] < second[0] or second[1] < first[0]


def test_the_three_non_timber_types_are_named_not_lost():
    assert [pr.forest_type_group(c) for c in (982, 983, 992)] == [
        "tropical hardwoods", "tropical hardwoods", "exotic hardwoods"]


# ── growth the plan implies ─────────────────────────────────────────────────────────────


def _evalid(counties=("12021", "12003")) -> pd.DataFrame:
    rows = []
    for fips, growth in zip(counties, (0.0, 20.0)):
        for attr, value in ((Attribute.NET_GROWTH, growth), (Attribute.GROWING_STOCK, 1000.0),
                            (Attribute.HARVEST_REMOVALS, 5.0)):
            rows.append({"geography": "county", "county_fips": fips, "attribute": attr.value,
                         "estimate": value})
    for attr, value in ((Attribute.NET_GROWTH, 30.0), (Attribute.GROWING_STOCK, 2500.0),
                        (Attribute.HARVEST_REMOVALS, 9.0)):
        rows.append({"geography": "state", "county_fips": None, "attribute": attr.value,
                     "estimate": value})
    return pd.DataFrame(rows)


START = pd.Series({"12021": 100.0, "12003": 1000.0})


def test_implied_growth_is_what_is_left_and_taken_less_what_was_there():
    got = pr.growth_against_fia(_land(), START, _evalid(), years=50).set_index("county_fips")

    baker = got.loc["12003"]                                  # 2400 left + 5000 cut - 1000 there
    assert baker["implied_net_growth_cuft_per_year"] == pytest.approx(6400 / 50)
    assert baker["implied_growth_to_fia"] == pytest.approx(128 / 20)
    assert baker["harvest_50yr_to_fia_stock"] == pytest.approx(5.0)


def test_a_county_fia_measures_as_not_growing_has_no_growth_ratio():
    got = pr.growth_against_fia(_land(), START, _evalid(), years=50).set_index("county_fips")

    assert pd.isna(got.loc["12021", "implied_growth_to_fia"])
    assert got.loc["12021", "harvest_cuft_per_year"] == pytest.approx(8.0)


def test_the_state_row_uses_fias_own_state_estimate_not_the_sum_of_counties():
    got = pr.growth_against_fia(_land(), START, _evalid(), years=50).set_index("county_fips")

    assert got.loc["state", Attribute.NET_GROWTH.value] == 30.0
    assert got.loc["state", "removed"] == 5400


def test_part_of_a_state_is_never_set_against_the_whole_states_estimate():
    evalid = _evalid(("12021", "12001"))                      # the plan has no unit in 12001

    got = pr.growth_against_fia(_land(), START, evalid, years=50)

    assert "state" not in set(got["county_fips"])


# ── the per-cycle table, read in chunks ─────────────────────────────────────────────────


def _trajectories() -> pd.DataFrame:
    """Two units over cycles 0-3: one clearcut in cycle 2 at age 30, one left to grow."""
    rows = []
    for cycle, (age, standing, removed, act) in enumerate(
            [(20, 100.0, 0.0, "none"), (25, 150.0, 0.0, "none"), (0, 10.0, 190.0, "clearcut"),
             (5, 30.0, 0.0, "none")]):
        rows.append(("12003-1", "h1", cycle, "corporate", "managed", 2.0, age, act, standing, removed))
    for cycle in range(4):
        rows.append(("12003-3", "h2", cycle, "family", "riparian", 1.0, 70 + 5 * cycle, "none",
                     50.0 + 10 * cycle, 0.0))
    return pd.DataFrame(rows, columns=pr.TRAJECTORY_COLUMNS)


COUNTY_OF = {"12003-1": "12003", "12003-3": "12003"}


def _chunked(size: int) -> dict[str, pd.DataFrame]:
    t = _trajectories()
    return pr.trajectory_summaries([t.iloc[i:i + size] for i in range(0, len(t), size)], COUNTY_OF)


@pytest.mark.parametrize("size", [1, 3, 5, 7])
def test_chunks_that_split_a_unit_give_the_same_answer_as_one_read(size):
    whole, split = _chunked(8), _chunked(size)

    for name in ("growth", "age", "runs"):
        pd.testing.assert_frame_equal(whole[name].reset_index(drop=True),
                                      split[name].reset_index(drop=True), check_dtype=False)
    assert split["start"].to_dict() == {"12003": 150.0}


def test_a_clearcuts_age_is_the_stands_before_the_cut_not_the_seedlings_after_it():
    age = _chunked(8)["age"]

    assert age[["activity", "age_class", "acres", "removed_cuft"]].to_dict("records") == [
        {"activity": "clearcut", "age_class": "30-39", "acres": 2.0, "removed_cuft": 190.0}]


def test_growth_counts_what_was_cut_as_grown():
    growth = _chunked(8)["growth"].set_index(["unit_class", "cycle"])["net_growth_cuft_per_ac_yr"]

    assert growth["managed", 2] == pytest.approx((10 + 190 - 150) / (2 * 5))
    assert growth["riparian", 1] == pytest.approx(10 / 5)
    assert growth["all", 1] == pytest.approx((50 + 10) / (3 * 5))
    assert pd.isna(growth["all", 0])


def test_selected_runs_carry_the_acres_and_volume_of_every_unit_on_them():
    runs = pd.DataFrame({"unit_id": list(UNITS), "run_hash": ["a", "b", "a", "a", "c", "c"]})

    got = pr.selected_runs(_land(), runs)

    assert got["acres"].sum() == 280 and got["removed_cuft"].sum() == 5400
    shared = got[got["run_hash"] == "a"].set_index("owner_group")["acres"]
    assert shared.to_dict() == {"Other public": 50.0, "Private": 100.0}


def test_a_unit_without_a_run_stops_the_review():
    runs = pd.DataFrame({"unit_id": list(UNITS)[1:], "run_hash": "a"})

    with pytest.raises(pr.ReviewInputError, match="1 planned units"):
        pr.selected_runs(_land(), runs)


# ── the imagery sample ──────────────────────────────────────────────────────────────────


def test_the_imagery_sample_is_the_same_every_time_and_asks_a_question_of_each_site():
    first, again = (pr.naip_sample(_land(), 2, seed=42) for _ in range(2))

    pd.testing.assert_frame_equal(first, again)
    assert first["unit_id"].is_unique
    assert (first["question"] == first["stratum"].map(pr.NAIP_ANSWERS)).all()
    assert (first["answer"] == "").all()


def test_the_imagery_sample_puts_park_counties_in_their_own_strata():
    got = pr.naip_sample(_land(), 5, seed=42).set_index("unit_id")["stratum"].to_dict()

    assert got["12021-1"] == "watch county, may be cut"
    assert got["12021-2"] == "watch county, grow only"
    assert got["12003-1"] == "clearcut in 2027"
    assert got["12003-2"] == "young stand"
    assert got["12003-3"] == "grow only"


def test_a_unit_too_small_to_judge_is_never_sampled():
    got = pr.naip_sample(_land(), 5, seed=42, min_acres=30.0)

    assert (got["acres"] >= 30).all() and "12021-3" not in set(got["unit_id"])


# ── the command ─────────────────────────────────────────────────────────────────────────


@pytest.fixture
def run_dir(tmp_path):
    d = tmp_path / "run"
    (d / "outputs").mkdir(parents=True)
    _plan().to_csv(d / "plan.csv.gz", index=False)
    _stands().to_csv(d / "stands.csv", index=False)
    rows = []
    for unit, v in UNITS.items():
        for cycle in range(3):
            cut = cycle == 1 and v[6] != "no_management"
            rows.append((unit, f"h-{unit}", cycle, v[2], v[4], v[5], v[10] + 5 * cycle,
                         "clearcut" if cut else "none", 10.0 * v[5], v[7] if cut else 0.0))
    pd.DataFrame(rows, columns=pr.TRAJECTORY_COLUMNS).to_csv(
        d / "outputs" / "trajectories.csv.gz", index=False)
    return d


def test_the_command_writes_every_table_outside_the_run_and_leaves_the_run_alone(
        run_dir, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(pr, "prescription_families", lambda _config: FAMILIES)
    before = {p: p.stat().st_mtime_ns for p in run_dir.rglob("*")}

    pr.main([str(run_dir), "--out", str(tmp_path / "review"), "--sample", "2"])

    head = json.loads(capsys.readouterr().out)
    assert head["acres"] == 280 and head["eligible_acres"] == 200 and head["cutting_acres"] == 150
    assert head["start_cuft"] == 2800
    written = {p.name for p in (tmp_path / "review").iterdir()}
    assert {"headline.json", "watch_counties.csv", "growth_against_fia.csv", "age_at_cut.csv",
            "naip_sample.csv", "selected_runs.csv.gz"} <= written
    assert {p: p.stat().st_mtime_ns for p in run_dir.rglob("*")} == before


def test_the_command_refuses_to_write_inside_the_run(run_dir):
    with pytest.raises(SystemExit):
        pr.main([str(run_dir), "--out", str(run_dir / "review")])
