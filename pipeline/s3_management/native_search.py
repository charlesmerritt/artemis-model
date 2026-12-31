"""
The annealer's search and greedy seed in Rust (`kernels/`), called through ctypes.

    cargo build --release --manifest-path kernels/Cargo.toml

`search` and `greedy_seed` take the arguments of the `annealer` functions they stand in for;
callers choose between them with `annealer.SearchBackend`. The exact search repeats CPython's
random stream and rounding, so its plan is the Python's to the bit. The fast one computes the
same cost changes by a shorter formula whose last bits differ, so it finds other plans.
"""

from __future__ import annotations

import ctypes as C
import functools
import math
import os
from pathlib import Path

import numpy as np

from pipeline.s3_management import annealer
from pipeline.s3_management import harvest_scheduler as hs

CRATE = Path(__file__).resolve().parents[2] / "kernels"
LIBRARY = Path(os.environ.get("ARTEMIS_KERNELS",
                              CRATE / "target/release/libartemis_kernels.so"))
BUILD = f"cargo build --release --manifest-path {CRATE / 'Cargo.toml'}"
ABI_VERSION = 1                # `artemis_abi_version` in kernels/src/lib.rs


class KernelsUnavailable(RuntimeError):
    """The Rust kernels are not built, or were built from another version of the crate."""


@functools.cache
def load(path: Path = LIBRARY) -> C.CDLL:
    try:
        lib = C.CDLL(str(path))
        version = lib.artemis_abi_version()
    except (OSError, AttributeError) as e:
        raise KernelsUnavailable(f"no usable Rust kernels at {path}\n  build them: {BUILD}") from e
    if version != ABI_VERSION:
        raise KernelsUnavailable(f"{path} has kernel ABI {version}, not {ABI_VERSION}\n"
                                 f"  rebuild it: {BUILD}")
    lib.artemis_search.restype = lib.artemis_segment.restype = None
    lib.artemis_greedy.restype = C.c_size_t
    return lib


def available() -> bool:
    try:
        load()
    except KernelsUnavailable:
        return False
    return True


def _struct(name: str, doubles: list[str], ints: list[str]) -> type[C.Structure]:
    return type(name, (C.Structure,), {"_fields_": [(f, C.c_double) for f in doubles]
                                       + [(f, C.c_int64) for f in ints]})


Schedule = _struct("Schedule", ["initial_temperature", "initial_accept_rate", "cooling",
                                "min_temperature", "frozen_accept_rate", "p_single"],
                   ["iterations", "stall_levels", "stall_when_frozen", "exact"])
Outcome = _struct("Outcome", ["objective", "initial_temperature", "seconds"],
                  ["levels", "proposed", "accepted"])
def _in(values, dtype) -> np.ndarray:
    return np.ascontiguousarray(values, dtype=dtype)


def _p(a: np.ndarray) -> C.c_void_p:
    return C.c_void_p(a.ctypes.data)


def _z(n: int) -> C.c_size_t:
    return C.c_size_t(n)


