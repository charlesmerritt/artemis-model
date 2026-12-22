"""County-by-county improvement: the pure core, the grid reads, and the stitch."""

import inspect
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import rasterio
from rasterio.transform import Affine

from pipeline.s1_initial_state import county_improvement as ci
from pipeline.s1_initial_state.add_back_methods import AddBackMethod, ConsensusRule, MethodMasks
from pipeline.s1_initial_state.county_improvement import (
    OUTSIDE,
    DisturbanceWindow,
    Grid,
    TREE_COLUMNS,
    DATA_ROOT,
    Recipe,
    TreeMapProvenance as TP,
    aoi_patch_count,
    county_summary,
    gate_rejections,
    hansen_rule,
    improve_block,
    improve_county,
    obata_rule,
    Inputs,
    required_pad,
    read_on_grid,
    run_manifest,
    SUM_KEYS,
    stitch_establishment,
    stitch_rasters,
    sum_county_summaries,
    sum_gate_rejections,
)
from pipeline.s1_initial_state.evt_gate import EvtGatePolicy
from pipeline.s1_initial_state.impute_establishment import EstablishmentMode as M
from pipeline.s1_initial_state.ownership_repair import OwnershipProvenance as OP

MODES = {1: M.SCALED_YOUNG, 2: M.DONOR_AS_IS, 3: M.SCALED_YOUNG, 4: M.SCALED_YOUNG}

PX = 0.2224  # acres per pixel


def block(tm, land=None, bookends=None, obata=None, nwos=None, strata=None, eligible=None,
          veto=None, hansen=None, **kw):
    tm = np.array(tm, dtype=np.uint32)
    land = np.ones(tm.shape, dtype=bool) if land is None else np.array(land, dtype=bool)
    # Default S2 (tree at both bookends): donor as is, provenance 2.
    strata = np.full(tm.shape, 2, dtype=np.uint8) if strata is None else np.array(strata, dtype=np.uint8)
    masks = MethodMasks({
        AddBackMethod.BOOKENDS: None if bookends is None else np.array(bookends, dtype=bool),
        AddBackMethod.OBATA_DISTURBANCE: None if obata is None else np.array(obata, dtype=bool),
        AddBackMethod.HANSEN_LOSS: None if hansen is None else np.array(hansen, dtype=bool),
    })
    nwos = np.full(tm.shape, 3, dtype=np.uint8) if nwos is None else np.array(nwos, dtype=np.uint8)
    kw.setdefault("rule", ConsensusRule.UNION)
    kw.setdefault("min_acres", 0.0)
    kw.setdefault("stratum_modes", MODES)
    if eligible is not None:
        kw["eligible"] = np.array(eligible, dtype=bool)
    if veto is not None:
        kw["patch_veto"] = np.array(veto, dtype=bool)
    return improve_block(tm, land, masks, strata, nwos, **kw)


def test_an_accepted_patch_takes_its_neighbours_plot_and_is_marked_added_back():
    r = block([[7, 7, 7, 7],
               [7, 0, 0, 7],
               [7, 7, 7, 7]],
              bookends=[[0, 0, 0, 0],
                        [0, 1, 1, 0],
                        [0, 0, 0, 0]])
    assert r.improved[1, 1:3].tolist() == [7, 7]
    assert r.provenance[1, 1:3].tolist() == [TP.ADDED_BACK, TP.ADDED_BACK]
    assert r.provenance[0, 0] == TP.PUBLISHED


def test_a_hole_no_method_proposes_stays_unmapped_land():
    r = block([[7, 0, 0]], bookends=[[0, 1, 0]])
    assert r.improved.tolist() == [[7, 7, 0]]
    assert r.provenance.tolist() == [[TP.PUBLISHED, TP.ADDED_BACK, TP.UNMAPPED_LAND]]


def test_water_is_never_added_back():
    r = block([[7, 0]], land=[[1, 0]], bookends=[[0, 1]])
    assert r.improved.tolist() == [[7, 0]]
    assert r.provenance.tolist() == [[TP.PUBLISHED, TP.WATER]]


def test_patches_under_the_minimum_area_are_dropped():
    tm = [[7, 0, 7, 0, 0, 7]]
    proposed = [[0, 1, 0, 1, 1, 0]]
    r = block(tm, bookends=proposed, min_acres=2 * PX)
    assert r.provenance[0].tolist() == [TP.PUBLISHED, TP.UNMAPPED_LAND, TP.PUBLISHED,
                                        TP.ADDED_BACK, TP.ADDED_BACK, TP.PUBLISHED]


def test_at_least_two_accepts_only_where_two_methods_agree():
    r = block([[7, 0, 0, 7]], bookends=[[0, 1, 1, 0]], obata=[[0, 1, 0, 0]],
              rule=ConsensusRule.AT_LEAST_TWO)
    assert r.provenance[0].tolist() == [TP.PUBLISHED, TP.ADDED_BACK, TP.UNMAPPED_LAND, TP.PUBLISHED]
    assert r.method_bits[0].tolist() == [0, 1 | 2, 1, 0]


def test_added_back_forest_gets_the_nearest_known_owner():
    r = block([[7, 0, 0]], bookends=[[0, 1, 0]], nwos=[[4, 1, 1]])
    assert r.ownership.tolist() == [[4, 4, 1]]
    assert r.ownership_provenance.tolist() == [[OP.PUBLISHED, OP.IMPUTED, OP.NOT_FOREST]]


def test_a_cut_or_regrowing_patch_is_marked_added_back_young_and_standing_forest_added_back():
    # Left patch S1 (logged 2016, tree 2024): scaled young list. Right patch S2: donor as is.
    r = block([[7, 0, 0, 7, 0, 0, 7]],
              bookends=[[0, 1, 1, 0, 1, 1, 0]],
              strata=[[0, 1, 1, 0, 2, 2, 0]])
    assert r.provenance[0].tolist() == [TP.PUBLISHED, TP.ADDED_BACK_YOUNG, TP.ADDED_BACK_YOUNG,
                                        TP.PUBLISHED, TP.ADDED_BACK, TP.ADDED_BACK, TP.PUBLISHED]
    assert r.improved[0].tolist() == [7] * 7          # both keep the donor TM_ID
    assert r.added_back[0].tolist() == [False, True, True, False, True, True, False]
    assert sorted(r.assignments["establishment_mode"]) == ["donor_as_is", "scaled_young"]


def test_a_patch_without_a_stratum_is_scaled_young():
    r = block([[7, 0, 7]], bookends=[[0, 1, 0]], strata=[[0, 0, 0]])
    assert r.provenance[0, 1] == TP.ADDED_BACK_YOUNG


def test_the_evt_gate_rejects_proposals_on_ineligible_pixels():
    r = block([[7, 0, 0, 7]], bookends=[[0, 1, 1, 0]], eligible=[[1, 1, 0, 1]])
    assert r.provenance[0].tolist() == [TP.PUBLISHED, TP.ADDED_BACK, TP.UNMAPPED_LAND, TP.PUBLISHED]


def test_the_evt_gate_applies_before_the_minimum_patch_area():
    # Three proposed pixels clear a 2-pixel MMU; gated down to one, the patch is dropped.
    r = block([[7, 0, 0, 0, 7]], bookends=[[0, 1, 1, 1, 0]], eligible=[[1, 1, 0, 0, 1]],
              min_acres=2 * PX)
    assert TP.added_back(r.provenance).sum() == 0


