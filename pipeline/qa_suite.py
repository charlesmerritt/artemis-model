"""The QA suite: every stage's checks on a run folder, and one page that shows them.

    uv run python main.py qa <run_dir> [--stage leto library schedule outputs] [--out DIR] [--strict]
    uv run python -m pipeline.qa_suite <run_dir> ...        # the same, needing only pandas

LETO, the young-plot step and ``outputs`` already report what they built, each in its
``qa/<stage>/`` (`pipeline.leto_qa`, `pipeline.young_plot_qa`, `pipeline.outputs_stage`). The
suite adds two things to that convention. Each stage gets a ``checks.csv`` of graded questions
(`pipeline.qa_checks`, limits in ``config/qa_checks.yaml``), ``library`` and ``schedule`` get a
report of their own, and ``qa/index.html`` puts every stage's checks on one page.

The checks read what the stages wrote and change none of it, so the suite runs on a finished
run. ``--out`` writes somewhere other than ``<run_dir>/qa``. The runner also calls
:func:`after_stage` when ``library``, ``schedule``, ``schedule-merge`` or ``outputs`` ends: it
logs what warns or fails and drops the checks of later stages, which described the old inputs.

**Adding a check** is one function under :func:`check` that returns a :class:`Measured`, and
its limits in the config. ``needs`` names the run files it reads: without one of them the check
is ``not_checked``. A check that raises is a ``fail`` that says why.

Three kinds of question:

* **leto, library, schedule:** did the stage finish its job? LETO's come from the FL5 and
  Liberty acceptance records (#173, #174), which measured them by hand.
* **outputs, against the run:** do the outputs agree with the plan? The stage already stops
  when they don't; the check records it.
* **outputs, against FIA:** is the plan believable? `pipeline.plan_review` computes the numbers.
  FIA's state row is used only when the run covers the whole state: county estimates share
  strata, so a sum of them has no usable error.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from functools import cached_property
from pathlib import Path

import pandas as pd

from pipeline import fia_evalid, plan_review, qa_report
from pipeline.qa_checks import (CHECKS, Check, Limits, Status, load_limits, read_checks, tally,
                                worst, write_checks)
from pipeline.s3_management.regime_assignment import GROW_ONLY_UNIT_CLASSES

log = logging.getLogger("artemis.qa")

QA = "qa"
STANDS, LIBRARY, CYCLES = "stands.csv", "library.csv", "fvs_cycles.csv.gz"
FAILURES, PLAN, SUMMARY = "fvs_failures.csv", "plan.csv.gz", "summary.json"
DEVIATION, UNREACHABLE = "deviation_by_cycle.csv", "unreachable_cells.csv"
RECONCILIATION = "reconciliation.csv"
TRAJECTORIES = "outputs/trajectories.csv.gz"
ACCOUNTING, DONORS = "qa/leto/area_accounting.csv", "qa/leto/donor_qa.csv"
HARVEST_QA, COVERAGE_QA = "qa/outputs/harvest_by_owner_group.csv", "qa/outputs/raster_coverage.csv"
NO_MANAGEMENT = "no_management"
YOUNG_PLOT, FIRST_YOUNG_ID = "young_plot", 1_000_000      # ADR 0003: add_back_ids' first new ID
CHUNK = 2_000_000                                         # rows of a table read at once


class Stage(StrEnum):
    """The stages the suite checks, in run order; the value is the ``qa/<stage>/`` folder."""

    LETO = "leto"
    LIBRARY = "library"
    SCHEDULE = "schedule"
    OUTPUTS = "outputs"


@dataclass(frozen=True)
class Measured:
    """What a check found: the value its limits grade, and what a reader needs to act on it."""

    value: float
    note: str = ""


class Run:
    """A run folder's tables, each read once."""

    def __init__(self, run_dir: Path):
        self.dir = Path(run_dir)

    def csv(self, name: str, **kwargs) -> pd.DataFrame:
        return pd.read_csv(self.dir / name, **kwargs)

    @cached_property
    def stands(self) -> pd.DataFrame:
        return self.csv(STANDS, dtype={"unit_id": str, "PLT_CN": str, "county_fips": str,
                                       "tm_id": str})

    @cached_property
    def plan(self) -> pd.DataFrame:
        plan = self.csv(PLAN, dtype=plan_review.PLAN_DTYPES)
        if "county_fips" not in plan and "county_fips" in self.stands:   # one landscape's plan
            plan["county_fips"] = plan["stand_id"].map(
                self.stands.set_index("unit_id")["county_fips"])
        return plan

    @cached_property
    def summary(self) -> dict:
        return json.loads((self.dir / SUMMARY).read_text())

    @cached_property
    def deviation(self) -> pd.DataFrame:
        """``schedule``'s targets as ``level`` (``county`` or ``owner_group``), ``key``,
        ``cycle``, ``volume_cuft`` and ``target_cuft``, from either shape of the file."""
        frame = self.csv(DEVIATION, dtype={"county_fips": str, "survey_unit": str})
        if "level" in frame:                   # merged survey units
            county = frame[frame["level"] == "county"]
            group = frame[frame["level"] == "state_owner_group"]
            frame = pd.concat([county.assign(key=county["county_fips"]),
                               group.assign(level="owner_group", key=group["owner_group"])])
        else:                                  # one landscape
            frame = frame.rename(columns={"dimension": "level"})
        return frame[["level", "key", "cycle", "volume_cuft", "target_cuft"]]

    @cached_property
    def library(self) -> LibraryTotals:
        units: set[str] = set()
        cutting: set[str] = set()
        runs: set[str] = set()
        for part in self.csv(LIBRARY, usecols=["unit_id", "base_prescription", "run_hash"],
                             dtype=str, chunksize=CHUNK):
            units |= set(part["unit_id"])
            cutting |= set(part.loc[part["base_prescription"] != NO_MANAGEMENT, "unit_id"])
            runs |= set(part["run_hash"])
        return LibraryTotals(units, cutting, runs)

    @cached_property
    def failed_runs(self) -> set[str]:
        """The library's failed runs: ``fvs_failures.csv`` also keeps earlier libraries'."""
        path = self.dir / FAILURES
        failed = set(pd.read_csv(path, dtype=str)["run_hash"]) if path.exists() else set()
        return (failed & self.library.runs) - self.cycle_runs

    @cached_property
    def cycle_runs(self) -> set[str]:
        return set().union(*(set(part["run_hash"]) for part in self.csv(
            CYCLES, usecols=["run_hash"], dtype=str, chunksize=CHUNK)))

    @cached_property
    def against_fia(self) -> dict[str, StateComparison]:
        """Per state in the plan, its numbers beside FIA's (`plan_review.growth_against_fia`)."""
        county_of = dict(zip(self.plan["stand_id"], self.plan["county_fips"]))
        chunks = self.csv(TRAJECTORIES, usecols=plan_review.TRAJECTORY_COLUMNS,
                          dtype={"unit_id": str, "run_hash": str}, chunksize=CHUNK)
        start = plan_review.trajectory_summaries(chunks, county_of)["start"]
        years = len(plan_review.cycle_columns(self.plan)) * plan_review.CYCLE_LENGTH
        out = {}
        for state, land in self.plan.groupby(self.plan["county_fips"].str[:2]):
            path = fia_evalid.table_path(state)
            if not path.exists():
                raise FileNotFoundError(f"no FIA table for state {state}: run `main.py fia-evalid "
                                        f"--state {state}`")
            evalid = pd.read_csv(path, dtype={"state_fips": str, "county_fips": str})
            table = plan_review.growth_against_fia(land, start, evalid, years)
            errors = evalid[evalid["geography"] == "state"].set_index("attribute")["se_pct"]
            out[state] = StateComparison(table.set_index("county_fips"), errors)
        return out