def search(land, obj, cfg: dict, greedy: list[int], seeds: list[int], workers: int,
           *, exact: bool = True) -> tuple[dict, list[dict]]:
    """``exact`` repeats the Python's rounding, so its plan is identical; False is faster."""
    a = cfg["anneal"]
    t0 = a["initial_temperature"]
    schedule = Schedule(
        initial_temperature=math.nan if t0 is None else float(t0),
        initial_accept_rate=float(a["initial_accept_rate"]), cooling=float(a["cooling_factor"]),
        min_temperature=float(a["min_temperature"]),
        frozen_accept_rate=float(a.get("frozen_accept_rate", 0.1)),
        p_single=annealer.effective_move_probabilities(a["move_weights"])["single_stand"],
        iterations=int(a["iterations_per_temperature"]) * land.n,
        stall_levels=int(a["stall_temperature_levels"]),
        stall_when_frozen=annealer.StallRule(a.get("stall_rule", "always"))
        is annealer.StallRule.WHEN_FROZEN, exact=exact)
    if not land.decision_stands:
        raise AssertionError("no stand has more than one trajectory; nothing to search")
    ints = [_in(x, np.int64) for x in (land.n_options, land._first, land._code, land.county_ix,
                                       land.owner_ix, land.decision_stands, greedy)]
    n_options, first, code, county, owner, decision, initial = ints
    vol, end = _in(land._vol, np.float64), _in(land._end, np.float64)
    targets = [_in(x, np.float64) for x in (obj.county_target, obj.county_scale,
                                            obj.owner_target, obj.owner_scale)]
    seed_array = _in(seeds, np.uint64)
    outcomes = (Outcome * len(seeds))()
    plans = np.empty((len(seeds), land.n), dtype=np.int64)
    load().artemis_search(
        _z(land.n), _z(len(end)), _z(land.n_cycles), _z(len(decision)), _z(len(land.counties)),
        _z(len(land.owners)), *map(_p, (n_options, first, vol, end, code, county, owner, decision)),
        C.c_double(obj.w_vol), C.c_double(obj.w_standing), C.c_double(obj.standing_max),
        C.c_int64(obj.use_county), C.c_int64(obj.use_owner), *map(_p, targets), C.byref(schedule),
        _z(len(seeds)), _p(seed_array), _z(workers), _p(initial), outcomes, _p(plans))
    results = [{"seed": seed, "choice": plan.tolist(),
                "accept_rate": o.accepted / o.proposed if o.proposed else 0.0,
                **{name: getattr(o, name) for name, _ in Outcome._fields_}}
               for seed, o, plan in zip(seeds, outcomes, plans)]
    return min(results, key=lambda r: r["objective"]), results


def greedy_seed(land, stands, caps: dict) -> list[int]:
    """`annealer.greedy_seed` with its allocator loop in Rust; the policy lookups stay Python's."""
    defaults = annealer.default_prescriptions(stands)
    ages = dict(zip(stands["unit_id"], stands["stand_age"]))
    ix = {sid: i for i, sid in enumerate(land.stand_ids)}
    option = np.full(land.n, -1, dtype=np.int64)
    events: list[tuple] = []
    for sid, base in defaults.items():
        i = ix.get(sid)
        presc = None if i is None else annealer.default_variant(base, land.options[i])
        if presc is None:
            continue
        option[i] = land.options[i].index(presc)
        events += [(i, c, v, ages[sid], land.county_ix[i], land.owner_ix[i])
                   for c, v in enumerate(land.vol(i, option[i])) if v > 0]
    if not events:
        raise AssertionError(
            "no default trajectory carries a harvest event; the greedy allocator would "
            "have nothing to allocate and the baseline would be vacuous."
        )
    stand, cycle, volume, age, county, owner = zip(*events)
    arrays = [_in(stand, np.int64), _in(cycle, np.int64), _in(volume, np.float64),
              _in(age, np.float64), _in(county, np.int64), _in(owner, np.int64)]

    def budget(dim: str, key: str) -> float:      # greedy_seed's cap / 5, then allocate_cycle's x 5
        return caps[dim][key] / annealer.CYCLE_YEARS * annealer.CYCLE_YEARS

    by_county = _in([budget(hs.COUNTY, k) for k in land.counties], np.float64)
    by_owner = _in([budget(hs.OWNER, k) for k in land.owners], np.float64)
    fully = np.zeros(land.n, dtype=np.uint8)
    load().artemis_greedy(_z(len(events)), _z(land.n), _z(land.n_cycles), _z(len(by_county)),
                        _z(len(by_owner)), *map(_p, arrays), C.c_double(budget(hs.TOTAL, "")),
                        _p(by_county), _p(by_owner), _p(fully))
    return [int(option[i]) if fully[i]
            else options.index("no_management") if "no_management" in options else 0
            for i, options in enumerate(land.options)]