def test_the_evt_gate_applies_before_the_consensus_rule():
    # Both methods agree on both holes; the gate strips the right one from every method,
    # so its two votes become none.
    r = block([[7, 0, 0, 7]], bookends=[[0, 1, 1, 0]], obata=[[0, 1, 1, 0]],
              eligible=[[1, 1, 0, 1]], rule=ConsensusRule.AT_LEAST_TWO)
    assert r.provenance[0].tolist() == [TP.PUBLISHED, TP.ADDED_BACK, TP.UNMAPPED_LAND, TP.PUBLISHED]


def test_method_bits_are_after_the_gate_and_raw_bits_before_it():
    r = block([[7, 0, 0, 7]], bookends=[[0, 1, 1, 0]], obata=[[0, 0, 1, 0]],
              eligible=[[1, 1, 0, 1]])
    assert r.method_bits[0].tolist() == [0, 1, 0, 0]
    assert r.method_bits_raw[0].tolist() == [0, 1, 1 | 2, 0]


def test_without_an_eligibility_mask_raw_and_gated_bits_agree():
    r = block([[7, 0, 0, 7]], bookends=[[0, 1, 1, 0]])
    assert r.method_bits.tolist() == r.method_bits_raw.tolist()


def test_added_back_covers_both_provenance_codes():
    prov = np.array([TP.WATER, TP.PUBLISHED, TP.ADDED_BACK, TP.UNMAPPED_LAND, TP.ADDED_BACK_YOUNG])
    assert TP.added_back(prov).tolist() == [False, False, True, False, True]


def test_county_summary_counts_added_back_acres_by_mode_and_both_as_holes():
    r = block([[7, 0, 0, 7, 0, 0, 7, 0]],
              bookends=[[0, 1, 1, 0, 1, 0, 0, 0]],
              strata=[[0, 1, 1, 0, 2, 2, 0, 5]])
    patches = r.assignments.assign(county_pixels=1)
    whole = (slice(None), slice(None))
    s = county_summary("12003", r, np.zeros(r.provenance.shape, dtype=np.uint8),
                       np.ones(r.provenance.shape, dtype=bool), whole,
                       np.zeros(r.provenance.shape, dtype=bool), Recipe.V1, 0.0, "all_forest", 63,
                       pd.DataFrame(patches))
    assert s["added_back_acres"] == pytest.approx(round(3 * PX, 1))
    assert s["added_back_acres_by_mode"] == {"scaled_young": round(2 * PX, 1),
                                             "donor_as_is": round(1 * PX, 1)}
    assert s["hole_acres"] == pytest.approx(round(5 * PX, 1))   # 3 added back + 2 still unmapped


def test_the_published_window_accepts_obata_cuts_dated_2010_through_2022():
    years = np.array([0, 2009, 2010, 2016, 2022, 2023])
    assert obata_rule(years, DisturbanceWindow.PUBLISHED).tolist() == [False, False, True, True, True, False]


def test_the_published_window_needs_hansen_loss_2001_2022_on_ground_that_was_30pct_canopy():
    lossyear = np.array([0, 1, 22, 23, 10])
    cover = np.array([90, 90, 30, 90, 29])
    assert hansen_rule(lossyear, cover, DisturbanceWindow.PUBLISHED).tolist() == \
        [False, True, True, False, False]


def _write(path, values, transform, nodata, crs="EPSG:5070"):
    values = np.asarray(values)
    with rasterio.open(path, "w", driver="GTiff", height=values.shape[0], width=values.shape[1],
                       count=1, dtype=values.dtype, crs=crs, transform=transform,
                       nodata=nodata) as dst:
        dst.write(values, 1)


def test_read_on_grid_pads_past_the_source_edge_with_fill(tmp_path):
    src = tmp_path / "src.tif"
    _write(src, np.array([[1, 2], [3, 4]], dtype=np.uint8), Affine(30, 0, 0, 0, -30, 60), 0)
    grid = Grid(Affine(30, 0, 30, 0, -30, 90), (3, 2))  # one row above, one column right
    assert read_on_grid(src, grid, fill=9).tolist() == [[9, 9], [2, 9], [4, 9]]


def test_read_on_grid_refuses_an_off_grid_source(tmp_path):
    src = tmp_path / "src.tif"
    _write(src, np.ones((2, 2), dtype=np.uint8), Affine(30, 0, 15, 0, -30, 60), 0)
    with pytest.raises(ValueError, match="off the grid"):
        read_on_grid(src, Grid(Affine(30, 0, 0, 0, -30, 60), (2, 2)), fill=0)


def test_read_on_grid_refuses_a_source_in_another_crs(tmp_path):
    src = tmp_path / "src.tif"
    _write(src, np.ones((2, 2), dtype=np.uint8), Affine(30, 0, 0, 0, -30, 60), 0, crs="EPSG:3857")
    with pytest.raises(ValueError, match="src.tif"):
        read_on_grid(src, Grid(Affine(30, 0, 0, 0, -30, 60), (2, 2)), fill=0)


def test_stitch_pastes_each_county_where_it_has_data_first_county_winning_overlaps(tmp_path):
    a, b = tmp_path / "a.tif", tmp_path / "b.tif"
    _write(a, np.array([[1, 1], [OUTSIDE, 1]], dtype=np.uint8), Affine(30, 0, 0, 0, -30, 60), OUTSIDE)
    _write(b, np.array([[2, OUTSIDE], [2, 2]], dtype=np.uint8), Affine(30, 0, 30, 0, -30, 30), OUTSIDE)
    out = tmp_path / "aoi.tif"
    assert stitch_rasters([a, b], out) == 1  # one pixel both counties claim
    with rasterio.open(out) as s:
        assert s.read(1).tolist() == [[1, 1, OUTSIDE], [OUTSIDE, 1, OUTSIDE], [OUTSIDE, 2, 2]]
        assert s.transform == Affine(30, 0, 0, 0, -30, 60)
        assert s.nodata == OUTSIDE


def county(fips, name, acres, credit, young):
    summary = {k: acres for k in SUM_KEYS}
    summary.update(county_fips=fips, county=name, rule="union",
                   added_back_credit_acres={"bookends": credit, "hansen_loss": None},
                   added_back_acres_by_mode={"scaled_young": young},
                   methods={"bookends": {"status": "ok"}, "hansen_loss": {"status": "missing"}},
                   evt_gate={"policy": "evt2022_agriculture_developed_v2",
                             "raw_proposal_acres": acres, "rejected_acres": credit})
    return summary


def test_county_summaries_sum_to_the_aoi_total_keeping_a_missing_method_missing():
    total = sum_county_summaries([county("12001", "Alachua", 1.04, 2.0, 0.5),
                                  county("12003", "Baker", 2.03, 3.0, 1.25)])

    assert total["added_back_acres"] == 3.1  # summed, then rounded once
    assert total["counties"] == ["12001 Alachua", "12003 Baker"]
    assert total["added_back_credit_acres"] == {"bookends": 5.0, "hansen_loss": None}
    assert total["added_back_acres_by_mode"] == {"scaled_young": 1.8}
    assert total["methods"] == {"bookends": "ok", "hansen_loss": "missing"}
    assert total["rule"] == "union"
    assert total["evt_gate"] == {"policy": "evt2022_agriculture_developed_v2",
                                 "raw_proposal_acres": 3.1, "rejected_acres": 5.0}