@dataclass(frozen=True)
class LibraryTotals:
    units: set[str]                           # with at least one option
    cutting: set[str]                         # with an option that cuts
    runs: set[str]


@dataclass(frozen=True)
class StateComparison:
    table: pd.DataFrame                       # by county_fips, and "state" when it is all there
    state_se_pct: pd.Series                   # FIA's sampling error of its state row


@dataclass(frozen=True)
class Spec:
    stage: Stage
    name: str
    needs: tuple[str, ...]
    measure: Callable[[Run], Measured]


SPECS: list[Spec] = []


def check(stage: Stage, *needs: str):
    """Register a check: its name is the function's, its question the docstring's first line."""
    def register(measure: Callable[[Run], Measured]):
        SPECS.append(Spec(stage, measure.__name__, needs, measure))
        return measure
    return register


def question(spec: Spec) -> str:
    return (spec.measure.__doc__ or "").strip().splitlines()[0]


def _some(values, most: int = 5) -> str:
    """
    >>> _some(["b", "a", "c"], most=2)
    'a, b and 1 more'
    """
    values = sorted(map(str, values))
    more = len(values) - most
    return ", ".join(values[:most]) + (f" and {more} more" if more > 0 else "")


# ── leto ───────────────────────────────────────────────────────────────────────────────


