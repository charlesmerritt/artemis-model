"""County-by-county improvement: the pure core, the grid reads, and the stitch."""

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import rasterio
from rasterio.transform import Affine

from pipeline.s1_initial_state import county_improvement as ci
from pipeline.s1_initial_state.add_back_methods import AddBackMethod, ConsensusRule, MethodMasks
from pipeline.s1_initial_state.county_improvement import (
    DEFAULT_WINDOW,
    OUTSIDE,
    DisturbanceWindow,
    Grid,
    TREE_COLUMNS,
    TreeMapProvenance as TP,
    aoi_patch_count,
    county_summary,
    gate_rejections,
    hansen_rule,
    improve_block,
    improve_county,
    landuse_eligibility,
    obata_rule,
    Inputs,
    reaches_pad_edge,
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
from pipeline.s1_initial_state.landuse_prototype_gate import LandUse, PrototypeGate
from pipeline.s1_initial_state.ownership_repair import OwnershipProvenance as OP

MODES = {1: M.SCALED_YOUNG, 2: M.DONOR_AS_IS, 3: M.SCALED_YOUNG, 4: M.SCALED_YOUNG}

PX = 0.2224  # acres per pixel


def block(tm, land=None, bookends=None, obata=None, nwos=None, strata=None, eligible=None,
          patch_blocked=None, **kw):
    tm = np.array(tm, dtype=np.uint32)
    land = np.ones(tm.shape, dtype=bool) if land is None else np.array(land, dtype=bool)
    # Default S2 (tree at both bookends): donor as is, provenance 2.
    strata = np.full(tm.shape, 2, dtype=np.uint8) if strata is None else np.array(strata, dtype=np.uint8)
    masks = MethodMasks({
        AddBackMethod.BOOKENDS: None if bookends is None else np.array(bookends, dtype=bool),
        AddBackMethod.OBATA_DISTURBANCE: None if obata is None else np.array(obata, dtype=bool),
    })
    nwos = np.full(tm.shape, 3, dtype=np.uint8) if nwos is None else np.array(nwos, dtype=np.uint8)
    kw.setdefault("rule", ConsensusRule.UNION)
    kw.setdefault("min_acres", 0.0)
    kw.setdefault("stratum_modes", MODES)
    if eligible is not None:
        kw["eligible"] = np.array(eligible, dtype=bool)
    if patch_blocked is not None:
        kw["patch_blocked"] = np.array(patch_blocked, dtype=bool)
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
                       np.zeros(r.provenance.shape, dtype=bool), ConsensusRule.UNION, 0.0, "all_forest", 63,
                       pd.DataFrame(patches), evt_gate=EvtGatePolicy.NONE)
    assert s["added_back_acres"] == pytest.approx(round(3 * PX, 1))
    assert s["added_back_acres_by_mode"] == {"scaled_young": round(2 * PX, 1),
                                             "donor_as_is": round(1 * PX, 1)}
    assert s["hole_acres"] == pytest.approx(round(5 * PX, 1))   # 3 added back + 2 still unmapped


def test_obata_rule_accepts_cuts_dated_2012_through_2022_by_default():
    years = np.array([0, 2010, 2011, 2012, 2016, 2022, 2023])
    assert obata_rule(years).tolist() == [False, False, False, True, True, True, False]


def test_hansen_rule_needs_loss_2012_2022_on_ground_that_was_30pct_canopy_by_default():
    lossyear = np.array([0, 1, 11, 12, 22, 23, 15])
    cover = np.array([90, 90, 90, 90, 30, 90, 29])
    assert hansen_rule(lossyear, cover).tolist() == [False, False, False, True, True, False, False]


def test_the_v1_to_v3_window_dates_obata_from_2010_and_hansen_from_2001():
    legacy = DisturbanceWindow.OBATA_2010_HANSEN_2001
    assert obata_rule(np.array([2009, 2010, 2022, 2023]), legacy).tolist() == [False, True, True, False]
    assert hansen_rule(np.array([0, 1, 22, 23]), np.full(4, 90), legacy).tolist() == [False, True, True, False]


