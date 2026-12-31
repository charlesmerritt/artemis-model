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
:func:`after_stage` when a stage ends (``schedule`` ends when the plan is written): it
logs the verdicts and drops the checks of later stages, which described the old inputs.

**Adding a check** is one function under :func:`check` that returns a :class:`Measured`, and
its limits in the config. ``needs`` names the run files it reads: without one of them the check
is ``not_checked``, as it is when it raises :class:`MissingInput`. Any other error is a ``fail``
that says why.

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
import shutil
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
RECONCILIATION, LETO_RECORD = "reconciliation.csv", "leto.json"
TRAJECTORIES = "outputs/trajectories.csv.gz"
ACCOUNTING, DONORS = "qa/leto/area_accounting.csv", "qa/leto/donor_qa.csv"
COVERAGE_QA = "qa/outputs/raster_coverage.csv"
NO_MANAGEMENT = "no_management"
YOUNG_PLOT, FIRST_YOUNG_ID = "young_plot", 1_000_000      # ADR 0003: add_back_ids' first new ID
CHUNK = 2_000_000                                         # rows of a table read at once
YOUNG_PLOTS = "young_plots"                               # a stage folder with checks of its own
QUESTIONS = "questions.csv"
CHECKED_RUN = "checked_run.txt"                           # an --out folder's: the run it describes


class Stage(StrEnum):
    """The stages the suite checks, in run order; the value is the ``qa/<stage>/`` folder."""

    LETO = "leto"
    LIBRARY = "library"
    SCHEDULE = "schedule"
    OUTPUTS = "outputs"


class MissingInput(LookupError):
    """A run without something a check needs, beyond a file: no verdict, not an error."""


