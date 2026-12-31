"""Python vs Rust `leto_ca.segment` on one real county: python bench_leto.py <fips>. One JSON line."""
import json
import sys
import time

import inputs
from pipeline import leto_ca, leto_stage
from pipeline.native import Backend

fips = sys.argv[1]
c = inputs.county(fips)
cfg = leto_stage.load_settings(fips).segmentation


def run(backend, repeats):
    times = []
    for _ in range(repeats):
        info = {}
        start = time.perf_counter()
        labels = leto_ca.segment(c["features"], c["forest"], c["ownership"], c["valid"],
                                 c["cell_acres"], cfg, similarity_raw=c["similarity"], info=info,
                                 log=lambda *_: None, backend=backend)
        times.append(time.perf_counter() - start)
    return labels, info, min(times)


python, python_info, python_s = run(Backend.PYTHON, 1)
rust, rust_info, rust_s = run(Backend.RUST, 5)
print(json.dumps({"county": inputs.COUNTIES[fips], "cells": int(c["valid"].sum()),
                  "stands": int(python.max()), "python_s": round(python_s, 2),
                  "rust_s": round(rust_s, 2), "speedup": round(python_s / rust_s, 1),
                  "cells_differing": int((rust != python).sum()),
                  "info_identical": rust_info == python_info}))