def test_county_summary_records_the_gate_and_what_it_rejected():
    r = block([[7, 0, 0, 0, 7]], bookends=[[0, 1, 1, 0, 0]], obata=[[0, 0, 1, 1, 0]],
              eligible=[[1, 1, 0, 0, 1]])
    whole = (slice(None), slice(None))
    shape = r.provenance.shape
    s = county_summary("12003", r, np.zeros(shape, dtype=np.uint8), np.ones(shape, dtype=bool),
                       whole, np.zeros(shape, dtype=bool), Recipe.V1, 0.0, "all_forest",
                       63, pd.DataFrame(r.assignments.assign(county_pixels=1)))
    assert s["evt_gate"] == {"policy": "evt2022_agriculture_v1",
                             "raw_proposal_acres": round(3 * PX, 1),
                             "rejected_acres": round(2 * PX, 1),
                             "patch_rejected_acres": 0.0}


LEGEND = pd.DataFrame({"VALUE": [7755, 7296, 9001],
                       "EVT_NAME": ["Crops", "Developed-Low Intensity", "Pine"]})


def test_gate_rejections_count_rejected_pixels_by_evt_class_largest_first():
    evt = np.array([[7755, 7296, 7296], [9001, 7755, 7296]])
    rejected = np.array([[1, 1, 1], [0, 0, 1]], dtype=bool)
    table = gate_rejections(evt, rejected, LEGEND)
    assert table.to_dict("list") == {
        "evt_value": [7296, 7755], "rejected_pixels": [3, 1],
        "rejected_acres": [round(3 * PX, 4), round(PX, 4)],
        "EVT_NAME": ["Developed-Low Intensity", "Crops"]}


def test_gate_rejections_sum_over_counties_by_evt_class():
    a = gate_rejections(np.array([7755, 7296]), np.array([True, True]), LEGEND)
    b = gate_rejections(np.array([7296, 7296]), np.array([True, True]), LEGEND)
    total = sum_gate_rejections([a, b])
    assert total["evt_value"].tolist() == [7296, 7755]
    assert total["rejected_pixels"].tolist() == [3, 1]
    assert total["rejected_acres"].tolist() == [round(3 * PX, 4), round(PX, 4)]
    assert total["EVT_NAME"].tolist() == ["Developed-Low Intensity", "Crops"]


def test_the_run_manifest_records_the_gate_rule_and_inputs():
    total = {"counties": ["12003 Baker"], "rule": "union", "methods": {"bookends": "run"},
             "evt_gate": {"policy": "evt2022_agriculture_developed_v2", "rejected_acres": 1.0}}
    m = run_manifest(total | {"recipe": "v4"}, Inputs(hansen=Path("/x/hansen.tif")))
    assert m["evt_gate"] == "evt2022_agriculture_developed_v2"
    assert m["rule"] == "union" and m["counties"] == ["12003 Baker"]
    assert m["inputs"]["hansen"] == "/x/hansen.tif" and m["inputs"]["obata"] is None


def test_the_run_manifest_names_the_obata_raster_the_recipe_read():
    total = {"counties": [], "rule": "union", "methods": {}, "evt_gate": {"policy": "p"}}
    inputs = Inputs(obata=Path("/x/p17r39.tif"), statewide_obata=Path("/fl/obata.tif"))
    v5 = run_manifest(total | {"recipe": "v5"}, inputs)["inputs"]
    v4 = run_manifest(total | {"recipe": "v4"}, inputs)["inputs"]
    assert v5["obata"] == "/fl/obata.tif" and v4["obata"] == "/x/p17r39.tif"
    assert "statewide_obata" not in v5 and "statewide_obata" not in v4


def test_gate_rejected_is_a_raw_proposal_the_gate_stripped_from_every_method():
    r = block([[7, 0, 0, 0, 7]], bookends=[[0, 1, 1, 0, 0]], obata=[[0, 0, 1, 1, 0]],
              eligible=[[1, 1, 1, 0, 1]])
    assert r.gate_rejected[0].tolist() == [False, False, False, True, False]


def test_a_patch_touching_a_veto_pixel_diagonally_is_rejected_whole():
    # The left patch touches the veto pixel at a corner; the right patch is clear of it.
    r = block([[7, 0, 0, 7, 0, 0, 7],
               [7, 7, 7, 7, 7, 7, 7]],
              bookends=[[0, 1, 1, 0, 1, 1, 0],
                        [0, 0, 0, 0, 0, 0, 0]],
              veto=[[0, 0, 0, 0, 0, 0, 0],
                    [1, 0, 0, 0, 0, 0, 0]])
    assert r.provenance[0].tolist() == [TP.PUBLISHED, TP.UNMAPPED_LAND, TP.UNMAPPED_LAND,
                                        TP.PUBLISHED, TP.ADDED_BACK, TP.ADDED_BACK, TP.PUBLISHED]
    assert r.patch_rejected[0].tolist() == [False, True, True, False, False, False, False]
    assert len(r.assignments) == 1


def test_a_veto_pixel_inside_a_patch_rejects_it():
    r = block([[7, 0, 0, 0, 7]], bookends=[[0, 1, 1, 1, 0]], veto=[[0, 0, 1, 0, 0]])
    assert TP.added_back(r.provenance).sum() == 0
    assert r.patch_rejected[0].tolist() == [False, True, True, True, False]


def test_the_patch_veto_judges_patches_after_the_minimum_area():
    # A one-pixel fragment by the veto pixel is dropped by the MMU, not counted as vetoed;
    # the two-pixel patch far from it survives both.
    r = block([[0, 7, 7, 7, 0, 0, 7]], bookends=[[1, 0, 0, 0, 1, 1, 0]],
              veto=[[0, 1, 0, 0, 0, 0, 0]], min_acres=2 * PX)
    assert r.patch_rejected.sum() == 0
    assert r.provenance[0].tolist() == [TP.UNMAPPED_LAND, TP.PUBLISHED, TP.PUBLISHED, TP.PUBLISHED,
                                        TP.ADDED_BACK, TP.ADDED_BACK, TP.PUBLISHED]


def test_without_a_veto_nothing_is_patch_rejected():
    r = block([[7, 0, 7]], bookends=[[0, 1, 0]])
    assert r.patch_rejected.sum() == 0


def test_county_summary_counts_patch_rejected_acres_apart_from_the_mmu_drop():
    none = [[0, 0, 0, 0, 0, 0]]
    r = block([[7, 0, 0, 7, 0, 7]], bookends=[[0, 1, 1, 0, 1, 0]], obata=none, hansen=none,
              veto=[[0, 0, 0, 0, 0, 1]], rule=Recipe.V4.rule)
    whole = (slice(None), slice(None))
    shape = r.provenance.shape
    s = county_summary("12003", r, np.zeros(shape, dtype=np.uint8), np.ones(shape, dtype=bool),
                       whole, np.zeros(shape, dtype=bool), Recipe.V4, 0.0, "all_forest",
                       63, pd.DataFrame(r.assignments.assign(county_pixels=2)))
    assert s["evt_gate"]["patch_rejected_acres"] == round(PX, 1)
    assert s["added_back_acres"] == round(2 * PX, 1)
    # From the rounded acres, as the published v1 and v4 summaries computed it.
    assert s["dropped_by_mmu_or_no_donor_acres"] == round(
        s["rule_accepted_before_mmu_acres"] - s["added_back_acres"]
        - s["evt_gate"]["patch_rejected_acres"], 1)
    assert s["disturbance_window"] == "2012_2022"


def test_the_2012_window_drops_obata_cuts_and_hansen_loss_before_2012():
    years = np.array([2011, 2012, 2022, 2023])
    assert obata_rule(years, DisturbanceWindow.Y2012_2022).tolist() == [False, True, True, False]
    lossyear = np.array([11, 12, 22, 23])
    cover = np.full(4, 90)
    assert hansen_rule(lossyear, cover, DisturbanceWindow.Y2012_2022).tolist() == \
        [False, True, True, False]


