"""Step 0b — FIA TREE rows for LETO's stage-4 tree lists, for donor plots the FL5 database lacks.

`FIA_5county_consolidated.db` holds 693 of the 694 TreeMap plots behind the v4 raster and
107 of #88's 410 young plots. The rest come from the full FIADB, whose TREE table has no
index, so this is one sequential scan keeping only the listed plots and `FIA_TREE_COLUMNS`.

    uv run python experiments/2026-10-19_fl5-leto-stands/00_extract_fia_trees.py <FIADB> <plots.txt> <out.csv>
"""

from __future__ import annotations

import csv
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline.s1_initial_state.data_sources import FIA_TREE_COLUMNS  # noqa: E402


def main() -> None:
    db, plots_txt, out = sys.argv[1:4]
    need = set(open(plots_txt).read().split())
    con = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)
    cols = [c for c in FIA_TREE_COLUMNS if c not in ("CN", "PLT_CN")]
    query = f"SELECT CAST(CN AS TEXT), CAST(PLT_CN AS TEXT), {', '.join(cols)} FROM TREE"
    t, n, kept = time.time(), 0, 0
    with open(out, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["CN", "PLT_CN", *cols])
        for row in con.execute(query):
            n += 1
            if row[1] in need:
                w.writerow(row)
                kept += 1
            if n % 5_000_000 == 0:
                print(f"{n:,} scanned, {kept:,} kept, {time.time() - t:,.0f} s", flush=True)
    print(f"done: {n:,} scanned, {kept:,} kept, {time.time() - t:,.0f} s", flush=True)


if __name__ == "__main__":
    main()