def test_the_default_window_is_2012_through_2022_for_both_detectors():
    assert DEFAULT_WINDOW is DisturbanceWindow.Y2012_2022
    assert DEFAULT_WINDOW.obata_years == (2012, 2022)
    assert DEFAULT_WINDOW.hansen_lossyear == (12, 22)
    assert DisturbanceWindow("2012_2022") is DEFAULT_WINDOW


def test_improve_county_defaults_to_the_v4_decision():
    import inspect

    defaults = {k: v.default for k, v in inspect.signature(improve_county).parameters.items()}
    assert defaults["rule"] is ConsensusRule.BOOKENDS_OR_OBATA_AND_HANSEN
    assert defaults["evt_gate"] is EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_QUARRY_V4
    assert defaults["window"] is DisturbanceWindow.Y2012_2022


def test_a_patch_touching_a_quarry_is_dropped_whole_and_one_that_does_not_is_kept():
    # Left patch (3 px) has one pixel on a quarry-adjacent cell; right patch is clear.
    r = block([[7, 0, 0, 0, 7, 0, 0, 7]],
              bookends=[[0, 1, 1, 1, 0, 1, 1, 0]],
              patch_blocked=[[1, 1, 0, 0, 0, 0, 0, 0]])
    assert r.provenance[0].tolist() == [TP.PUBLISHED] + [TP.UNMAPPED_LAND] * 3 + [
        TP.PUBLISHED, TP.ADDED_BACK, TP.ADDED_BACK, TP.PUBLISHED]
    assert r.patch_rejected[0].tolist() == [False, True, True, True, False, False, False, False]


def test_a_patch_is_eight_connected_so_a_diagonal_touch_drops_all_of_it():
    r = block([[7, 0, 7],
               [7, 7, 0]],
              bookends=[[0, 1, 0],
                        [0, 0, 1]],
              patch_blocked=[[0, 0, 0],
                             [0, 0, 1]])
    assert TP.added_back(r.provenance).sum() == 0
    assert r.patch_rejected.sum() == 2


def test_the_quarry_gate_drops_patches_after_the_minimum_area_not_pixels_before_it():
    # Gating pixels first would leave a 2-pixel patch that clears a 2-pixel MMU.
    r = block([[7, 0, 0, 0, 7]], bookends=[[0, 1, 1, 1, 0]],
              patch_blocked=[[0, 1, 0, 0, 0]], min_acres=2 * PX)
    assert TP.added_back(r.provenance).sum() == 0


def test_county_summary_records_the_window_and_the_acres_the_patch_rule_dropped():
    r = block([[7, 0, 0, 7, 0, 7]], bookends=[[0, 1, 1, 0, 1, 0]],
              patch_blocked=[[0, 0, 1, 0, 0, 0]])
    whole = (slice(None), slice(None))
    shape = r.provenance.shape
    s = county_summary("12003", r, np.zeros(shape, dtype=np.uint8), np.ones(shape, dtype=bool),
                       whole, np.zeros(shape, dtype=bool), ConsensusRule.UNION, 0.0, "all_forest",
                       63, pd.DataFrame(r.assignments.assign(county_pixels=1)),
                       evt_gate=EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_QUARRY_V4,
                       window=DisturbanceWindow.Y2012_2022)
    assert s["disturbance_window"] == "2012_2022"
    assert s["evt_gate"]["patch_rejected_acres"] == round(2 * PX, 1)
    assert s["added_back_acres"] == round(PX, 1)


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
                   disturbance_window="2012_2022",
                   evt_gate={"policy": "evt2022_agriculture_developed_v2",
                             "raw_proposal_acres": acres, "rejected_acres": credit,
                             "patch_rejected_acres": young})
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
                                 "raw_proposal_acres": 3.1, "rejected_acres": 5.0,
                                 "patch_rejected_acres": 1.8}
    assert total["disturbance_window"] == "2012_2022"


