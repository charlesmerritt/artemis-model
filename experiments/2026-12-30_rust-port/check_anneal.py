"""Bit-for-bit check and proposal rate: check_anneal.py <landscape.pkl> hot|cold [levels].

`hot` starts from the greedy seed and calibrates T0. `cold` starts from the plan Rust reaches
after 200 quick levels, at that level's temperature, where few moves are accepted.
"""
import json
import sys
import time
from pathlib import Path

import artemis_rs
import inputs
from pipeline.s3_management import annealer

land, obj, cfg, start = inputs.landscape(Path(sys.argv[1]))
mode, levels = sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 1


def with_levels(t0, n, calibrate):
    """cfg stopped after n levels from t0; its own calibration still draws from the RNG."""
    a = {**cfg["anneal"], "min_temperature": t0 * cfg["anneal"]["cooling_factor"] ** (n - 0.5)}
    return {**cfg, "anneal": {**a, "initial_temperature": None if calibrate else t0}}


def rust(c, plan, seed):
    return artemis_rs.search(land, obj, c, plan, [seed], 1)[0]


probe = rust({**cfg, "anneal": {**cfg["anneal"], "min_temperature": 1e300}}, start, 42)
t0 = probe["initial_temperature"]
if mode == "cold":
    quick = with_levels(t0, 200, False)
    quick["anneal"]["iterations_per_temperature"] = 1
    start = rust(quick, start, 42)["choice"]
    t0 *= cfg["anneal"]["cooling_factor"] ** 200
c = with_levels(t0, levels, mode == "hot")
t = time.perf_counter()
py = annealer.anneal(land, obj, c, 42, start)
py_s = time.perf_counter() - t
t = time.perf_counter()
rs = rust(c, start, 42)
rs_s = time.perf_counter() - t
same = {k: py[k] == rs[k] for k in ("choice", "objective", "initial_temperature", "levels",
                                    "proposed", "accepted")}
print(json.dumps({"mode": mode, "levels": rs["levels"], "proposed": rs["proposed"],
                  "accept_rate": round(rs["accept_rate"], 4), "objective": rs["objective"],
                  "python_s": round(py_s, 2), "rust_s": round(rs["seconds"], 3),
                  "rust_call_s": round(rs_s, 3), "speedup": round(py_s / rs["seconds"], 1),
                  "python_proposals_per_s": round(py["proposed"] / py_s),
                  "rust_proposals_per_s": round(rs["proposed"] / rs["seconds"]),
                  "identical": same}))
