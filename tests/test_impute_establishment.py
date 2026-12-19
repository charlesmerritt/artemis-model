"""Nearest-neighbour establishment imputation for recovered TreeMap patches."""


import numpy as np
import pandas as pd
import pytest

from pipeline.s1_initial_state.impute_establishment import (
    donor_assignments,
    label_patches,
)


def test_label_patches_is_8_connected():
    mask = np.zeros((5, 5), dtype=bool)
    mask[0, 0] = True
    mask[1, 1] = True  # diagonal neighbour: same patch
    mask[3, 3] = True  # separate patch
    labels, count = label_patches(mask)
    assert count == 2
    assert labels[0, 0] == labels[1, 1]
    assert labels[3, 3] != labels[0, 0]


def test_donor_is_the_modal_neighbour_tm_id():
    # A 2x2 patch; the ring around it holds three pixels of plot 12 and one of plot 7.
    donors = np.zeros((7, 7), dtype=np.int32)
    donors[0, 0:3] = 12
    donors[0, 3] = 7
    donors[1, 0] = 12
    patch = np.zeros((7, 7), dtype=bool)
    patch[2:4, 2:4] = True
    labels, count = label_patches(patch)
    assignments, unresolved = donor_assignments(donors, labels)
    assert count == 1
    assert unresolved == []
    assert assignments.loc[1, "donor_tm_id"] == "12"


def test_tie_break_prefers_the_lowest_tm_id():
    donors = np.zeros((7, 7), dtype=np.int32)
    donors[0, 0:2] = 20
    donors[0, 2:4] = 9
    patch = np.zeros((7, 7), dtype=bool)
    patch[2:4, 2:4] = True
    labels, _ = label_patches(patch)
    assignments, _ = donor_assignments(donors, labels)
    assert assignments.loc[1, "donor_tm_id"] == "9"


def test_donor_ring_expands_past_zero_valued_hole_pixels():
    # Pixels adjacent to the patch are TreeMap holes (0); the only donors sit
    # one pixel further out. The ring must expand past the holes.
    donors = np.zeros((9, 9), dtype=np.int32)
    donors[0, 3:6] = 33
    patch = np.zeros((9, 9), dtype=bool)
    patch[3:6, 3:6] = True
    patch[3, 2] = True  # second patch pixel directly beside a donor column
    patch[2, 2] = True  # diagonal arm, so the hole band is thicker
    labels, count = label_patches(patch)
    assignments, unresolved = donor_assignments(donors, labels)
    assert count == 1
    assert unresolved == []
    assert assignments.loc[1, "donor_tm_id"] == "33"


def test_unresolvable_patch_is_reported_not_assigned():
    donors = np.zeros((9, 9), dtype=np.int32)  # no donors anywhere
    patch = np.zeros((9, 9), dtype=bool)
    patch[3:6, 3:6] = True
    labels, _ = label_patches(patch)
    assignments, unresolved = donor_assignments(donors, labels, ring_radii=(3,))
    assert unresolved == [1]
    assert pd.isna(assignments.loc[1, "donor_tm_id"])


def test_assignment_carries_patch_geometry_and_stratum():
    donors = np.zeros((9, 9), dtype=np.int32)
    donors[0, 3:6] = 55
    patch = np.zeros((9, 9), dtype=bool)
    patch[3:6, 3:6] = True
    strata = np.zeros((9, 9), dtype=np.uint8)
    strata[patch] = 1  # S1
    labels, _ = label_patches(patch)
    assignments, unresolved = donor_assignments(donors, labels, strata=strata)
    row = assignments.loc[1]
    assert row["pixels"] == 9
    assert row["acres"] == pytest.approx(2.0016)
    assert row["stratum"] == 1
    # S1 was cut before the 2016 vintage: establishment window closes at 2016.
    assert row["est_year_low"] is None and row["est_year_high"] == 2016


# ── scaled nearest-neighbour establishment ──────────────────────────────────────────────