@check(Stage.LETO, ACCOUNTING)
def acre_drift(run: Run) -> Measured:
    """Largest gap, in acres, between a county's parent stands and its units plus deleted speckle."""
    table = run.csv(ACCOUNTING, dtype={"county_fips": str}).set_index("county_fips")
    drift = table["drift_acres"].abs()
    return Measured(drift.max(), f"county {drift.idxmax()}, of {len(table)}")


@check(Stage.LETO, ACCOUNTING)
def deleted_speckle_pct(run: Run) -> Measured:
    """Share of forest acres deleted as speckle that no neighbour could take."""
    table = run.csv(ACCOUNTING)
    deleted, forest = table["deleted_speckle_acres"].sum(), table["parent_stand_acres"].sum()
    return Measured(100 * deleted / forest, f"{deleted:,.0f} of {forest:,.0f} ac")


@check(Stage.LETO, DONORS)
def donor_plots_missing(run: Run) -> Measured:
    """TreeMap plots with no row in the FIA extract, which fell back to TreeMap's own table."""
    region = run.csv(DONORS, dtype={"scope": str}).set_index("scope").loc["region"]
    return Measured(region["plots_missing_from_fia"], f"{region['acres_missing_from_fia']:,.0f} ac")


@check(Stage.LETO, DONORS)
def representative_share(run: Run) -> Measured:
    """Acre-weighted share of a parent stand's cells that its one representative plot stands for."""
    region = run.csv(DONORS, dtype={"scope": str}).set_index("scope").loc["region"]
    return Measured(region["representative_share_acre_weighted"],
                    f"{region['acres_under_half_share']:,.0f} ac under half")


@check(Stage.LETO, STANDS)
def repeated_unit_ids(run: Run) -> Measured:
    """Management units whose ID another unit also has."""
    repeated = run.stands.loc[run.stands["unit_id"].duplicated(keep=False), "unit_id"].unique()
    return Measured(len(repeated), _some(repeated))


@check(Stage.LETO, STANDS)
def stands_without_age(run: Run) -> Measured:
    """Management units with no stand age: harvest eligibility cannot be judged."""
    lost = run.stands.loc[run.stands["stand_age"].isna(), "unit_id"]
    return Measured(len(lost), _some(lost))


@check(Stage.LETO, STANDS)
def young_plot_id_mismatches(run: Run) -> Measured:
    """Units where a young plot lacks a new ID, or a TreeMap plot has one (ADR 0003)."""
    new = pd.to_numeric(run.stands["tm_id"]) >= FIRST_YOUNG_ID
    wrong = run.stands.loc[new != (run.stands["origin"] == YOUNG_PLOT), "unit_id"]
    return Measured(len(wrong), _some(wrong))


# ── library ────────────────────────────────────────────────────────────────────────────


@check(Stage.LIBRARY, STANDS, LIBRARY)
def stands_without_options(run: Run) -> Measured:
    """Stands with no trajectory to choose from."""
    lost = set(run.stands["unit_id"]) - run.library.units
    return Measured(len(lost), _some(lost))


@check(Stage.LIBRARY, STANDS, LIBRARY)
def grow_only_cutting_options(run: Run) -> Measured:
    """Riparian or non-timberland stands offered a trajectory that cuts."""
    grow_only = run.stands.loc[run.stands["unit_class"].isin(GROW_ONLY_UNIT_CLASSES), "unit_id"]
    wrong = set(grow_only) & run.library.cutting
    return Measured(len(wrong), _some(wrong))


@check(Stage.LIBRARY, LIBRARY, CYCLES)
def failed_run_pct(run: Run) -> Measured:
    """Share of the library's distinct FVS runs that failed."""
    failed, total = len(run.failed_runs), len(run.library.runs)
    return Measured(100 * failed / total, f"{failed:,} of {total:,} runs")


