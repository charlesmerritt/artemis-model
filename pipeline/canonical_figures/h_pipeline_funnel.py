"""Figure H: the pipeline funnel, raster repair → LETO → trajectory library → schedule.

Each step's key counts come from the run's own records, one CSV row per (step, measure):

- ``raster_repair``: forest acres added back and improved forest acres, from the repair run
  that ``leto.json`` points to. A sub-state run points at the statewide repair, so the
  counts are its ``county_summaries.csv`` rows for the run's counties (``leto.json``'s
  ``counties``); a repair without that table gives its whole ``summary.json``, and the
  ``scope`` column says so. A run whose ``leto.json`` names no repair (or has no
  ``leto.json``) leaves the step out.
- ``leto``: the planned management units, their acres and the riparian units' share of them.
- ``trajectory_library``: the distinct FVS runs that succeeded (``fvs_cycles.csv.gz``) and the
  mean options per planned unit, the plan's ``library_size`` (what the annealer chose from),
  or, in a plan without it, the unit's rows in ``library.csv``.
"""

from __future__ import annotations

import json

import pandas as pd
from matplotlib.figure import Figure

from pipeline import run
from pipeline.canonical_figures import CanonicalFigure, FigureInputs, MissingFigureInput, style

COUNTY_SUMMARIES = "county_summaries.csv"         # the repair's per-county summaries
REPAIR_MEASURES = ("added_back_acres", "improved_forest_acres")
COLUMNS = ["step", "measure", "value", "scope"]
RUN = "run"
RIPARIAN = "riparian"


def _rows(step: str, values: dict[str, float], scope: str) -> list[dict]:
    return [{"step": step, "measure": m, "value": float(v), "scope": scope}
            for m, v in values.items()]


def _repair(inputs: FigureInputs) -> list[dict]:
    """The repair step's rows, or none when the run was built without a repair."""
    record_path = inputs.run_dir / run.LETO_RECORD
    if not record_path.exists():
        return []
    record = json.loads(record_path.read_text())
    if not record.get("repair"):
        return []
    repair = inputs.run_dir / record["repair"]["path"]
    by_county = repair / COUNTY_SUMMARIES
    if by_county.exists():
        counties = pd.read_csv(by_county, dtype={"county_fips": str})
        ours = set(record.get("counties", {}))
        missing = ours - set(counties["county_fips"])
        if missing:
            raise MissingFigureInput(f"figure H: the repair's {by_county} has no row for the "
                                     f"run's counties {sorted(missing)}")
        rows = counties[counties["county_fips"].isin(ours)]
        values = {m: rows[m].sum() for m in REPAIR_MEASURES}
        scope = f"run counties ({len(rows)} of {len(counties)})"
    else:
        summary_path = repair / run.SUMMARY
        if not summary_path.exists():
            raise MissingFigureInput(f"figure H needs the repair summary {summary_path} "
                                     f"that {record_path} points to")
        summary = json.loads(summary_path.read_text())
        values = {m: summary[m] for m in REPAIR_MEASURES}
        scope = f"whole repair ({len(summary.get('counties', []))} counties)"
    return _rows("raster_repair", values, scope)


def _leto(plan: pd.DataFrame) -> list[dict]:
    acres = plan["acres"].sum()
    riparian = plan.loc[plan["unit_class"] == RIPARIAN, "acres"].sum()
    return _rows("leto", {"management_units": len(plan), "unit_acres": acres,
                          "riparian_acres_pct": 100 * riparian / acres}, RUN)


def _options_per_unit(inputs: FigureInputs) -> pd.Series:
    if "library_size" in inputs.plan:
        return inputs.plan["library_size"]
    library = pd.read_csv(inputs.run_dir / run.LIBRARY, usecols=["unit_id"], dtype=str)
    return library["unit_id"].value_counts().reindex(inputs.plan["unit_id"], fill_value=0)


def _library(inputs: FigureInputs) -> list[dict]:
    runs = pd.read_csv(inputs.run_dir / run.CYCLES, usecols=["run_hash"], dtype=str)
    return _rows("trajectory_library", {"fvs_runs": runs["run_hash"].nunique(),
                                        "options_per_unit_mean": _options_per_unit(inputs).mean()},
                 RUN)


def funnel(inputs: FigureInputs) -> pd.DataFrame:
    """Each pipeline step's key counts: step, measure (its unit in the name), value, scope."""
    return pd.DataFrame([*_repair(inputs), *_leto(inputs.plan), *_library(inputs)],
                        columns=COLUMNS)


def draw(frame: pd.DataFrame) -> Figure:
    fig = Figure(figsize=(style.WIDTH, style.PANEL_HEIGHT))
    ax = fig.subplots()
    ax.set_axis_off()
    fig.suptitle("Pipeline funnel", x=0.01, ha="left", fontsize=style.TITLE_SIZE)
    return fig


FIGURE = CanonicalFigure(
    "h_pipeline_funnel",
    "Pipeline funnel: raster repair, LETO management units, the FVS trajectory library and the "
    "schedule, with each step's key counts from the run's records.",
    funnel, draw)