def test_the_published_window_is_obata_from_2010_and_hansen_from_2001():
    assert DisturbanceWindow.PUBLISHED.obata_years == (2010, 2022)
    assert DisturbanceWindow.PUBLISHED.hansen_lossyear == (1, 22)
    assert DisturbanceWindow("2012_2022").hansen_lossyear == (12, 22)


def test_the_detector_rules_default_to_the_2012_window():
    assert obata_rule(np.array([2011, 2012])).tolist() == [False, True]
    assert hansen_rule(np.array([11, 12]), np.full(2, 90)).tolist() == [False, True]


def test_improve_county_defaults_to_the_v4_decision():
    defaults = {k: p.default for k, p in inspect.signature(improve_county).parameters.items()}
    assert defaults["recipe"] is Recipe.V4






def test_patch_rejections_and_the_window_sum_into_the_aoi_total():
    a = county("12001", "Alachua", 1.0, 2.0, 0.5)
    b = county("12003", "Baker", 2.0, 3.0, 1.0)
    for s, rejected in ((a, 0.5), (b, 1.25)):
        s["evt_gate"]["patch_rejected_acres"] = rejected
        s["disturbance_window"] = "2012_2022"
    total = sum_county_summaries([a, b])
    assert total["evt_gate"]["patch_rejected_acres"] == 1.8
    assert total["disturbance_window"] == "2012_2022"


def test_the_run_manifest_records_the_disturbance_window():
    total = {"counties": ["12003 Baker"], "rule": "union", "methods": {"bookends": "run"},
             "evt_gate": {"policy": "evt2022_agriculture_v1"}, "disturbance_window": "2012_2022"}
    assert run_manifest(total | {"recipe": "v4"}, Inputs())["disturbance_window"] == "2012_2022"


def test_stitch_places_counties_whose_grids_start_inside_the_mosaic(tmp_path):
    # Counties are pasted into their own window of the mosaic; the second starts two
    # columns right and one row down of the mosaic's corner.
    a, b = tmp_path / "a.tif", tmp_path / "b.tif"
    _write(a, np.array([[1, 1, 1], [1, OUTSIDE, OUTSIDE]], dtype=np.uint8),
           Affine(30, 0, 0, 0, -30, 60), OUTSIDE)
    _write(b, np.array([[2, 2], [2, 2]], dtype=np.uint8), Affine(30, 0, 60, 0, -30, 30), OUTSIDE)
    out = tmp_path / "state.tif"
    assert stitch_rasters([a, b], out) == 0
    with rasterio.open(out) as s:
        assert s.read(1).tolist() == [[1, 1, 1, OUTSIDE], [1, OUTSIDE, 2, 2],
                                      [OUTSIDE, OUTSIDE, 2, 2]]


def test_stitch_refuses_a_county_off_the_mosaic_lattice(tmp_path):
    a, b = tmp_path / "a.tif", tmp_path / "b.tif"
    _write(a, np.ones((2, 2), dtype=np.uint8), Affine(30, 0, 0, 0, -30, 60), OUTSIDE)
    _write(b, np.ones((2, 2), dtype=np.uint8), Affine(30, 0, 45, 0, -30, 60), OUTSIDE)
    with pytest.raises(ValueError, match="off the grid"):
        stitch_rasters([a, b], tmp_path / "state.tif")


def _county_and_patches(patch_cells):
    inside = np.zeros((9, 9), dtype=bool)
    inside[3:6, 3:6] = True                     # the county; a pad of 3 around it
    patches = np.zeros((9, 9), dtype=bool)
    for r, c in patch_cells:
        patches[r, c] = True
    return patches, inside


def test_a_patch_inside_the_county_needs_no_more_padding():
    patches, inside = _county_and_patches([(4, 4), (4, 5)])
    assert required_pad(patches, inside, pad=3, margin=2) == 3


def test_a_patch_reaching_from_the_county_toward_the_grid_edge_grows_the_padding():
    # It runs from the county to one pixel off the left edge: one pixel short of the margin.
    patches, inside = _county_and_patches([(4, 1), (4, 2), (4, 3)])
    assert required_pad(patches, inside, pad=3, margin=2) == 3 + 1 + 2


def test_a_patch_cut_off_by_the_grid_edge_grows_the_padding_past_the_margin():
    patches, inside = _county_and_patches([(4, 0), (4, 1), (4, 2), (4, 3)])
    assert required_pad(patches, inside, pad=3, margin=2) == 3 + 2 + 2


def test_a_patch_at_the_grid_edge_that_never_reaches_the_county_is_ignored():
    patches, inside = _county_and_patches([(0, 0), (0, 1)])
    assert required_pad(patches, inside, pad=3, margin=2) == 3


def test_a_patch_crossing_a_county_line_counts_once_in_the_aoi():
    # The stitched provenance: one patch spans the county line at column 2, one sits apart.
    prov = np.array([[TP.PUBLISHED, TP.ADDED_BACK_YOUNG, TP.ADDED_BACK_YOUNG, TP.PUBLISHED, TP.ADDED_BACK],
                     [OUTSIDE, TP.UNMAPPED_LAND, TP.ADDED_BACK_YOUNG, TP.PUBLISHED, TP.PUBLISHED]],
                    dtype=np.uint8)
    assert aoi_patch_count(prov) == 2
    # Each county lists the crossing patch, so summing their counts would say 3.
    assert "patches" not in sum_county_summaries([county("12001", "Alachua", 1.0, 2.0, 0.5)])


def _patches(rows) -> pd.DataFrame:
    """County ``establishment_patches.csv`` rows as ``stitch`` reads them."""
    tm_id, mode, county_pixels = zip(*rows)
    return pd.DataFrame({"county_fips": "12003", "patch_id": range(1, len(rows) + 1),
                         "donor_tm_id": pd.array(tm_id, dtype="string"),
                         "establishment_mode": pd.array(mode, dtype="string"),
                         "county_pixels": county_pixels})


TREES_CSV = ("TM_ID,PLT_CN,STATUSCD,TPA_UNADJ,SPCD,DIA,HT,CR\n"
             "55,1234567890123456789,1,60.0,111,10.0,70.0,40\n"
             "66,1234567890123456700,2,6.0,111,9.0,60.0,0\n"
             "77,1234567890123456711,1,30.0,611,8.0,50.0,30\n")


def test_stitching_no_resolved_patch_writes_an_empty_list_and_a_summary(tmp_path, monkeypatch):
    (tmp_path / "trees.csv").write_text(TREES_CSV)
    monkeypatch.setattr(ci, "donor_forest_types", lambda vat, tm_ids: pd.Series(dtype=float))
    result = stitch_establishment(_patches([(pd.NA, "scaled_young", 4)]),
                                  Inputs(tree_table=tmp_path / "trees.csv"), tmp_path)
    assert result["tree_list_rows"] == {}
    assert result["live_effect"]["total"]["acres"] == 0.0
    written = pd.read_csv(tmp_path / "establishment_tree_lists.csv")
    assert written.empty
    assert list(written.columns) == [*TREE_COLUMNS, "establishment_mode", "establishment_age",
                                     "forest_type_group"]


def test_the_stitch_records_donors_that_establish_nothing(tmp_path, monkeypatch):
    (tmp_path / "trees.csv").write_text(TREES_CSV)
    monkeypatch.setattr(ci, "donor_forest_types",
                        lambda vat, tm_ids: pd.Series({"55": 142, "66": 142}))
    patches = _patches([("55", "donor_as_is", 3), ("66", "scaled_young", 10), ("66", "scaled_young", 5)])
    result = stitch_establishment(patches, Inputs(tree_table=tmp_path / "trees.csv"), tmp_path)
    assert result["tree_list_rows"] == {"donor_as_is": 1}           # donor 77's rows never read
    assert result["unestablished_donors"] == [
        {"TM_ID": "66", "establishment_mode": "scaled_young", "acres": round(15 * PX, 1)}]