@check(Stage.LIBRARY, LIBRARY, CYCLES)
def runs_unaccounted(run: Run) -> Measured:
    """FVS runs the library names that have neither cycles nor a recorded failure."""
    lost = run.library.runs - run.cycle_runs - run.failed_runs
    return Measured(len(lost), _some(lost))


# ── schedule ───────────────────────────────────────────────────────────────────────────


@check(Stage.SCHEDULE, STANDS, PLAN)
def stands_not_planned(run: Run) -> Measured:
    """Stands with no trajectory selected, or with more than one."""
    planned, stands = run.plan["stand_id"], run.stands
    reported = run.summary.get("counties_reported") if (run.dir / SUMMARY).exists() else None
    if reported:                               # part of a survey unit was asked for (ADR 0010)
        stands = stands[stands["county_fips"].isin(reported)]
    lost = set(stands["unit_id"]) - set(planned) | set(planned[planned.duplicated()])
    return Measured(len(lost), _some(lost))


@check(Stage.SCHEDULE, SUMMARY)
def survey_units_without_a_plan(run: Run) -> Measured:
    """FIA survey units the targets cover that no schedule was merged for."""
    if "units_expected" not in run.summary:
        return Measured(0, "scheduled as one landscape")
    lost = set(run.summary["units_expected"]) - set(run.summary["units_scheduled"])
    return Measured(len(lost), _some(lost))


def _worst_gap(frame: pd.DataFrame, keys: list[str]) -> Measured:
    """The largest gap from a positive target, in percent, over ``keys``."""
    total = frame.groupby(keys)[["volume_cuft", "target_cuft"]].sum()
    total = total[total["target_cuft"] > 0]
    if total.empty:
        return Measured(math.nan, "no targets at this level")
    gap = 100 * (total["volume_cuft"] / total["target_cuft"] - 1)
    at = gap.abs().idxmax()
    where = f"{at[0]}, cycle {at[1]}" if isinstance(at, tuple) else str(at)
    return Measured(abs(gap[at]), f"{where}: {gap[at]:+.1f}%")


@check(Stage.SCHEDULE, DEVIATION)
def horizon_deviation_pct(run: Run) -> Measured:
    """Gap between the whole plan's harvest and its target over the horizon."""
    county = run.deviation[run.deviation["level"] == "county"]
    return _worst_gap(county.assign(all="all counties"), ["all"])


@check(Stage.SCHEDULE, DEVIATION)
def owner_group_cycle_deviation_pct(run: Run) -> Measured:
    """Worst gap from target of any owner group in any cycle."""
    return _worst_gap(run.deviation[run.deviation["level"] == "owner_group"], ["key", "cycle"])


@check(Stage.SCHEDULE, DEVIATION)
def county_horizon_deviation_pct(run: Run) -> Measured:
    """Worst gap from target of any county over the horizon."""
    return _worst_gap(run.deviation[run.deviation["level"] == "county"], ["key"])


@check(Stage.SCHEDULE, UNREACHABLE)
def unreachable_targets(run: Run) -> Measured:
    """Targets no choice of trajectories could meet: the library's limit, not the search's."""
    cells = run.csv(UNREACHABLE, dtype=str)
    return Measured(len(cells), _some(set(cells["dimension"] + " " + cells["key"])))


# ── outputs ────────────────────────────────────────────────────────────────────────────


@check(Stage.OUTPUTS, HARVEST_QA)
def plan_mismatch_pct(run: Run) -> Measured:
    """Worst gap between the trajectory table's removals and the plan's, by owner group and cycle."""
    table = run.csv(HARVEST_QA)
    gap = 100 * table["difference_cuft"].abs() / table["plan_cuft"].abs().clip(lower=1)
    return Measured(gap.max(), f"{len(table)} owner groups and cycles")


@check(Stage.OUTPUTS, COVERAGE_QA)
def acres_off_the_maps_pct(run: Run) -> Measured:
    """Share of planned acres in units too small to appear on any map."""
    found = run.csv(COVERAGE_QA).set_index("measure")["value"]
    return Measured(100 * found["acres_without_a_cell"] / found["planned_acres"],
                    f"{found['units_without_a_cell']:,.0f} units")


FIA_NEEDS = (PLAN, STANDS, TRAJECTORIES)