@dataclass(frozen=True)
class Measured:
    """What a check found: the value its limits grade, and what a reader needs to act on it.
    A check that measures several things alike returns a list, and the worst one stands."""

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
        stands = self.csv(STANDS, dtype={"unit_id": str, "PLT_CN": str, "county_fips": str,
                                         "tm_id": str})
        if stands.empty:
            raise ValueError(f"{STANDS} holds no stands")
        return stands

    def stand_columns(self, *names: str) -> list[pd.Series]:
        """Columns only ``leto`` writes; the runner's contract does not require them."""
        missing = [n for n in names if n not in self.stands]
        if missing:
            raise MissingInput(f"{STANDS} has no {', '.join(missing)}")
        return [self.stands[n] for n in names]

    @cached_property
    def plan(self) -> pd.DataFrame:
        plan = self.csv(PLAN, dtype=plan_review.PLAN_DTYPES)
        if plan.empty:
            raise ValueError(f"{PLAN} plans nothing")
        return plan

    @cached_property
    def county_of(self) -> dict[str, str]:
        """Each planned unit's county FIPS; a single landscape's plan leaves it to the stands."""
        if "county_fips" in self.plan:
            return dict(zip(self.plan["stand_id"], self.plan["county_fips"]))
        return dict(zip(*self.stand_columns("unit_id", "county_fips")))

    @cached_property
    def summary(self) -> dict:
        return json.loads((self.dir / SUMMARY).read_text())

    @cached_property
    def reported_counties(self) -> set[str] | None:
        """The counties ``leto`` was asked for, when it had to build more (ADR 0010); else ``None``."""
        path = self.dir / LETO_RECORD
        counties = json.loads(path.read_text()).get("report_counties") if path.exists() else None
        return set(counties) if counties else None

    @cached_property
    def deviation(self) -> pd.DataFrame:
        """``schedule``'s targets as ``level`` (``county``, ``survey_unit`` or ``owner_group``),
        ``key``, ``cycle``, ``volume_cuft`` and ``target_cuft``, from either shape of the file."""
        frame = self.csv(DEVIATION, dtype={"county_fips": str, "survey_unit": str})
        if frame.empty:
            raise ValueError(f"{DEVIATION} holds no targets")
        if "level" in frame:                   # merged survey units
            fips, group, unit = (frame[c] if c in frame else pd.Series("", index=frame.index)
                                 for c in ("county_fips", "owner_group", "survey_unit"))
            key = {"county": fips, "state_owner_group": group,
                   "survey_unit_owner_group": "unit " + unit + " " + group}
            frame["key"] = pd.Series(None, index=frame.index, dtype=object)
            for level, names in key.items():
                frame["key"] = frame["key"].where(frame["level"] != level, names)
            frame["level"] = frame["level"].replace({"state_owner_group": "owner_group",
                                                     "survey_unit_owner_group": "survey_unit"})
        else:                                  # one landscape
            frame = frame.rename(columns={"dimension": "level"})
        for column in ("key", "volume_cuft", "target_cuft"):
            _whole(frame[column], f"{column} in {DEVIATION}")
        return frame[["level", "key", "cycle", "volume_cuft", "target_cuft"]]

    @cached_property
    def cycle_runs(self) -> set[str]:
        """The FVS runs with results. No file at all means that no run has any."""
        if not (self.dir / CYCLES).exists():
            return set()
        return set().union(*(set(part["run_hash"]) for part in self.csv(
            CYCLES, usecols=["run_hash"], dtype=str, chunksize=CHUNK)))

    @cached_property
    def library(self) -> LibraryTotals:
        units: set[str] = set()
        cutting: set[str] = set()
        runs: set[str] = set()
        for part in self.csv(LIBRARY, usecols=["unit_id", "base_prescription", "run_hash"],
                             dtype=str, chunksize=CHUNK):
            units |= set(part.loc[part["run_hash"].isin(self.cycle_runs), "unit_id"])
            cutting |= set(part.loc[part["base_prescription"] != NO_MANAGEMENT, "unit_id"])
            runs |= set(_whole(part["run_hash"], f"run_hash in {LIBRARY}"))
            _whole(part["base_prescription"], f"base_prescription in {LIBRARY}")
        if not runs:
            raise ValueError(f"{LIBRARY} holds no options")
        return LibraryTotals(units, cutting, runs)

    @cached_property
    def failed_runs(self) -> set[str]:
        """The library's failed runs: ``fvs_failures.csv`` also keeps earlier libraries'."""
        path = self.dir / FAILURES
        failed = set(pd.read_csv(path, dtype=str)["run_hash"]) if path.exists() else set()
        return (failed & self.library.runs) - self.cycle_runs

    @cached_property
    def trajectories(self) -> TrajectoryTotals:
        """One pass over the per-cycle table."""
        horizon = len(plan_review.cycle_columns(self.plan))
        units: list[pd.Series] = []
        cycles: list[pd.Series] = []

        def chunks():
            for part in self.csv(TRAJECTORIES, usecols=plan_review.TRAJECTORY_COLUMNS,
                                 dtype={"unit_id": str, "run_hash": str}, chunksize=CHUNK):
                scored = part[part["cycle"].between(1, horizon)]
                _whole(scored["removed_cuft"], f"removed_cuft in {TRAJECTORIES}")
                units.append(scored.groupby("unit_id")["removed_cuft"].sum())
                cycles.append(scored.groupby("cycle")["removed_cuft"].sum())
                yield part

        try:
            county_of = self.county_of
        except MissingInput:                   # only the comparison with FIA needs counties
            county_of = {}
        start = plan_review.trajectory_summaries(chunks(), county_of)["start"]
        return TrajectoryTotals(start, *(pd.concat(found).groupby(level=0).sum()
                                         for found in (units, cycles)))

    @cached_property
    def fia(self) -> dict[str, pd.DataFrame]:
        """The FIA table of each state in the plan."""
        states = sorted({fips[:2] for fips in self.county_of.values()})
        missing = [s for s in states if not fia_evalid.table_path(s).exists()]
        if missing:
            raise MissingInput("no FIA table: run " + ", ".join(
                f"`main.py fia-evalid --state {s}`" for s in missing))
        tables = {s: pd.read_csv(fia_evalid.table_path(s),
                                 dtype={"state_fips": str, "county_fips": str}) for s in states}
        for state, table in tables.items():
            if not {"county", "state"} <= set(table["geography"]):
                raise MissingInput(f"state {state}'s FIA table lacks its county or state rows")
        return tables

    @cached_property
    def against_fia(self) -> dict[str, StateComparison]:
        """Per state in the plan, its numbers beside FIA's (`plan_review.growth_against_fia`)."""
        tables = self.fia                      # before the long read, so a missing one costs nothing
        start = self.trajectories.start
        years = len(plan_review.cycle_columns(self.plan)) * plan_review.CYCLE_LENGTH
        out = {}
        plan = self.plan.assign(county_fips=self.plan["stand_id"].map(self.county_of))
        for state, land in plan.groupby(plan["county_fips"].str[:2]):
            table = plan_review.growth_against_fia(land, start, tables[state], years)
            errors = tables[state]
            errors = errors[errors["geography"] == "state"].set_index("attribute")["se_pct"]
            out[state] = StateComparison(table.set_index("county_fips"), errors)
        return out


