"""The Rust search against the Python one: the same plan to the bit, or a clear refusal."""

import random

import pandas as pd
import pytest

from pipeline import native
from pipeline.s3_management import annealer as A
from pipeline.s3_management import harvest_scheduler as hs

CUT = "pine_plantation_short_rotation"
COUNTIES = ("Baker", "Columbia", "Union")
CYCLES = 4

built = pytest.mark.skipif(not native.available(), reason="no Rust kernels and no cargo")


@pytest.fixture(autouse=True)
def _fresh_stand_lookups():
    A._LOOKUPS.clear()


def _case(cost_form, stands=60, seed=3):
    """Random stands: odd volumes and acres, so any difference in rounding shows."""
    rng = random.Random(seed)
    units = pd.DataFrame([{
        "unit_id": f"u{i}", "PLT_CN": str(10**18 + i), "county": rng.choice(COUNTIES),
        "owner_class": rng.choice(["corporate", "family"]), "acres": rng.uniform(1, 90),
        "unit_class": "riparian" if i % 9 == 0 else "managed", "OWN_CODE": 4, "FORTYPCD": 161,
        "stand_age": rng.choice([20, 30, 30, 45])} for i in range(stands)])
    library, cycles = [], []
    for u in units.itertuples():
        labels = ["no_management"] + ([] if u.unit_class == "riparian" else
                                      [f"{CUT}@+{o}" for o in (0, 5, 10)])
        for label in labels:
            run = f"{u.PLT_CN}-{label}"
            library.append({"unit_id": u.unit_id, "PLT_CN": u.PLT_CN, "prescription": label,
                            "run_hash": run})
            for c in range(CYCLES + 1):
                cut = label != "no_management" and rng.random() < 0.5
                cycles.append({"run_hash": run, "PLT_CN": u.PLT_CN, "cycle": c,
                               "removed_merch_cuft_per_ac": rng.uniform(50, 3000) if cut else 0.0,
                               "MCuFt": rng.uniform(100, 4000)})
    caps = {hs.TOTAL: {"": 90_000.0}, hs.COUNTY: {c: 30_000.0 for c in COUNTIES},
            hs.OWNER: {"Private": 90_000.0}}
    cfg = A.load_config()
    cfg["n_cycles"], cfg["cost_form"] = CYCLES, cost_form
    cfg["dimensions"] = [hs.COUNTY, hs.OWNER]
    cfg["anneal"] = {**cfg["anneal"], "cooling_factor": 0.8}
    return units, pd.DataFrame(library), pd.DataFrame(cycles), cfg, caps


def _solve(case, backend, seeds):
    units, library, cycles, cfg, caps = case
    land, obj, greedy = A.build_landscape(units, library, cycles, cfg, caps, backend=backend)
    best, results = A.search(land, obj, cfg, greedy, seeds, 2, backend)
    return greedy, best, results


@built
@pytest.mark.parametrize("cost_form", list(A.CostForm))
def test_the_exact_search_repeats_the_python_to_the_bit(cost_form):
    case = _case(cost_form)
    seeds = [42, 2**31 - 1, 2**33 + 5]          # the last takes two 32-bit seed digits

    greedy, best, results = _solve(case, A.SearchBackend.PYTHON, seeds)
    rust_greedy, rust_best, rust = _solve(case, A.SearchBackend.RUST, seeds)

    assert rust_greedy == greedy and any(greedy)
    assert rust_best["seed"] == best["seed"]
    for p, r in zip(results, rust, strict=True):
        assert p["accepted"] > 0
        for key in ("seed", "choice", "objective", "initial_temperature", "levels", "proposed",
                    "accepted", "accept_rate"):
            assert r[key] == p[key], key


@built
def test_the_fast_search_reports_the_objective_of_the_plan_it_returns():
    units, library, cycles, cfg, caps = _case(A.CostForm.CHI_SQUARED)
    fast = A.SearchBackend.RUST_FAST
    land, obj, greedy = A.build_landscape(units, library, cycles, cfg, caps, backend=fast)
    obj.reset(greedy)
    seeded = obj.total()

    best, _ = A.search(land, obj, cfg, greedy, [1, 2], 2, fast)

    obj.reset(best["choice"])
    assert obj.total() == pytest.approx(best["objective"], rel=1e-9)
    assert best["objective"] < seeded


BOTH = [A.SearchBackend.PYTHON, pytest.param(A.SearchBackend.RUST, marks=built)]


@pytest.mark.parametrize("backend", BOTH)
def test_a_case_with_no_harvest_is_refused_alike(backend):
    units, library, cycles, cfg, caps = _case(A.CostForm.CHI_SQUARED)
    cycles["removed_merch_cuft_per_ac"] = 0.0
    with pytest.raises(AssertionError, match="no default trajectory carries a harvest"):
        A.build_landscape(units, library, cycles, cfg, caps, backend=backend)


@built
def test_a_case_with_nothing_to_choose_is_refused():
    units, library, cycles, cfg, caps = _case(A.CostForm.CHI_SQUARED)
    land, obj, greedy = A.build_landscape(units, library, cycles, cfg, caps)
    land.decision_stands = []
    with pytest.raises(AssertionError, match="nothing to search"):
        A.search(land, obj, cfg, greedy, [1], 1, A.SearchBackend.RUST)
