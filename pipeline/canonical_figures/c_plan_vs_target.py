"""Figure C: planned harvest against the TPO target per cycle, in total and per owner group.

The harvest is ``plan.csv.gz``'s ``cuft_cycle_<c>`` summed per owner group; the target is the
deviation file's state-owner-group rows (`outputs_stage.owner_targets`). Both are per year:
the cycle's volume / the projection's cycle length, in million ft³. The ``Run total`` rows
sum the owner groups.
"""

from __future__ import annotations

import pandas as pd
from matplotlib.figure import Figure
from matplotlib.lines import Line2D

from pipeline import outputs_stage
from pipeline.canonical_figures import CanonicalFigure, FigureInputs, MissingFigureInput, style

RUN_TOTAL = "Run total"
CUFT_PER_MCUFT = 1e6
CYCLE_COLUMN = "cuft_cycle_"


def _per_cycle(frame: pd.DataFrame, value: str) -> pd.DataFrame:
    """``frame`` (owner_group, cycle, value) with the run total's rows added."""
    total = frame.groupby("cycle", as_index=False)[value].sum().assign(owner_group=RUN_TOTAL)
    return pd.concat([total, frame], ignore_index=True)


def plan_vs_target(inputs: FigureInputs) -> pd.DataFrame:
    """Per owner group (and the run total) and cycle: planned harvest and target, M ft³/yr."""
    targets = outputs_stage.owner_targets(inputs.run_dir)
    if targets is None:
        raise MissingFigureInput(f"figure C needs the schedule's {outputs_stage.DEVIATION} "
                                 f"in {inputs.run_dir}")
    cols = [c for c in inputs.plan.columns if c.startswith(CYCLE_COLUMN)]
    harvest = (inputs.plan.groupby("owner_group")[cols].sum().reset_index()
               .melt(id_vars="owner_group", var_name="cycle", value_name="harvest_cuft"))
    harvest["cycle"] = harvest["cycle"].str.removeprefix(CYCLE_COLUMN).astype(int)
    out = _per_cycle(harvest, "harvest_cuft").merge(
        _per_cycle(targets, "target_cuft"), on=["owner_group", "cycle"], how="left")
    years = inputs.table.groupby("cycle")["calendar_year"].first()
    per_year = inputs.cycle_years * CUFT_PER_MCUFT
    out = pd.DataFrame({
        "owner_group": out["owner_group"], "cycle": out["cycle"],
        "calendar_year": out["cycle"].map(years).astype(int),
        "harvest_mcuft_per_yr": out["harvest_cuft"] / per_year,
        "target_mcuft_per_yr": out["target_cuft"] / per_year})
    order = [RUN_TOTAL, *style.owner_group_colors(harvest["owner_group"])]
    out["owner_group"] = pd.Categorical(out["owner_group"], categories=order, ordered=True)
    return out.sort_values(["owner_group", "cycle"]).astype({"owner_group": str})


def _subtitle(rows: pd.DataFrame) -> str:
    target = rows["target_mcuft_per_yr"].sum(min_count=1)
    if pd.isna(target) or target == 0:
        return "no TPO target"
    deviation = 100 * (rows["harvest_mcuft_per_yr"].sum() / target - 1)
    return f"horizon total {deviation:+.1f}% vs target"


def draw(frame: pd.DataFrame) -> Figure:
    panels = list(dict.fromkeys(frame["owner_group"]))
    colors = {RUN_TOTAL: style.TOTAL, **style.owner_group_colors(panels[1:])}
    fig = Figure(figsize=(style.WIDTH, style.PANEL_HEIGHT * 1.25))
    axes = fig.subplots(1, len(panels), squeeze=False)[0]
    for ax, panel in zip(axes, panels):
        rows = frame[frame["owner_group"] == panel]
        width = 0.7 * rows["calendar_year"].diff().median() if len(rows) > 1 else 3.5
        ax.bar(rows["calendar_year"], rows["harvest_mcuft_per_yr"], width=width,
               color=colors[panel])
        ax.plot(rows["calendar_year"], rows["target_mcuft_per_yr"], color=style.REFERENCE,
                linestyle="--", linewidth=1.4, drawstyle="steps-mid")
        ax.set_title(panel, fontsize=style.LABEL_SIZE, fontweight="bold", pad=16)
        ax.text(0, 1.02, _subtitle(rows), transform=ax.transAxes, fontsize=style.TICK_SIZE,
                color=style.INK_SECONDARY)
        ax.set_xlabel("cycle start year")
    axes[0].set_ylabel("M ft³/yr")
    fig.suptitle("Planned harvest and TPO target per cycle", x=0.01, ha="left",
                 fontsize=style.TITLE_SIZE)
    fig.legend(handles=[Line2D([], [], color=style.REFERENCE, linestyle="--",
                               label="TPO target; bars: planned harvest")], loc="upper right")
    fig.tight_layout(rect=(0, 0, 1, 0.93))
    return fig


FIGURE = CanonicalFigure(
    "c_plan_vs_target",
    "Planned harvest against the TPO target per cycle (M ft³/yr), in total and per owner group.",
    plan_vs_target, draw)