# ── recipes ─────────────────────────────────────────────────────────────────────────────


def test_v4_is_bookends_or_both_detectors_behind_the_quarry_gate_in_2012_2022():
    assert Recipe.V4.rule is ConsensusRule.BOOKENDS_OR_OBATA_AND_HANSEN
    assert Recipe.V4.evt_gate is EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_QUARRY_V4
    assert Recipe.V4.window is DisturbanceWindow.Y2012_2022


@pytest.mark.parametrize("recipe, gate", [
    (Recipe.V1, EvtGatePolicy.AGRICULTURE_V1),
    (Recipe.V2, EvtGatePolicy.AGRICULTURE_DEVELOPED_V2),
    (Recipe.V3, EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_V3),
])
def test_v1_to_v3_are_the_union_in_the_published_window_behind_their_own_gate(recipe, gate):
    assert recipe.rule is ConsensusRule.UNION
    assert recipe.window is DisturbanceWindow.PUBLISHED
    assert recipe.evt_gate is gate


@pytest.mark.parametrize("recipe", list(Recipe))
def test_every_recipe_refuses_inputs_missing_a_raster_it_reads(recipe):
    from dataclasses import replace

    region = Inputs.for_region(Path("region"), obata=Path("o.tif"))
    recipe.require(region)
    obata_field = "statewide_obata" if recipe.obata.name == "STATEWIDE" else "obata"
    with pytest.raises(ValueError, match=obata_field):
        recipe.require(replace(region, **{obata_field: None}))
    with pytest.raises(ValueError, match="hansen"):
        recipe.require(replace(region, hansen=None))
    # No region: the AlphaEarth scores and model are per region, never Florida's by default.
    with pytest.raises(ValueError, match="scored, model, ownership"):
        recipe.require(Inputs(obata=Path("o.tif"), statewide_obata=Path("s.tif"), hansen=Path("h.tif")))


def test_improve_county_checks_the_recipe_inputs_before_reading_anything(tmp_path):
    from pipeline.s1_initial_state.county_improvement import improve_county

    inputs = Inputs(obata=tmp_path / "o.tif", counties=tmp_path / "no_such.shp")
    with pytest.raises(ValueError, match="hansen"):
        improve_county("12003", inputs, tmp_path, recipe=Recipe.V4)


def test_the_county_summary_and_manifest_name_the_recipe():
    none = [[0, 0, 0]]
    r = block([[7, 0, 7]], bookends=[[0, 1, 0]], obata=none, hansen=none, rule=Recipe.V4.rule)
    whole = (slice(None), slice(None))
    shape = r.provenance.shape
    s = county_summary("12003", r, np.zeros(shape, dtype=np.uint8), np.ones(shape, dtype=bool),
                       whole, np.zeros(shape, dtype=bool), Recipe.V4, 0.0, "all_forest", 63,
                       pd.DataFrame(r.assignments.assign(county_pixels=1)))
    assert s["recipe"] == "v4"
    assert s["rule"] == "bookends_or_obata_and_hansen"
    assert s["evt_gate"]["policy"] == "evt2022_agriculture_developed_pasture_quarry_v4"
    assert s["disturbance_window"] == "2012_2022"
    total = sum_county_summaries([s, s])
    assert total["recipe"] == "v4"
    assert run_manifest(total, Inputs())["recipe"] == "v4"


# ── the command line ────────────────────────────────────────────────────────────────────

DETECTORS = ["--obata-tif", "o.tif", "--region-dir", "region"]


def test_the_cli_runs_v4_unless_told_otherwise():
    from pipeline.s1_initial_state.county_improvement import parse_args

    assert parse_args(DETECTORS).recipes == [Recipe.V4]
    assert parse_args([*DETECTORS, "--recipe", "v1"]).recipes == [Recipe.V1]
    assert parse_args([*DETECTORS, "--recipe", "v1", "v4"]).recipes == [Recipe.V1, Recipe.V4]


@pytest.mark.parametrize("flag", ["--rule", "--evt-gate", "--disturbance-window", "--min-acres"])
def test_the_cli_has_no_flag_that_overrides_part_of_a_recipe(flag):
    from pipeline.s1_initial_state.county_improvement import parse_args

    with pytest.raises(SystemExit):
        parse_args([*DETECTORS, flag, "union"])


def test_the_cli_needs_the_region_inputs():
    from pipeline.s1_initial_state.county_improvement import parse_args

    with pytest.raises(SystemExit):
        parse_args(["--obata-tif", "o.tif"])


def test_a_scene_recipe_needs_the_obata_tif_and_v5_the_regions_obata(tmp_path):
    from pipeline.s1_initial_state.county_improvement import Region, missing_inputs

    region = Region(tmp_path)
    for path in (region.scored, region.model, region.ownership, region.hansen, region.zones,
                 region.zone_table, region.zone_scored):
        path.touch()
    inputs = Inputs.for_region(tmp_path, obata=None)
    assert missing_inputs([Recipe.V4], inputs) == ["--obata-tif (recipes v4)"]
    assert missing_inputs([Recipe.V5], inputs) == [str(region.obata)]
    assert missing_inputs([Recipe.V4, Recipe.V5], inputs) == ["--obata-tif (recipes v4)",
                                                              str(region.obata)]
    region.obata.touch()
    assert missing_inputs([Recipe.V5], inputs) == []
    scene = tmp_path / "p17r39.tif"
    with_scene = Inputs.for_region(tmp_path, obata=scene)
    assert missing_inputs([Recipe.V4, Recipe.V5], with_scene) == [str(scene)]


def test_an_obata_tif_no_selected_recipe_reads_is_named_as_ignored():
    from pipeline.s1_initial_state.county_improvement import ignored_flags

    given = Inputs(obata=Path("p17r39.tif"))
    assert ignored_flags([Recipe.V5], given) == ["--obata-tif (recipe v5 reads the region's obata.tif)"]
    assert ignored_flags([Recipe.V4, Recipe.V5], given) == []
    assert ignored_flags([Recipe.V5], Inputs()) == []


def test_the_cli_takes_a_county_list_or_a_state_not_both():
    from pipeline.s1_initial_state.county_improvement import parse_args

    assert parse_args([*DETECTORS, "--state", "FL"]).state == "FL"
    assert parse_args([*DETECTORS, "--counties", "12003", "12023"]).counties == ["12003", "12023"]
    with pytest.raises(SystemExit):
        parse_args([*DETECTORS, "--state", "FL", "--counties", "12003"])


def test_region_inputs_come_from_the_region_folder_and_hansen_can_be_overridden():
    a = Inputs.for_region(Path("/r/fl"), obata=Path("/o.tif"))
    assert (a.scored, a.model, a.ownership, a.hansen) == (
        Path("/r/fl/hole_prob_similarity.tif"), Path("/r/fl/hole_model.json"),
        Path("/r/fl/us_forest_ownership.tif"), Path("/r/fl/hansen.tif"))
    assert a.obata == Path("/o.tif")
    b = Inputs.for_region(Path("/r/fl"), obata=Path("/o.tif"), hansen=Path("/ee/hansen_aoi.tif"))
    assert b.hansen == Path("/ee/hansen_aoi.tif")