from pipeline.s1_initial_state.impute_establishment import (  # noqa: E402
    EstablishmentDensity as D,
    EstablishmentMode as M,
    EstablishmentPolicy,
    establishment_effect,
    live_stand_metrics,
    scaled_establishment_lists,
    unestablished_donors,
)
from pipeline.s1_initial_state.young_stand_profiles import (  # noqa: E402
    BA_FACTOR,
    ForestTypeGroup as G,
    YoungStandProfile,
)

BIG_CN = "1234567890123456789"   # a 19-digit PLT_CN that a float would round


def _policy(density=D.FOREST_TYPE_PROFILE, modes=None) -> EstablishmentPolicy:
    slash = YoungStandProfile(tpa=600.0, dbh_in=2.5, ht_ft=12.0, n_plots=400,
                              profile_from=G.LONGLEAF_SLASH)
    return EstablishmentPolicy(
        target_age=5, density=density,
        stratum_modes=modes or {1: M.SCALED_YOUNG, 2: M.DONOR_AS_IS, 3: M.SCALED_YOUNG, 4: M.SCALED_YOUNG},
        profiles={G.LONGLEAF_SLASH: slash})


def _donor_table() -> pd.DataFrame:
    # Mature slash pine donor 55: 90 TPA slash (111) and 30 TPA sweetgum (611) alive, one dead tree.
    return pd.DataFrame({
        "TM_ID": ["55", "55", "55", "55"],
        "PLT_CN": [BIG_CN] * 4,
        "STATUSCD": [1, 1, 1, 2],
        "TPA_UNADJ": [60.0, 30.0, 30.0, 6.0],
        "SPCD": [111, 111, 611, 111],
        "DIA": [10.0, 12.0, 8.0, 9.0],
        "HT": [70.0, 75.0, 50.0, 60.0],
        "CR": [40, 35, 30, 0],
    })


FORTYPES = pd.Series({"55": 142})


def test_stratum_modes_follow_config_and_unlisted_strata_are_scaled():
    policy = _policy()
    assert policy.mode_for(1) is M.SCALED_YOUNG
    assert policy.mode_for(2) is M.DONOR_AS_IS
    assert policy.mode_for(0) is M.SCALED_YOUNG   # no stratum: no evidence of standing forest


def test_committed_policy_scales_s1_s3_s4_and_keeps_s2_as_is():
    from pipeline.s1_initial_state.impute_establishment import load_establishment_policy

    policy = load_establishment_policy()
    assert [policy.mode_for(s) for s in (1, 2, 3, 4)] == [
        M.SCALED_YOUNG, M.DONOR_AS_IS, M.SCALED_YOUNG, M.SCALED_YOUNG]
    assert policy.target_age == 5
    assert policy.density is D.FOREST_TYPE_PROFILE


def test_scaled_list_takes_species_shares_from_the_donor_and_density_and_size_from_the_profile():
    keys = pd.DataFrame({"TM_ID": ["55"], "establishment_mode": [M.SCALED_YOUNG]})
    lists = scaled_establishment_lists(keys, _donor_table(), FORTYPES, _policy())
    assert lists["SPCD"].tolist() == [111, 611]                       # one row per live species
    assert lists["TPA_UNADJ"].tolist() == pytest.approx([600 * 90 / 120, 600 * 30 / 120])
    assert lists["DIA"].tolist() == [2.5, 2.5]
    assert lists["HT"].tolist() == [12.0, 12.0]
    assert (lists["STATUSCD"] == 1).all()
    assert (lists["establishment_mode"] == "scaled_young").all()
    assert (lists["establishment_age"] == 5).all()
    assert (lists["forest_type_group"] == "longleaf_slash").all()
    assert lists["PLT_CN"].tolist() == [BIG_CN, BIG_CN]                # the donor's, digit for digit


def test_donor_density_keeps_the_donor_tpa_but_still_resets_size():
    keys = pd.DataFrame({"TM_ID": ["55"], "establishment_mode": [M.SCALED_YOUNG]})
    lists = scaled_establishment_lists(keys, _donor_table(), FORTYPES, _policy(density=D.DONOR))
    assert lists["TPA_UNADJ"].tolist() == pytest.approx([90.0, 30.0])
    assert lists["DIA"].tolist() == [2.5, 2.5]