@dataclass(frozen=True)
class LibraryTotals:
    units: set[str]                           # with at least one option whose FVS run has results
    cutting: set[str]                         # with an option that cuts
    runs: set[str]


@dataclass(frozen=True)
class TrajectoryTotals:
    start: pd.Series                          # standing volume in the inventory year, by county
    by_unit: pd.Series                        # removed over the horizon
    by_cycle: pd.Series                       # removed by every unit


@dataclass(frozen=True)
class StateComparison:
    table: pd.DataFrame                       # by county_fips, and "state" when it is all there
    state_se_pct: pd.Series                   # FIA's sampling error of its state row


@dataclass(frozen=True)
class Spec:
    stage: Stage
    name: str
    needs: tuple[str, ...]
    measure: Callable[[Run], Measured | list[Measured]]


SPECS: list[Spec] = []


def check(stage: Stage, *needs: str):
    """Register a check: its name is the function's, its question the docstring."""
    def register(measure: Callable[[Run], Measured | list[Measured]]):
        SPECS.append(Spec(stage, measure.__name__, needs, measure))
        return measure
    return register


def question(spec: Spec) -> str:
    return " ".join((spec.measure.__doc__ or "").split())


def _whole(values: pd.Series, what: str) -> pd.Series:
    """``values``, or an error naming how many are blank: a sum would skip them in silence.

    >>> _whole(pd.Series([1.0, None]), "acres")
    Traceback (most recent call last):
    ...
    ValueError: 1 of 2 acres are blank
    """
    blank = int(values.isna().sum())
    if blank:
        raise ValueError(f"{blank} of {len(values)} {what} are blank")
    return values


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
    drift = _whole(table["drift_acres"], f"drift_acres in {ACCOUNTING}").abs()
    return Measured(drift.max(), f"county {drift.idxmax()}, of {len(table)}")


@check(Stage.LETO, ACCOUNTING)
def deleted_speckle_pct(run: Run) -> Measured:
    """Share of forest acres deleted as speckle that no neighbour could take."""
    table = run.csv(ACCOUNTING)
    deleted, forest = (_whole(table[c], f"{c} in {ACCOUNTING}").sum()
                       for c in ("deleted_speckle_acres", "parent_stand_acres"))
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
    tm_id, origin = run.stand_columns("tm_id", "origin")
    _whole(origin, f"origin in {STANDS}")
    new = pd.to_numeric(tm_id) >= FIRST_YOUNG_ID
    wrong = run.stands.loc[(new != (origin == YOUNG_PLOT)) | tm_id.isna(), "unit_id"]
    return Measured(len(wrong), _some(wrong))


# ── library ────────────────────────────────────────────────────────────────────────────


@check(Stage.LIBRARY, STANDS, LIBRARY)
def stands_without_options(run: Run) -> Measured:
    """Stands with no trajectory to choose from, or none whose FVS run worked."""
    lost = set(run.stands["unit_id"]) - run.library.units
    return Measured(len(lost), _some(lost))


@check(Stage.LIBRARY, STANDS, LIBRARY)
def grow_only_cutting_options(run: Run) -> Measured:
    """Riparian or non-timberland stands offered a trajectory that cuts."""
    unit_class = _whole(run.stands["unit_class"], f"unit_class in {STANDS}")
    grow_only = run.stands.loc[unit_class.isin(GROW_ONLY_UNIT_CLASSES), "unit_id"]
    wrong = set(grow_only) & run.library.cutting
    return Measured(len(wrong), _some(wrong))


