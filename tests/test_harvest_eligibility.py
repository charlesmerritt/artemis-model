"""Age eligibility is applied to actual schedules, including rendered FVS operations."""

from copy import deepcopy

import pytest

from pipeline.harvest_eligibility import (
    HarvestEligibilityPolicy, MissingStandAgeError, UnknownAgeAction, enforce_schedule,
)
from pipeline.s3_management.regime_assignment import (
    assign_prescription, load_regimes_config, resolve_operations,
)
from pipeline.s4_fvs import regime_library, regime_templates


def policy(minimum=15):
    config = deepcopy(load_regimes_config())
    config["harvest_eligibility"]["minimum_age_years"] = minimum
    return HarvestEligibilityPolicy.from_config(config)


def excluding_config():
    """The opt-in alternative to the default hard error: exclude and record why."""
    config = deepcopy(load_regimes_config())
    config["harvest_eligibility"]["unknown_age_action"] = "exclude_managed_candidate"
    return config


def years(name, age, *, minimum=15, horizon=50):
    config = load_regimes_config()
    operations, notes = resolve_operations(
        config["prescriptions"][name], inv_year=2022, cycle_years=5,
        horizon_years=horizon, stand_age=age, harvest_eligibility=policy(minimum),
    )
    return [op.year - 2022 for op in operations], notes


@pytest.mark.parametrize("age,expected", [(0, 15), (4.9, 15), (5, 10), (50, 10)])
def test_family_thin_age_at_entry(age, expected):
    resolved, _ = years("family_light_thin", age)
    assert resolved == [expected]


@pytest.mark.parametrize("minimum,expected", [(15, [15, 30, 45]), (40, [40]), (55, [])])
def test_restoration_shifts_whole_sequence_and_clips_horizon(minimum, expected):
    config = deepcopy(load_regimes_config())
    config["harvest_eligibility"]["minimum_age_years"] = minimum
    p = assign_prescription({"OWN_CODE": 7, "FORTYPCD": 161, "stand_age": 0}, config=config)
    assert [op.year - 2022 for op in p.operations] == expected


def test_repeated_end_bound_is_clamped_instead_of_lost():
    # Deferred from 10 to 15 years out; the window end, 45 after deferral, clamps to 20.
    resolved, _ = years("public_selection_light", 0, horizon=20)
    assert resolved == [15]


@pytest.mark.parametrize("name,age,expected", [
    ("pine_plantation_short_rotation", 0, [15, 25]),
    ("pine_plantation_short_rotation", 22, [5]),
    ("pine_plantation_long_rotation", 0, [20, 35]),
    ("hardwood_clearcut_regen", 0, [50]),
])
def test_existing_higher_age_targets_remain(name, age, expected):
    assert years(name, age)[0] == expected


UNKNOWN_AGES = [None, float("nan"), float("inf"), -1, "bad", True]


def test_configured_policy_errors_on_unknown_age():
    assert policy().unknown_age_action is UnknownAgeAction.ERROR


@pytest.mark.parametrize("age", UNKNOWN_AGES)
def test_unknown_age_is_a_hard_error_for_managed_assignment(age):
    with pytest.raises(MissingStandAgeError, match="stand age"):
        assign_prescription({"OWN_CODE": 4, "FORTYPCD": 161, "stand_age": age})


def test_absent_age_column_is_a_hard_error():
    with pytest.raises(MissingStandAgeError, match="stand age"):
        assign_prescription({"OWN_CODE": 4, "FORTYPCD": 161})


def test_unknown_age_is_a_hard_error_for_library_render():
    with pytest.raises(MissingStandAgeError, match="stand age"):
        regime_library.render_keyfile("MU", "1234567890123456789", "pine_plantation")


def test_unknown_age_still_allowed_where_nothing_is_harvested():
    p = assign_prescription({"OWN_CODE": 8, "FORTYPCD": 161})   # local: grow-only default
    assert p.prescription_id == "no_management" and p.operations == ()
    p = assign_prescription({"OWN_CODE": 4, "FORTYPCD": 161, "SMZ_Pct": 100})
    assert p.prescription_id == "no_management" and p.operations == ()


def test_missing_stand_age_error_is_a_value_error():
    assert issubclass(MissingStandAgeError, ValueError)


@pytest.mark.parametrize("age", UNKNOWN_AGES)
def test_unknown_age_excludes_managed_assignment_with_reason(age):
    p = assign_prescription({"OWN_CODE": 4, "FORTYPCD": 161, "stand_age": age},
                            config=excluding_config())
    assert p.operations == ()
    assert p.regen_slot is None
    assert "unknown stand age" in " ".join(p.notes)
    key = regime_templates.render_keyfile("MU", "1234567890123456789", p.prescription_id,
                                          p.operations)
    assert "ThinDBH" not in key and "Estab" not in key


def test_leto_age_alias_and_riparian_override():
    p = assign_prescription({"OWN_CODE": 4, "FORTYPCD": 161, "STDAGE_MEAN": 22})
    assert [op.year for op in p.operations] == [2027]
    p = assign_prescription({"OWN_CODE": 4, "FORTYPCD": 161, "STDAGE_MEAN": 22, "SMZ_Pct": 100})
    assert p.operations == () and p.regen_slot is None


