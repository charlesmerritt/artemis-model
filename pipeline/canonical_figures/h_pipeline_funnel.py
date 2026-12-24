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
- ``schedule``: the plan's harvest over the horizon (Σ ``cuft_cycle_<c>``) and the TPO target
  over it, the deviation file's state owner-group rows (`outputs_stage.owner_targets`), in
  million ft³. Both are recomputed so single-landscape and merged runs read alike.
"""

from __future__ import annotations

import json

import pandas as pd
from matplotlib.figure import Figure
from matplotlib.patches import FancyBboxPatch

from pipeline import outputs_stage, run
from pipeline.canonical_figures import CanonicalFigure, FigureInputs, MissingFigureInput, style

COUNTY_SUMMARIES = "county_summaries.csv"         # the repair's per-county summaries
REPAIR_MEASURES = ("added_back_acres", "improved_forest_acres")
COLUMNS = ["step", "measure", "value", "scope"]
RUN = "run"
CYCLE_COLUMN = "cuft_cycle_"
CUFT_PER_MCUFT = 1e6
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


def _schedule(inputs: FigureInputs) -> list[dict]:
    targets = outputs_stage.owner_targets(inputs.run_dir)
    if targets is None:
        raise MissingFigureInput(f"figure H needs the schedule's {outputs_stage.DEVIATION} "
                                 f"in {inputs.run_dir}")
    cols = [c for c in inputs.plan.columns if c.startswith(CYCLE_COLUMN)]
    measures = {"horizon_harvest_mcuft": inputs.plan[cols].to_numpy().sum() / CUFT_PER_MCUFT}
    if len(targets):                   # part of a survey unit has no owner-group target
        measures["horizon_target_mcuft"] = targets["target_cuft"].sum() / CUFT_PER_MCUFT
    return _rows("schedule", measures, RUN)


def funnel(inputs: FigureInputs) -> pd.DataFrame:
    """Each pipeline step's key counts: step, measure (its unit in the name), value, scope."""
    return pd.DataFrame([*_repair(inputs), *_leto(inputs.plan), *_library(inputs),
                         *_schedule(inputs)], columns=COLUMNS)


STEP_TITLES = {"raster_repair": "Raster repair", "leto": "LETO management units",
               "trajectory_library": "FVS trajectory library", "schedule": "Schedule"}
MEASURE_LABELS = {   # measure -> its line in the step's box
    "added_back_acres": "{:,.0f} ac forest added back",
    "improved_forest_acres": "{:,.0f} ac improved forest",
    "management_units": "{:,.0f} units",
    "unit_acres": "{:,.0f} ac",
    "riparian_acres_pct": "{:.1f}% of acres riparian",
    "fvs_runs": "{:,.0f} distinct FVS runs",
    "options_per_unit_mean": "{:.1f} mean options per unit",
    "horizon_harvest_mcuft": "{:,.1f} M ft³ harvest",
    "horizon_target_mcuft": "{:,.1f} M ft³ TPO target",
}
MARGIN, BOX_GAP = 0.01, 0.035        # axes fractions: the edges, and between boxes (arrows)
TOP_HEIGHT, NARROWING = 0.9, 0.1     # the first box's height; each next box is this much shorter
PAD = 0.012                          # text inset in a box


def _subtitle(frame: pd.DataFrame) -> str:
    values = frame.set_index("measure")["value"]
    target = values.get("horizon_target_mcuft", 0.0)
    if not target:
        return "no TPO target"
    return f"horizon harvest {100 * (values['horizon_harvest_mcuft'] / target - 1):+.1f}% vs target"


def draw(frame: pd.DataFrame) -> Figure:
    steps = list(dict.fromkeys(frame["step"]))
    fig = Figure(figsize=(style.WIDTH, style.PANEL_HEIGHT))
    ax = fig.add_axes((0, 0, 1, 0.82))
    ax.set_axis_off()
    width = (1 - 2 * MARGIN - BOX_GAP * (len(steps) - 1)) / len(steps)
    for i, step in enumerate(steps):
        rows = frame[frame["step"] == step]
        x, height = MARGIN + i * (width + BOX_GAP), TOP_HEIGHT - NARROWING * i
        top = 0.5 + height / 2
        ax.add_patch(FancyBboxPatch((x, 0.5 - height / 2), width, height,
                                    boxstyle="round,pad=0,rounding_size=0.02",
                                    facecolor=style.NEUTRAL, edgecolor=style.BASELINE,
                                    transform=ax.transAxes))
        ax.text(x + PAD, top - 0.05, STEP_TITLES.get(step, step), fontsize=style.LABEL_SIZE,
                fontweight="bold", va="top", transform=ax.transAxes)
        lines = [MEASURE_LABELS.get(m, f"{{:,.2f}} {m}").format(v)
                 for m, v in zip(rows["measure"], rows["value"])]
        ax.text(x + PAD, top - 0.2, "\n".join(lines), fontsize=style.TICK_SIZE, va="top",
                linespacing=1.6, transform=ax.transAxes)
        if rows["scope"].iloc[0] != RUN:
            ax.text(x + PAD, 0.5 - height / 2 + 0.05, f"scope: {rows['scope'].iloc[0]}",
                    fontsize=style.TICK_SIZE - 0.5, color=style.INK_SECONDARY,
                    transform=ax.transAxes)
        if i:
            ax.annotate("", xy=(x, 0.5), xytext=(x - BOX_GAP, 0.5), xycoords=ax.transAxes,
                        arrowprops={"arrowstyle": "-|>", "color": style.INK_SECONDARY})
    fig.suptitle("Pipeline funnel: from raster repair to the schedule", x=0.01, y=0.98,
                 ha="left", fontsize=style.TITLE_SIZE)
    fig.text(0.01, 0.86, _subtitle(frame[frame["step"] == "schedule"]),
             fontsize=style.SUBTITLE_SIZE, color=style.INK_SECONDARY)
    return fig


FIGURE = CanonicalFigure(
    "h_pipeline_funnel",
    "Pipeline funnel: raster repair, LETO management units, the FVS trajectory library and the "
    "schedule, with each step's key counts from the run's records.",
    funnel, draw)
