"""
The schedule stage partitioned by FIA survey unit (`statewide-scheduling.md` §0, Amendment A).

Each survey unit is annealed on its own against its county totals and its own owner-group
totals. Every objective term lies inside one unit, so the unit optima add up to the state
optimum, and a unit never reads another unit's state.

    uv run python -m pipeline.run schedule <run_dir> --partition survey_unit \\
        --targets config/tpo_targets_fl.csv [--unit 1 2] [--restarts R] [--workers N]
    uv run python -m pipeline.run schedule-merge <run_dir> --targets config/tpo_targets_fl.csv

A unit writes ``<run_dir>/schedule/<unitcd>/``: ``plan.csv.gz``, ``deviation_by_cycle.csv``,
``attainable_envelope.csv``, ``seeds.csv`` and ``summary.json``. It is skipped when its
summary records the same config and inputs hashes (resume). Its seeds derive from the base
seed and the unit, so rerunning one unit alone reproduces it and leaves the others alone.
``schedule-merge`` writes the state plan, deviations at three levels, the target/plan
reconciliation and the cells no plan can reach.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import time
from enum import Enum
from pathlib import Path

import pandas as pd

from pipeline.s3_management import annealer
from pipeline.s3_management import federal_split as fs
from pipeline.s3_management import tpo_nrum as tn

log = logging.getLogger("artemis")

SCHEDULE_DIR = "schedule"
ENVELOPE = "attainable_envelope.csv"
RECONCILIATION = "reconciliation.csv"
UNREACHABLE = "unreachable_cells.csv"
GZIP = {"method": "gzip", "mtime": 0}     # no timestamp: a rerun is byte-identical
LIBRARY_COLUMNS = ["unit_id", "PLT_CN", "prescription", "run_hash"]


class Partition(Enum):
    NONE = "none"                  # one landscape: today's FL5 schedule
    SURVEY_UNIT = "survey_unit"    # one landscape per FIA survey unit (Amendment A)


def unit_seed(base_seed: int, state_fips: str, unitcd: str) -> int:
    """A unit's base seed: fixed by the run's seed and the unit alone."""
    digest = hashlib.sha256(f"{base_seed}:{state_fips}:{unitcd}".encode()).hexdigest()
    return int(digest[:8], 16) % (2 ** 31)


def assign_units(stands: pd.DataFrame, targets: pd.DataFrame) -> pd.Series:
    """Each stand's survey unit, from the target table's county rows.

    A county with units but no target row stops the run, naming the county (§5.2).
    """
    county = targets[targets["level"] == tn.Level.COUNTY.value]
    unit_of = dict(zip(county["county_fips"], county["unitcd"]))
    missing = sorted(set(stands["county_fips"]) - set(unit_of))
    if missing:
        raise ValueError(f"counties {missing} have stands but no TPO target row")
    return stands["county_fips"].map(unit_of)


def with_owner_groups(stands: pd.DataFrame, run_dir: Path) -> pd.DataFrame:
    """``stands`` with ``tpo_owner_group``, routing federal units by `federal_split`."""
    path = run_dir / fs.OVERRIDES
    routed = (pd.read_csv(path, dtype={"unit_id": str}) if path.exists()
              else pd.DataFrame({"unit_id": [], "tpo_owner_group": []}))
    return fs.apply_overrides(stands, routed)


def read_library(path: Path, unit_ids: set[str]) -> pd.DataFrame:
    """The library rows of ``unit_ids`` only, IDs as strings (the full table is GBs)."""
    chunks = pd.read_csv(path, usecols=LIBRARY_COLUMNS, dtype=str, chunksize=2_000_000)
    return pd.concat([c[c["unit_id"].isin(unit_ids)] for c in chunks], ignore_index=True)


def excluded_prescriptions(run_dir: Path) -> dict[str, list[str]]:
    """A scenario folder's practice limit; empty for a base run (``pipeline.scenarios``)."""
    from pipeline import scenarios
    return scenarios.excluded_prescriptions(run_dir)


