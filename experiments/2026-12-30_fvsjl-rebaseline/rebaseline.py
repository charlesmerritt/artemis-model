"""Rerun the archived FL5 production keyfiles on FVSjl through `trajectory_library.run_fvs`.

    python rebaseline.py run <work dir> [--threads 24] [--sample N]
    python rebaseline.py compare <work dir>

The archive (`legacy/archive/fl5-leto-stands/work` on R2) holds 39,461 keyfiles, the FVS_Data.db
they read and the cycle rows FVSsn wrote for them, so the comparison needs no Fortran build.
The keyfiles run under their archived hashes: this checks the engine, not `enumerate_library`.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path

import numpy as np
import pandas as pd

from pipeline.s4_fvs import trajectory_library as tl
from pipeline.s4_fvs.fvsjl import FvsEngineKind

HERE = Path(__file__).resolve().parent
KEY = ["run_hash", "PLT_CN", "cycle", "calendar_year"]
METRICS = ["Age", "BA", "MCuFt", "removed_merch_cuft_per_ac"]


def archive() -> Path:
    """The main checkout's data/r2_cache, shared by every worktree; ARTEMIS_R2_CACHE overrides."""
    root = os.environ.get("ARTEMIS_R2_CACHE")
    if root is None:
        common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                cwd=HERE, capture_output=True, text=True, check=True).stdout
        root = Path(common.strip()).parent / "data/r2_cache"
    return Path(root) / "legacy/archive/fl5-leto-stands/work"


def fortran() -> pd.DataFrame:
    return tl._read_cycles(archive() / "fvs_cycles.csv.gz")


def run(work: Path, threads: int, sample: int | None) -> None:
    old = fortran()
    plt_of = dict(zip(old["run_hash"], old["PLT_CN"]))
    failed = pd.read_csv(archive() / "fvs_failures.csv")["run_hash"]
    names = sorted(p.stem for p in (archive() / "keyfiles").glob("*.key"))
    if sample:
        names = sorted(np.random.default_rng(7).choice(names, sample, replace=False))
    keyfiles = {h: (archive() / "keyfiles" / f"{h}.key").read_text() for h in names}
    for h in names:                             # FVSsn's failures have no rows to take a plot from
        plt_of.setdefault(h, re.search(r"StandCN\n(\S+)", keyfiles[h]).group(1))
    work.mkdir(parents=True, exist_ok=True)
    paths = tl.RunPaths(work=work, data_db=archive() / "FVS_Data.db", engine=FvsEngineKind.FVSJL)
    t = time.perf_counter()
    tl.run_fvs(keyfiles, plt_of, paths, threads)
    seconds = time.perf_counter() - t
    record = {"program": paths.engine_tag(), "threads": threads, "runs": len(names),
              "seconds": seconds, "runs_per_second": len(names) / seconds,
              "fvssn_failed": sorted(set(failed) & set(names))}
    (work / "run.json").write_text(json.dumps(record, indent=2))
    print(json.dumps(record))


def compare(work: Path) -> None:
    new = tl._read_cycles(work / "fvs_cycles.csv.gz")
    ran = {p.stem for p in (work / "keyfiles").glob("*.key")}
    old = fortran()
    old = old[old["run_hash"].isin(ran)]
    m = old.merge(new, on=KEY, suffixes=("_f", "_j"), validate="one_to_one")
    kinds = {h: "no_management" if "_no_management" in (t := (work / "keyfiles" / f"{h}.key").read_text())
             else "clearcut" if re.search(r"ThinDBH.* 1\.00 ", t) else "thin" for h in ran}
    m["regime"] = m["run_hash"].map(kinds)
    rows = []
    for regime, g in [("all", m), *m.groupby("regime")]:
        for c in METRICS:
            f, j = g[f"{c}_f"].to_numpy(float), g[f"{c}_j"].to_numpy(float)
            rel = np.abs(j - f) / np.maximum(np.abs(f), 10)
            differs = g["run_hash"][j != f]
            rows.append({"regime": regime, "metric": c, "runs": g["run_hash"].nunique(),
                         "rows": len(g), "identical": np.mean(j == f),
                         "within_1pct": np.mean(rel <= 0.01), "over_5pct": np.mean(rel > 0.05),
                         "max_abs": np.abs(j - f).max(), "runs_differing": differs.nunique(),
                         "total_f": f.sum(),
                         "total_change": j.sum() / f.sum() - 1 if f.any() else 0.0})
    table = pd.DataFrame(rows)
    table.to_csv(work / "comparison.csv", index=False)
    last = m[m["cycle"] == tl.NUM_CYCLE - 1]
    ghost = new[(new["BA"] <= 5) & (new["MCuFt"] > 500)]
    summary = {
        "runs": len(ran), "fvssn_rows": len(old), "fvsjl_rows": len(new), "matched_rows": len(m),
        "only_fvssn": sorted(set(old["run_hash"]) - set(new["run_hash"])),
        "only_fvsjl": sorted(set(new["run_hash"]) - set(old["run_hash"])),
        "final_mcuft_change": last["MCuFt_j"].sum() / last["MCuFt_f"].sum() - 1,
        "ghost_rows": len(ghost),
        "runs_identical": int(m.assign(same=np.all([m[f"{c}_f"] == m[f"{c}_j"] for c in METRICS], axis=0))
                              .groupby("run_hash")["same"].all().sum())}
    (work / "comparison.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))
    print(table.to_string(index=False, float_format=lambda v: f"{v:.6g}"))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("step", choices=["run", "compare"])
    ap.add_argument("work", type=Path)
    ap.add_argument("--threads", type=int, default=24)
    ap.add_argument("--sample", type=int, default=None)
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    run(a.work, a.threads, a.sample) if a.step == "run" else compare(a.work)
