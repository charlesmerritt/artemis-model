"""
Harvest-level scenarios: one trajectory library, rescheduled against scaled TPO targets.

Daigneault, Simons-Legaard & Weiskittel (2024, Forest Policy and Economics 161:103178) run
one landscape against harvest targets from very low to very high and read carbon, harvest
and habitat as tradeoffs against the reference. ARTEMIS's precomputed library makes that
axis cheap: a level scales every TPO target row, and only ``schedule``, ``schedule-merge``
and ``outputs`` rerun. The levels live in ``config/scenarios.yaml`` (``axes.harvest_level``).

    uv run python -m pipeline.scenarios                                  # print the levels
    uv run python -m pipeline.scenarios prepare <run_dir> --level very_high \\
        --targets config/tpo_targets_fl.csv
    uv run python -m pipeline.run schedule <run_dir>/scenarios/very_high \\
        --partition survey_unit --targets <run_dir>/scenarios/very_high/targets.csv
    uv run python -m pipeline.run schedule-merge <run_dir>/scenarios/very_high \\
        --targets <run_dir>/scenarios/very_high/targets.csv
    uv run python -m pipeline.scenarios compare <run_dir> <run_dir>/scenarios/* \\
        --out <run_dir>/scenario_tradeoffs

``prepare`` makes ``<run_dir>/scenarios/<level>/``: links to the base run's inputs (stands,
library, FVS cycles and keyfiles, the units layer, the leto folder, the federal overrides),
the scaled ``targets.csv`` and ``scenario.json``. A scenario folder is an ordinary run
folder, so every stage runs on it unchanged, and its schedule never overwrites the base's.

``compare`` reads each folder's ``plan.csv.gz`` and writes ``tradeoffs.csv`` (one row per
scenario: 50-year removals, ending standing volume, acres by prescription family, each also
as a percent change from the reference) and ``removals_by_cycle.csv`` (removals against the
scenario's own target, by owner group and cycle).
"""

from __future__ import annotations

import argparse
import json
import logging
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
import yaml

from pipeline.leto_stage import COUNTY_DIR, UNITS_GPKG
from pipeline.s3_management import federal_split as fs
from pipeline.s3_management.regime_assignment import (PrescriptionFamily, load_regimes_config,
                                                      prescription_families)

log = logging.getLogger("artemis")

CONFIG = Path(__file__).resolve().parents[1] / "config" / "scenarios.yaml"
SCENARIO_DIR = "scenarios"
TARGETS = "targets.csv"
RECORD = "scenario.json"
PLAN = "plan.csv.gz"
TARGET_ID_DTYPES = {"state_fips": str, "unitcd": str, "county_fips": str}
# What a scenario folder borrows from its base run: every stage input, no stage output.
SHARED_INPUTS = ("stands.csv", "library.csv", "fvs_cycles.csv.gz", "fvs_failures.csv",
                 "FVS_Data.db", "keyfiles", "leto.json", UNITS_GPKG, COUNTY_DIR, fs.OVERRIDES)


@dataclass(frozen=True)
class HarvestLevel:
    name: str
    multiplier: float
    label: str


class UnknownLevel(KeyError):
    """A harvest level that ``config/scenarios.yaml`` does not declare."""


def harvest_levels(config: dict | None = None) -> dict[str, HarvestLevel]:
    """The declared harvest levels, by name; every multiplier must be positive.

    >>> harvest_levels({"axes": {"harvest_level": {"levels": {"x": {"multiplier": 1.1, "label": "X"}}}}})
    {'x': HarvestLevel(name='x', multiplier=1.1, label='X')}
    >>> harvest_levels({"axes": {"harvest_level": {"levels": {"x": {"multiplier": 0}}}}})
    Traceback (most recent call last):
    ...
    ValueError: harvest level 'x' needs a positive multiplier, not 0
    """
    if config is None:
        config = yaml.safe_load(CONFIG.read_text())
    out = {}
    for name, spec in config["axes"]["harvest_level"]["levels"].items():
        m = spec.get("multiplier")
        if not isinstance(m, (int, float)) or isinstance(m, bool) or m <= 0:
            raise ValueError(f"harvest level {name!r} needs a positive multiplier, not {m!r}")
        out[name] = HarvestLevel(name, float(m), spec.get("label", name))
    return out


def level(name: str, config: dict | None = None) -> HarvestLevel:
    levels = harvest_levels(config)
    if name not in levels:
        raise UnknownLevel(f"no harvest level {name!r} in {CONFIG.name}; declared: {sorted(levels)}")
    return levels[name]


