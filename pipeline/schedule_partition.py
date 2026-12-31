"""
The schedule stage partitioned by FIA survey unit (`statewide-scheduling.md` §0, Amendment A).

Each survey unit is annealed on its own against its county totals and its own owner-group
totals. Every objective term lies inside one unit, so the unit optima add up to the state
optimum, and a unit never reads another unit's state.

    uv run python -m pipeline.run schedule <run_dir> [--target-period P] [--targets <csv>]
        [--unit 1 2] [--restarts R] [--workers N] [--backend B]
    uv run python -m pipeline.run schedule-merge <run_dir> [--targets <csv>]

The targets are the run's own counties' (`pipeline.run_area`): the committed table for their
state unless ``--targets`` names another. A run holding part of a survey unit is refused.

A unit writes ``<run_dir>/schedule/<unitcd>/``: ``plan.csv.gz``, ``deviation_by_cycle.csv``,
``attainable_envelope.csv``, ``seeds.csv`` and ``summary.json``. It is skipped when its
summary records the same config and inputs hashes (resume). Its seeds derive from the base
seed and the unit, so rerunning one unit alone reproduces it and leaves the others alone.
The merge, which ``schedule`` runs itself unless ``--unit`` is given, writes the run's plan,
deviations, target/plan reconciliation and the cells no plan can reach. It refuses a run with a
unit still to schedule, or with units scheduled under different configs or inputs, and
warns when the run's files have changed since.

**What is reported.** When ``leto`` was asked for only part of a unit, everything the merge
writes covers just the counties asked for: the plan, and deviations and unreachable cells per
county. Owner-group targets exist only for the whole unit, so that fit stays in
``schedule/<unitcd>/``, with the whole unit's plan. State rows and the reconciliation are
written only for a run that holds the whole state.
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

from pipeline import run_area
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
    SURVEY_UNIT = "survey_unit"    # one landscape per FIA survey unit (Amendment A)
    NONE = "none"                  # the five-county pilot's one landscape, as published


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


def file_hash(path: Path) -> str:
    """Size and mtime: the library is GBs, and a rewrite always changes one of them."""
    st = path.stat()
    return f"{st.st_size}:{st.st_mtime_ns}"


def inputs_hash(run_dir: Path, targets_path: Path) -> str:
    """What a unit was scheduled from: the run's stands, library, cycles and split, and the targets.

    The run's own files count by size and mtime, so a copied or touched file reads as changed.
    """
    return hashlib.sha256("|".join(
        [file_hash(run_dir / n) for n in ("stands.csv", "library.csv", "fvs_cycles.csv.gz")]
        + [hashlib.sha256(targets_path.read_bytes()).hexdigest(),
           file_hash(run_dir / fs.OVERRIDES) if (run_dir / fs.OVERRIDES).exists() else ""]
    ).encode()).hexdigest()[:16]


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
                  cfg: dict, restarts: int, workers: int, inputs_hash: str,
                  targets_path: Path, backend: annealer.SearchBackend) -> dict:
    out = run_dir / SCHEDULE_DIR / unitcd
    period = tn.Period(cfg["target_period"])
    state = str(targets["state_fips"].iloc[0])
    config_hash = hashlib.sha256(json.dumps(
        {"anneal": cfg["anneal"], "objectives": cfg["objectives"], "period": period.value,
         "cost_form": cfg["cost_form"].value, "min_target_cuft": cfg["min_target_cuft"],
         "dimensions": cfg["dimensions"], "restarts": restarts, "seed": cfg["seed"],
         # The other backends agree to the bit, so changing between them redoes nothing.
         **({"backend": backend.value} if backend is annealer.SearchBackend.RUST_FAST else {})},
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
        cycles = pd.read_csv(run_dir / "fvs_cycles.csv.gz", dtype={"PLT_CN": str})
        cycles = cycles[cycles["run_hash"].isin(set(library["run_hash"]))]
        land, obj, greedy = annealer.build_landscape(unit_stands, library, cycles, cfg, caps,
                                                     county_col="county_fips", backend=backend)
        del library, cycles
        build_seconds = time.perf_counter() - t0
        log.info("schedule: unit %s landscape, %d stands, built in %.0f s", unitcd, land.n,
                 build_seconds)
        obj.reset(greedy)
        greedy_objective = obj.total()
        base = unit_seed(cfg["seed"], state, unitcd)
        seeds = [base + i for i in range(restarts)]
        t = time.perf_counter()
        best, results = annealer.search(land, obj, cfg, greedy, seeds, workers, backend)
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
        "backend": backend.value,
        "options_per_stand": sum(map(len, land.options)) / land.n,
        "best_seed": best["seed"], "objective_best": best["objective"],
        "objective_greedy": greedy_objective, "evenflow_cost": evenflow,
        "build_seconds": build_seconds, "search_seconds": search_seconds,
        "wall_seconds": time.perf_counter() - t0, "peak_pss_bytes": pss.peak,
        "targets": str(targets_path.resolve()),
        "config_hash": config_hash, "inputs_hash": inputs_hash,
    }
    done.write_text(json.dumps(summary, indent=2))
    log.info("schedule: unit %s objective %.4f (greedy %.4f), %.0f s, peak PSS %.1f GB",
             unitcd, best["objective"], greedy_objective, summary["wall_seconds"],
             pss.peak / 1e9)
    return summary


def schedule_survey_units(run_dir: Path, targets_path: Path | None, cfg: dict, restarts: int,
                          workers: int, units: list[str] | None,
                          backend: annealer.SearchBackend = annealer.SearchBackend.AUTO,
                          ) -> list[dict]:
    """Schedule the run's survey units (or ``units``) against its own counties' targets.

    ``targets_path`` replaces the committed table. With no ``units`` the plans are merged too.
    """
    from pipeline.run import read_stands

    backend = backend.resolve()
    stands = read_stands(run_dir)
    held = run_area.run_counties(run_dir, stands)
    targets_path = targets_path or run_area.target_table(held)
    targets = tn.load_targets(targets_path)
    stands["survey_unit"] = assign_units(stands, targets)
    chosen = units or sorted(stands["survey_unit"].unique())
    run_area.check_whole_units(run_dir, held, run_area.survey_units(targets), chosen)
    log.info("schedule: survey unit %s against %s, %s", ", ".join(chosen), targets_path,
             cfg["target_period"])
    stands = with_owner_groups(stands, run_dir)
    inputs = inputs_hash(run_dir, targets_path)
    done = [schedule_unit(run_dir, u, stands, targets, cfg, restarts, workers, inputs,
                          Path(targets_path), backend) for u in chosen]
    if units is None:
        merge(run_dir, targets_path)
    return done


# --------------------------------------------------------------------------------------
# Merge
# --------------------------------------------------------------------------------------

def _one(summaries: dict[str, dict], key: str) -> str | None:
    """The value every scheduled unit recorded under ``key``; mixed units do not merge."""
    values = {u: s.get(key) for u, s in summaries.items()}
    if len(set(values.values())) > 1:
        raise run_area.AreaError(f"the survey units were scheduled with different {key}: {values}\n"
                                 "  rerun schedule without --unit")
    return next(iter(values.values()))


def _check_no_leftovers(summaries: dict[str, dict], stands: pd.DataFrame, folder: Path) -> None:
    """Refuse a unit the run no longer has stands for: rerunning ``schedule`` never redoes it."""
    present = set(stands["county_fips"])
    if extra := {u for u, s in summaries.items() if not present & set(s["counties"])}:
        raise run_area.AreaError(f"survey unit {run_area.listed(extra)} has no stands in this run: "
                                 f"move its folder out of {folder}")


def _check_mergeable(summaries: dict[str, dict], needed: set[str], folder: Path) -> None:
    """Refuse units that do not make up the run: one missing, or scheduled another way."""
    if missing := needed - set(summaries):
        raise run_area.AreaError(
            f"survey unit {run_area.listed(missing)} is not scheduled in {folder}: a partial plan "
            "is not comparable with the run's targets\n  run schedule without --unit; it skips "
            "the units already done")
    for key, what in (("config_hash", "settings"),
                      ("inputs_hash", "stands, library, cycles or targets; a file copied or "
                                      "touched between units also counts")):
        units: dict[str | None, list[str]] = {}
        for unit, summary in sorted(summaries.items()):
            units.setdefault(summary.get(key), []).append(unit)
        if len(units) > 1:
            sides = "\n".join(f"  {value}: unit {', '.join(us)}" for value, us in units.items())
            raise run_area.AreaError(
                f"the survey units were scheduled with different {key} ({what}):\n{sides}\n"
                "  rerun schedule without --unit; it redoes the units that differ from the "
                "settings and inputs it is given")


def _warn_if_inputs_changed(summaries: dict[str, dict], run_dir: Path) -> None:
    """Say when the run's files are not the ones its units were scheduled from.

    A warning, not a refusal: copying a finished run changes its files' mtimes and nothing else.
    """
    recorded = next(iter(summaries.values()))
    targets = Path(recorded.get("targets") or "")
    if targets.is_file() and recorded.get("inputs_hash") != inputs_hash(run_dir, targets):
        log.warning("schedule: the stands, library, cycles or targets changed after the units were "
                    "scheduled; unless the run was only copied, rerun schedule without --unit")


def merge(run_dir: Path, targets_path: Path | None = None) -> dict:
    """The run's plan and reports from its units' plans, for the counties asked for.

    The period, and the table unless ``targets_path`` is given, are those the units recorded.
    Every unit with stands must be scheduled, all under one config and one set of inputs.
    """
    from pipeline.run import read_stands

    folder = run_dir / SCHEDULE_DIR
    unit_dirs = sorted(d for d in folder.iterdir() if d.is_dir()) if folder.exists() else []
    summaries = {d.name: json.loads((d / "summary.json").read_text()) for d in unit_dirs
                 if (d / "summary.json").exists()}
    if not summaries:
        raise run_area.AreaError(f"no survey unit is scheduled in {run_dir}: run schedule first")
    stands = read_stands(run_dir)
    _check_no_leftovers(summaries, stands, folder)
    period = tn.Period(_one(summaries, "target_period"))
    held = run_area.run_counties(run_dir, stands)
    if targets_path is None:
        recorded = _one(summaries, "targets")
        targets_path = Path(recorded) if recorded else run_area.target_table(held)
    targets = tn.load_targets(targets_path)
    t = targets[targets["period"] == period.value]
    unit_of = run_area.survey_units(t)
    _check_mergeable(summaries, set(assign_units(stands, t)), folder)
    _warn_if_inputs_changed(summaries, run_dir)
    units_expected = sorted({unit_of[f] for f in held if f in unit_of} | set(summaries))
    whole_state = set(units_expected) == set(unit_of.values())
    t = t[t["unitcd"].isin(units_expected) | (t["level"] == tn.Level.STATE.value)]
    plan = pd.concat([pd.read_csv(run_dir / SCHEDULE_DIR / u / "plan.csv.gz",
                                  dtype={"stand_id": str, "PLT_CN": str, "county_fips": str,
                                         "survey_unit": str})
                      for u in sorted(summaries)], ignore_index=True)
    if not plan["stand_id"].is_unique:
        raise AssertionError("the merged plan repeats a unit_id")
    report = run_area.reported_counties(run_dir)
    planned = set(plan["county_fips"])
    part = report is not None and bool(planned - report)      # only part of a unit was asked for
    if part:
        plan = plan[plan["county_fips"].isin(report)].reset_index(drop=True)
        if plan.empty:
            raise run_area.AreaError(f"county {run_area.listed(report)} has no stands to report; "
                                     f"the whole unit's plan is in {folder}")
        t = t[t["county_fips"].isin(report)]
        log.info("schedule: reporting %d of the %d counties scheduled; the whole-unit plan and "
                 "its owner-group fit are in %s", len(report), len(planned), folder)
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
    levels = [level_rows("county", ["county_fips"], county_t)]
    if not part:
        levels.append(level_rows("survey_unit_owner_group", ["survey_unit", "owner_group"], unit_t))
    if whole_state and not part:
        levels.append(level_rows("state_owner_group", ["owner_group"], state_t))
    dev = pd.concat(levels, ignore_index=True)
    dev["calendar_year"] = annealer.INV_YEAR + dev["cycle"] * per
    dev["deviation_cuft"] = dev["volume_cuft"] - dev["target_cuft"]
    dev["deviation_pct"] = 100 * dev["deviation_cuft"] / dev["target_cuft"].where(
        dev["target_cuft"] > 0)
    dev.to_csv(run_dir / "deviation_by_cycle.csv", index=False)

    # Reconciliation per owner group and cycle: state TPO, the sum of the unit targets (the
    # cells scored), and the plan. Target gap = data's; plan gap = the search's or library's.
    (run_dir / RECONCILIATION).unlink(missing_ok=True)
    if whole_state and not part:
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
    if part:
        unreachable = unreachable[(unreachable["dimension"] == "county")
                                  & unreachable["key"].isin(report)]
    unreachable.to_csv(run_dir / UNREACHABLE, index=False)

    total_t = county_t.sum() * n
    summary = {
        "partition": Partition.SURVEY_UNIT.value, "target_period": period.value,
        "units_expected": units_expected, "units_scheduled": sorted(summaries),
        "units_without_stands": sorted(set(units_expected) - set(summaries)),
        "counties_run": len(planned), "counties_reported": sorted(planned & report if part else planned),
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