def test_the_stitch_is_named_for_the_state_or_the_number_of_counties():
    from pipeline.s1_initial_state.county_improvement import stitch_name

    assert stitch_name("FL", ["12001"] * 67) == "fl_statewide"
    assert stitch_name(None, ["12003", "12023", "12047", "12121", "12125"]) == "aoi_5county"


def _write_counties(path: Path):
    import geopandas as gpd
    from shapely.geometry import box

    gpd.GeoDataFrame(
        {"ADMIN_FIPS": ["12003", "12001", "23001"], "STATE": ["FL", "FL", "ME"],
         "STATE_FIPS": ["12", "12", "23"], "NAME": ["Baker", "Alachua", "Androscoggin"]},
        geometry=[box(0, 0, 3000, 3000), box(3000, 0, 9000, 6000), box(0, 9000, 300, 9300)],
        crs=5070).to_file(path)


def test_a_state_is_its_counties_by_postal_code_or_fips_in_fips_order(tmp_path):
    from pipeline.s1_initial_state.county_improvement import state_counties

    shp = tmp_path / "counties.shp"
    _write_counties(shp)
    assert state_counties(shp, "FL") == ["12001", "12003"]
    assert state_counties(shp, "fl") == ["12001", "12003"]
    assert state_counties(shp, "23") == ["23001"]
    with pytest.raises(ValueError, match="ZZ"):
        state_counties(shp, "ZZ")


# ── the multi-county run ────────────────────────────────────────────────────────────────


def test_counties_run_largest_grid_first_and_the_oversized_ones_alone():
    from pipeline.s1_initial_state.county_improvement import run_batches

    big, rest = run_batches({"a": 30_000_000, "b": 5_000_000, "c": 9_000_000, "d": 25_000_000},
                            big_px=20_000_000)
    assert big == ["a", "d"]
    assert rest == ["c", "b"]


def test_county_grid_pixels_count_the_padded_grid_each_county_runs_on(tmp_path):
    from pipeline.s1_initial_state.county_improvement import PAD_PX, county_grid_pixels

    shp = tmp_path / "counties.shp"
    _write_counties(shp)
    sizes = county_grid_pixels(shp, ["12003", "12001"])
    # Snapping to the lattice can add a pixel each way; the count is for ordering only.
    assert sizes["12003"] == (101 + 2 * PAD_PX) ** 2
    assert sizes["12001"] == (201 + 2 * PAD_PX) ** 2


def test_a_county_is_done_once_a_run_logged_ok_and_left_its_summary(tmp_path):
    import json

    from pipeline.s1_initial_state.county_improvement import county_dir, done_counties, log_run

    for fips, status, recipe in (("12001", "error", "v4"), ("12001", "ok", "v4"),
                                 ("12003", "ok", "v4"), ("12005", "error", "v4"),
                                 ("12007", "ok", "v3")):
        log_run(tmp_path, {"fips": fips, "status": status, "recipe": recipe, "obata": "o.tif"})
    for fips in ("12001", "12005", "12007"):
        county_dir(tmp_path, fips).mkdir(parents=True)
        (county_dir(tmp_path, fips) / "summary.json").write_text(json.dumps({}))
    assert done_counties(tmp_path, Recipe.V4, Path("o.tif")) == {"12001"}
    assert done_counties(tmp_path, Recipe.V3, Path("o.tif")) == {"12007"}


def test_a_county_decided_from_another_obata_raster_is_not_done(tmp_path):
    import json

    from pipeline.s1_initial_state.county_improvement import county_dir, done_counties, log_run

    log_run(tmp_path, {"fips": "12001", "status": "ok", "recipe": "v5", "obata": "/x/p17r39.tif"})
    log_run(tmp_path, {"fips": "12003", "status": "ok", "recipe": "v5"})   # logged before the source was
    log_run(tmp_path, {"fips": "12005", "status": "ok", "recipe": "v5", "obata": "/fl/obata.tif"})
    for fips in ("12001", "12003", "12005"):
        county_dir(tmp_path, fips).mkdir(parents=True)
        (county_dir(tmp_path, fips) / "summary.json").write_text(json.dumps({}))
    assert done_counties(tmp_path, Recipe.V5, Path("/fl/obata.tif")) == {"12005"}


def test_a_county_run_logs_the_obata_raster_it_read(tmp_path, monkeypatch):
    from pipeline.s1_initial_state import county_improvement as ci

    monkeypatch.setattr(ci, "improve_county", lambda *a, **k: {"added_back_acres": 1.0,
                                                               "patches": 1, "pad_px": 0})
    inputs = Inputs(obata=Path("/x/p17r39.tif"), statewide_obata=Path("/fl/obata.tif"))
    assert ci.run_county("12001", Recipe.V5, inputs, tmp_path)["obata"] == "/fl/obata.tif"
    assert ci.run_county("12001", Recipe.V4, inputs, tmp_path)["obata"] == "/x/p17r39.tif"


def test_a_failing_county_is_logged_with_its_traceback_not_raised(tmp_path, monkeypatch):
    from pipeline.s1_initial_state import county_improvement as ci

    def boom(*a, **k):
        raise RuntimeError("no LANDFIRE here")

    monkeypatch.setattr(ci, "improve_county", boom)
    record = ci.run_county("12003", Recipe.V4, Inputs(), tmp_path)
    assert record["fips"] == "12003" and record["recipe"] == "v4"
    assert record["status"] == "error" and "no LANDFIRE here" in record["error"]


def test_a_county_run_records_what_it_added_back(tmp_path, monkeypatch):
    from pipeline.s1_initial_state import county_improvement as ci

    monkeypatch.setattr(ci, "improve_county", lambda *a, **k: {
        "added_back_acres": 12.5, "patches": 3, "pad_px": 64})
    record = ci.run_county("12003", Recipe.V4, Inputs(), tmp_path)
    assert record["status"] == "ok"
    assert (record["added_back_acres"], record["patches"], record["pad_px"]) == (12.5, 3, 64)
    assert record["seconds"] >= 0 and record["peak_rss_gb"] > 0


def test_the_stitch_refuses_to_run_until_every_county_is_done(tmp_path):
    from pipeline.s1_initial_state.county_improvement import county_dir, stitch

    county_dir(tmp_path, "12001").mkdir(parents=True)
    (county_dir(tmp_path, "12001") / "summary.json").write_text("{}")
    with pytest.raises(ValueError, match="12003"):
        stitch(["12001", "12003"], tmp_path, Inputs(), "aoi_2county")


def test_a_county_window_snaps_outward_to_whole_pixels_of_the_treemap_lattice():
    from pipeline.s1_initial_state.county_improvement import Lattice

    lattice = Lattice(left=-2361585.0, top=3177435.0)
    bounds = (796752.36627286, 252185.03139664, 1609016.51443515, 961154.43793337)
    window, transform = lattice.window(bounds)
    west, north = transform * (0, 0)
    east, south = transform * (window.width, window.height)
    assert west <= bounds[0] and south <= bounds[1]
    assert east >= bounds[2] and north >= bounds[3]
    assert (west - lattice.left) % 30 == 0 and (lattice.top - north) % 30 == 0


def test_stamp_donors_leaves_unresolved_patches_as_holes():
    from pipeline.s1_initial_state.county_improvement import stamp_donors

    donor = np.array([[0, 0, 7], [0, 0, 0]], dtype=np.uint32)
    labels = np.array([[1, 1, 0], [2, 2, 0]], dtype=np.int32)
    recovered = stamp_donors(donor, labels, pd.DataFrame({"donor_tm_id": [42, pd.NA]}, index=[1, 2]))
    assert np.array_equal(recovered, [[True, True, False], [False, False, False]])
    assert np.array_equal(donor, [[42, 42, 7], [0, 0, 0]])