def test_county_summary_records_the_gate_and_what_it_rejected():
    r = block([[7, 0, 0, 0, 7]], bookends=[[0, 1, 1, 0, 0]], obata=[[0, 0, 1, 1, 0]],
              eligible=[[1, 1, 0, 0, 1]])
    whole = (slice(None), slice(None))
    shape = r.provenance.shape
    s = county_summary("12003", r, np.zeros(shape, dtype=np.uint8), np.ones(shape, dtype=bool),
                       whole, np.zeros(shape, dtype=bool), ConsensusRule.UNION, 0.0, "all_forest",
                       63, pd.DataFrame(r.assignments.assign(county_pixels=1)),
                       evt_gate=EvtGatePolicy.AGRICULTURE_V1)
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
             "disturbance_window": "2012_2022",
             "evt_gate": {"policy": "evt2022_agriculture_developed_v2", "rejected_acres": 1.0}}
    m = run_manifest(total, Inputs(hansen=Path("/x/hansen.tif")))
    assert m["evt_gate"] == "evt2022_agriculture_developed_v2"
    assert m["rule"] == "union" and m["counties"] == ["12003 Baker"]
    assert m["disturbance_window"] == "2012_2022"
    assert m["inputs"]["hansen"] == "/x/hansen.tif" and m["inputs"]["obata"] is None


def test_gate_rejected_is_a_raw_proposal_the_gate_stripped_from_every_method():
    r = block([[7, 0, 0, 0, 7]], bookends=[[0, 1, 1, 0, 0]], obata=[[0, 0, 1, 1, 0]],
              eligible=[[1, 1, 1, 0, 1]])
    assert r.gate_rejected[0].tolist() == [False, False, False, True, False]


def _gate(tmp_path, trailing, transform, years=3):
    """A saved prototype gate of ``years`` and its two-band raster beside it."""
    path = tmp_path / "landuse_gate.json"
    PrototypeGate({LandUse.MATURE_FOREST: np.ones((1, 64))}, years).save(path)
    trailing = np.asarray(trailing, dtype=np.uint8)
    with rasterio.open(path.with_suffix(".tif"), "w", driver="GTiff", height=trailing.shape[0],
                       width=trailing.shape[1], count=2, dtype="uint8", crs="EPSG:5070",
                       transform=transform) as dst:
        dst.write(np.stack([trailing, np.ones_like(trailing)]))
    return path


def test_the_landuse_gate_passes_pixels_non_forest_for_fewer_than_its_fitted_years(tmp_path):
    t = Affine(30, 0, 0, 0, -30, 30)
    gate = _gate(tmp_path, [[0, 2, 3, 6]], t, years=3)
    eligible, covered = landuse_eligibility(gate, Grid(t, (1, 4)))
    assert eligible[0].tolist() == [True, True, False, False]
    assert covered.all()


def test_the_landuse_gate_reports_pixels_its_raster_does_not_cover(tmp_path):
    gate = _gate(tmp_path, [[6, 6]], Affine(30, 0, 0, 0, -30, 30))
    eligible, covered = landuse_eligibility(gate, Grid(Affine(30, 0, 30, 0, -30, 30), (1, 2)))
    assert covered[0].tolist() == [True, False]
    assert eligible[0].tolist() == [False, True]