@check(Stage.LIBRARY, LIBRARY)
def failed_run_pct(run: Run) -> Measured:
    """Share of the library's distinct FVS runs that failed."""
    failed, total = len(run.failed_runs), len(run.library.runs)
    return Measured(100 * failed / total, f"{failed:,} of {total:,} runs")


@check(Stage.LIBRARY, LIBRARY)
def runs_unaccounted(run: Run) -> Measured:
    """FVS runs the library names that have neither cycles nor a recorded failure."""
    lost = run.library.runs - run.cycle_runs - run.failed_runs
    return Measured(len(lost), _some(lost))


# ── schedule ───────────────────────────────────────────────────────────────────────────


@check(Stage.SCHEDULE, STANDS, PLAN)
def stands_not_planned(run: Run) -> Measured:
    """Stands with no trajectory selected or more than one, and planned units that are no stand."""
    planned, stands = run.plan["stand_id"], run.stands
    asked = stands
    if run.reported_counties is not None:
        asked = stands[stands["county_fips"].isin(run.reported_counties)]
    lost = ((set(asked["unit_id"]) - set(planned)) | (set(planned) - set(stands["unit_id"]))
            | set(planned[planned.duplicated()]))
    return Measured(len(lost), _some(lost))


@check(Stage.SCHEDULE, SUMMARY)
def survey_units_without_a_plan(run: Run) -> Measured:
    """FIA survey units the targets cover that hold stands and have no plan."""
    if "units_expected" not in run.summary:
        raise MissingInput("scheduled as one landscape, not by survey unit")
    lost = (set(run.summary["units_expected"]) - set(run.summary["units_scheduled"])
            - set(run.summary.get("units_without_stands", [])))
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


@check(Stage.SCHEDULE, PLAN, DEVIATION)
def deviation_file_mismatch_pct(run: Run) -> list[Measured]:
    """Harvest the target comparison leaves out or adds, against the plan's own, cycle by cycle: it
    has no row for land without a target, and an older plan's file would be graded as this one's."""
    planned = _planned_by_cycle(run)
    out = []
    for level, rows in run.deviation.groupby("level"):
        if level in ("county", "owner_group", "survey_unit"):
            out.append(_gap(rows.groupby("cycle")["volume_cuft"].sum(), planned, f"by {level}"))
    return out


def _planned_by_cycle(run: Run) -> pd.Series:
    columns = plan_review.cycle_columns(run.plan)
    return pd.Series({int(c.removeprefix(plan_review.CYCLE_PREFIX)):
                      _whole(run.plan[c], f"{c} in {PLAN}").sum() for c in columns})


def _gap(got: pd.Series, planned: pd.Series, note: str) -> Measured:
    """The sum of the gaps between two series of volumes, as a percent of the planned total."""
    gap = got.sub(planned, fill_value=0.0).abs().sum()
    total = planned.abs().sum()
    return Measured(100 * gap / total if total else (math.inf if gap > 0 else 0.0), note)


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


@check(Stage.SCHEDULE, DEVIATION)
def survey_unit_horizon_deviation_pct(run: Run) -> Measured:
    """Worst gap of any owner group in any survey unit over the horizon: these are the targets the
    search scores, and two units' errors can cancel in the state's total."""
    return _worst_gap(run.deviation[run.deviation["level"] == "survey_unit"], ["key"])


@check(Stage.SCHEDULE, DEVIATION)
def harvest_without_target_pct(run: Run) -> list[Measured]:
    """Share of the harvest cut where the target is zero, which no gap in percent can show."""
    out = []
    for level, rows in run.deviation.groupby("level"):
        total = rows.groupby("key")[["volume_cuft", "target_cuft"]].sum()
        untargeted = total[(total["target_cuft"] <= 0) & (total["volume_cuft"] > 0)]
        harvest = total["volume_cuft"].sum()
        out.append(Measured(100 * untargeted["volume_cuft"].sum() / harvest if harvest else 0.0,
                            f"{level} {_some(untargeted.index)}" if len(untargeted) else ""))
    return out


@check(Stage.SCHEDULE, UNREACHABLE)
def unreachable_targets(run: Run) -> Measured:
    """Targets no choice of trajectories could meet: the library's limit, not the search's."""
    cells = run.csv(UNREACHABLE, dtype=str)
    return Measured(len(cells), _some(set(cells["dimension"] + " " + cells["key"])))


