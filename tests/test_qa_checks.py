"""A check's verdict and its ``checks.csv`` (`pipeline.qa_checks`)."""

import math

import pandas as pd
import pytest

from pipeline import qa_checks as qc
from pipeline.qa_checks import Check, Limits, Status


def test_a_check_must_have_limits_or_say_it_only_reports():
    with pytest.raises(ValueError, match="limits or report_only"):
        Limits()
    with pytest.raises(ValueError, match="not both"):
        Limits(warn_above=1, report_only=True)


def test_a_value_that_only_reports_is_never_a_warning():
    assert Limits(report_only=True).grade(99.0) is Status.INFO


def test_fail_outranks_warn_on_both_sides_and_a_limit_itself_passes():
    limits = Limits(warn_below=0.8, warn_above=1.2, fail_below=0.5, fail_above=1.5)

    assert [limits.grade(v) for v in (0.4, 0.5, 0.8, 1.2, 1.5, 1.6)] == [
        Status.FAIL, Status.WARN, Status.PASS, Status.PASS, Status.WARN, Status.FAIL]


def test_a_value_that_could_not_be_measured_is_not_a_pass():
    assert Limits(warn_above=1).grade(math.nan) is Status.NOT_CHECKED
    assert Limits(report_only=True).grade(math.nan) is Status.NOT_CHECKED


def test_an_unchecked_question_outranks_a_pass_but_not_a_warning():
    assert qc.worst([Status.PASS, Status.NOT_CHECKED]) is Status.NOT_CHECKED
    assert qc.worst([Status.WARN, Status.NOT_CHECKED, Status.INFO]) is Status.WARN


def test_checks_survive_the_csv(tmp_path):
    checks = [Check("leto", "a", Status.WARN, 1.5, "warn above 1", "12003: +1.5%"),
              Check("leto", "b", Status.NOT_CHECKED, limits="fail above 0", note="needs x.csv")]

    back = qc.read_checks(qc.write_checks(tmp_path / "leto", checks))

    assert back[0] == checks[0]
    assert (back[1].status, back[1].note) == (Status.NOT_CHECKED, "needs x.csv")
    assert math.isnan(back[1].value)


def test_the_young_plot_steps_own_checks_read_as_pass_or_fail_and_a_blank_is_no_pass(tmp_path):
    folder = tmp_path / "young_plots"
    folder.mkdir()
    pd.DataFrame({"check": ["ids_join", "counts_match"], "passed": [True, None]}).to_csv(
        folder / qc.CHECKS, index=False)

    back = qc.read_checks(folder / qc.CHECKS)

    assert [(c.stage, c.check, c.status) for c in back] == [
        ("young_plots", "ids_join", Status.PASS), ("young_plots", "counts_match", Status.FAIL)]


def test_a_misspelled_limit_stops(tmp_path):
    (tmp_path / "c.yaml").write_text("leto:\n  drift: {warn_abov: 1}\n")

    with pytest.raises(TypeError, match="warn_abov"):
        qc.load_limits(tmp_path / "c.yaml")