@pytest.mark.parametrize("unusable", ["", "bad", float("nan"), -1])
def test_invalid_authoritative_age_is_not_replaced_by_a_lower_priority_alias(unusable):
    # docs/harvest-eligibility.html: the first alias present is authoritative. A
    # unit-average STDAGE_MEAN cannot certify the stand whose own age is invalid.
    with pytest.raises(MissingStandAgeError, match="stand age"):
        assign_prescription({"OWN_CODE": 4, "FORTYPCD": 161,
                             "stand_age": unusable, "STDAGE_MEAN": 22})


@pytest.mark.parametrize("field,value", [
    ("mode", "disabled"), ("underage_action", "ignore"),
    ("unknown_age_action", "assume_mature"), ("minimum_age_years", -1),
    ("minimum_age_years", float("nan")), ("minimum_age_years", float("inf")),
    ("minimum_age_years", True), ("minimum_age_years", "15"),
])
def test_invalid_policy_rejected(field, value):
    config = deepcopy(load_regimes_config())
    config["harvest_eligibility"][field] = value
    with pytest.raises(ValueError, match="harvest_eligibility"):
        HarvestEligibilityPolicy.from_config(config)


@pytest.mark.parametrize("field", ["mode", "minimum_age_years", "underage_action", "unknown_age_action"])
def test_missing_policy_field_rejected(field):
    config = deepcopy(load_regimes_config())
    del config["harvest_eligibility"][field]
    with pytest.raises(ValueError, match="harvest_eligibility"):
        HarvestEligibilityPolicy.from_config(config)


def test_missing_or_misspelled_policy_is_not_ignored():
    with pytest.raises(ValueError, match="harvest_eligibility"):
        HarvestEligibilityPolicy.from_config({})
    config = deepcopy(load_regimes_config())
    config["harvest_eligibility"]["minimum_age"] = 20
    with pytest.raises(ValueError, match="harvest_eligibility"):
        HarvestEligibilityPolicy.from_config(config)


def test_library_uses_same_deferral_and_preserves_operations():
    with pytest.warns(UserWarning, match="deferred"):
        thins = regime_library.build_thins("pine_plantation", stand_age=0)
    assert [(t.year - 2022, t.proportion) for t in thins] == [(15, .4), (30, 1.)]
    exclude = HarvestEligibilityPolicy.from_config(excluding_config())
    with pytest.warns(UserWarning, match="unknown stand age"):
        key = regime_library.render_keyfile("MU", "1234567890123456789", "pine_plantation",
                                            harvest_eligibility=exclude)
    assert "ThinDBH" not in key and "Estab" not in key


def test_library_render_obeys_actual_projection_horizon():
    with pytest.warns(UserWarning):
        key = regime_library.render_keyfile(
            "MU", "1234567890123456789", "pine_plantation", stand_age=0,
            cycle_years=5, num_cycle=4,
        )
    lines = [line for line in key.splitlines() if line.startswith("ThinDBH")]
    assert len(lines) == 1 and "2037" in lines[0]


def test_no_management_is_valid_without_age():
    assert years("no_management", None) == ([], ())
    assert regime_library.build_thins("no_management") == []


def test_grid_deferral_uses_actual_entry_year_and_fractional_age():
    resolved, _ = enforce_schedule(
        {"year": 2032}, stand_age=4.9, inv_year=2022, cycle_years=5,
        horizon_years=50, policy=policy(),
    )
    assert resolved == {"year": 2037}


def test_an_entry_cannot_carry_an_absolute_year_past_the_age_check():
    config = deepcopy(load_regimes_config())
    config["prescriptions"]["family_light_thin"]["entries"][0]["year"] = 2027
    with pytest.raises(ValueError, match="unknown entry keys"):
        assign_prescription({"OWN_CODE": 3, "stand_age": 0}, config=config)


@pytest.mark.parametrize("cycle,horizon", [(0, 50), (-5, 50), (5, -1), (2.5, 50)])
def test_invalid_projection_grid_fails_clearly(cycle, horizon):
    with pytest.raises(ValueError, match="cycle|horizon"):
        enforce_schedule({"year": 2032}, stand_age=0, inv_year=2022,
                         cycle_years=cycle, horizon_years=horizon, policy=policy())


def test_library_rejects_incompatible_cycle_before_fvs_silently_reschedules():
    with pytest.raises(ValueError, match="cycle"):
        regime_library.render_keyfile("MU", "MU", "public_active_thinning",
                                     stand_age=20, cycle_years=10)


def test_changed_harvest_cannot_reuse_original_regeneration_year():
    regen = [regime_templates.Regeneration(year=2048)]
    with pytest.raises(ValueError, match="regeneration"):
        regime_library.render_keyfile("MU", "MU", "pine_plantation",
                                     stand_age=0, regen=regen)
    key = regime_library.render_keyfile("MU", "MU", "pine_plantation",
                                       stand_age=15, regen=regen)
    assert "Estab" in key and "2048" in key
