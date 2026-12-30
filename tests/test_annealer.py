"""The simulated-annealing trajectory selector, on landscapes small enough to solve by hand."""

import gc

import pandas as pd
import pytest

from pipeline.s3_management import annealer as A
from pipeline.s3_management import harvest_scheduler as hs

PERIOD = "2013_2024"
# The corporate pine default, so the greedy seed takes it where the caps allow.
CUT = "pine_plantation_short_rotation"


def _toy(county="Baker"):
    """Two corporate stands in one county, each choosing between growing and one cut.

    Stand `a` cuts 100 cuft/ac in cycle 1; stand `b` cuts 100 cuft/ac in cycle 2. With one acre
    each and a 100 cuft target per cycle, the only zero-deviation plan cuts both.
    """
    stands = pd.DataFrame({
        "unit_id": ["a", "b"], "PLT_CN": ["1234567890123456789", "2"], "county": [county] * 2,
        "owner_class": ["corporate"] * 2, "acres": [1.0, 1.0], "unit_class": ["upland"] * 2,
        "OWN_CODE": [4, 4], "FORTYPCD": [161, 161], "stand_age": [30, 30],
    })
    library = pd.DataFrame({"unit_id": ["a", "a", "b", "b"],
                            "prescription": ["no_management", CUT, "no_management", CUT]})
    rows = []
    for plt, cut_cycle in [("1234567890123456789", 1), ("2", 2)]:
        for presc in ["no_management", CUT]:
            for cycle in (1, 2):
                removed = 100.0 if presc == CUT and cycle == cut_cycle else 0.0
                rows.append({"PLT_CN": plt, "prescription": presc, "cycle": cycle,
                             "removed_merch_cuft_per_ac": removed, "MCuFt": 1000.0})
    return stands, library, pd.DataFrame(rows)


def _caps(target=100.0, county="Baker"):
    return {hs.TOTAL: {"": target}, hs.COUNTY: {county: target}, hs.OWNER: {"Private": target}}


def _cfg():
    cfg = A.load_config()
    cfg["objectives"] = [{"metric": "harvest_volume", "weight": 1.0}]
    cfg["dimensions"] = [hs.COUNTY, hs.OWNER]
    return cfg


def test_tpo_caps_reads_every_county_and_the_all_counties_total_per_cycle():
    caps = A.tpo_caps(PERIOD)

    assert set(caps[hs.COUNTY]) == {"Baker", "Columbia", "Hamilton", "Suwanee", "Union"}
    assert caps[hs.TOTAL] == {"": pytest.approx(77505800.0 * A.CYCLE_YEARS)}
    assert caps[hs.OWNER]["Private"] > 0 and "All owners" not in caps[hs.OWNER]


def test_tpo_county_applies_the_workbook_spelling():
    assert A.tpo_county("Suwannee") == "Suwanee"
    assert A.tpo_county("Baker") == "Baker"


def test_landscape_scales_per_acre_volumes_and_keeps_ids_exact():
    stands, library, cycles = _toy()
    land = A.Landscape(stands, library, cycles, n_cycles=2)

    assert land.stand_ids == ["a", "b"]
    assert land.options == [["no_management", CUT], ["no_management", CUT]]
    assert land.volumes[0] == [[0.0, 0.0], [100.0, 0.0]]
    assert land.decision_stands == [0, 1]


def test_landscape_drops_a_stand_whose_county_has_no_target():
    stands, library, cycles = _toy(county="Alachua")
    land = A.Landscape(stands, library, cycles, n_cycles=2, counties={"Baker"})

    assert land.n == 0 and land.dropped_no_trajectory == 2


def test_anneal_finds_the_zero_deviation_plan_and_is_deterministic_by_seed():
    stands, library, cycles = _toy()
    land = A.Landscape(stands, library, cycles, n_cycles=2)
    cfg = _cfg()
    obj = A.Objective(land, _caps(), cfg)

    first = A.anneal(land, obj, cfg, seed=7, initial=[0, 0])
    again = A.anneal(land, A.Objective(land, _caps(), cfg), cfg, seed=7, initial=[0, 0])

    assert first["choice"] == [1, 1]
    assert first["objective"] == pytest.approx(0.0)
    assert again["choice"] == first["choice"] and again["proposed"] == first["proposed"]


def test_plan_frame_reports_the_selected_trajectory_per_stand():
    stands, library, cycles = _toy()
    land = A.Landscape(stands, library, cycles, n_cycles=2)

    plan = A.plan_frame(land, [1, 0], stands)

    assert plan["prescription"].tolist() == [CUT, "no_management"]
    assert plan["PLT_CN"].tolist() == ["1234567890123456789", "2"]
    assert plan["owner_group"].tolist() == ["Private", "Private"]
    assert plan["cuft_cycle_1"].tolist() == [100.0, 0.0]


