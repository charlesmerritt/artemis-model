"""`leto`'s area: what it builds and reports for the counties or state asked for (ADR 0010)."""

import pandas as pd
import pytest

from pipeline import run, run_area
from pipeline.run_area import AreaError, leto_area

FLORIDA = run_area.survey_units(run_area.tn.load_targets(run_area.CONFIG / "tpo_targets_fl.csv"))


def test_one_county_builds_its_whole_survey_unit_and_reports_itself():
    area = leto_area(["12125"], None, FLORIDA)

    assert area.report == ["12125"]
    assert len(area.run) == 21 and {"12003", "12125"} <= set(area.run)
    assert {FLORIDA[f] for f in area.run} == {FLORIDA["12125"]}


def test_a_state_builds_and_reports_every_county():
    area = leto_area(None, "12", FLORIDA)
    assert area.run == area.report == sorted(FLORIDA) and len(area.run) == 67


def test_a_repair_without_the_rest_of_the_unit_is_refused():
    pilot = ["12003", "12023", "12047", "12121", "12125"]
    with pytest.raises(AreaError, match="survey unit 1 has to run whole.*lacks 16 of its counties"):
        leto_area(["12125"], None, pilot)


def test_no_area_is_an_error_not_a_default(tmp_path):
    (tmp_path / "manifest.json").write_text('{"counties": ["12125 Union"]}')
    with pytest.raises(SystemExit, match="error: name the area to run"):
        run.main(["leto", str(tmp_path / "run"), "--repair", str(tmp_path)])


def test_an_unknown_county_and_a_two_state_run_are_refused():
    with pytest.raises(AreaError, match="no TPO target row for county 12999"):
        leto_area(["12999"], None, FLORIDA)
    with pytest.raises(AreaError, match="one state, not 2"):
        leto_area(["12125", "13007"], None, FLORIDA)


def test_a_state_with_no_target_table_is_built_as_asked_with_a_warning(caplog):
    area = leto_area(["23003"], None, ["23003", "23005"])
    assert area.run == area.report == ["23003"]
    assert "no TPO target table for state 23" in caplog.text


def test_stands_that_do_not_say_their_county_have_no_area(tmp_path):
    with pytest.raises(AreaError, match="does not say which counties"):
        run_area.run_counties(tmp_path, pd.DataFrame({"unit_id": ["a"]}))
