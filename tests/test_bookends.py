"""The bookend method: LANDFIRE 2016/2024 strata, the AlphaEarth S3/S4 gate, the minimum patch area."""

import numpy as np
import pandas as pd

from pipeline.s1_initial_state.bookends import (
    ACRES_PER_PIXEL,
    GatedScores,
    apply_mmu,
    legend_code_sets,
    scored_add_back,
    stratify_block,
    unconditional_add_back,
)


def test_legend_code_sets_split_tree_logged_and_water():
    legend = pd.DataFrame({
        "VALUE": [100, 200, 300, 400, 7193, 7292, 9823, 7191],
        "EVT_NAME": [
            "Rocky Mountain Montane Dry-Mesic Mixed Conifer Forest",
            "Eastern Warm Temperate Urban Evergreen Forest",
            "Eastern Warm Temperate Orchard",
            "Introduced Upland Vegetation - Tree",  # Tree lifeform, no excluded prefix
            "Recently Logged Tree",
            "Open Water",
            "Southeastern Ruderal Grassland",
            "Recently Logged Herb",
        ],
        "EVT_LF": ["Tree", "Tree", "Tree", "Tree", "Tree", "NA", "Herbaceous", "Herbaceous"],
    })
    codes = legend_code_sets(legend)
    assert 100 in codes.tree
    assert 400 in codes.tree
    assert 200 not in codes.tree and 300 not in codes.tree  # urban/orchard excluded by design
    assert 7193 in codes.tree and 7193 in codes.logged
    assert 7191 in codes.logged
    assert 7292 == codes.water
    assert 9823 not in codes.tree


def test_stratify_block_classifies_each_history_with_its_vintage_legend():
    legend16 = pd.DataFrame({
        "VALUE": [100, 200, 300, 7191, 7193, 9823, 7292],
        "EVT_NAME": [
            "Montane Mixed Conifer Forest", "Eastern Warm Temperate Urban Evergreen Forest",
            "Eastern Warm Temperate Orchard", "Recently Logged Herb", "Recently Logged Tree",
            "Southeastern Ruderal Grassland", "Open Water",
        ],
        "EVT_LF": ["Tree", "Tree", "Tree", "Herbaceous", "Tree", "Herbaceous", "NA"],
    })
    # New vintage codes differ, so using the 2016 legend for both is wrong.
    legend24 = legend16.copy()
    legend24["VALUE"] = [110, 210, 310, 7291, 7293, 9923, 7392]
    evt16 = np.array([
        [100, 100, 100, 100, 100],
        [200, 200, 200, 200, 200],
        [300, 300, 300, 300, 300],
        [7191, 7191, 7191, 7191, 7191],
        [7193, 7193, 7193, 7193, 7193],
        [9823, 9823, 9823, 9823, 9823],
        [-9999, -9999, -9999, -9999, -9999],
    ])
    evt24 = np.tile([110, 210, 9923, 7392, -9999], (7, 1))
    # Columns are forest, excluded urban tree, grass, water, and unknown.
    # Rows are forest, urban, orchard, logged herb, logged tree, grass, unknown.
    expected = np.array([
        [2, 3, 3, 3, 3],
        [4, 5, 5, 5, 5],
        [4, 5, 5, 5, 5],
        [1, 3, 3, 3, 3],
        [1, 3, 3, 3, 3],
        [4, 5, 5, 5, 5],
        [4, 5, 5, 5, 5],
    ], dtype=np.uint8)
    actual = stratify_block(evt16, evt24, legend_code_sets(legend16), legend_code_sets(legend24))
    np.testing.assert_array_equal(actual, expected)


def test_unconditional_add_back_takes_only_s1_and_s2():
    strata = np.array([[1, 2, 3], [4, 5, 0]], dtype=np.uint8)
    assert np.array_equal(
        unconditional_add_back(strata),
        np.array([[True, True, False], [False, False, False]]),
    )


def test_apply_mmu_drops_8_connected_patches_under_the_minimum_area():
    mask = np.array([[1, 1, 0, 0, 1],
                     [0, 1, 0, 0, 0],
                     [0, 0, 1, 0, 0]], dtype=bool)
    # The diagonal pixel joins the 3-pixel patch (8-connected): 4 pixels; the corner is alone.
    kept = apply_mmu(mask, min_acres=3.5 * ACRES_PER_PIXEL)
    assert kept.tolist() == [[True, True, False, False, False],
                             [False, True, False, False, False],
                             [False, False, True, False, False]]
    assert np.array_equal(apply_mmu(mask, 0.0), mask)


def test_scored_add_back_gates_s3_and_s4_on_both_stages_and_keeps_s1_s2_outright():
    from pipeline.s1_initial_state.embed_holes import SCORE_SCALE

    strata = np.array([[1, 2, 3, 4, 3, 5]], dtype=np.uint8)
    hole = np.ones(strata.shape, dtype=bool)
    prob = np.array([0.0, 0.0, 0.9, 0.9, 0.1, 0.9])
    sim = np.array([0.0, 0.0, 0.95, 0.95, 0.95, 0.95])
    scored = np.stack([prob * SCORE_SCALE, (sim + 1) * SCORE_SCALE]).astype(np.uint16)
    gate = GatedScores(similarity_threshold=0.9, decision_threshold=0.5)
    out = scored_add_back(strata, hole, scored, gate, min_acres=0.0)
    assert out[0].tolist() == [True, True, True, True, False, False]


def test_per_zone_gates_take_each_pixels_zone_thresholds_and_pass_nothing_off_a_zone():
    from pipeline.s1_initial_state.bookends import GatedScores

    gate = GatedScores.per_zone(np.array([[1, 2, 0, 3]], dtype=np.uint16),
                                {1: GatedScores(0.9, 0.5), 2: GatedScores(0.8, 0.6)})
    assert gate.similarity_threshold.tolist() == [[0.9, 0.8, np.inf, np.inf]]
    assert gate.decision_threshold.tolist() == [[0.5, 0.6, np.inf, np.inf]]


def test_scored_add_back_applies_each_zones_own_thresholds():
    from pipeline.s1_initial_state.bookends import GatedScores, scored_add_back
    from pipeline.s1_initial_state.embed_holes import SCORE_SCALE

    strata = np.full((1, 2), 3, dtype=np.uint8)
    # Both pixels: probability 0.55, similarity 0.85.
    scored = np.stack([np.full((1, 2), 0.55 * SCORE_SCALE), np.full((1, 2), 1.85 * SCORE_SCALE)])
    gate = GatedScores.per_zone(np.array([[1, 2]], dtype=np.uint16),
                                {1: GatedScores(0.9, 0.5), 2: GatedScores(0.8, 0.5)})
    accepted = scored_add_back(strata, np.ones((1, 2), dtype=bool), scored, gate, min_acres=0.0)
    assert accepted.tolist() == [[False, True]]
