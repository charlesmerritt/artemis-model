"""The EVT 2022 add-back gate: which LANDFIRE classes may take an add-back proposal."""

from pathlib import Path

import numpy as np
import pandas as pd

from pipeline.s1_initial_state.evt_gate import (
    DEFAULT_EVT_GATE,
    DEVELOPED_BLOCKED,
    PASTURE_BLOCKED,
    QUARRY_PATCH_BLOCKED,
    EvtGatePolicy,
    eligibility,
    patch_blocking,
)

# The published v1 run's legend (improved-rasters-evt2022-gated/aoi_5county/), which
# carries the LF 2022 EVT columns the gate reads and the ``eligible`` column it chose.
PUBLISHED_V1 = Path(__file__).parent / "fixtures" / "evt2022_gate_legend_v1.csv"


def legend(*rows):
    return pd.DataFrame(rows, columns=["VALUE", "EVT_NAME", "EVT_LF", "EVT_PHYS"])


LEGEND = legend(
    (7292, "Open Water", "Water", "Open Water"),
    (7296, "Developed-Low Intensity", "Developed", "Developed-Low Intensity"),
    (7755, "Agriculture-Cultivated Crops and Irrigated Agriculture", "Agriculture", "Agricultural"),
    (7990, "Eastern Warm Temperate Orchard", "Tree", "Agricultural"),
    (7997, "Eastern Warm Temperate Pasture and Hayland", "Herb", "Agricultural"),
    (9001, "Some Pine Forest", "Tree", "Conifer"),
)


def test_v1_reproduces_the_published_legends_eligible_column():
    published = pd.read_csv(PUBLISHED_V1)
    codes = EvtGatePolicy.AGRICULTURE_V1.eligible_codes(published)
    assert sorted(codes) == sorted(published.loc[published["eligible"], "VALUE"])


def test_v2_is_v1_with_the_developed_classes_blocked():
    published = pd.read_csv(PUBLISHED_V1)
    v1 = set(EvtGatePolicy.AGRICULTURE_V1.eligible_codes(published))
    v2 = set(EvtGatePolicy.AGRICULTURE_DEVELOPED_V2.eligible_codes(published))
    assert v1 - v2 == set(DEVELOPED_BLOCKED)
    assert v2 < v1


def test_v1_blocks_crops_and_orchards_keeps_pasture_and_forest():
    codes = set(EvtGatePolicy.AGRICULTURE_V1.eligible_codes(LEGEND))
    assert codes == {7296, 7997, 9001}


def test_the_policy_values_are_the_names_recorded_in_run_summaries():
    assert EvtGatePolicy("evt2022_agriculture_v1") is EvtGatePolicy.AGRICULTURE_V1
    assert EvtGatePolicy("evt2022_agriculture_developed_v2") is EvtGatePolicy.AGRICULTURE_DEVELOPED_V2
    assert EvtGatePolicy("evt2022_agriculture_developed_pasture_v3") is EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_V3
    assert EvtGatePolicy("none") is EvtGatePolicy.NONE


def test_eligibility_fails_closed_on_codes_the_legend_does_not_list_and_on_nodata():
    evt = np.array([[9001, 7997, 7755], [1234, 32767, -9999]], dtype=np.int16)
    ok = eligibility(evt, LEGEND, EvtGatePolicy.AGRICULTURE_V1)
    assert ok.tolist() == [[True, True, False], [False, False, False]]


def test_v2_eligibility_rejects_developed_pixels_v1_accepts():
    evt = np.array([7296, 9001])
    assert eligibility(evt, LEGEND, EvtGatePolicy.AGRICULTURE_V1).tolist() == [True, True]
    assert eligibility(evt, LEGEND, EvtGatePolicy.AGRICULTURE_DEVELOPED_V2).tolist() == [False, True]


def test_no_gate_leaves_every_pixel_eligible():
    evt = np.array([7755, 1234, 32767])
    assert eligibility(evt, LEGEND, EvtGatePolicy.NONE).tolist() == [True, True, True]


def test_v3_is_v2_with_eastern_warm_temperate_pasture_and_hay_blocked():
    published = pd.read_csv(PUBLISHED_V1)
    v2 = set(EvtGatePolicy.AGRICULTURE_DEVELOPED_V2.eligible_codes(published))
    v3 = set(EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_V3.eligible_codes(published))
    assert PASTURE_BLOCKED == (7997,)
    assert v2 - v3 == {7997}


def test_v3_eligibility_rejects_7997_and_keeps_forest():
    evt = np.array([7997, 7296, 9001])
    assert eligibility(evt, LEGEND, EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_V3).tolist() == [False, False, True]


def test_v4_lets_the_same_pixels_through_as_v3():
    published = pd.read_csv(PUBLISHED_V1)
    v3 = set(EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_V3.eligible_codes(published))
    v4 = set(EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_QUARRY_V4.eligible_codes(published))
    assert v4 == v3
    assert 7295 in v4    # a quarry pixel is eligible; v4 gates the patch that touches it


def test_v4_is_the_default_and_its_value_is_recorded_in_run_summaries():
    assert EvtGatePolicy("evt2022_agriculture_developed_pasture_quarry_v4") is DEFAULT_EVT_GATE
    assert DEFAULT_EVT_GATE is EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_QUARRY_V4


def test_only_v4_gates_patches_and_it_gates_those_touching_a_quarry():
    assert QUARRY_PATCH_BLOCKED == (7295,)
    assert EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_QUARRY_V4.patch_blocked_codes == (7295,)
    for policy in set(EvtGatePolicy) - {EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_QUARRY_V4}:
        assert policy.patch_blocked_codes == ()


def test_patch_blocking_marks_quarry_pixels_and_their_eight_neighbours():
    evt = np.full((5, 5), 9001)
    evt[2, 2] = 7295
    blocked = patch_blocking(evt, EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_QUARRY_V4)
    expected = np.zeros((5, 5), dtype=bool)
    expected[1:4, 1:4] = True    # the quarry pixel and its 8 neighbours, diagonals included
    assert blocked.tolist() == expected.tolist()


def test_patch_blocking_is_empty_under_a_gate_without_a_patch_rule():
    evt = np.array([[7295, 9001]])
    assert not patch_blocking(evt, EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_V3).any()
