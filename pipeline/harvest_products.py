"""What a plan harvests: removed volume by species and by product, pulpwood against sawtimber.

    uv run python -m pipeline.harvest_products <run_dir> --runs <selected_runs.csv.gz>
                                               --out <dir> [--workers N] [--limit N]

``library`` keeps one number per run and cycle, the merchantable cubic feet removed
(``FVS_Summary2.RMCuFt``), so a finished run says how much wood a plan takes and not which
trees. This module reruns only the FVS runs a plan selected (`plan_review.selected_runs`), with
FVS's own cut list switched on, and splits each run's removals:

* **species**: the tree's FIA code (``SpeciesFIA``); softwood is a code under 300.
* **product** (:class:`Product`), FVS's own Southern-variant split of a cut tree. FVS gives a
  tree ``MCuFt``, its merchantable volume, and ``SCuFt``, the part of it in sawlogs. Sawtimber
  is ``SCuFt``; pulpwood is the rest, ``MCuFt - SCuFt``: every tree under sawlog size, and the
  tops of those over it.

The size limits are FVS's defaults for Region 8 outside North Carolina, set in
``sn/sitset.f`` (:data:`SIZE_LIMITS`); no ARTEMIS keyfile overrides them. They are FVS's, not a
Florida mill's: chip-n-saw has no class of its own and falls in sawtimber from 10 in.

**Read-only and fail-closed.** Nothing in the run folder is written. The rerun is the original
keyfile plus two output keywords, and each run's cut list must add up to the removals the
schedule used (:func:`check_removals`); a run that does not is reported, never averaged in.
"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import sqlite3
import subprocess
import tempfile
from concurrent.futures import ProcessPoolExecutor
from enum import StrEnum
from pathlib import Path

import pandas as pd

from pipeline.s4_fvs import trajectory_library as tl

log = logging.getLogger("artemis.products")

SOFTWOOD_BELOW = 300                    # FIA: species codes under 300 are softwoods
CUT_COLUMNS = ("Year", "SpeciesFIA", "TPA", "DBH", "MCuFt", "SCuFt")
KEY = ["run_hash", "cycle", "spcd", "product"]
ABSOLUTE_TOLERANCE = 1.0                # ft³/ac: the cut list sums single-precision trees
RELATIVE_TOLERANCE = 0.01


class Product(StrEnum):
    PULPWOOD = "pulpwood"
    SAWTIMBER = "sawtimber"


class SpeciesGroup(StrEnum):
    SOFTWOOD = "softwood"
    HARDWOOD = "hardwood"


# FVS sn/sitset.f, "LOAD VOLUME DEFAULT MERCH. SPECS", IREGN 8 and IFOR not 11 (North Carolina):
# least d.b.h. and top diameter, inches. Read 2026-12-31 at ForestVegetationSimulator 5fa2d24.
SIZE_LIMITS = {
    (SpeciesGroup.SOFTWOOD, Product.PULPWOOD): {"min_dbh": 4.0, "top": 4.0,
                                                "note": "loblolly and spruce pine: 6 in"},
    (SpeciesGroup.HARDWOOD, Product.PULPWOOD): {"min_dbh": 4.0, "top": 4.0,
                                                "note": "seven species: 6 in"},
    (SpeciesGroup.SOFTWOOD, Product.SAWTIMBER): {"min_dbh": 10.0, "top": 7.0, "note": ""},
    (SpeciesGroup.HARDWOOD, Product.SAWTIMBER): {"min_dbh": 12.0, "top": 9.0, "note": ""},
}


class KeyfileShape(ValueError):
    """A keyfile without the one ``Summary`` output record the cut list is added beside."""


class RemovalsMismatch(ValueError):
    """Runs whose cut list does not add up to the removals the schedule used."""


def species_group(spcd: int) -> SpeciesGroup:
    """
    >>> species_group(131), species_group(221), species_group(611)
    (<SpeciesGroup.SOFTWOOD: 'softwood'>, <SpeciesGroup.SOFTWOOD: 'softwood'>, <SpeciesGroup.HARDWOOD: 'hardwood'>)
    """
    return SpeciesGroup.SOFTWOOD if int(spcd) < SOFTWOOD_BELOW else SpeciesGroup.HARDWOOD


def with_cut_list(keyfile: str) -> str:
    """``keyfile`` asking FVS for its cut list too: ``CutList`` for every cycle, ``CutLiDB 2``
    (to the database, not the text report). Nothing that changes growth or harvest is touched."""
    lines = keyfile.splitlines()
    at = [i for i, line in enumerate(lines) if line.split()[:1] == ["Summary"]]
    if len(at) != 1:
        raise KeyfileShape(f"expected one Summary record in the keyfile, found {len(at)}")
    block = max((i for i in range(at[0]) if lines[i].strip().lower() == "database"), default=None)
    if block is None:
        raise KeyfileShape("the keyfile's Summary record is in no DataBase block")
    out = [*lines[:block], f"{'CutList':<10}{0:>10d}", *lines[block:at[0] + 1],
           f"{'CutLiDB':<10}{2:>10d}", *lines[at[0] + 1:]]
    return "\n".join(out) + "\n"


def split_cut_list(run_hash: str, cuts: pd.DataFrame) -> pd.DataFrame:
    """One run's cut trees as removed ft³/ac by cycle, species and product.

    A tree's volumes are per tree and ``TPA`` is the trees per acre cut, so their product is
    per acre. ``SCuFt`` over ``MCuFt`` would make pulpwood negative: that stops the run.
    """
    missing = set(CUT_COLUMNS) - set(cuts.columns)
    if missing:
        raise ValueError(f"FVS_CutList lacks {sorted(missing)}")
    merch = cuts["MCuFt"] * cuts["TPA"]
    saw = cuts["SCuFt"].fillna(0.0) * cuts["TPA"]
    if ((saw - merch) > 1e-3 * merch.clip(lower=1.0)).any():
        raise ValueError(f"run {run_hash}: a cut tree's sawlog volume exceeds its merchantable")
    base = pd.DataFrame({"run_hash": run_hash,
                         "cycle": (cuts["Year"].astype(int) - tl.INV_YEAR) // tl.CYCLE_YEARS,
                         "spcd": cuts["SpeciesFIA"].astype(int)})
    long = pd.concat([base.assign(product=Product.SAWTIMBER.value, cuft_per_ac=saw),
                      base.assign(product=Product.PULPWOOD.value,
                                  cuft_per_ac=(merch - saw).clip(lower=0.0))])
    out = long.groupby(KEY, as_index=False)["cuft_per_ac"].sum()
    return out[out["cuft_per_ac"] > 0].reset_index(drop=True)


def check_removals(products: pd.DataFrame, cycles: pd.DataFrame) -> pd.DataFrame:
    """The (run, cycle) cells whose cut list misses the schedule's removals; empty when all agree.

    ``cycles`` is ``fvs_cycles.csv.gz``. A cell agrees within :data:`ABSOLUTE_TOLERANCE` or
    :data:`RELATIVE_TOLERANCE`, whichever is wider. Cycles past the last scored one are ignored.
    """
    last = (tl.LAST_ENTRY_YEAR - tl.INV_YEAR) // tl.CYCLE_YEARS
    got = products.groupby(["run_hash", "cycle"])["cuft_per_ac"].sum().rename("cut_list")
    want = cycles.set_index(["run_hash", "cycle"])["removed_merch_cuft_per_ac"].rename("scheduled")
    both = pd.concat([got, want[want > 0]], axis=1).fillna(0.0).reset_index()
    both = both[both["cycle"].between(1, last)]
    allowed = (both["scheduled"] * RELATIVE_TOLERANCE).clip(lower=ABSOLUTE_TOLERANCE)
    return both[(both["cut_list"] - both["scheduled"]).abs() > allowed].reset_index(drop=True)


def harvest_table(products: pd.DataFrame, weights: pd.DataFrame, by: list[str]) -> pd.DataFrame:
    """Removed ft³ by ``by``, species group, species and product: per-acre volumes times the
    acres on each run (``weights``: ``run_hash``, ``acres`` and the ``by`` columns)."""
    scored = products[products["cycle"].between(1, (tl.LAST_ENTRY_YEAR - tl.INV_YEAR)
                                                // tl.CYCLE_YEARS)]
    joined = scored.merge(weights, on="run_hash", how="inner", validate="m:m")
    joined["removed_cuft"] = joined["cuft_per_ac"] * joined["acres"]
    joined["species_group"] = joined["spcd"].map(lambda s: species_group(s).value)
    keys = [*by, "species_group", "spcd", "product"]
    return joined.groupby(keys, as_index=False)["removed_cuft"].sum()


def rerun(args: tuple[str, str, str, str]) -> tuple[str, str | None, pd.DataFrame | None]:
    """One selected run with its cut list: ``(run_hash, error or None, its products)``.

    The keyfile is read from the run folder and the modified copy lives in a temporary
    directory. A run that cuts nothing writes no ``FVS_CutList`` table: an empty split.
    """
    run_hash, keyfile, data_db, fvs_bin = args
    tmp = Path(tempfile.mkdtemp(prefix="fvs_cuts_"))
    try:
        (tmp / "run.key").write_text(with_cut_list(Path(keyfile).read_text()))
        os.symlink(data_db, tmp / "FVS_Data.db")
        proc = subprocess.run([fvs_bin, "--keywordfile=run.key"], cwd=tmp, capture_output=True,
                              text=True, timeout=900, check=False)
        if proc.returncode not in tl.FVS_OK_RETURNCODES:
            return run_hash, f"FVS stop code {proc.returncode}", None
        out_db = tmp / "FVS_Out.db"
        if not out_db.exists():
            return run_hash, "no FVS_Out.db", None
        con = sqlite3.connect(out_db)
        try:
            have = con.execute("SELECT 1 FROM sqlite_master WHERE name = 'FVS_CutList'").fetchone()
            cuts = (pd.read_sql(f"SELECT {', '.join(CUT_COLUMNS)} FROM FVS_CutList", con)
                    if have else pd.DataFrame(columns=list(CUT_COLUMNS)))
        finally:
            con.close()
        return run_hash, None, split_cut_list(run_hash, cuts)
    except Exception as exc:  # noqa: BLE001 - reported per run, never silently dropped
        return run_hash, f"{type(exc).__name__}: {exc}", None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("run_dir", type=Path, help="the finished run; read only")
    p.add_argument("--runs", type=Path, required=True, help="plan_review's selected_runs.csv.gz")
    p.add_argument("--out", type=Path, required=True, help="a folder outside the run")
    p.add_argument("--workers", type=int, default=2)
    p.add_argument("--limit", type=int, default=None,
                   help="only the runs carrying the most removed volume, for a first look")
    p.add_argument("--fvs-bin", type=Path, default=Path(os.environ.get("FVSSN_BIN",
                                                                       tl.REPO / "fvs/bin/FVSsn")))
    a = p.parse_args(argv)
    run_dir, out = a.run_dir.resolve(), a.out.resolve()
    if out.is_relative_to(run_dir):
        p.error("--out must be outside the run folder, which this command only reads")
    weights = pd.read_csv(a.runs, dtype={"run_hash": str, "survey_unit": str})
    volume = weights.groupby("run_hash")["removed_cuft"].sum().sort_values(ascending=False)
    chosen = list(volume[volume > 0].index[:a.limit])
    log.info("%d of %d selected runs remove wood; rerunning %d (%.1f%% of the volume)",
             int((volume > 0).sum()), len(volume), len(chosen),
             100 * volume.loc[chosen].sum() / volume.sum())
    tasks = [(h, str(run_dir / "keyfiles" / f"{h}.key"), str(run_dir / "FVS_Data.db"),
              str(a.fvs_bin.resolve())) for h in chosen]
    frames, failed = [], []
    with ProcessPoolExecutor(max_workers=a.workers) as pool:
        for n, (h, err, frame) in enumerate(pool.map(rerun, tasks, chunksize=32), start=1):
            if err:
                failed.append({"run_hash": h, "error": err})
            else:
                frames.append(frame)
            if n % 2000 == 0:
                log.info("  %d/%d runs (%d failed)", n, len(tasks), len(failed))
    out.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(failed, columns=["run_hash", "error"]).to_csv(out / "failed.csv", index=False)
    if not frames:
        raise SystemExit(f"no run gave a cut list; see {out / 'failed.csv'}")
    products = pd.concat(frames, ignore_index=True)
    products.to_csv(out / "run_products.csv.gz", index=False)
    ran = set(chosen) - {f["run_hash"] for f in failed}
    cycles = pd.read_csv(run_dir / "fvs_cycles.csv.gz", dtype={"run_hash": str},
                         usecols=["run_hash", "cycle", "removed_merch_cuft_per_ac"])
    off = check_removals(products, cycles[cycles["run_hash"].isin(ran)])
    off.to_csv(out / "removals_mismatch.csv", index=False)
    if len(off):
        raise RemovalsMismatch(f"{off['run_hash'].nunique()} runs' cut lists miss the schedule's "
                               f"removals: {out / 'removals_mismatch.csv'}. No totals written")
    for by in ("owner_group", "survey_unit"):
        w = weights.groupby(["run_hash", by], as_index=False)["acres"].sum()
        harvest_table(products, w, [by]).to_csv(out / f"harvest_by_species_product_{by}.csv",
                                                index=False)
    log.info("%d runs, %d failed -> %s", len(ran), len(failed), out)


if __name__ == "__main__":
    main()