def apply_practice_limit(library: pd.DataFrame, stands: pd.DataFrame,
                         exclude: dict[str, list[str]]) -> pd.DataFrame:
    """Library rows less the prescriptions a practice limit closes to each owner class.

    Every stand keeps at least one option (``no_management`` cannot be excluded), and a
    stand left with none stops the run rather than dropping out of the plan.

    >>> lib = pd.DataFrame({"unit_id": ["a", "a", "b", "b"],
    ...                     "prescription": ["no_management", "cc", "no_management", "cc"]})
    >>> st = pd.DataFrame({"unit_id": ["a", "b"], "owner_class": ["family", "corporate"]})
    >>> apply_practice_limit(lib, st, {"family": ["cc"]})["prescription"].tolist()
    ['no_management', 'no_management', 'cc']
    >>> apply_practice_limit(lib, st, {}) is lib
    True
    """
    if not exclude:
        return library
    owner = library["unit_id"].map(dict(zip(stands["unit_id"], stands["owner_class"])))
    closed = pd.Series(False, index=library.index)
    for owner_class, prescriptions in exclude.items():
        closed |= (owner == owner_class) & library["prescription"].isin(prescriptions)
    kept = library[~closed]
    lost = set(library["unit_id"]) - set(kept["unit_id"])
    if lost:
        raise ValueError(f"the practice limit leaves {len(lost)} stands with no prescription, "
                         f"e.g. {sorted(lost)[:3]}")
    return kept.reset_index(drop=True)


def file_hash(path: Path) -> str:
    """Size and mtime: the library is GBs, and a rewrite always changes one of them."""
    st = path.stat()
    return f"{st.st_size}:{st.st_mtime_ns}"


class PssSampler:
    """Peak proportional set size over this process tree, sampled from outside it.

    The sampler is its own process, not a thread: the search forks its restarts, and a
    forking parent should hold no other threads.
    """

    SCRIPT = """
import sys, time
from pathlib import Path
root, out, every = int(sys.argv[1]), Path(sys.argv[2]), float(sys.argv[3])
def pss(pid):
    try:
        for line in Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines():
            if line.startswith("Pss:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return 0
def tree(pid):
    todo, seen = [pid], []
    while todo:
        p = todo.pop(); seen.append(p)
        try:
            for t in Path(f"/proc/{p}/task").iterdir():
                todo.extend(int(k) for k in (t / "children").read_text().split())
        except OSError:
            pass
    return seen
peak = 0
while Path(f"/proc/{root}").exists() and not out.with_suffix(".stop").exists():
    peak = max(peak, sum(pss(p) for p in tree(root)))
    out.write_text(str(peak))
    time.sleep(every)
"""

    def __init__(self, scratch: Path, every: float = 2.0):
        self.out, self.every, self.peak = scratch / "pss_peak", every, 0

    def __enter__(self):
        self.out.parent.mkdir(parents=True, exist_ok=True)
        self.out.with_suffix(".stop").unlink(missing_ok=True)
        self.proc = subprocess.Popen([sys.executable, "-c", self.SCRIPT, str(os.getpid()),
                                      str(self.out), str(self.every)])
        return self

    def __exit__(self, *exc):
        self.out.with_suffix(".stop").touch()
        self.proc.wait(timeout=30)
        self.peak = int(self.out.read_text()) if self.out.exists() else 0
        self.out.unlink(missing_ok=True)
        self.out.with_suffix(".stop").unlink(missing_ok=True)