def _library_and_cycles():
    """`_toy` in the trajectory library's shape: options carry a run hash, cycles are per run."""
    stands, library, cycles = _toy()
    run_of = {(p, presc): f"{p[-1]}-{presc}" for p, presc in
              cycles[["PLT_CN", "prescription"]].drop_duplicates().itertuples(index=False)}
    plt_of_unit = dict(zip(stands["unit_id"], stands["PLT_CN"]))
    library = library.assign(PLT_CN=library["unit_id"].map(plt_of_unit))
    library["run_hash"] = [run_of[(p, presc)] for p, presc in
                           library[["PLT_CN", "prescription"]].itertuples(index=False)]
    cycles = cycles.assign(run_hash=[run_of[(p, presc)] for p, presc in
                                     cycles[["PLT_CN", "prescription"]].itertuples(index=False)])
    return stands, library, cycles.drop(columns="prescription")


def test_build_landscape_joins_options_to_their_runs():
    stands, library, cycles = _library_and_cycles()
    cfg = _cfg()
    cfg["n_cycles"] = 2

    land, obj, greedy = A.build_landscape(stands, library, cycles, cfg, _caps())

    assert land.options == [["no_management", CUT], ["no_management", CUT]]
    assert land.volumes[1] == [[0.0, 0.0], [0.0, 100.0]]
    assert len(greedy) == 2


def test_build_landscape_refuses_a_stand_that_lost_every_option():
    stands, library, cycles = _library_and_cycles()
    cfg = _cfg()
    cfg["n_cycles"] = 2

    with pytest.raises(AssertionError, match="lost every option"):
        A.build_landscape(stands, library, cycles[cycles["PLT_CN"] != "2"], cfg, _caps())


def test_search_keeps_the_best_restart():
    stands, library, cycles = _library_and_cycles()
    cfg = _cfg()
    cfg["n_cycles"] = 2
    land, obj, greedy = A.build_landscape(stands, library, cycles, cfg, _caps())

    best, results = A.search(land, obj, cfg, greedy, seeds=[1, 2, 3], workers=2)

    assert [r["seed"] for r in results] == [1, 2, 3]
    assert best["objective"] == min(r["objective"] for r in results) == pytest.approx(0.0)


class _Untouchable:
    """Stands in for a per-option Python structure the search must not read.

    Forked restarts share the parent's landscape copy-on-write. Reading a Python object
    writes its reference count, which copies its page into the worker, so a search that
    reads per-option lists ends up holding a private copy of the whole landscape per worker.
    """

    def __getattr__(self, name):
        raise AssertionError(f"the search read a per-option Python structure ({name})")

    def __getitem__(self, key):
        raise AssertionError("the search read a per-option Python structure")

    def __len__(self):
        raise AssertionError("the search read a per-option Python structure")


def test_the_search_reads_only_the_flat_buffers_not_per_option_python_objects():
    stands, library, cycles = _toy()
    cfg = _cfg()
    land = A.Landscape(stands, library, cycles, n_cycles=2)
    obj = A.Objective(land, _caps(), cfg)
    expected = A.anneal(land, obj, cfg, seed=7, initial=[0, 0])

    land.options = land.volumes = land.standing = _Untouchable()
    obj = A.Objective(land, _caps(), cfg)

    assert A.anneal(land, obj, cfg, seed=7, initial=[0, 0]) == expected


def test_the_flat_buffers_hold_exactly_the_reported_volumes():
    stands, library, cycles = _toy()
    land = A.Landscape(stands, library, cycles, n_cycles=2)

    for i in range(land.n):
        assert land.n_options[i] == len(land.options[i])
        for k in range(land.n_options[i]):
            assert list(land.vol(i, k)) == land.volumes[i][k]
            assert land.standing_of(i, k) == land.standing[i][k]


def _two_county_toy():
    """`_toy` with stand `b` moved to a second county keyed by FIPS."""
    stands, library, cycles = _toy()
    stands = stands.assign(county_fips=["12003", "12023"])
    return stands, library, cycles


def test_cost_forms_price_a_cell_by_its_declared_scale():
    floor = 10.0
    targets = [100.0, 300.0, 0.0]
    assert A.CostForm.RELATIVE_SQUARED.scales(targets, floor) == [100.0, 300.0, 10.0]
    chi = A.CostForm.CHI_SQUARED.scales(targets, floor)
    assert chi == pytest.approx([(100 * 400) ** .5, (300 * 400) ** .5, (10 * 400) ** .5])
    assert A.CostForm.ABSOLUTE_SQUARED.scales(targets, floor) == [400.0] * 3


