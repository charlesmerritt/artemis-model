"""Python vs Rust `segment` on one real county: python bench_leto.py <fips>. One JSON line."""
import json
import sys
import time
from types import SimpleNamespace

import numpy as np

import artemis_rs
import inputs
from pipeline import leto_ca, leto_stage


def stable_numpy():
    """NumPy as `leto_ca` sees it, with argsort's ties in segment-ID order."""
    names = {k: getattr(np, k) for k in dir(np) if not k.startswith("__")}
    return SimpleNamespace(**{**names, "argsort": lambda a: np.argsort(a, kind="stable")})


def timed(fn, repeats=1):
    best, out = float("inf"), None
    for _ in range(repeats):
        t = time.perf_counter()
        out = fn()
        best = min(best, time.perf_counter() - t)
    return best, out


fips = sys.argv[1]
c = inputs.county(fips)
cfg = leto_stage.load_settings(fips).segmentation
args = (c["features"], c["forest"], c["ownership"], c["valid"], c["cell_acres"], cfg)
kw = {"similarity_raw": c["similarity"]}
py_s, current = timed(lambda: leto_ca.segment(*args, **kw, log=lambda *_: None))
rs_s, rust = timed(lambda: artemis_rs.segment(*args, **kw), 5)
leto_ca.np = stable_numpy()
_, stable = timed(lambda: leto_ca.segment(*args, **kw, log=lambda *_: None))
print(json.dumps({"county": inputs.COUNTIES[fips], "cells": int(c["valid"].sum()),
                  "python_s": round(py_s, 3), "rust_s": round(rs_s, 3),
                  "speedup": round(py_s / rs_s, 1), "segments_python": int(current.max()),
                  "segments_python_stable_sort": int(stable.max()), "segments_rust": int(rust.max()),
                  "rust_equals_stable_python": bool(np.array_equal(rust, stable)),
                  "current_python_equals_stable": bool(np.array_equal(current, stable))}))