def _against_state(run: Run, value: Callable[[pd.Series], float],
                   attribute: fia_evalid.Attribute) -> Measured:
    """The state furthest from 1 of ``value``, a ratio of its row in the comparison."""
    found = {}
    for state, compared in run.against_fia.items():
        if "state" in compared.table.index:
            ratio = value(compared.table.loc["state"])
            if not math.isnan(ratio):
                found[state] = (ratio, compared.state_se_pct[attribute.value])
    if not found:
        return Measured(math.nan, "no whole state with an FIA estimate above 0 to compare with")
    state = max(found, key=lambda s: abs(math.log(max(found[s][0], 1e-9))))
    ratio, se = found[state]
    return Measured(ratio, f"state {state}: {ratio:.2f} times FIA's, whose sampling error is {se:.1f}%")


@check(Stage.OUTPUTS, *FIA_NEEDS)
def forest_area_vs_fia_pct(run: Run) -> Measured:
    """Gap between the planned acres and FIA's forest land."""
    area = fia_evalid.Attribute.FOREST_AREA
    found = _against_state(run, lambda row: row["acres"] / row[area.value], area)
    return Measured(abs(100 * (found.value - 1)), found.note)


@check(Stage.OUTPUTS, *FIA_NEEDS)
def growing_stock_to_fia(run: Run) -> Measured:
    """Standing volume in the inventory year, as a ratio to FIA's growing stock."""
    stock = fia_evalid.Attribute.GROWING_STOCK
    return _against_state(run, lambda row: row["start"] / row[stock.value], stock)


@check(Stage.OUTPUTS, *FIA_NEEDS)
def growth_to_fia(run: Run) -> Measured:
    """Net growth the plan needs over the horizon, as a ratio to FIA's measured net growth."""
    return _against_state(run, lambda row: row["implied_growth_to_fia"],
                          fia_evalid.Attribute.NET_GROWTH)


@check(Stage.OUTPUTS, *FIA_NEEDS)
def harvest_to_fia_growth(run: Run) -> Measured:
    """Planned harvest a year, as a ratio to FIA's measured net growth."""
    return _against_state(run, lambda row: row["harvest_to_fia_growth"],
                          fia_evalid.Attribute.NET_GROWTH)


@check(Stage.OUTPUTS, *FIA_NEEDS)
def harvest_where_fia_has_none_pct(run: Run) -> Measured:
    """Share of the harvest from counties where FIA measures no harvest at all."""
    counties = pd.concat([c.table.drop(index="state", errors="ignore")
                          for c in run.against_fia.values()])
    none = counties[counties[fia_evalid.Attribute.HARVEST_REMOVALS.value].fillna(0) <= 0]
    cut = none[none["removed"] > 0]
    total = counties["removed"].sum()
    return Measured(100 * cut["removed"].sum() / total if total else math.nan,
                    f"counties {_some(cut.index, most=12)}" if len(cut) else "")


# ── running them ───────────────────────────────────────────────────────────────────────


def evaluate(run: Run, stage: Stage, limits: dict[str, dict[str, Limits]]) -> list[Check]:
    """Every check of ``stage``, graded."""
    out = []
    for spec in (s for s in SPECS if s.stage is stage):
        limit = limits[stage.value][spec.name]
        missing = [n for n in spec.needs if not (run.dir / n).exists()]
        if missing:
            out.append(Check(stage, spec.name, Status.NOT_CHECKED, limits=str(limit),
                             note=f"needs {', '.join(missing)}"))
            continue
        try:
            found = spec.measure(run)
        except Exception as e:  # noqa: BLE001 - a check that cannot run is a fail, never a pass
            log.exception("qa: %s %s could not run", stage, spec.name)
            out.append(Check(stage, spec.name, Status.FAIL, limits=str(limit),
                             note=f"could not run: {type(e).__name__}: {e}"))
            continue
        value = float(found.value)
        out.append(Check(stage, spec.name, limit.grade(value), value, str(limit), found.note))
    return out


NOTES = {CHECKS: "Every check, with the limits it was graded against (config/qa_checks.yaml).",
         "questions.csv": "What each check asks.",
         FAILURES: "FVS runs that failed, and why.",
         DEVIATION: "Harvest against target, by cycle.",
         RECONCILIATION: "State targets, the survey units' targets and the plan, by owner group and cycle.",
         UNREACHABLE: "Targets no choice of trajectories could meet."}