def test_the_stitch_refuses_counties_decided_under_different_recipes(tmp_path):
    import json

    from pipeline.s1_initial_state.county_improvement import county_dir, stitch

    for fips, recipe in (("12001", "v4"), ("12003", "v3")):
        county_dir(tmp_path, fips).mkdir(parents=True)
        (county_dir(tmp_path, fips) / "summary.json").write_text(json.dumps({"recipe": recipe}))
    with pytest.raises(ValueError, match="v3.*v4|v4.*v3"):
        stitch(["12001", "12003"], tmp_path, Inputs(), "aoi_2county")


def test_the_check_compares_the_mosaic_with_treemap_and_its_summary(tmp_path):
    import json

    t = Affine(30, 0, -2361585.0 + 300, 0, -30, 3177435.0 - 300)
    profile = dict(driver="GTiff", height=1, width=4, count=1, crs="EPSG:5070", transform=t)
    with rasterio.open(tmp_path / "tm.tif", "w", dtype="uint32", nodata=0, **profile) as dst:
        dst.write(np.array([[[5, 6, 0, 0]]], dtype=np.uint32))
    out = tmp_path / "fl_statewide"
    out.mkdir()
    with rasterio.open(out / "treemap2022_published.tif", "w", dtype="uint32", nodata=0, **profile) as dst:
        dst.write(np.array([[[5, 7, 0, 0]]], dtype=np.uint32))      # one pixel differs
    with rasterio.open(out / "treemap2022_provenance.tif", "w", dtype="uint8", nodata=OUTSIDE,
                       **profile) as dst:
        dst.write(np.array([[[TP.PUBLISHED, TP.PUBLISHED, TP.ADDED_BACK, TP.ADDED_BACK_YOUNG]]],
                           dtype=np.uint8))
    (out / "summary.json").write_text(json.dumps({"added_back_acres": round(2 * PX, 1)}))
    from pipeline.s1_initial_state.county_improvement import check_stitched

    record = check_stitched(out, Inputs(treemap=tmp_path / "tm.tif"))
    assert record["published_px"] == 2 and record["published_differs_from_treemap_px"] == 1
    assert record["raster_added_back_acres"] == record["summary_added_back_acres"] == round(2 * PX, 1)
    assert json.loads((out / "check.json").read_text()) == record


def test_the_shared_sources_sit_under_one_data_root():
    a = Inputs.at(Path("/data"), obata=Path("/o.tif"))
    assert a.treemap == Path("/data/TreeMap-2022/Data/TreeMap2022_CONUS.tif")
    assert a.tree_table == Path("/data/TreeMap-2022/Data/TreeMap2022_CONUS_Tree_Table.csv")
    assert a.landfire == Path("/data/landfire")
    assert a.counties == Path("/data/county_p010g.shp_nt00934/countyp010g.shp")
    assert a.obata == Path("/o.tif")
    assert Inputs.at(DATA_ROOT) == Inputs()


def test_the_cli_reads_the_shared_sources_from_the_data_root():
    from pipeline.s1_initial_state.county_improvement import parse_args

    assert parse_args(DETECTORS).data_root == DATA_ROOT
    assert parse_args([*DETECTORS, "--data-root", "/mirror"]).data_root == Path("/mirror")


@pytest.mark.parametrize("recipe", [Recipe.V1, Recipe.V2, Recipe.V3, Recipe.V4])
def test_the_published_recipes_drop_accepted_patches_under_5_acres(recipe):
    assert recipe.min_acres == 5.0


def test_each_recipe_runs_in_its_own_folder_under_the_out_root():
    from pipeline.s1_initial_state.county_improvement import recipe_root

    assert recipe_root(Path("/runs"), Recipe.V4) == Path("/runs/v4")
    assert recipe_root(Path("/runs"), Recipe.V1) == Path("/runs/v1")


# ── holes before and after ──────────────────────────────────────────────────────────────


def test_holes_before_are_every_hole_and_after_only_the_ones_left_unmapped():
    from pipeline.s1_initial_state.county_improvement import hole_masks

    prov = np.array([[TP.WATER, TP.PUBLISHED, TP.ADDED_BACK, TP.UNMAPPED_LAND,
                      TP.ADDED_BACK_YOUNG, OUTSIDE]], dtype=np.uint8)
    before, after = hole_masks(prov)
    assert before.tolist() == [[False, False, True, True, True, False]]
    assert after.tolist() == [[False, False, False, True, False, False]]


def test_the_hole_count_is_by_county_zone_stratum_and_recipe():
    from pipeline.s1_initial_state.county_improvement import hole_pixels

    u8 = lambda rows: np.array(rows, dtype=np.uint8)  # noqa: E731
    provenance = {Recipe.V1: u8([[2, 2, 4, 3, 1, 3]]),
                  Recipe.V4: u8([[3, 2, 4, 3, 1, 3]])}
    strata = u8([[3, 3, 1, 3, 0, 4]])
    county = np.array([[1, 1, 1, 2, 2, 2]], dtype=np.uint16)
    zone = np.array([[7, 7, 7, 7, 7, 9]], dtype=np.uint16)
    table = hole_pixels(provenance, strata, county, zone).set_index(
        ["county", "zone", "stratum", "recipe"]).sort_index()
    assert table.loc[(1, 7, 3, "v1")].tolist() == [2, 2, 0]   # before, added, remaining
    assert table.loc[(1, 7, 3, "v4")].tolist() == [2, 1, 1]
    assert table.loc[(1, 7, 1, "v4")].tolist() == [1, 1, 0]
    assert table.loc[(2, 7, 3, "v4")].tolist() == [1, 0, 1]
    assert table.loc[(2, 9, 4, "v1")].tolist() == [1, 0, 1]
    assert len(table) == 8                               # no row for the published pixel
    assert list(table.columns) == ["before_px", "added_px", "remaining_px"]


def test_recipes_that_disagree_on_the_holes_before_are_refused():
    from pipeline.s1_initial_state.county_improvement import hole_pixels

    zeros = np.zeros((1, 2), dtype=np.uint16)
    with pytest.raises(ValueError, match="holes"):
        hole_pixels({Recipe.V1: np.array([[3, 1]], dtype=np.uint8),
                     Recipe.V4: np.array([[3, 3]], dtype=np.uint8)},
                    np.zeros((1, 2), dtype=np.uint8), zeros, zeros)


def test_the_hole_table_sums_bands_into_acres_and_names_counties_and_zones():
    from pipeline.s1_initial_state.county_improvement import hole_table

    band = pd.DataFrame({"county": [1, 1, 2], "zone": [7, 7, 0], "stratum": [3, 3, 4],
                         "recipe": ["v4", "v4", "v4"], "before_px": [10, 5, 4],
                         "added_px": [6, 1, 0], "remaining_px": [4, 4, 4]})
    table = hole_table([band], ["12001", "12003"], {7: "75a"})
    assert table.to_dict("records") == [
        {"county_fips": "12001", "zone": "75a", "stratum": "S3", "recipe": "v4",
         "before_acres": round(15 * PX, 4), "added_acres": round(7 * PX, 4),
         "remaining_acres": round(8 * PX, 4)},
        {"county_fips": "12003", "zone": "none", "stratum": "S4", "recipe": "v4",
         "before_acres": round(4 * PX, 4), "added_acres": 0.0,
         "remaining_acres": round(4 * PX, 4)}]


def _mosaic(path, values, transform, nodata=OUTSIDE):
    profile = dict(driver="GTiff", height=values.shape[0], width=values.shape[1], count=1,
                   crs="EPSG:5070", transform=transform, dtype=values.dtype, nodata=nodata)
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(values, 1)


