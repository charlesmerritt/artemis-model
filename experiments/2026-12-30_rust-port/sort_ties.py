"""How far `merge_small_segments`' unstable argsort moves stands: sort_ties.py <fips>.

Compares today's Python labels with the Rust ones (= Python with a stable sort). A stand is
unchanged when some stand in the other result has exactly its cells.
"""
import json
import sys

import numpy as np

import artemis_rs
import inputs
from pipeline import leto_ca, leto_stage

fips = sys.argv[1]
c = inputs.county(fips)
args = (c["features"], c["forest"], c["ownership"], c["valid"], c["cell_acres"],
        leto_stage.load_settings(fips).segmentation)
now = leto_ca.segment(*args, similarity_raw=c["similarity"], log=lambda *_: None)
stable = artemis_rs.segment(*args, similarity_raw=c["similarity"])
v = c["valid"]
pairs, shared = np.unique(np.stack([now[v], stable[v]]), axis=1, return_counts=True)
same = (shared == np.bincount(now[v])[pairs[0]]) & (shared == np.bincount(stable[v])[pairs[1]])
print(json.dumps({"county": inputs.COUNTIES[fips], "stands_now": int(now.max()),
                  "stands_changed_pct": round(100 * (1 - same.sum() / now.max()), 2),
                  "cells_in_changed_stands_pct": round(100 * (1 - shared[same].sum() / v.sum()), 2)}))