# ── outputs ────────────────────────────────────────────────────────────────────────────


@check(Stage.OUTPUTS, PLAN, STANDS, TRAJECTORIES)
def plan_mismatch_pct(run: Run) -> list[Measured]:
    """Removals that differ, by unit or by cycle, between the trajectory table and the plan as it
    is now."""
    planned = _whole(run.plan.set_index("stand_id")["total_removed_cuft"],
                     f"total_removed_cuft in {PLAN}")
    got = run.trajectories
    apart = set(planned.index) ^ set(got.by_unit.index)
    if apart:
        return [Measured(math.inf, f"{len(apart)} units are in only one of the two: {_some(apart)}")]
    return [_gap(got.by_unit, planned, f"over {len(planned):,} units"),
            _gap(got.by_cycle, _planned_by_cycle(run), "by cycle")]


@check(Stage.OUTPUTS, COVERAGE_QA)
def acres_off_the_maps_pct(run: Run) -> Measured:
    """Share of planned acres in units too small to appear on any map."""
    found = run.csv(COVERAGE_QA).set_index("measure")["value"]
    return Measured(100 * found["acres_without_a_cell"] / found["planned_acres"],
                    f"{found['units_without_a_cell']:,.0f} units")


FIA_NEEDS = (PLAN, STANDS, TRAJECTORIES)


def _against_state(run: Run, ratio: Callable[[pd.Series], float],
                   attribute: fia_evalid.Attribute) -> list[Measured]:
    """Per state the run covers whole, ``ratio`` of its row in the comparison."""
    found = []
    for state, compared in run.against_fia.items():
        if "state" in compared.table.index:
            value = ratio(compared.table.loc["state"])
            se = compared.state_se_pct[attribute.value]
            found.append(Measured(value, f"state {state}: {value:.2f} times FIA's, whose sampling "
                                         f"error is {se:.1f}%"))
    if not found:
        raise MissingInput("the run covers part of a state, and FIA's estimate is for all of it")
    return found


@check(Stage.OUTPUTS, *FIA_NEEDS)
def forest_area_vs_fia_pct(run: Run) -> list[Measured]:
    """Gap between the planned acres and FIA's forest land."""
    area = fia_evalid.Attribute.FOREST_AREA
    return [Measured(abs(100 * (m.value - 1)), m.note)
            for m in _against_state(run, lambda row: row["acres"] / row[area.value], area)]


@check(Stage.OUTPUTS, *FIA_NEEDS)
def growing_stock_to_fia(run: Run) -> list[Measured]:
    """Standing volume in the inventory year, as a ratio to FIA's growing stock."""
    stock = fia_evalid.Attribute.GROWING_STOCK
    return _against_state(run, lambda row: row["start"] / row[stock.value], stock)


@check(Stage.OUTPUTS, *FIA_NEEDS)
def growth_to_fia(run: Run) -> list[Measured]:
    """Net growth the plan needs over the horizon, as a ratio to FIA's measured net growth."""
    return _against_state(run, lambda row: row["implied_growth_to_fia"],
                          fia_evalid.Attribute.NET_GROWTH)


@check(Stage.OUTPUTS, *FIA_NEEDS)
def harvest_to_fia_growth(run: Run) -> list[Measured]:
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
    return [_evaluate(run, spec, limits[stage.value][spec.name]) for spec in SPECS
            if spec.stage is stage]


def _evaluate(run: Run, spec: Spec, limit: Limits) -> Check:
    def verdict(status: Status, value: float = math.nan, note: str = "") -> Check:
        return Check(spec.stage.value, spec.name, status, value, str(limit), note)

    missing = [n for n in spec.needs if not (run.dir / n).exists()]
    if missing:
        return verdict(Status.NOT_CHECKED, note=f"needs {', '.join(missing)}")
    try:
        found = spec.measure(run)
        graded = [verdict(limit.grade(float(m.value)), float(m.value), m.note)
                  for m in (found if isinstance(found, list) else [found])]
    except MissingInput as e:
        return verdict(Status.NOT_CHECKED, note=str(e))
    except Exception as e:  # noqa: BLE001 - a check that cannot run is a fail, never a pass
        log.exception("qa: %s %s could not run", spec.stage, spec.name)
        return verdict(Status.NOT_CHECKED if limit.report_only else Status.FAIL,
                       note=f"could not run: {type(e).__name__}: {e}")
    stands = worst(c.status for c in graded)
    return next((c for c in graded if c.status is stands), verdict(stands, note="nothing to measure"))


