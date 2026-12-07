"""Timberland: FIA's productivity test on a pixel's plot, with ownership left out (ADR 0006)."""

import pandas as pd
import pytest

from pipeline.timberland import (
    ForestEligibility,
    MissingTimberlandPlots,
    Timber,
    TimberlandPolicy,
    plot_timber,
)

PINE, MANGROVE, MELALEUCA, PALMS = 161, 982, 992, 983
TIMBERLAND_RULE = TimberlandPolicy(ForestEligibility.TIMBERLAND,
                                   frozenset({MANGROVE, MELALEUCA, PALMS}))
PLOT_A = "1234567890123456789"            # 19 digits: must survive exactly
PLOT_B = "100000000000022"


def _cond(*rows):
    return pd.DataFrame(rows, columns=["PLT_CN", "CONDID", "COND_STATUS_CD", "CONDPROP_UNADJ",
                                       "SITECLCD", "RESERVCD"])


def _forest_types(**by_plot):
    return pd.Series(by_plot, dtype="Int64")


def test_a_plot_whose_dominant_condition_is_site_class_one_to_six_is_timberland():
    cond = _cond((PLOT_A, 1, 1, 1.0, 6, 0), (PLOT_B, 1, 1, 1.0, 1, 0))

    timber = plot_timber(cond, pd.Series({PLOT_A: PINE, PLOT_B: PINE}), TIMBERLAND_RULE)

    assert timber.to_dict() == {PLOT_A: Timber.TIMBERLAND, PLOT_B: Timber.TIMBERLAND}


def test_site_class_seven_is_not_timberland():
    cond = _cond((PLOT_A, 1, 1, 1.0, 7, 0))

    assert plot_timber(cond, pd.Series({PLOT_A: PINE}), TIMBERLAND_RULE)[PLOT_A] \
        is Timber.NON_TIMBERLAND


def test_the_dominant_forest_condition_decides_a_plot_of_several_conditions():
    cond = _cond((PLOT_A, 1, 1, 0.3, 7, 0),        # a smaller unproductive forest condition
                 (PLOT_A, 2, 1, 0.5, 4, 0),        # the dominant forest condition
                 (PLOT_A, 3, 2, 0.2, None, 0))     # non-forest: never dominant

    assert plot_timber(cond, pd.Series({PLOT_A: PINE}), TIMBERLAND_RULE)[PLOT_A] \
        is Timber.TIMBERLAND


def test_reserved_status_on_the_plot_is_ignored_ownership_decides_land_status():
    cond = _cond((PLOT_A, 1, 1, 1.0, 3, 1))

    assert plot_timber(cond, pd.Series({PLOT_A: PINE}), TIMBERLAND_RULE)[PLOT_A] \
        is Timber.TIMBERLAND


@pytest.mark.parametrize("forest_type", [MANGROVE, MELALEUCA, PALMS])
def test_a_non_timber_forest_type_is_never_timberland_whatever_its_site_class(forest_type):
    cond = _cond((PLOT_A, 1, 1, 1.0, 3, 0))

    assert plot_timber(cond, pd.Series({PLOT_A: forest_type}), TIMBERLAND_RULE)[PLOT_A] \
        is Timber.NON_TIMBERLAND


def test_a_plot_without_a_cond_row_stops_the_run_and_names_it():
    cond = _cond((PLOT_A, 1, 1, 1.0, 3, 0))

    with pytest.raises(MissingTimberlandPlots, match=PLOT_B):
        plot_timber(cond, pd.Series({PLOT_A: PINE, PLOT_B: PINE}), TIMBERLAND_RULE)


def test_a_plot_without_a_forest_condition_stops_the_run():
    cond = _cond((PLOT_A, 1, 2, 1.0, None, 0))

    with pytest.raises(MissingTimberlandPlots, match=PLOT_A):
        plot_timber(cond, pd.Series({PLOT_A: PINE}), TIMBERLAND_RULE)


def test_a_dominant_condition_without_a_site_class_stops_the_run():
    cond = _cond((PLOT_A, 1, 1, 1.0, None, 0))

    with pytest.raises(MissingTimberlandPlots, match="site class"):
        plot_timber(cond, pd.Series({PLOT_A: PINE}), TIMBERLAND_RULE)


def test_all_forest_makes_every_plot_timberland_without_reading_its_conditions():
    policy = TimberlandPolicy(ForestEligibility.ALL_FOREST, frozenset({MANGROVE}))

    timber = plot_timber(_cond(), pd.Series({PLOT_A: MANGROVE}), policy)

    assert timber.to_dict() == {PLOT_A: Timber.TIMBERLAND}


def test_the_policy_reads_from_config_and_fails_closed_on_an_unknown_value():
    policy = TimberlandPolicy.from_config({"policy": "timberland",
                                           "non_timber_forest_types": [982, 992, 983]})

    assert policy == TIMBERLAND_RULE
    with pytest.raises(ValueError, match="all_forest"):
        TimberlandPolicy.from_config({"policy": "everything", "non_timber_forest_types": []})


def test_the_policy_records_itself_for_the_run_record():
    assert TIMBERLAND_RULE.record() == {"policy": "timberland",
                                        "non_timber_forest_types": [982, 983, 992]}
