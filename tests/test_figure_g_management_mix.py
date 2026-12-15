"""Figure G: acres by owner group and prescription family, and the family on each prescription."""

import pytest
import yaml

from pipeline.s3_management import regime_assignment as ra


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