def test_compare_writes_holes_before_and_after_and_the_table(tmp_path):
    import geopandas as gpd
    import json
    from shapely.geometry import box

    from pipeline.s1_initial_state.county_improvement import compare_runs

    t = Affine(30, 0, 0, 0, -30, 120)
    runs = {}
    for recipe, row in ((Recipe.V1, [2, 2, 4, 3]), (Recipe.V4, [3, 2, 4, 3])):
        run = tmp_path / str(recipe) / "aoi_2county"
        run.mkdir(parents=True)
        _mosaic(run / "treemap2022_provenance.tif", np.array([row] * 4, dtype=np.uint8), t)
        _mosaic(run / "bookend_strata.tif", np.array([[3, 3, 1, 3]] * 4, dtype=np.uint8), t)
        runs[recipe] = run
    counties = tmp_path / "counties.gpkg"
    gpd.GeoDataFrame({"ADMIN_FIPS": ["12001", "12003"]},
                     geometry=[box(0, 0, 60, 120), box(60, 0, 120, 120)],
                     crs="EPSG:5070").to_file(counties)
    out = tmp_path / "compare"
    total = compare_runs(runs, counties, ["12001", "12003"], out, zones=None, band_rows=3)

    with rasterio.open(out / "holes_before.tif") as src:
        assert src.read(1).tolist() == [[1, 1, 1, 1]] * 4
    with rasterio.open(out / "holes_after_v4.tif") as src:
        assert src.read(1).tolist() == [[1, 0, 0, 1]] * 4
    table = pd.read_csv(out / "holes_by_county_zone_stratum.csv", dtype={"county_fips": str})
    v4 = table[(table["recipe"] == "v4") & (table["county_fips"] == "12001")]
    assert v4["before_acres"].sum() == pytest.approx(8 * PX, abs=1e-3)
    assert v4["remaining_acres"].sum() == pytest.approx(4 * PX, abs=1e-3)
    assert total["v1"]["remaining_acres"] == round(4 * PX, 1)
    assert total["v4"] == {"before_acres": round(16 * PX, 1), "added_acres": round(8 * PX, 1),
                           "remaining_acres": round(8 * PX, 1)}
    assert json.loads((out / "holes_summary.json").read_text())["recipes"] == total


def test_compare_refuses_runs_on_different_grids(tmp_path):
    from pipeline.s1_initial_state.county_improvement import compare_runs

    for recipe, x in ((Recipe.V1, 0), (Recipe.V4, 30)):
        run = tmp_path / str(recipe)
        run.mkdir()
        _mosaic(run / "treemap2022_provenance.tif", np.full((2, 2), 3, dtype=np.uint8),
                Affine(30, 0, x, 0, -30, 60))
    with pytest.raises(ValueError, match="grid"):
        compare_runs({r: tmp_path / str(r) for r in (Recipe.V1, Recipe.V4)}, tmp_path / "c.shp",
                     ["12001"], tmp_path / "out", zones=None)


def test_the_compare_stage_is_part_of_a_full_run():
    from pipeline.s1_initial_state.county_improvement import Stage

    assert Stage("compare") is Stage.COMPARE


def test_a_region_names_its_zones_by_level_iv_code(tmp_path):
    from pipeline.s1_initial_state.county_improvement import Region

    region = Region(tmp_path)
    assert region.zone_labels() == {}
    pd.DataFrame({"zone_id": [1, 2], "l4_code": ["75a", "65p"]}).to_csv(region.zone_table, index=False)
    assert region.zone_labels() == {1: "75a", 2: "65p"}
    assert region.zones == tmp_path / "zones.tif"


def test_v5_is_v4_with_all_developed_gated_no_minimum_patch_area_and_a_hole_model_per_zone():
    from pipeline.s1_initial_state.county_improvement import HoleModel
    from pipeline.s1_initial_state.evt_gate import EvtGatePolicy

    assert (Recipe.V5.rule, Recipe.V5.window) == (Recipe.V4.rule, Recipe.V4.window)
    assert Recipe.V4.evt_gate is EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_QUARRY_V4
    assert Recipe.V5.evt_gate is EvtGatePolicy.AGRICULTURE_ALL_DEVELOPED_PASTURE_QUARRY_V5
    assert Recipe.V5.min_acres == 0.0
    assert Recipe.V5.hole_model is HoleModel.ZONES
    assert {r.hole_model for r in (Recipe.V1, Recipe.V2, Recipe.V3, Recipe.V4)} == {HoleModel.REGION}


def test_a_zoned_recipe_refuses_inputs_without_the_zones():
    from dataclasses import replace

    region = Inputs.for_region(Path("/r/fl"), obata=Path("o.tif"))
    assert (region.zones, region.zone_table, region.zone_scored) == (
        Path("/r/fl/zones.tif"), Path("/r/fl/zones.csv"),
        Path("/r/fl/hole_prob_similarity_zones.tif"))   # never the region model's scores
    Recipe.V5.require(region)
    Recipe.V4.require(replace(region, zones=None, zone_table=None))
    with pytest.raises(ValueError, match="zones"):
        Recipe.V5.require(replace(region, zones=None))
    with pytest.raises(ValueError, match="zone_scored"):
        Recipe.V5.require(replace(region, zone_scored=None))


def test_each_zone_takes_the_thresholds_of_the_model_it_was_folded_into(tmp_path):
    import json

    from pipeline.s1_initial_state.county_improvement import zone_gates

    def model(path, sim, dec):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"similarity_threshold": sim, "decision_threshold": dec}))

    model(tmp_path / "hole_model.json", 0.7, 0.5)
    model(tmp_path / "models/75d/hole_model.json", 0.9, 0.4)
    model(tmp_path / "models/l3_75/hole_model.json", 0.8, 0.6)
    pd.DataFrame({"zone_id": [1, 2, 3], "model": ["75d", "l3_75", "region"]}).to_csv(
        tmp_path / "zones.csv", index=False)
    gates = zone_gates(tmp_path / "zones.csv", tmp_path / "hole_model.json")
    assert {z: (g.similarity_threshold, g.decision_threshold) for z, g in gates.items()} == {
        1: (0.9, 0.4), 2: (0.8, 0.6), 3: (0.7, 0.5)}


def test_v5_reads_the_regions_statewide_obata_and_v1_to_v4_the_scene_given():
    from dataclasses import replace

    from pipeline.s1_initial_state.county_improvement import ObataCoverage

    assert Recipe.V5.obata is ObataCoverage.STATEWIDE
    assert {r.obata for r in (Recipe.V1, Recipe.V2, Recipe.V3, Recipe.V4)} == {ObataCoverage.SCENE}
    region = Inputs.for_region(Path("/r/fl"), obata=Path("p17r39.tif"))
    assert region.statewide_obata == Path("/r/fl/obata.tif")
    assert region.obata_for(Recipe.V4) == Path("p17r39.tif")
    assert region.obata_for(Recipe.V5) == Path("/r/fl/obata.tif")
    # v5 runs without a scene raster; v4 does not run without one.
    Recipe.V5.require(replace(region, obata=None))
    with pytest.raises(ValueError, match="statewide_obata"):
        Recipe.V5.require(replace(region, statewide_obata=None))
    with pytest.raises(ValueError, match="obata"):
        Recipe.V4.require(replace(region, obata=None))


def test_the_obata_tif_flag_is_needed_only_by_a_scene_recipe():
    from pipeline.s1_initial_state.county_improvement import parse_args

    args = parse_args(["--region-dir", "r", "--recipe", "v5"])
    assert args.obata_tif is None