def test_donor_as_is_rows_are_the_verbatim_tree_rows():
    keys = pd.DataFrame({"TM_ID": ["55"], "establishment_mode": [M.DONOR_AS_IS]})
    lists = scaled_establishment_lists(keys, _donor_table(), FORTYPES, _policy())
    assert len(lists) == 4                                             # dead tree included, as published
    assert lists["DIA"].tolist() == [10.0, 12.0, 8.0, 9.0]
    assert (lists["establishment_mode"] == "donor_as_is").all()
    assert lists["establishment_age"].isna().all()


def test_one_donor_can_seed_both_modes_and_each_is_keyed_separately():
    keys = pd.DataFrame({"TM_ID": ["55", "55"], "establishment_mode": [M.SCALED_YOUNG, M.DONOR_AS_IS]})
    lists = scaled_establishment_lists(keys, _donor_table(), FORTYPES, _policy())
    assert lists.groupby("establishment_mode").size().to_dict() == {"donor_as_is": 4, "scaled_young": 2}


def test_the_donor_forest_type_group_picks_the_profile():
    policy = _policy()
    policy.profiles[G.OAK_GUM_CYPRESS] = YoungStandProfile(900.0, 1.8, 10.0, 5, G.HARDWOOD)
    keys = pd.DataFrame({"TM_ID": ["55"], "establishment_mode": [M.SCALED_YOUNG]})
    lists = scaled_establishment_lists(keys, _donor_table(), pd.Series({"55": 608}), policy)
    assert lists["TPA_UNADJ"].sum() == pytest.approx(900.0)
    assert (lists["forest_type_group"] == "oak_gum_cypress").all()


def test_live_stand_metrics_count_only_live_trees():
    m = live_stand_metrics(_donor_table(), keys=["TM_ID"])
    assert m.loc["55", "live_tpa"] == pytest.approx(120.0)
    ba = BA_FACTOR * (60 * 100 + 30 * 144 + 30 * 64)
    assert m.loc["55", "live_ba_ft2_per_ac"] == pytest.approx(ba)


def test_establishment_effect_compares_mature_donors_with_what_is_established():
    keys = pd.DataFrame({"TM_ID": ["55", "55"], "establishment_mode": [M.SCALED_YOUNG, M.DONOR_AS_IS]})
    lists = scaled_establishment_lists(keys, _donor_table(), FORTYPES, _policy())
    acres = pd.DataFrame({"TM_ID": ["55", "55", "55"],
                          "establishment_mode": ["scaled_young", "scaled_young", "donor_as_is"],
                          "acres": [10.0, 30.0, 5.0]})
    effect = establishment_effect(acres, _donor_table(), lists)
    mature_ba = BA_FACTOR * (60 * 100 + 30 * 144 + 30 * 64)
    young_ba = BA_FACTOR * 600 * 2.5**2
    young = effect["by_mode"]["scaled_young"]
    assert young["acres"] == pytest.approx(40.0)
    assert young["mature_donor"]["live_ba_ft2"] == pytest.approx(40 * mature_ba, rel=1e-3)
    assert young["established"]["live_ba_ft2"] == pytest.approx(40 * young_ba, rel=1e-3)
    assert young["established"]["live_tpa"] == pytest.approx(600.0)
    as_is = effect["by_mode"]["donor_as_is"]
    assert as_is["established"]["live_ba_ft2"] == pytest.approx(as_is["mature_donor"]["live_ba_ft2"])
    total = effect["total"]
    assert total["acres"] == pytest.approx(45.0)
    assert total["established"]["live_ba_ft2"] == pytest.approx(40 * young_ba + 5 * mature_ba, rel=1e-3)


def _dead_donor_table() -> pd.DataFrame:
    # Donor 66: one standing-dead tree and nothing alive, so no species mix to scale.
    return pd.DataFrame({"TM_ID": ["66"], "PLT_CN": ["987654321098765432"], "STATUSCD": [2],
                         "TPA_UNADJ": [6.0], "SPCD": [111], "DIA": [9.0], "HT": [60.0], "CR": [0]})


