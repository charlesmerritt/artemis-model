"""Eleven restarts on eleven workers: bench_search.py <landscape.pkl> python|exact|fast.

`python` runs one temperature level and reports its rate; the Rust modes run to convergence.
"""
import json
import sys
import time
from pathlib import Path

import artemis_rs
import inputs
from pipeline.s3_management import annealer

land, obj, cfg, greedy = inputs.landscape(Path(sys.argv[1]))
mode, seeds = sys.argv[2], [cfg["seed"] + i for i in range(11)]
t = time.perf_counter()
if mode == "python":
    a = {**cfg["anneal"], "initial_temperature": 0.0118, "min_temperature": 0.0117}
    best, results = annealer.search(land, obj, {**cfg, "anneal": a}, greedy, seeds, 11)
else:
    best, results = artemis_rs.search(land, obj, cfg, greedy, seeds, 11, exact=mode == "exact")
wall = time.perf_counter() - t
objectives = sorted(r["objective"] for r in results)
print(json.dumps({
    "mode": mode, "wall_s": round(wall, 1), "levels": [r["levels"] for r in results],
    "proposed": sum(r["proposed"] for r in results), "best_objective": best["objective"],
    "median_objective": objectives[5], "worst_objective": objectives[-1],
    "best_seed": best["seed"], "seconds_per_restart": [round(r["seconds"], 1) for r in results],
    "proposals_per_s_per_worker": round(sum(r["proposed"] / r["seconds"] for r in results) / 11)}))