def schedule_unit(run_dir: Path, unitcd: str, stands: pd.DataFrame, targets: pd.DataFrame,
                  cfg: dict, restarts: int, workers: int, inputs_hash: str) -> dict:
    out = run_dir / SCHEDULE_DIR / unitcd
    period = tn.Period(cfg["target_period"])
    state = str(targets["state_fips"].iloc[0])
    config_hash = hashlib.sha256(json.dumps(
        {"anneal": cfg["anneal"], "objectives": cfg["objectives"], "period": period.value,
         "cost_form": cfg["cost_form"].value, "min_target_cuft": cfg["min_target_cuft"],
         "dimensions": cfg["dimensions"], "restarts": restarts, "seed": cfg["seed"]},
        sort_keys=True, default=str).encode()).hexdigest()[:16]
    done = out / "summary.json"
    if done.exists():
        prior = json.loads(done.read_text())
        if prior.get("config_hash") == config_hash and prior.get("inputs_hash") == inputs_hash:
            log.info("schedule: unit %s already done under this config; skipped", unitcd)
            return prior

    t0 = time.perf_counter()
    caps = tn.unit_caps(targets, unitcd, period, annealer.CYCLE_YEARS)
    unit_stands = stands[stands["survey_unit"] == unitcd].reset_index(drop=True)
    with PssSampler(out) as pss:
        library = read_library(run_dir / "library.csv", set(unit_stands["unit_id"]))
        library = apply_practice_limit(library, unit_stands, excluded_prescriptions(run_dir))
        cycles = pd.read_csv(run_dir / "fvs_cycles.csv.gz", dtype={"PLT_CN": str})
        cycles = cycles[cycles["run_hash"].isin(set(library["run_hash"]))]
        land, obj, greedy = annealer.build_landscape(unit_stands, library, cycles, cfg, caps,
                                                     county_col="county_fips")
        del library, cycles
        build_seconds = time.perf_counter() - t0
        log.info("schedule: unit %s landscape, %d stands, built in %.0f s", unitcd, land.n,
                 build_seconds)
        obj.reset(greedy)
        greedy_objective = obj.total()
        base = unit_seed(cfg["seed"], state, unitcd)
        seeds = [base + i for i in range(restarts)]
        t = time.perf_counter()
        best, results = annealer.search(land, obj, cfg, greedy, seeds, workers)
        search_seconds = time.perf_counter() - t
    viol = obj.violation_vector(best["choice"])     # resets obj to the best plan
    evenflow = obj._dim_cost()                       # the weighted-free harvest term
    envelope = obj.attainable_envelope()

    out.mkdir(parents=True, exist_ok=True)
    plan = annealer.plan_frame(land, best["choice"], unit_stands)
    fips_of = dict(zip(unit_stands["unit_id"], unit_stands["county_fips"]))
    plan.insert(plan.columns.get_loc("county") + 1, "county_fips", plan["stand_id"].map(fips_of))
    plan.insert(plan.columns.get_loc("county_fips") + 1, "survey_unit", unitcd)
    plan.to_csv(out / "plan.csv.gz", index=False, compression=GZIP)
    viol.assign(survey_unit=unitcd).to_csv(out / "deviation_by_cycle.csv", index=False)
    envelope.assign(survey_unit=unitcd).to_csv(out / ENVELOPE, index=False)
    pd.DataFrame([{k: r[k] for k in ("seed", "objective", "levels", "seconds")}
                  for r in results]).to_csv(out / "seeds.csv", index=False)
    summary = {
        "survey_unit": unitcd, "stands": land.n, "acres": sum(land.acres),
        "counties": land.counties, "owner_groups": land.owners, "restarts": restarts,
        "cooling_factor": cfg["anneal"]["cooling_factor"], "cost_form": cfg["cost_form"].value,
        "min_target_cuft": cfg["min_target_cuft"], "target_period": period.value,
        "options_per_stand": sum(map(len, land.options)) / land.n,
        "best_seed": best["seed"], "objective_best": best["objective"],
        "objective_greedy": greedy_objective, "evenflow_cost": evenflow,
        "build_seconds": build_seconds, "search_seconds": search_seconds,
        "wall_seconds": time.perf_counter() - t0, "peak_pss_bytes": pss.peak,
        "config_hash": config_hash, "inputs_hash": inputs_hash,
    }
    done.write_text(json.dumps(summary, indent=2))
    log.info("schedule: unit %s objective %.4f (greedy %.4f), %.0f s, peak PSS %.1f GB",
             unitcd, best["objective"], greedy_objective, summary["wall_seconds"],
             pss.peak / 1e9)
    return summary


def schedule_survey_units(run_dir: Path, targets_path: Path, cfg: dict, restarts: int,
                          workers: int, units: list[str] | None) -> list[dict]:
    from pipeline.run import read_stands

    targets = tn.load_targets(targets_path)
    stands = with_owner_groups(read_stands(run_dir), run_dir)
    stands["survey_unit"] = assign_units(stands, targets)
    inputs_hash = hashlib.sha256("|".join(
        [file_hash(run_dir / n) for n in ("stands.csv", "library.csv", "fvs_cycles.csv.gz")]
        + [hashlib.sha256(targets_path.read_bytes()).hexdigest(),
           file_hash(run_dir / fs.OVERRIDES) if (run_dir / fs.OVERRIDES).exists() else ""]
        # Only a practice-limited scenario adds a term, so every other run's hash, and the
        # resume of its finished units, is unchanged.
        + ([json.dumps(excluded_prescriptions(run_dir), sort_keys=True)]
           if excluded_prescriptions(run_dir) else [])
    ).encode()).hexdigest()[:16]
    chosen = units or sorted(stands["survey_unit"].unique())
    return [schedule_unit(run_dir, u, stands, targets, cfg, restarts, workers, inputs_hash)
            for u in chosen]


# --------------------------------------------------------------------------------------
# Merge
# --------------------------------------------------------------------------------------

