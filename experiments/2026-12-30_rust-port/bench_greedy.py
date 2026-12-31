"""The Rust greedy seed against the Python one stored in the landscape cache: bench_greedy.py <pkl>."""
import json
import sys
import time
from pathlib import Path

import pandas as pd

import artemis_rs
import inputs
from pipeline.s3_management import annealer

land, obj, cfg, reference = inputs.landscape(Path(sys.argv[1]))
stands = pd.read_csv(inputs.GOLDEN / "leto-v4/carved_stands.csv", dtype={"unit_id": str, "PLT_CN": str})
t = time.perf_counter()
annealer.default_prescriptions(stands)
policy_s = time.perf_counter() - t
t = time.perf_counter()
seed = artemis_rs.greedy_seed(land, stands, annealer.tpo_caps(cfg["target_period"]))
print(json.dumps({"rust_seed_s": round(time.perf_counter() - t, 2),
                  "of_which_policy_lookup_in_python_s": round(policy_s, 2),
                  "identical_to_python": seed == reference}))
