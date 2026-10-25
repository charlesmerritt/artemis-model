"""Step 9 — how many FVS runs LETO-exact stands need, and how long they take here.

With LETO's stages 4-5 every management unit is its own FVS stand, so no run is shared: the
library is one run per (unit, option). Options are 2026-10-12's `repeat_offsets_25` menu,
enumerated by 2026-10-08's `enumerate_variant`; they depend on owner class, forest branch,
unit class and stand age only, so they are counted once per distinct combination. Owner
class, branch and county are step 1's for the unit; age is LETO's.

Then a sample of managed units is run through FVS with all of its options, from LETO's stand
and tree rows (`work/leto_fvs/FVS_Inventory_*.db`, copied into the keyfiles' table names),
on the same worker count as step 3. A matched sample of step 3's plot-stand keyfiles is rerun
alongside as the per-run baseline. For each sampled unit, LETO's 2022 standing volume is
compared with its representative plot's (step 3's no-management run).

Writes `outputs/leto_run_estimate.json`.

    uv run python experiments/2026-10-19_fl5-leto-stands/09_run_estimate.py [--sample 120] [--workers 10]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

import common as C

RS, RS_LETO = C.raster_set()
FL = C.load("permissive_library", C.PERMISSIVE / "01_fvs_library.py")
import fvs_runner  # noqa: E402  (2026-10-08's, importable once FL has set the path)

LETO_FVS = C.WORK / "leto_fvs"
VARIANT = "repeat_offsets_25"


def leto_tables(leto_fvs: Path) -> tuple[pd.DataFrame, pd.DataFrame]:
    stands, trees = [], []
    for db in sorted(leto_fvs.glob("FVS_Inventory_*.db")):
        con = sqlite3.connect(db)
        stands.append(pd.read_sql("SELECT * FROM FVS_StandInit", con))
        trees.append(pd.read_sql("SELECT * FROM FVS_TreeInit", con))
        con.close()
    return pd.concat(stands, ignore_index=True), pd.concat(trees, ignore_index=True)


def scheduling_frame(leto_stands: pd.DataFrame) -> pd.DataFrame:
    """Every LETO FVS stand with step 1's scheduling attributes and LETO's age."""
    sched = pd.read_csv(C.STANDS_CSV, dtype={"PLT_CN": str, "unit_id": str, "tm_id": str})
    sched["STAND_ID"] = "MU_" + sched["unit_id"].str.removeprefix("MU")
    out = leto_stands[["STAND_ID", "AGE"]].merge(
        sched[["STAND_ID", "unit_id", "county", "owner_class", "forest_branch", "unit_class",
               "acres", "PLT_CN"]], on="STAND_ID", how="left")
    out["scheduled"] = out["unit_id"].notna()
    return out


def option_counts(frame: pd.DataFrame, variant) -> pd.Series:
    """Options per scheduled stand, enumerated once per (owner, branch, class, age)."""
    keys = ["owner_class", "forest_branch", "unit_class", "AGE"]
    combos = frame[frame["scheduled"]].drop_duplicates(keys)[keys].reset_index(drop=True)
    combos["unit_id"] = "C" + combos.index.astype(str)
    combos["PLT_CN"] = combos["unit_id"]
    combos["stand_age"] = combos["AGE"].astype(float)
    lib = FL.enumerate_variant(variant, combos, {}, {}, {})
    combos["options"] = combos["unit_id"].map(lib.groupby("unit_id").size())
    return frame.merge(combos[keys + ["options"]], on=keys, how="left")["options"]


def run_batch(tasks: list[tuple], workers: int) -> tuple[float, list]:
    t = time.perf_counter()
    with ProcessPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(fvs_runner.run_one, tasks, chunksize=4))
    return time.perf_counter() - t, results


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=int, default=120)
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--leto-fvs", type=Path, default=LETO_FVS)
    args = ap.parse_args()
    variant = next(v for v in FL.menus.VARIANTS if v.name == VARIANT)
    leto_stands, leto_trees = leto_tables(args.leto_fvs)
    frame = scheduling_frame(leto_stands)
    frame["options"] = option_counts(frame, variant)
    sched = frame[frame["scheduled"]]
    managed = sched[sched["unit_class"] == "managed"]

    # The timing sample: managed units, all of their options, from LETO's own rows.
    sample = managed.sample(n=min(args.sample, len(managed)), random_state=0)
    sample = sample.assign(PLT_CN=sample["STAND_ID"], stand_age=sample["AGE"].astype(float))
    keyfiles: dict[str, str] = {}
    lib = FL.enumerate_variant(variant, sample, {}, keyfiles, {})
    work = Path(tempfile.mkdtemp(prefix="leto_timing_", dir=C.WORK))
    db = work / "FVS_Data.db"
    con = sqlite3.connect(db)
    ids = set(sample["STAND_ID"])
    leto_stands[leto_stands["STAND_ID"].isin(ids)].to_sql("FVS_StandInit_Plot", con, index=False)
    leto_trees[leto_trees["STAND_ID"].isin(ids)].to_sql("FVS_TreeInit_Plot", con, index=False)
    con.close()
    (work / "keys").mkdir()
    tasks = []
    for h, text in keyfiles.items():
        path = work / "keys" / f"{h}.key"
        path.write_text(text)
        tasks.append((h, str(path), str(db), str(FL.FVS_BIN)))
    leto_wall, leto_res = run_batch(tasks, args.workers)

    # Baseline: as many of step 3's plot-stand runs, same machine, same workers.
    base_keys = sorted((C.WORK / "keyfiles").glob("*.key"))
    rng = np.random.default_rng(0)
    base_keys = [base_keys[i] for i in rng.choice(len(base_keys), size=min(len(tasks), len(base_keys)), replace=False)]
    base_wall, base_res = run_batch([(k.stem, str(k), str(C.FVS_DATA_DB), str(FL.FVS_BIN)) for k in base_keys],
                                    args.workers)

    # 2022 standing volume: LETO's composite list vs the representative plot's run.
    grow = {r[0]: r[2] for r in leto_res if not r[1]}
    no_mgmt = lib[lib["base_prescription"] == "no_management"].set_index("unit_id")["run_hash"]
    cycles = pd.read_csv(C.WORK / "fvs_cycles.csv.gz", usecols=["PLT_CN", "run_hash", "cycle", "MCuFt"],
                         dtype={"PLT_CN": str})
    lib_rep = pd.read_csv(C.WORK / C.SET_NAME / "library_repeat_offsets_25.csv", dtype={"PLT_CN": str, "unit_id": str})
    rep_hash = lib_rep[lib_rep["prescription"] == "no_management"].set_index("unit_id")["run_hash"]
    start = cycles[cycles["cycle"] == 0].set_index("run_hash")["MCuFt"]
    rows = []
    for s in sample.itertuples():
        rows_out = grow.get(no_mgmt.get(s.unit_id))
        if not rows_out:
            continue
        leto_vol = next((r["MCuFt"] for r in rows_out if r["Year"] == 2022), np.nan)
        rows.append({"STAND_ID": s.STAND_ID, "acres": s.acres, "leto_2022_mcuft_ac": leto_vol,
                     "rep_plot_2022_mcuft_ac": start.get(rep_hash.get(s.unit_id), np.nan)})
    vol = pd.DataFrame(rows).dropna()
    w = vol["acres"]

    leto_per_run = leto_wall * args.workers / len(tasks)
    base_per_run = base_wall * args.workers / len(base_keys)
    total_runs = int(frame["options"].fillna(1).sum())
    sched_runs = int(sched["options"].sum())
    managed_small = managed[managed["acres"] < 5]
    report = {
        "fvs_stands": int(len(frame)),
        "scheduled_stands": int(len(sched)),
        "runs_if_every_unit_is_its_own_fvs_stand": {
            "scheduled_stands": sched_runs,
            "all_units_incl_unknown_owner_as_grow_only": total_runs,
            "managed_units_under_5_ac": int(managed_small["options"].sum()),
            "managed_units_5_ac_and_over": int(managed[managed["acres"] >= 5]["options"].sum()),
            "riparian_units": int(sched[sched["unit_class"] == "riparian"]["options"].sum()),
        },
        "runs_shared_per_plot_steps_3": int(pd.read_csv(C.OUTPUTS / "library_size.csv")
                                            .set_index("raster_set").loc[C.SET_NAME, "distinct_runs"]),
        "timing": {
            "workers": args.workers,
            "leto_sample_units": int(len(sample)), "leto_runs": len(tasks),
            "leto_failures": sum(1 for r in leto_res if r[1]),
            "leto_seconds_per_run_per_worker": round(leto_per_run, 3),
            "plot_stand_runs": len(base_keys), "plot_stand_failures": sum(1 for r in base_res if r[1]),
            "plot_stand_seconds_per_run_per_worker": round(base_per_run, 3),
            "leto_tree_records_per_stand_median": float(
                leto_trees[leto_trees["STAND_ID"].isin(ids)].groupby("STAND_ID").size().median()),
        },
        "projected_hours_on_this_machine": {
            "scheduled_stands": round(sched_runs * leto_per_run / args.workers / 3600, 1),
            "managed_5_ac_and_over_plus_riparian": round(
                (int(managed[managed["acres"] >= 5]["options"].sum())
                 + int(sched[sched["unit_class"] == "riparian"]["options"].sum()))
                * leto_per_run / args.workers / 3600, 1),
        },
        "standing_volume_2022_leto_vs_representative_plot": {
            "units_compared": int(len(vol)),
            "acre_weighted_mean_leto": round(float((vol["leto_2022_mcuft_ac"] * w).sum() / w.sum()), 1),
            "acre_weighted_mean_rep_plot": round(float((vol["rep_plot_2022_mcuft_ac"] * w).sum() / w.sum()), 1),
            "median_abs_pct_difference": round(float(
                ((vol["leto_2022_mcuft_ac"] - vol["rep_plot_2022_mcuft_ac"]).abs()
                 / vol["rep_plot_2022_mcuft_ac"].replace(0, np.nan)).median() * 100), 1),
        },
    }
    (args.leto_fvs / "leto_run_estimate.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