def reference_level(config: dict | None = None) -> str:
    if config is None:
        config = yaml.safe_load(CONFIG.read_text())
    return config["axes"]["harvest_level"]["reference_level"]


def scale_targets(targets: pd.DataFrame, lvl: HarvestLevel) -> pd.DataFrame:
    """Every target row's ``cuft_per_year`` times the level's multiplier, provenance kept.

    All levels (county, survey unit, state) scale together, so the reconciliation's target
    gap scales too and stays a property of the data, not of the scenario.

    >>> t = pd.DataFrame({"level": ["county", "state"], "county_fips": ["12001", ""],
    ...                   "cuft_per_year": [100.0, 400.0], "derivation": ["source", "source"]})
    >>> scale_targets(t, HarvestLevel("high", 1.25, "High"))[["cuft_per_year", "derivation"]]
       cuft_per_year              derivation
    0          125.0  source; harvest_level high x1.25
    1          500.0  source; harvest_level high x1.25
    """
    if "cuft_per_year" not in targets.columns:
        raise ValueError("a target table needs a cuft_per_year column")
    out = targets.copy()
    out["cuft_per_year"] = out["cuft_per_year"].astype(float) * lvl.multiplier
    tag = f"harvest_level {lvl.name} x{lvl.multiplier:g}"
    out["derivation"] = (out["derivation"].astype(str) + "; " + tag
                         if "derivation" in out.columns else tag)
    return out


def prepare(run_dir: Path, lvl: HarvestLevel, targets_path: Path) -> Path:
    """Make ``<run_dir>/scenarios/<level>/``: linked inputs, scaled targets, a record.

    Fails closed when the base run lacks its stands or library, since a scenario of a run
    that cannot be scheduled is not a scenario. Re-preparing the same level replaces the
    links and targets and leaves any schedule or outputs already in the folder alone (their
    resume hashes include the targets, so a changed multiplier reruns them).
    """
    run_dir = Path(run_dir).resolve()
    for required in ("stands.csv", "library.csv"):
        if not (run_dir / required).exists():
            raise FileNotFoundError(f"{run_dir} has no {required}: run leto and library first")
    out = run_dir / SCENARIO_DIR / lvl.name
    out.mkdir(parents=True, exist_ok=True)
    linked = []
    for name in SHARED_INPUTS:
        src, dst = run_dir / name, out / name
        if not src.exists():
            continue
        if dst.is_symlink() or dst.exists():
            if not dst.is_symlink():
                raise FileExistsError(f"{dst} is a real file, not a link to the base run")
            dst.unlink()
        dst.symlink_to(src)
        linked.append(name)
    targets = pd.read_csv(targets_path, dtype=TARGET_ID_DTYPES)
    scale_targets(targets, lvl).to_csv(out / TARGETS, index=False)
    (out / RECORD).write_text(json.dumps({
        "harvest_level": lvl.name, "multiplier": lvl.multiplier, "label": lvl.label,
        "base_run": str(run_dir), "base_targets": str(Path(targets_path).resolve()),
        "linked_inputs": linked}, indent=2) + "\n")
    log.info("scenario %s (x%g): %s, %d inputs linked", lvl.name, lvl.multiplier, out, len(linked))
    return out


def _scenario_name(run_dir: Path, ref_name: str) -> tuple[str, float]:
    record = run_dir / RECORD
    if record.exists():
        r = json.loads(record.read_text())
        return r["harvest_level"], float(r["multiplier"])
    return ref_name, 1.0           # the base run itself is the reference


def _families(plan: pd.DataFrame, families: dict[str, PrescriptionFamily]) -> pd.Series:
    unknown = sorted(set(plan["base_prescription"]) - set(families))
    if unknown:
        raise KeyError(f"prescriptions with no declared family: {unknown}")
    fam = plan["base_prescription"].map(families).astype(str)
    grow_only = plan["unit_class"].isin(["riparian", "non_timberland"])
    return fam.where(~grow_only, PrescriptionFamily.NO_MANAGEMENT.value)


def summarize(run_dir: Path, ref_name: str, families: dict[str, PrescriptionFamily]) -> dict:
    """One scenario's headline numbers from its merged ``plan.csv.gz``."""
    plan = pd.read_csv(Path(run_dir) / PLAN, dtype={"stand_id": str, "PLT_CN": str})
    name, mult = _scenario_name(Path(run_dir), ref_name)
    fam = _families(plan, families)
    row = {"scenario": name, "multiplier": mult, "run_dir": str(run_dir),
           "units": len(plan), "acres": float(plan["acres"].sum()),
           "removed_cuft_50yr": float(plan["total_removed_cuft"].sum()),
           "ending_standing_cuft": float(plan["ending_standing_cuft"].sum())}
    for f in PrescriptionFamily:
        row[f"acres_{f.value}"] = float(plan.loc[fam == f.value, "acres"].sum())
    return row