NOTES = {CHECKS: "Every check, with the limits it was graded against (config/qa_checks.yaml).",
         QUESTIONS: "What each check asks.",
         FAILURES: "FVS runs that failed, and why.",
         DEVIATION: "Harvest against target, by cycle.",
         RECONCILIATION: "State targets, the survey units' targets and the plan, by owner group and cycle.",
         UNREACHABLE: "Targets no choice of trajectories could meet."}
STAGE_TABLES = {Stage.LIBRARY: (FAILURES,),                 # what each new report shows besides
                Stage.SCHEDULE: (DEVIATION, RECONCILIATION, UNREACHABLE)}


def _drop(folder: Path, stage: Stage) -> None:
    """Remove what the suite wrote to a stage's folder: its checks, and the report it lays out for a
    stage that has none of its own."""
    own = (qa_report.INDEX, *STAGE_TABLES[stage]) if stage in STAGE_TABLES else ()
    for name in (CHECKS, *own):
        (folder / name).unlink(missing_ok=True)


def _write_stage_report(run: Run, stage: Stage, folder: Path, checks: list[Check]) -> None:
    """``library`` and ``schedule`` have no report of their own: their checks and tables, as a page.
    A table that cannot be read costs the page and not the checks."""
    try:
        for name in STAGE_TABLES[stage]:
            if (run.dir / name).exists():
                shutil.copyfile(run.dir / name, folder / name)
        qa_report.write_index(folder, f"{stage.value.capitalize()} QA", NOTES,
                              f"{run.dir.name}: {tally(checks)}")
    except (ValueError, OSError):
        log.exception("qa: the %s report could not be laid out", stage)


def _read_stage(path: Path) -> list[Check]:
    """A stage's checks, worst first. A damaged file is a fail, and a check it lacks not checked."""
    name = path.parent.name
    try:
        checks = read_checks(path)
    except Exception as e:  # noqa: BLE001 - whatever is wrong with it, it is not a pass
        return [Check(name, path.name, Status.FAIL, note=f"cannot be read: {e}")]
    found = {c.check for c in checks}
    checks += [Check(name, s.name, Status.NOT_CHECKED, note=f"not in {name}/{CHECKS}")
               for s in SPECS if s.stage == name and s.name not in found]
    ranks = list(Status)
    return sorted(checks, key=lambda c: -ranks.index(c.status))


def write_page(out: Path, run_name: str) -> list[Check]:
    """``<out>/index.html`` and ``checks.csv``: every stage's checks, worst first within a stage,
    with links to each stage's own report. A stage without checks is named, and is no pass."""
    folders = [YOUNG_PLOTS, *(s.value for s in Stage)]
    unchecked = [s.value for s in Stage if not (out / s.value / CHECKS).exists()]
    checks = [c for name in folders if (out / name / CHECKS).exists()
              for c in _read_stage(out / name / CHECKS)]
    write_checks(out, checks)
    pd.DataFrame([{"stage": s.stage.value, "check": s.name, "question": question(s)}
                  for s in SPECS]).to_csv(out / QUESTIONS, index=False)
    pages = {f"{name}/{qa_report.INDEX}": name for name in folders
             if (out / name / qa_report.INDEX).exists()}
    verdict = worst([c.status for c in checks] + [Status.NOT_CHECKED] * bool(unchecked))
    summary = f"{run_name}: {verdict.value.replace('_', ' ')} ({tally(checks)})"
    if unchecked:
        summary += f". No checks yet: {', '.join(unchecked)}"
    qa_report.write_index(out, "Run QA", NOTES, summary,
                          pages=qa_report.Pages("Stage reports", pages))
    return checks


