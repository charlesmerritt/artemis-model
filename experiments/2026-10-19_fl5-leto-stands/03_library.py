"""Step 3 — the open menu (`repeat_offsets_25`) over the LETO stands, priced with FVS.

2026-10-12's step 3 unchanged (2026-10-08's `enumerate_variant` and `run_missing`), with its
`WORK` pointed here: this experiment's stands, input database, keyfiles and run cache.

    uv run python experiments/2026-10-19_fl5-leto-stands/03_library.py --workers 10
"""

from __future__ import annotations

import sys

import common as C

RS, RS_LETO = C.raster_set()
LIB = C.load("raster_set_library", C.RASTER_SETS / "03_library.py")


if __name__ == "__main__":
    if "--raster-sets" not in sys.argv:
        sys.argv += ["--raster-sets", C.SET_NAME]
    LIB.main()
