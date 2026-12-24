"""Harvest-level scenarios: scaled targets, scenario folders and the tradeoff table."""

import json

import pandas as pd
import pytest

from pipeline import run
from pipeline import scenarios as sc
from tests.test_schedule_partition import STANDS, _run_dir, _targets


def test_every_declared_level_has_a_positive_multiplier_and_the_reference_is_one():
    levels = sc.harvest_levels()
    ref = sc.reference_level()
    assert levels[ref].multiplier == 1.0
    assert all(lvl.multiplier > 0 for lvl in levels.values())


def test_an_undeclared_level_is_refused_by_name():
    with pytest.raises(sc.UnknownLevel, match="no harvest level 'huge'"):
        sc.level("huge")


def test_scaling_keeps_ids_as_strings_and_scales_every_level_row(tmp_path):
    path = _targets(tmp_path)
    base = pd.read_csv(path, dtype=sc.TARGET_ID_DTYPES)
    scaled = sc.scale_targets(base, sc.HarvestLevel("high", 1.25, "High"))
    assert scaled["cuft_per_year"].tolist() == pytest.approx((base["cuft_per_year"] * 1.25).tolist())
    assert scaled["county_fips"].dropna().str.startswith("12").all()
    assert scaled["derivation"].str.endswith("harvest_level high x1.25").all()


def test_prepare_links_the_base_inputs_and_writes_scaled_targets(tmp_path):
    _run_dir(tmp_path)
    targets = _targets(tmp_path)
    out = sc.prepare(tmp_path, sc.HarvestLevel("high", 1.25, "High"), targets)
    assert out == (tmp_path / "scenarios" / "high").resolve()
    for name in ("stands.csv", "library.csv", "fvs_cycles.csv.gz", "tpo_owner_groups.csv"):
        assert (out / name).is_symlink()
    record = json.loads((out / sc.RECORD).read_text())
    assert record["multiplier"] == 1.25 and "stands.csv" in record["linked_inputs"]
    base_total = pd.read_csv(targets)["cuft_per_year"].sum()
    assert pd.read_csv(out / sc.TARGETS)["cuft_per_year"].sum() == pytest.approx(1.25 * base_total)


def test_prepare_refuses_a_run_that_has_no_library(tmp_path):
    (tmp_path / "stands.csv").write_text("unit_id\n")
    with pytest.raises(FileNotFoundError, match="library.csv"):
        sc.prepare(tmp_path, sc.HarvestLevel("high", 1.25, "High"), tmp_path / "t.csv")


def test_prepare_never_replaces_a_real_file_in_the_scenario_folder(tmp_path):
    _run_dir(tmp_path)
    targets = _targets(tmp_path)
    out = tmp_path / "scenarios" / "high"
    out.mkdir(parents=True)
    (out / "stands.csv").write_text("mine\n")
    with pytest.raises(FileExistsError):
        sc.prepare(tmp_path, sc.HarvestLevel("high", 1.25, "High"), targets)


def _schedule_and_merge(d, targets):
    run.main(["schedule", str(d), "--partition", "survey_unit", "--targets", str(targets),
              "--restarts", "2", "--workers", "1", "--cost-form", "chi_squared"])
    run.main(["schedule-merge", str(d), "--targets", str(targets)])


def test_a_scenario_schedules_in_its_own_folder_and_compares_against_the_base(tmp_path):
    _run_dir(tmp_path)
    targets = _targets(tmp_path)
    _schedule_and_merge(tmp_path, targets)
    base_plan = (tmp_path / "plan.csv.gz").read_bytes()

    low = sc.prepare(tmp_path, sc.HarvestLevel("very_low", 0.75, "Very low"), targets)
    _schedule_and_merge(low, low / sc.TARGETS)
    assert (tmp_path / "plan.csv.gz").read_bytes() == base_plan   # the base is untouched
    assert (low / "schedule" / "1" / "plan.csv.gz").exists()

    table = sc.compare([tmp_path, low], tmp_path / "cmp")
    assert table["scenario"].tolist() == ["very_low", sc.reference_level()]
    ref = table.set_index("scenario").loc[sc.reference_level()]
    assert ref["removed_cuft_50yr_pct_vs_ref"] == 0.0
    assert ref["acres"] == pytest.approx(len(STANDS))
    families = [c for c in table if c.startswith("acres_") and not c.endswith("_pct_vs_ref")]
    assert table[families].sum(axis=1).tolist() == pytest.approx(table["acres"].tolist())
    by_cycle = pd.read_csv(tmp_path / "cmp" / "removals_by_cycle.csv")
    assert set(by_cycle["scenario"]) == {"very_low", sc.reference_level()}
    assert by_cycle.groupby("scenario")["removed_cuft"].sum().to_dict() == pytest.approx(
        table.set_index("scenario")["removed_cuft_50yr"].to_dict())


