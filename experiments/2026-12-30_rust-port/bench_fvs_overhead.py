"""Python's cost per FVS run: the real `run_one` + `cycles_of_run` around a stub that only
copies a prepared FVS_Out.db. Everything it measures is overhead; none of it is FVS."""
import json
import sqlite3
import stat
import tempfile
import time
from pathlib import Path

import pandas as pd

from pipeline.s4_fvs import trajectory_library as tl

RUNS = 200
with tempfile.TemporaryDirectory() as d:
    d = Path(d)
    rows = []
    for c in range(tl.NUM_CYCLE + 1):
        base = {"CaseID": "x", "StandID": "s", "Year": tl.INV_YEAR + c * tl.CYCLE_YEARS, "Age": 5 * c,
                "BA": 80.0, "MCuFt": 1500.0, "RMCuFt": 0.0, "RmvCode": 0,
                **{col: 0.0 for col in tl.REMOVAL_COLS}, **{f"pad{i}": 1.0 for i in range(20)}}
        rows += [{**base, "RmvCode": 1, "RMCuFt": 500.0}, {**base, "RmvCode": 2}] if c == 4 else [base]
    with sqlite3.connect(d / "out.db") as con:
        pd.DataFrame(rows).to_sql("FVS_Summary2", con, index=False)
    (d / "run.key").write_text("STOP\n")
    (d / "data.db").touch()
    stub = d / "fvs"
    stub.write_text(f"#!/bin/sh\ncp {d}/out.db FVS_Out.db\n")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    t = time.perf_counter()
    for i in range(RUNS):
        h, err, out = tl.run_one((str(i), str(d / "run.key"), str(d / "data.db"), str(stub)))
        assert err is None, err
        assert len(tl.cycles_of_run(h, "1", out)) == tl.NUM_CYCLE + 1
    each = (time.perf_counter() - t) / RUNS
recorded = 42 * 60 * 10 / 51112          # experiments/2026-11-09_fl5-acceptance: 42 min, 10 workers
print(json.dumps({"python_overhead_ms_per_run": round(1000 * each, 1),
                  "recorded_worker_ms_per_run": round(1000 * recorded),
                  "overhead_share": round(each / recorded, 3)}))