def test_a_scaled_donor_without_live_trees_is_reported_not_silently_dropped(caplog):
    keys = pd.DataFrame({"TM_ID": ["55", "66"], "establishment_mode": [M.SCALED_YOUNG] * 2})
    table = pd.concat([_donor_table(), _dead_donor_table()], ignore_index=True)
    lists = scaled_establishment_lists(keys, table, pd.Series({"55": 142, "66": 142}), _policy())
    assert set(lists["TM_ID"]) == {"55"}
    assert "66" in caplog.text                                         # warned, by TM_ID
    missing = unestablished_donors(keys, lists)
    assert missing.to_dict("records") == [{"TM_ID": "66", "establishment_mode": "scaled_young"}]


def test_no_donors_give_an_empty_list_that_keeps_the_list_columns():
    keys = pd.DataFrame({"TM_ID": pd.Series(dtype="string"), "establishment_mode": pd.Series(dtype="string")})
    lists = scaled_establishment_lists(keys, _donor_table(), FORTYPES, _policy())
    assert lists.empty
    assert list(lists.columns) == [*_donor_table().columns, "establishment_mode",
                                   "establishment_age", "forest_type_group"]
    assert lists.groupby("establishment_mode").size().to_dict() == {}


def test_establishment_effect_of_no_acres_is_empty_not_an_error():
    keys = pd.DataFrame({"TM_ID": pd.Series(dtype="string"), "establishment_mode": pd.Series(dtype="string")})
    lists = scaled_establishment_lists(keys, _donor_table(), FORTYPES, _policy())
    acres = pd.DataFrame({"TM_ID": pd.Series(dtype="string"),
                          "establishment_mode": pd.Series(dtype="string"), "acres": pd.Series(dtype=float)})
    effect = establishment_effect(acres, _donor_table().iloc[:0], lists)
    assert effect["by_mode"] == {}
    assert effect["total"]["acres"] == 0.0
    assert effect["total"]["established"]["live_tpa"] is None


def test_an_unestablished_donor_counts_its_acres_with_nothing_established():
    keys = pd.DataFrame({"TM_ID": ["66"], "establishment_mode": [M.SCALED_YOUNG]})
    lists = scaled_establishment_lists(keys, _dead_donor_table(), pd.Series({"66": 142}), _policy())
    acres = pd.DataFrame({"TM_ID": ["66"], "establishment_mode": ["scaled_young"], "acres": [10.0]})
    effect = establishment_effect(acres, _dead_donor_table(), lists)
    assert effect["total"]["established"] == {"live_tpa": 0.0, "live_ba_ft2_per_ac": 0.0,
                                              "live_trees": 0, "live_ba_ft2": 0}


# ── the profile pools, gaps in the patch labels, a donor the tree table lacks ──────────


def test_a_group_without_a_profile_borrows_the_nearest_pool_up_the_tree():
    slash = YoungStandProfile(600.0, 2.5, 12.0, 400, G.LONGLEAF_SLASH)
    softwood = YoungStandProfile(700.0, 2.0, 11.0, 900, G.SOFTWOOD)
    every = YoungStandProfile(800.0, 1.5, 9.0, 5000, G.ALL)
    policy = EstablishmentPolicy(5, D.FOREST_TYPE_PROFILE, {},
                                 {G.LONGLEAF_SLASH: slash, G.SOFTWOOD: softwood, G.ALL: every})
    assert policy.profile_for(G.LONGLEAF_SLASH) is slash                 # its own first
    assert policy.profile_for(G.LOBLOLLY_SHORTLEAF) is softwood          # one pool up
    assert policy.profile_for(G.OAK_GUM_CYPRESS) is every                # hardwood -> all
    assert policy.profile_for(G.ALL) is every


def test_a_group_with_no_profile_anywhere_up_the_tree_is_an_error():
    policy = EstablishmentPolicy(5, D.FOREST_TYPE_PROFILE, {},
                                 {G.LONGLEAF_SLASH: YoungStandProfile(1.0, 1.0, 1.0, 1, G.LONGLEAF_SLASH)})
    # The message names the last pool reached, not the group asked for.
    with pytest.raises(KeyError, match="no young-stand profile for all or any pool above it"):
        policy.profile_for(G.OAK_PINE)