STAGE_TABLES = {Stage.LIBRARY: (FAILURES,),                 # what each new report shows besides
                Stage.SCHEDULE: (DEVIATION, RECONCILIATION, UNREACHABLE)}


def _write_stage_report(run: Run, stage: Stage, folder: Path, checks: list[Check]) -> None:
    """``library`` and ``schedule`` have no report of their own: their checks and tables, as a page."""
    for name in STAGE_TABLES[stage]:
        (folder / name).unlink(missing_ok=True)
        if (run.dir / name).exists():
            run.csv(name, dtype=str, keep_default_na=False).to_csv(folder / name, index=False)
    qa_report.write_index(folder, f"{stage.value.capitalize()} QA", NOTES,
                          f"{run.dir.name}: {tally(checks)}")


def write_page(out: Path, run_name: str) -> list[Check]:
    """``<out>/index.html`` and ``checks.csv``: the checks in every ``<out>/<stage>/``, worst first
    within a stage, with links to each stage's own report."""
    order = [s.value for s in Stage]
    files = sorted(out.glob(f"*/{CHECKS}"),
                   key=lambda p: (order.index(p.parent.name) if p.parent.name in order else -1,
                                  p.parent.name))
    ranks = list(Status)
    checks = [c for f in files for c in sorted(read_checks(f), key=lambda c: -ranks.index(c.status))]
    write_checks(out, checks)
    pd.DataFrame([{"stage": s.stage.value, "check": s.name, "question": question(s)}
                  for s in SPECS]).to_csv(out / "questions.csv", index=False)
    pages = {f"{p.parent.name}/{qa_report.INDEX}": p.parent.name
             for p in sorted(out.glob(f"*/{qa_report.INDEX}"))}
    verdict = worst(c.status for c in checks).value.replace("_", " ")
    qa_report.write_index(out, "Run QA", NOTES, f"{run_name}: {verdict} ({tally(checks)})",
                          pages=qa_report.Pages("Stage reports", pages))
    return checks


def write(run_dir: Path, out: Path | None = None, stages: list[Stage] | None = None) -> list[Check]:
    """Check ``stages`` (default: all) of ``run_dir`` into ``out`` (default: its ``qa/``), then the
    run's page over every stage checked so far. The checks on that page."""
    run, limits = Run(run_dir), load_limits()
    out = Path(out) if out else run.dir / QA
    for stage in stages or list(Stage):
        folder = out / stage.value
        checks = evaluate(run, stage, limits)
        write_checks(folder, checks)
        if stage in STAGE_TABLES:
            _write_stage_report(run, stage, folder, checks)
    return write_page(out, run.dir.resolve().name)


def after_stage(run_dir: Path, stage: Stage) -> None:
    """Check the stage that just ended. Never raises: a finished stage is not lost to its QA."""
    try:
        later = list(Stage)[list(Stage).index(stage) + 1:]
        for old in later:
            (Path(run_dir) / QA / old.value / CHECKS).unlink(missing_ok=True)
        report(write(run_dir, stages=[stage]), stage)
    except Exception:  # noqa: BLE001 - reported, with the stage's results already on disk
        log.exception("qa: the %s checks could not be written", stage)


def report(checks: list[Check], stage: Stage | None = None) -> None:
    """Log the tally, then each check that warns or fails."""
    shown = [c for c in checks if stage is None or c.stage == stage]
    log.info("qa: %s", tally(shown))
    for c in shown:
        if c.status in (Status.WARN, Status.FAIL):
            log.warning("qa: %s %s %s = %.4g (%s) %s", c.status.value.upper(), c.stage, c.check,
                        c.value, c.limits, c.note)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--stage", dest="stages", type=Stage, nargs="+", default=None,
                        choices=list(Stage), metavar="STAGE",
                        help="leto, library, schedule, outputs (default: all)")
    parser.add_argument("--out", type=Path, default=None,
                        help="where the reports go (default: <run_dir>/qa)")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a check fails")


def run_command(args: argparse.Namespace) -> None:
    if not args.run_dir.is_dir():
        sys.exit(f"error: {args.run_dir} is not a run folder")
    checks = write(args.run_dir, args.out, args.stages)
    report(checks)
    if args.strict and any(c.status is Status.FAIL for c in checks):
        sys.exit(1)


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    add_arguments(parser)
    run_command(parser.parse_args(argv))


if __name__ == "__main__":
    main()
