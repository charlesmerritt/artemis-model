"""Prescriptions are chosen per Harris owner class (config/management_regimes.yaml)."""

from copy import deepcopy

import pytest

from pipeline.s3_management.regime_assignment import (
    assign_prescription, eligible_prescriptions, load_regimes_config,
)


def test_corporate_pine_stand_takes_the_corporate_menu():
    p = assign_prescription({"OWN_CODE": 4, "FORTYPCD": 161, "stand_age": 22})
    assert p.owner_class == "corporate"
    # The declared default is the pulpwood rotation, rather than any allowed menu entry.
    assert p.prescription_id == "pine_plantation_short_rotation"
    # Past the thin at 15: only the regeneration harvest at 25, in the next cycle.
    assert [(op.year, op.cut.proportion) for op in p.operations] == [(2027, 1.0)]
    assert p.regen_slot == "planted_pine_regen"


def test_a_rotation_past_its_thin_still_replants():
    p = assign_prescription({"OWN_CODE": 4, "FORTYPCD": 161, "stand_age": 22})
    (harvest,) = p.operations
    assert [(r.year, r.species, r.natural) for r in harvest.regeneration] == [(2028, "LP", False)]
    assert "thin dropped: stand is at or past rotation age" in p.notes


def _with_default(entries):
    config = deepcopy(load_regimes_config())
    config["prescriptions"]["custom"] = {"forest_types": ["any"], "entries": entries}
    for spec in config["owner_classes"].values():
        spec["default"] = {branch: "custom" for branch in spec["default"]}
    return config


def _assign(entries, age=30, **unit):
    return assign_prescription({"OWN_CODE": 4, "FORTYPCD": 161, "stand_age": age, **unit},
                               config=_with_default(entries))


def test_a_repeated_entry_expands_every_interval_through_until():
    p = _assign([{"kind": "selection", "anchor": "years_from_start", "at": 10,
                  "every": 10, "until": 30, "proportion": 0.2}])
    assert [(op.year, op.cut.min_dbh, op.cut.max_dbh) for op in p.operations] == [
        (2032, 0.0, 999.0), (2042, 0.0, 999.0), (2052, 0.0, 999.0)]


def test_a_commercial_thin_keeps_its_own_dbh_window_and_species():
    p = _assign([{"kind": "commercial_thin", "anchor": "years_from_start", "at": 5,
                  "min_dbh": 4.0, "max_dbh": 9.0, "proportion": 0.3, "species": 131}])
    (op,) = p.operations
    assert (op.year, op.cut.min_dbh, op.cut.max_dbh, op.cut.proportion, op.cut.species) == (
        2027, 4.0, 9.0, 0.3, 131)
    assert op.regeneration == ()


def test_natural_regeneration_follows_the_stand_composition():
    p = _assign([{"kind": "regeneration_harvest", "anchor": "stand_age", "at": 40,
                  "regeneration": {"mode": "natural"}}], stand_sdi={"WO": 3.0, "SU": 1.0})
    (harvest,) = p.operations
    assert harvest.year == 2032
    assert [(r.species, r.trees_per_acre, r.natural) for r in harvest.regeneration] == [
        ("WO", 300.0, True), ("SU", 100.0, True)]


@pytest.mark.parametrize("entry, message", [
    ({"kind": "selection", "anchor": "years_from_start", "at": 10, "proportion": 0.2,
      "interval": 10}, "unknown entry keys"),
    ({"kind": "commercial_thin", "anchor": "years_from_start", "at": 10, "proportion": 0.2},
     "missing"),
    ({"kind": "regeneration_harvest", "anchor": "stand_age", "at": 25, "proportion": 0.5,
      "regeneration": {"mode": "plant"}}, "not allowed"),
    ({"kind": "selection", "anchor": "years_from_start", "at": 10, "proportion": 0.2,
      "every": 10}, "go together"),
])
def test_a_malformed_entry_is_a_config_error(entry, message):
    with pytest.raises(ValueError, match=message):
        _assign([entry])


@pytest.mark.parametrize("field, value", [
    ("kind", "shelterwood"), ("anchor", "calendar_year")])
def test_an_unknown_kind_or_anchor_is_a_config_error(field, value):
    entry = {"kind": "selection", "anchor": "years_from_start", "at": 10, "proportion": 0.2}
    with pytest.raises(ValueError):
        _assign([{**entry, field: value}])


@pytest.mark.parametrize("owner", ["family", "corporate", "tribal", "federal", "state", "local", "unknown"])
def test_every_harris_forest_class_may_decline_to_harvest(owner):
    assert "no_management" in eligible_prescriptions(owner)