@pytest.mark.parametrize("form,expected", [
    # a (12003) cuts 100 in cycle 1, b (12023) cuts nothing; targets 100 per county-cycle:
    # three of the four cells miss by 100. Chi's T_dim is 200, the county targets' sum.
    (A.CostForm.RELATIVE_SQUARED, 3 * 1.0),
    (A.CostForm.CHI_SQUARED, 3 * 100.0 ** 2 / (100.0 * 200.0)),
    (A.CostForm.ABSOLUTE_SQUARED, 3 * (100.0 / 200.0) ** 2),
])
def test_the_objective_scores_each_cost_form_by_hand(form, expected):
    stands, library, cycles = _two_county_toy()
    land = A.Landscape(stands, library, cycles, n_cycles=2, county_col="county_fips")
    cfg = _cfg()
    cfg["dimensions"] = [hs.COUNTY]
    cfg["cost_form"], cfg["min_target_cuft"] = form, 1.0
    caps = {hs.TOTAL: {"": 200.0}, hs.COUNTY: {"12003": 100.0, "12023": 100.0},
            hs.OWNER: {"Private": 200.0}}
    obj = A.Objective(land, caps, cfg)
    obj.reset([1, 0])          # a cuts in cycle 1; three of four cells miss by 100
    assert obj.total() == pytest.approx(expected)
    # b then cuts in cycle 2, closing 12023's cycle 2; 12003's cycle 2 and 12023's cycle 1
    # still miss. The incremental delta agrees with the full recompute.
    d = obj.delta_and_apply(1, 0, 1, apply=True)
    assert d == pytest.approx(-expected / 3)
    obj_total = obj.total()
    obj.reset([1, 1])
    assert obj.total() == pytest.approx(obj_total) == pytest.approx(2 * expected / 3)


def test_a_zero_target_without_a_floor_stops_the_run():
    stands, library, cycles = _two_county_toy()
    land = A.Landscape(stands, library, cycles, n_cycles=2, county_col="county_fips")
    cfg = _cfg()
    cfg["min_target_cuft"] = 0.0
    caps = {hs.TOTAL: {"": 100.0}, hs.COUNTY: {"12003": 100.0, "12023": 0.0},
            hs.OWNER: {"Private": 100.0}}
    with pytest.raises(AssertionError, match="min_target_cuft"):
        A.Objective(land, caps, cfg)


def test_the_landscape_keys_counties_by_fips_and_takes_the_owner_group_override():
    stands, library, cycles = _two_county_toy()
    stands = stands.assign(tpo_owner_group=["Other public", "Private"])
    land = A.Landscape(stands, library, cycles, n_cycles=2, county_col="county_fips")
    assert land.counties == ["12003", "12023"]
    assert land.owners == ["Other public", "Private"]
    plan = A.plan_frame(land, [0, 0], stands)
    assert plan["owner_group"].tolist() == ["Other public", "Private"]


def test_the_stall_counter_under_each_rule():
    always, frozen = A.StallRule.ALWAYS, A.StallRule.WHEN_FROZEN
    # An improving level always resets the count.
    assert A.next_stall_count(5, improved=True, accept_rate=0.01, rule=frozen, frozen_rate=0.1) == 0
    assert A.next_stall_count(5, improved=True, accept_rate=0.9, rule=always, frozen_rate=0.1) == 0
    # `always` counts every level without a new best, hot or not (FL5's published plans).
    assert A.next_stall_count(5, improved=False, accept_rate=0.9, rule=always, frozen_rate=0.1) == 6
    # `when_frozen` ignores levels still hot enough to accept many moves.
    assert A.next_stall_count(5, improved=False, accept_rate=0.5, rule=frozen, frozen_rate=0.1) == 5
    assert A.next_stall_count(5, improved=False, accept_rate=0.05, rule=frozen, frozen_rate=0.1) == 6


def test_anneal_under_when_frozen_still_finds_the_zero_deviation_plan():
    stands, library, cycles = _toy()
    land = A.Landscape(stands, library, cycles, n_cycles=2)
    cfg = _cfg()
    cfg["anneal"] = {**cfg["anneal"], "stall_rule": "when_frozen", "frozen_accept_rate": 0.1}
    res = A.anneal(land, A.Objective(land, _caps(), cfg), cfg, seed=7, initial=[0, 0])
    assert res["choice"] == [1, 1] and res["objective"] == pytest.approx(0.0)


def test_attribute_lookup_survives_a_reused_frame_id():
    """A cache entry left by a collected frame must not answer for a new frame at its id.

    Forced here by planting the dead frame's entry under the new frame's id, the state an
    allocator reusing the address produces (it did, in tests/test_schedule_partition.py).
    """
    first = pd.DataFrame({"unit_id": ["U1"], "county": ["Baker"]})
    assert A._attr_lookup(first, "county") == {"U1": "Baker"}
    second = pd.DataFrame({"unit_id": ["U1"], "county": ["Union"]})
    A._LOOKUPS[(id(second), "county")] = A._LOOKUPS[(id(first), "county")]
    assert A._attr_lookup(second, "county") == {"U1": "Union"}


def test_attribute_lookup_caches_and_forgets_a_collected_frame():
    stands = pd.DataFrame({"unit_id": ["U1"], "county": ["Baker"]})
    assert A._attr_lookup(stands, "county") is A._attr_lookup(stands, "county")
    key = (id(stands), "county")
    del stands
    gc.collect()
    assert key not in A._LOOKUPS
