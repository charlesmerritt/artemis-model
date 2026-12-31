"""What the cutting options do to a stand, swept over every prescription, age and offset.

These are the options the statewide Florida schedule chose among (`trajectory_library.OPEN_LIBRARY`
over `config/management_regimes.yaml`). Three tests record a rule a reviewer should agree with or
change, not a rule known to be right; each says so.
"""

import pytest

from pipeline.s3_management.regime_assignment import (
    load_regimes_config,
    prescription_families,
)
from pipeline.s4_fvs import trajectory_library as tl

CONFIG = load_regimes_config()
MANAGED = sorted(p for p in CONFIG["prescriptions"] if p != "no_management")
OWNERS = sorted(CONFIG["owner_classes"])
AGES = [0, 1, 5, 10, 14, 15, 18, 22, 23, 25, 30, 40, 60, 80, 120, 200]
STAND_SPECIES = {"SA": 300.0, "WO": 100.0}               # slash pine and white oak, by density
CLEARCUTTING = sorted(p for p, f in prescription_families(CONFIG).items()
                      if f.value == "regeneration_harvest")


def _entries(prescription, age, offset=0, sdi=STAND_SPECIES):
    base = tl.build_entries(CONFIG, prescription, float(age), tl.RotationMode.REPEAT, sdi)
    return tl.shift_entries(base, offset)


def _clearcut(entry) -> bool:
    return entry.thin.proportion >= 1.0


@pytest.mark.parametrize("offset", tl.OFFSETS_0_25)
@pytest.mark.parametrize("prescription", MANAGED)
class TestEveryOption:
    def test_cuts_fall_on_cycle_years_inside_the_horizon_and_never_twice_in_one(
            self, prescription, offset):
        for age in AGES:
            years = [e.thin.year for e in _entries(prescription, age, offset)]
            assert years == sorted(set(years)), age
            assert all(tl.INV_YEAR < y <= tl.LAST_ENTRY_YEAR and (y - tl.INV_YEAR) % 5 == 0
                       for y in years), age

    def test_no_stand_is_cut_before_age_15(self, prescription, offset):
        for age in AGES:
            born = tl.INV_YEAR - age
            for entry in _entries(prescription, age, offset):
                assert entry.thin.year - born >= 15, (age, entry.thin.year)
                if _clearcut(entry):
                    born = entry.thin.year

    def test_every_clearcut_regrows_and_nothing_else_does(self, prescription, offset):
        for age in AGES:
            for entry in _entries(prescription, age, offset):
                assert bool(entry.regen) == _clearcut(entry), (age, entry.thin.year)
                assert all(0 <= r.year - entry.thin.year < 5 for r in entry.regen), age


def test_only_the_clearcut_family_clearcuts():
    clearcutting = {p for p in MANAGED for age in AGES if any(map(_clearcut, _entries(p, age)))}

    assert clearcutting == set(CLEARCUTTING)


def test_every_managed_prescription_cuts_a_stand_of_harvest_age():
    assert [p for p in MANAGED if not _entries(p, 30)] == []


@pytest.mark.parametrize("branch", ["pine", "hardwood"])
def test_every_owner_has_the_same_cutting_options(branch):
    """Records today's rule, for review: national parks are federal, so they get the full list."""
    options = {o: set(tl.regimes_for(tl.OPEN_LIBRARY, CONFIG, o, branch)) for o in OWNERS}

    assert "federal" in options
    assert all(o == options["federal"] for o in options.values()), options
    assert options["federal"] & set(CLEARCUTTING)


def _regen(prescription, age, sdi=STAND_SPECIES):
    """Each clearcut's regeneration, in order: (years after the cut, natural?, species)."""
    return [(e.regen[0].year - e.thin.year, e.regen[0].natural, {r.species for r in e.regen})
            for e in _entries(prescription, age, sdi=sdi) if e.regen]


def test_loblolly_is_planted_whatever_pine_stood_there():
    """Records today's rule, for review: slash pine ground is replanted to loblolly."""
    planted = [species for p in CLEARCUTTING for age in AGES
               for _, natural, species in _regen(p, age, sdi={"SA": 400.0}) if not natural]

    assert planted and all(species == {"LP"} for species in planted)


@pytest.mark.parametrize("prescription", ["pine_plantation_short_rotation",
                                          "pine_plantation_long_rotation"])
def test_an_older_stands_first_plantation_clearcut_regrows_on_its_own(prescription):
    """Records today's rule, for review: past thinning age, the first clearcut of a planted
    rotation resolves to a plain clearcut, so it regrows naturally and only the next is planted."""
    first, second = _regen(prescription, 30)

    assert first[1:] == (True, {"SA", "WO"})
    assert second[1:] == (False, {"LP"})
    assert _regen(prescription, 5)[0][1:] == (False, {"LP"})


@pytest.mark.xfail(strict=True, reason="issue #159: the configured delay is dropped, so "
                                       "hardwood regrows after one year")
def test_hardwood_regrowth_waits_as_long_as_its_prescription_says():
    want = CONFIG["prescriptions"]["hardwood_clearcut_regen"]["regen"]["delay_years"]

    assert [delay for delay, *_ in _regen("hardwood_clearcut_regen", 80)] == [want]
