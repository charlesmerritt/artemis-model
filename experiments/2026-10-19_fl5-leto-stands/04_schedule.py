"""Step 4 — anneal the LETO-stand landscape as 2026-10-08 and 2026-10-12 did.

2026-10-12's step 4 unchanged: the deck's search, objective, TPO targets (2013-2024), cooling
0.98 and seeds. Only the restart count is a flag: 102k stands make each restart about nine
times the deck's 11.8k-stand search, so `--restarts 11` (2026-10-08 step 2's count, one wave on
11 cores) is the default here, against the deck's 22. Writes `outputs/leto-v4/`
(`summary.json`, `deviation_by_cycle.csv`, `capacity.csv`, `plan.csv.gz`, `seeds.csv`).

    uv run python experiments/2026-10-19_fl5-leto-stands/04_schedule.py --restarts 11 --workers 11
"""

from __future__ import annotations

import argparse
import sys

import common as C

RS, RS_LETO = C.raster_set()
SCHED = C.load("raster_set_schedule", C.RASTER_SETS / "04_schedule.py")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--restarts", type=int, default=11)
    args, rest = ap.parse_known_args()
    SCHED.RESTARTS = args.restarts
    sys.argv = [sys.argv[0], *rest]
    if "--raster-sets" not in rest:
        sys.argv += ["--raster-sets", C.SET_NAME]
    if "--workers" not in rest:
        sys.argv += ["--workers", str(args.restarts)]
    SCHED.main()