def test_a_patch_id_missing_from_the_labels_gets_no_row():
    donors = np.array([[5, 5, 5, 5, 5]])
    labels = np.array([[0, 1, 0, 3, 0]])       # no patch 2
    assignments, unresolved = donor_assignments(donors, labels)
    assert assignments.index.tolist() == [1, 3]
    assert assignments["donor_tm_id"].tolist() == ["5", "5"]
    assert unresolved == []


def test_a_donor_the_tree_table_lacks_gets_no_rows_and_no_warning(caplog):
    keys = pd.DataFrame({"TM_ID": ["55", "77"], "establishment_mode": [M.DONOR_AS_IS] * 2})
    lists = scaled_establishment_lists(keys, _donor_table(), pd.Series({"55": 142, "77": 142}),
                                       _policy())
    assert set(lists["TM_ID"]) == {"55"}
    assert "no live trees" not in caplog.text


def _ring_donors(far_at):
    """A 12 x 20 grid: patch pixel (5, 10), donor 3 diagonal to it, two donor 9s at ``far_at``."""
    donors = np.zeros((12, 20), dtype=int)
    donors[6, 11] = 3
    for r, c in far_at:
        donors[r, c] = 9
    labels = np.zeros((12, 20), dtype=int)
    labels[5, 10] = 1
    return donors, labels


@pytest.mark.parametrize("far_at", [[(0, 10), (0, 11)], [(11, 10), (11, 11)],
                                    [(5, 0), (6, 0)], [(5, 19), (6, 19)]],
                         ids=["above", "below", "left", "right"])
def test_the_ring_is_clipped_on_every_side_to_its_radius(far_at):
    donors, labels = _ring_donors(far_at)
    assignments, unresolved = donor_assignments(donors, labels, ring_radii=(1,))
    assert assignments.loc[1, "donor_tm_id"] == "3" and unresolved == []


def test_a_plot_numbered_1_can_donate_and_an_unreached_patch_is_na():
    donors = np.array([[1, 0, 0, 0, 0, 0]])
    labels = np.array([[0, 1, 0, 0, 0, 2]])
    assignments, unresolved = donor_assignments(donors, labels, ring_radii=(1,))
    assert assignments.loc[1, "donor_tm_id"] == "1"
    unreached = assignments.loc[2, "donor_tm_id"]
    assert pd.isna(unreached) and unreached is not None and unresolved == [2]


def test_a_patch_takes_the_stratum_of_its_own_pixels_not_its_bounding_box():
    labels = np.zeros((3, 3), dtype=int)
    strata = np.ones((3, 3), dtype=int)                  # S1 around a diagonal S4 patch
    for i in range(3):
        labels[i, i], strata[i, i] = 1, 4
    assignments, _ = donor_assignments(np.full((3, 3), 5), labels, strata=strata)
    assert assignments.loc[1, "stratum"] == 4


def test_a_missing_or_treeless_donor_does_not_stop_the_donors_after_it():
    dead = _donor_table().assign(TM_ID="66", STATUSCD=2)
    keys = pd.DataFrame({"TM_ID": ["77", "66", "55"], "establishment_mode": [M.SCALED_YOUNG] * 3})
    lists = scaled_establishment_lists(keys, pd.concat([dead, _donor_table()]),
                                       pd.Series({"55": 142, "66": 142, "77": 142}), _policy())
    assert set(lists["TM_ID"]) == {"55"}
    assert lists.index.tolist() == list(range(len(lists)))


def test_donor_as_is_rows_carry_the_donors_forest_type_group():
    keys = pd.DataFrame({"TM_ID": ["55", "55"], "establishment_mode": [M.SCALED_YOUNG, M.DONOR_AS_IS]})
    lists = scaled_establishment_lists(keys, _donor_table(), FORTYPES, _policy())
    assert (lists["forest_type_group"] == "longleaf_slash").all()
    assert lists.index.tolist() == list(range(6))