def tradeoff_table(rows: list[dict], ref_name: str) -> pd.DataFrame:
    """Scenario rows, each metric also as a percent change from the reference row.

    >>> rows = [{"scenario": "reference", "multiplier": 1.0, "removed_cuft_50yr": 100.0},
    ...         {"scenario": "high", "multiplier": 1.25, "removed_cuft_50yr": 120.0}]
    >>> tradeoff_table(rows, "reference")[["scenario", "removed_cuft_50yr_pct_vs_ref"]]
        scenario  removed_cuft_50yr_pct_vs_ref
    0  reference                           0.0
    1       high                          20.0
    """
    table = pd.DataFrame(rows).sort_values("multiplier", kind="stable").reset_index(drop=True)
    refs = table[table["scenario"] == ref_name]
    if len(refs) != 1:
        raise ValueError(f"exactly one {ref_name!r} run is needed to compare against, "
                         f"found {len(refs)}")
    ref = refs.iloc[0]
    metrics = [c for c in table.columns
               if c not in ("scenario", "multiplier", "run_dir", "units")
               and pd.api.types.is_numeric_dtype(table[c])]
    for c in metrics:
        table[f"{c}_pct_vs_ref"] = (100.0 * (table[c] - ref[c]) / ref[c]) if ref[c] else float("nan")
    return table


def removals_by_cycle(run_dir: Path, ref_name: str, cycle_years: int = 5) -> pd.DataFrame:
    """Planned removals by owner group and cycle, beside the scenario's state target."""
    plan = pd.read_csv(Path(run_dir) / PLAN, dtype={"stand_id": str, "PLT_CN": str})
    name, _ = _scenario_name(Path(run_dir), ref_name)
    cols = sorted((c for c in plan.columns if c.startswith("cuft_cycle_")),
                  key=lambda c: int(c.rsplit("_", 1)[1]))
    long = plan.melt(id_vars=["owner_group"], value_vars=cols, var_name="cycle",
                     value_name="removed_cuft")
    long["cycle"] = long["cycle"].str.rsplit("_", n=1).str[1].astype(int)
    out = long.groupby(["owner_group", "cycle"], as_index=False)["removed_cuft"].sum()
    out.insert(0, "scenario", name)
    targets = Path(run_dir) / TARGETS
    if targets.exists():
        t = pd.read_csv(targets, dtype=TARGET_ID_DTYPES)
        state = t[t["level"] == "state"].groupby("owner_group")["cuft_per_year"].sum()
        out["state_target_cuft"] = out["owner_group"].map(state * cycle_years)
    return out


def compare(run_dirs: list[Path], out_dir: Path) -> pd.DataFrame:
    families = prescription_families(load_regimes_config())
    ref_name = reference_level()
    rows = [summarize(d, ref_name, families) for d in run_dirs]
    table = tradeoff_table(rows, ref_name)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    table.to_csv(out_dir / "tradeoffs.csv", index=False)
    pd.concat([removals_by_cycle(d, ref_name) for d in run_dirs]).to_csv(
        out_dir / "removals_by_cycle.csv", index=False)
    log.info("compared %d scenarios -> %s", len(rows), out_dir)
    return table


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    sub = parser.add_subparsers(dest="cmd")
    prep = sub.add_parser("prepare", help="a scenario folder with scaled targets")
    prep.add_argument("run_dir", type=Path)
    prep.add_argument("--level", required=True)
    prep.add_argument("--targets", type=Path, required=True, help="the base TPO target table")
    cmp_ = sub.add_parser("compare", help="tradeoff tables across scheduled scenario folders")
    cmp_.add_argument("run_dirs", type=Path, nargs="+")
    cmp_.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.cmd == "prepare":
        prepare(args.run_dir, level(args.level), args.targets)
    elif args.cmd == "compare":
        dirs = [d for d in args.run_dirs if (d / PLAN).exists()]
        skipped = sorted(set(args.run_dirs) - set(dirs))
        if skipped:
            log.warning("no %s yet, left out: %s", PLAN, [str(d) for d in skipped])
        compare(dirs, args.out)
    else:
        ref = reference_level()
        for lvl in harvest_levels().values():
            mark = "  (reference)" if lvl.name == ref else ""
            print(f"{lvl.name:<10} x{lvl.multiplier:<6g} {lvl.label}{mark}")


if __name__ == "__main__":
    main()