def test_compare_needs_exactly_one_reference():
    rows = [{"scenario": "high", "multiplier": 1.25, "removed_cuft_50yr": 1.0}]
    with pytest.raises(ValueError, match="exactly one"):
        sc.tradeoff_table(rows, "reference")


def test_grow_only_units_count_as_no_management_whatever_they_were_given():
    plan = pd.DataFrame({"base_prescription": ["pine_plantation_short_rotation"] * 2,
                         "unit_class": ["managed", "riparian"]})
    from pipeline.s3_management.regime_assignment import load_regimes_config, prescription_families
    fam = sc._families(plan, prescription_families(load_regimes_config()))
    assert fam.tolist() == ["regeneration_harvest", "no_management"]


def test_the_declared_practice_limits_resolve_to_real_prescriptions():
    limits = sc.practice_limits()
    assert "family_no_clearcut" in limits
    closed = limits["family_no_clearcut"].exclude["family"]
    assert "pine_plantation_short_rotation" in closed and "no_management" not in closed
    assert "family_light_thin" not in closed


def test_a_practice_limit_closes_prescriptions_only_in_its_own_scenario(tmp_path):
    _run_dir(tmp_path)
    targets = _targets(tmp_path)
    _schedule_and_merge(tmp_path, targets)
    base_plan = (tmp_path / "plan.csv.gz").read_bytes()
    base_summary = json.loads((tmp_path / "schedule" / "1" / "summary.json").read_text())

    # Close regeneration harvests to the toy's federal stand (12005-2) only.
    lim = sc.PracticeLimit("federal_no_clearcut", "No federal clearcuts",
                           {"federal": ("pine_plantation_short_rotation",)})
    ref = sc.level(sc.reference_level())
    alt = sc.prepare(tmp_path, ref, targets, lim)
    assert alt.name == "federal_no_clearcut"
    record = json.loads((alt / sc.RECORD).read_text())
    assert record["excluded_prescriptions"] == {"federal": ["pine_plantation_short_rotation"]}
    _schedule_and_merge(alt, alt / sc.TARGETS)

    plan = pd.read_csv(alt / "plan.csv.gz", dtype={"stand_id": str})
    assert plan.set_index("stand_id").loc["12005-2", "prescription"] == "no_management"
    assert sc.excluded_prescriptions(tmp_path) == {}
    assert (tmp_path / "plan.csv.gz").read_bytes() == base_plan            # base untouched
    again = json.loads((tmp_path / "schedule" / "1" / "summary.json").read_text())
    assert again == base_summary
    assert json.loads((alt / "schedule" / "2" / "summary.json").read_text())[
        "inputs_hash"] != json.loads((tmp_path / "schedule" / "2" / "summary.json").read_text())[
        "inputs_hash"]

    table = sc.compare([tmp_path, alt], tmp_path / "cmp").set_index("scenario")
    assert table.loc["federal_no_clearcut", "practice_limit"] == "federal_no_clearcut"
    assert table.loc[sc.reference_level(), "practice_limit"] == ""


def test_the_base_runs_resume_hash_is_the_same_with_or_without_the_limit_code(tmp_path):
    # A base run and a harvest-level scenario carry no limit, so they add no hash term:
    # units finished before this code still resume.
    _run_dir(tmp_path)
    targets = _targets(tmp_path)
    low = sc.prepare(tmp_path, sc.HarvestLevel("very_low", 0.75, "Very low"), targets)
    assert sc.excluded_prescriptions(tmp_path) == {} and sc.excluded_prescriptions(low) == {}
