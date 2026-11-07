"""PER-87: prescriptions as entry lists render the keyfiles the template renderer did.

`fixtures/prescription_parity.json` was written by the template-based renderer before it
was deleted (`fixtures/make_prescription_parity.py` records the two intended departures).
Every prescription in the live config, at every stand age 0-60 and with and without a
stand composition, must still render byte for byte.
"""
from __future__ import annotations

import json

import pytest

from pipeline.s3_management.regime_assignment import load_regimes_config
from tests.fixtures.make_prescription_parity import FIXTURE, render_case

GOLDEN = json.loads(FIXTURE.read_text())


def _case(key: str) -> tuple[str, float, bool]:
    name, age, sdi = key.split("|")
    return name, float(age.removeprefix("age=")), sdi == "sdi=yes"


@pytest.mark.parametrize("key", sorted(GOLDEN))
def test_entry_list_renders_the_template_keyfile(key):
    assert render_case(*_case(key)) == GOLDEN[key]


def test_fixture_covers_every_live_prescription():
    names = {key.split("|")[0] for key in GOLDEN}
    assert names == set(load_regimes_config()["prescriptions"])