def merge(run_dir: Path, targets_path: Path, period: tn.Period) -> dict:
    targets = tn.load_targets(targets_path)
    t = targets[targets["period"] == period.value]
    unit_dirs = sorted(d for d in (run_dir / SCHEDULE_DIR).iterdir() if d.is_dir())
    units_expected = sorted(set(t.loc[t["level"] == tn.Level.COUNTY.value, "unitcd"]))
    summaries = {d.name: json.loads((d / "summary.json").read_text()) for d in unit_dirs
                 if (d / "summary.json").exists()}
    plan = pd.concat([pd.read_csv(run_dir / SCHEDULE_DIR / u / "plan.csv.gz",
                                  dtype={"stand_id": str, "PLT_CN": str, "county_fips": str,
                                         "survey_unit": str})
                      for u in sorted(summaries)], ignore_index=True)
    if not plan["stand_id"].is_unique:
        raise AssertionError("the merged plan repeats a unit_id")
    plan.to_csv(run_dir / "plan.csv.gz", index=False, compression=GZIP)

    cyc_cols = [c for c in plan.columns if c.startswith("cuft_cycle_")]
    n = len(cyc_cols)
    long = plan.melt(id_vars=["county_fips", "survey_unit", "owner_group"],
                     value_vars=cyc_cols, var_name="cycle", value_name="volume_cuft")
    long["cycle"] = long["cycle"].str.removeprefix("cuft_cycle_").astype(int)
    per = annealer.CYCLE_YEARS

    def level_rows(level, keys, tgt):
        v = long.groupby(keys + ["cycle"])["volume_cuft"].sum()
        full = pd.MultiIndex.from_tuples(
            [(*k, c) if isinstance(k, tuple) else (k, c)
             for k in tgt.index for c in range(1, n + 1)], names=keys + ["cycle"])
        v = v.reindex(full, fill_value=0.0).reset_index()
        v["target_cuft"] = [tgt.loc[tuple(r[k] for k in keys) if len(keys) > 1 else r[keys[0]]]
                            for _, r in v.iterrows()]
        v["level"] = level
        return v

    county_t = t[t["level"] == tn.Level.COUNTY.value].set_index("county_fips")[
        "cuft_per_year"] * per
    unit_t = t[t["level"] == tn.Level.SURVEY_UNIT.value].set_index(
        ["unitcd", "owner_group"])["cuft_per_year"] * per
    unit_t.index = unit_t.index.set_names(["survey_unit", "owner_group"])
    state_t = t[t["level"] == tn.Level.STATE.value].set_index("owner_group")["cuft_per_year"] * per
    dev = pd.concat([
        level_rows("county", ["county_fips"], county_t),
        level_rows("survey_unit_owner_group", ["survey_unit", "owner_group"], unit_t),
        level_rows("state_owner_group", ["owner_group"], state_t),
    ], ignore_index=True)
    dev["calendar_year"] = annealer.INV_YEAR + dev["cycle"] * per
    dev["deviation_cuft"] = dev["volume_cuft"] - dev["target_cuft"]
    dev["deviation_pct"] = 100 * dev["deviation_cuft"] / dev["target_cuft"].where(
        dev["target_cuft"] > 0)
    dev.to_csv(run_dir / "deviation_by_cycle.csv", index=False)

    # Reconciliation per owner group and cycle: state TPO, the sum of the unit targets (the
    # cells scored), and the plan. Target gap = data's; plan gap = the search's or library's.
    st = dev[dev["level"] == "state_owner_group"].set_index(["owner_group", "cycle"])
    unit_sum = unit_t.groupby(level="owner_group").sum()
    rec = st[["calendar_year", "target_cuft", "volume_cuft"]].rename(
        columns={"target_cuft": "state_tpo_cuft", "volume_cuft": "plan_cuft"}).reset_index()
    rec["unit_targets_cuft"] = rec["owner_group"].map(unit_sum)
    rec["target_gap_cuft"] = rec["state_tpo_cuft"] - rec["unit_targets_cuft"]
    rec["plan_gap_cuft"] = rec["unit_targets_cuft"] - rec["plan_cuft"]
    rec.to_csv(run_dir / RECONCILIATION, index=False)

    env = pd.concat([pd.read_csv(run_dir / SCHEDULE_DIR / u / ENVELOPE, dtype={"key": str})
                     for u in sorted(summaries)], ignore_index=True)
    unreachable = env[~env["target_within_envelope"].astype(bool)]
    unreachable.to_csv(run_dir / UNREACHABLE, index=False)

    total_t = county_t.sum() * n
    summary = {
        "partition": Partition.SURVEY_UNIT.value, "target_period": period.value,
        "units_expected": units_expected, "units_scheduled": sorted(summaries),
        "units_missing": sorted(set(units_expected) - set(summaries)),
        "stands": int(len(plan)), "acres": float(plan["acres"].sum()),
        "harvest_cuft_50yr": float(plan[cyc_cols].sum().sum()),
        "target_cuft_50yr": float(total_t),
        "unreachable_cells": int(len(unreachable)),
        "unreachable_keys": sorted(set(map(tuple, unreachable[["survey_unit", "dimension",
                                                                 "key"]].astype(str).values))),
        "wall_seconds_total": sum(s["wall_seconds"] for s in summaries.values()),
        "peak_pss_bytes_max": max(s["peak_pss_bytes"] for s in summaries.values()),
        "per_unit": summaries,
    }
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    return summary
