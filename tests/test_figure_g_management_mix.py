"""Figure G: acres by owner class group and prescription family, and the family on each
prescription."""

import pandas as pd
import pytest
import yaml

from pipeline import outputs_stage as os_
from pipeline import run
from pipeline.s3_management import regime_assignment as ra
from pipeline.s4_fvs import trajectory_library as tl
from tests.test_outputs_stage import CUT, _canonical, _figure_csv
from tests.test_outputs_stage import run_dir  # noqa: F401  (the fixture, through `scheduled`)


def _config_without(tmp_path, prescription: str, family=None):
    config = yaml.safe_load(ra.CONFIG_PATH.read_text())
    if family is None:
        del config["prescriptions"][prescription]["family"]
    else:
        config["prescriptions"][prescription]["family"] = family
    path = tmp_path / "management_regimes.yaml"
    path.write_text(yaml.safe_dump(config))
    return str(path)


def test_every_prescription_in_the_regime_config_declares_a_family():
    config = ra.load_regimes_config()

    families = ra.prescription_families(config)

    assert families.keys() == config["prescriptions"].keys()
    assert families["no_management"] is ra.PrescriptionFamily.NO_MANAGEMENT
    assert families["family_light_thin"] is ra.PrescriptionFamily.COMMERCIAL_THIN
    assert families["public_selection_light"] is ra.PrescriptionFamily.COMMERCIAL_THIN
    assert families["pine_plantation_short_rotation"] is ra.PrescriptionFamily.REGENERATION_HARVEST


def test_a_prescription_without_a_family_fails_the_config_load_naming_it(tmp_path):
    path = _config_without(tmp_path, "public_thin_restore")

    with pytest.raises(ValueError, match="public_thin_restore"):
        ra.load_regimes_config(path)


def test_a_prescription_with_an_unknown_family_fails_the_config_load_naming_it(tmp_path):
    path = _config_without(tmp_path, "family_light_thin", family="partial_cut")

    with pytest.raises(ValueError, match="family_light_thin.*partial_cut"):
        ra.load_regimes_config(path)


# ── figure G through the outputs stage ─────────────────────────────────────────────────

MANAGEMENT_MIX = "g_management_mix"


@pytest.fixture
def scheduled(request):
    """The outputs-stage tests' run folder after ``schedule``."""
    return request.getfixturevalue("run_dir")


def _relabel(d, old: str, new: str) -> None:
    """Swap prescription ``old`` for ``new`` (labels with an offset) in the plan and library."""
    for name in (run.PLAN, run.LIBRARY):
        frame = pd.read_csv(d / name, dtype=str)
        swap = frame["prescription"] == old
        frame.loc[swap, "prescription"] = new
        frame.loc[swap, "base_prescription"] = tl.split_label(new)[0]
        if "fvs_run_id" in frame:
            frame.loc[swap, "fvs_run_id"] = frame.loc[swap, "fvs_run_id"].str.replace(old, new)
        frame.to_csv(d / name, index=False)


def _mix(d) -> pd.DataFrame:
    _canonical(d)
    return _figure_csv(d, MANAGEMENT_MIX).set_index(["owner_class_group", "family"])["acres"]


def test_figure_g_gives_acres_per_owner_class_group_and_family(scheduled):
    # the fixture's units: corporate (TPO Private) and state (TPO Other public)
    _relabel(scheduled, CUT, "public_selection_light@+0")

    g = _mix(scheduled)

    assert g.to_dict() == {
        ("Corporate", "no_management"): 0.0, ("Corporate", "commercial_thin"): 0.0,
        ("Corporate", "regeneration_harvest"): 3.0,
        ("Public", "no_management"): 0.5, ("Public", "commercial_thin"): 3.0,
        ("Public", "regeneration_harvest"): 0.0}


def test_figure_g_acres_sum_to_the_plans_acres_per_owner_class_group(scheduled):
    g = _mix(scheduled)

    assert g.groupby(level="owner_class_group").sum().to_dict() == {"Corporate": 3.0,
                                                                     "Public": 3.5}


def test_figure_g_counts_a_riparian_unit_as_no_management_whatever_its_prescription(scheduled):
    _relabel(scheduled, "no_management", "family_light_thin@+0")   # grows only: no entries

    g = _mix(scheduled)

    assert g[("Public", "no_management")] == 0.5
    assert g[("Public", "commercial_thin")] == 0.0


def test_a_planned_prescription_without_a_family_stops_the_figures_naming_it(scheduled):
    _relabel(scheduled, CUT, "mystery_rx@+0")

    with pytest.raises(ValueError, match="mystery_rx"):
        _canonical(scheduled)

    assert not (scheduled / os_.FIGURES_DIR).exists()