def test_county_summary_counts_landuse_rejections_apart_from_the_evt_gate():
    # Pixel 3 fails EVT; pixel 2 passes EVT and fails the land-use gate.
    evt_ok = np.array([[1, 1, 1, 0, 1]], dtype=bool)
    landuse_ok = np.array([[1, 1, 0, 1, 1]], dtype=bool)
    r = block([[7, 0, 0, 0, 7]], bookends=[[0, 1, 1, 0, 0]], obata=[[0, 0, 1, 1, 0]],
              eligible=evt_ok & landuse_ok)
    landuse_rejected = r.gate_rejected & evt_ok
    whole = (slice(None), slice(None))
    shape = r.provenance.shape
    s = county_summary("12003", r, np.zeros(shape, dtype=np.uint8), np.ones(shape, dtype=bool),
                       whole, np.zeros(shape, dtype=bool), ConsensusRule.UNION, 0.0, "all_forest",
                       63, pd.DataFrame(r.assignments.assign(county_pixels=1)),
                       evt_gate=EvtGatePolicy.AGRICULTURE_V1,
                       landuse_rejected=landuse_rejected, landuse_years=3)
    assert s["evt_gate"]["rejected_acres"] == round(PX, 1)
    assert s["landuse_gate"] == {"years": 3, "rejected_acres": round(PX, 1)}


def test_county_summary_without_a_landuse_gate_records_none():
    r = block([[7, 0, 7]], bookends=[[0, 1, 0]])
    shape = r.provenance.shape
    s = county_summary("12003", r, np.zeros(shape, dtype=np.uint8), np.ones(shape, dtype=bool),
                       (slice(None), slice(None)), np.zeros(shape, dtype=bool), ConsensusRule.UNION,
                       0.0, "all_forest", 63, pd.DataFrame(r.assignments.assign(county_pixels=1)),
                       evt_gate=EvtGatePolicy.AGRICULTURE_V1)
    assert s["landuse_gate"] == {"years": None, "rejected_acres": 0.0}


def test_landuse_gate_rejections_sum_over_counties_and_old_summaries_count_as_ungated():
    a, b = county("12001", "Alachua", 1.0, 2.0, 0.5), county("12003", "Baker", 2.0, 3.0, 1.0)
    a["landuse_gate"] = {"years": 3, "rejected_acres": 1.04}
    b["landuse_gate"] = {"years": 3, "rejected_acres": 2.03}
    assert sum_county_summaries([a, b])["landuse_gate"] == {"years": 3, "rejected_acres": 3.1}
    old = county("12007", "Bradford", 1.0, 1.0, 1.0)
    assert sum_county_summaries([old])["landuse_gate"] == {"years": None, "rejected_acres": 0.0}


def test_a_patch_crossing_a_county_line_counts_once_in_the_aoi():
    # The stitched provenance: one patch spans the county line at column 2, one sits apart.
    prov = np.array([[TP.PUBLISHED, TP.ADDED_BACK_YOUNG, TP.ADDED_BACK_YOUNG, TP.PUBLISHED, TP.ADDED_BACK],
                     [OUTSIDE, TP.UNMAPPED_LAND, TP.ADDED_BACK_YOUNG, TP.PUBLISHED, TP.PUBLISHED]],
                    dtype=np.uint8)
    assert aoi_patch_count(prov) == 2
    # Each county lists the crossing patch, so summing their counts would say 3.
    assert "patches" not in sum_county_summaries([county("12001", "Alachua", 1.0, 2.0, 0.5)])


def test_a_candidate_patch_in_the_county_near_the_grid_edge_needs_more_padding():
    inside = np.zeros((10, 10), dtype=bool)
    inside[3:7, 3:7] = True
    candidate = np.zeros((10, 10), dtype=bool)
    candidate[4:6, 4:6] = True                  # deep in the county: its ring fits the grid
    assert not reaches_pad_edge(candidate, inside, margin=2)
    candidate[5, 6:9] = True                    # the same patch now runs to column 8
    assert reaches_pad_edge(candidate, inside, margin=2)
    beyond = np.zeros((10, 10), dtype=bool)
    beyond[0, 0] = True                         # at the edge, but never touches the county
    assert not reaches_pad_edge(beyond, inside, margin=2)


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
