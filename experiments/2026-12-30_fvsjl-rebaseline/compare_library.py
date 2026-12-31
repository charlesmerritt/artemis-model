"""Every run of one `library` run directory against another's, matched by stand and prescription.

    python compare_library.py <FVSsn run dir> <FVSjl run dir>

The engines never share a run_hash, so a run is matched by the options that use it.
"""
import json
import sys
from pathlib import Path

import pandas as pd

from pipeline.s4_fvs import trajectory_library as tl

METRICS = ["Age", "BA", "MCuFt", "removed_merch_cuft_per_ac"]

a, b = map(Path, sys.argv[1:3])
option = ["unit_id", "prescription"]
la, lb = (pd.read_csv(d / "library.csv", usecols=[*option, "run_hash"], dtype=str) for d in (a, b))
both = la.merge(lb, on=option, suffixes=("_a", "_b"), validate="one_to_one")
assert len(both) == len(la) == len(lb), "the two libraries offer different options"
pairs = both[["run_hash_a", "run_hash_b"]].drop_duplicates().set_axis(["run_a", "run_b"], axis=1)
assert pairs["run_a"].is_unique and pairs["run_b"].is_unique
ca, cb = (tl._read_cycles(d / "fvs_cycles.csv.gz") for d in (a, b))
m = (pairs.merge(ca, left_on="run_a", right_on="run_hash")
     .merge(cb, left_on=["run_b", "cycle"], right_on=["run_hash", "cycle"], suffixes=("_a", "_b")))
out = {"runs": len(pairs), "runs_a": int(pairs["run_a"].isin(ca["run_hash"]).sum()),
       "runs_b": int(pairs["run_b"].isin(cb["run_hash"]).sum()), "rows": len(m)}
for c in METRICS:
    x, y = m[f"{c}_a"], m[f"{c}_b"]
    out[c] = {"identical": (x == y).mean(), "runs_differing": int(m.loc[x != y, "run_a"].nunique()),
              "max_abs": float((x - y).abs().max()), "total_change": y.sum() / x.sum() - 1}
print(json.dumps(out, indent=2))