def _report_folder(run: Run, out: Path) -> Path:
    """``out``, once it is safe to write to: new, empty, or a report folder the suite made. Reusing
    another run's drops that run's checks. The young-plot step's checks are copied in."""
    mark, name = out / CHECKED_RUN, str(run.dir.resolve())
    if out.resolve().is_relative_to(run.dir.resolve()):
        raise ValueError(f"{out} is inside the run folder: use a folder outside it, or leave --out "
                         f"out for {run.dir / QA}")
    if out.exists() and not mark.exists() and any(out.iterdir()):
        raise ValueError(f"{out} already holds files that are not a QA report: use a new folder")
    out.mkdir(parents=True, exist_ok=True)
    if any((out / stage.value).is_symlink() for stage in Stage):
        raise ValueError(f"{out} holds a link where a stage's report goes: use a new folder")
    if mark.exists() and mark.read_text().strip() != name:
        for stage in Stage:
            _drop(out / stage.value, stage)
    mark.write_text(name + "\n")
    shutil.rmtree(out / YOUNG_PLOTS, ignore_errors=True)
    young = run.dir / QA / YOUNG_PLOTS / CHECKS
    if young.exists():
        (out / YOUNG_PLOTS).mkdir()
        shutil.copyfile(young, out / YOUNG_PLOTS / CHECKS)
    return out


def write(run_dir: Path, out: Path | None = None, stages: list[Stage] | None = None) -> list[Check]:
    """Check ``stages`` (default: all) of ``run_dir`` into ``out`` (default: its ``qa/``), then the
    run's page over every stage checked so far. The checks on that page."""
    run, limits = Run(run_dir), load_limits()
    own = run.dir / QA
    out = own if out is None or Path(out).resolve() == own.resolve() else _report_folder(run, Path(out))
    for stage in stages or list(Stage):
        folder = out / stage.value
        checks = evaluate(run, stage, limits)
        _drop(folder, stage)
        write_checks(folder, checks)
        if stage in STAGE_TABLES:
            _write_stage_report(run, stage, folder, checks)
    return write_page(out, run.dir.resolve().name)


def after_stage(run_dir: Path, stage: Stage) -> None:
    """Check the stage that just ended. Never raises: a finished stage is not lost to its QA. The
    checks of this stage and later ones go first, so none describes what is no longer there."""
    try:
        qa = Path(run_dir) / QA
        for old in list(Stage)[list(Stage).index(stage):]:
            _drop(qa / old.value, old)
        for name in (CHECKS, qa_report.INDEX):
            (qa / name).unlink(missing_ok=True)
        report(write(run_dir, stages=[stage]), stage)
    except Exception:  # noqa: BLE001 - reported, with the stage's results already on disk
        log.exception("qa: the %s checks could not be written", stage)


def report(checks: list[Check], stage: Stage | None = None) -> None:
    """Log the tally, each check that warns or fails, and the names of those not checked."""
    shown = [c for c in checks if stage is None or c.stage == stage]
    log.info("qa: %s", tally(shown))
    for c in shown:
        if c.status in (Status.WARN, Status.FAIL):
            log.warning("qa: %s %s %s = %.4g (%s) %s", c.status.value.upper(), c.stage, c.check,
                        c.value, c.limits, c.note)
    skipped = [f"{c.stage} {c.check}" for c in shown if c.status is Status.NOT_CHECKED]
    if skipped:
        log.info("qa: not checked: %s", ", ".join(skipped))


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--stage", dest="stages", type=Stage, nargs="+", default=None,
                        choices=list(Stage), metavar="STAGE",
                        help="leto, library, schedule, outputs (default: all)")
    parser.add_argument("--out", type=Path, default=None,
                        help="where the reports go (default: <run_dir>/qa)")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a check fails, or when nothing could be checked")


def run_command(args: argparse.Namespace) -> None:
    if not args.run_dir.is_dir():
        sys.exit(f"error: {args.run_dir} is not a run folder")
    try:
        checks = write(args.run_dir, args.out, args.stages)
    except ValueError as e:
        sys.exit(f"error: {e}")
    report(checks)
    found = {c.status for c in checks}
    if args.strict and (Status.FAIL in found or found <= {Status.NOT_CHECKED}):
        sys.exit(1)


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    add_arguments(parser)
    run_command(parser.parse_args(argv))


if __name__ == "__main__":
    main()
