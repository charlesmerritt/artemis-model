"""Figure J, the initial-state check: the model's forest area and growing stock against FIA's.

Per run county, the model's forest area is its planned units' acres and its growing stock the
inventory year's (cycle 0) ``MCuFt × acres`` from the trajectory table; FIA's are its EVALID
county rows (`evalid.county_estimates`), with their sampling errors. A county with no EVALID
row (Florida's Broward has no forest plot) is ``no_fia_estimate``: no FIA value, never 0.
"""

from __future__ import annotations

import pandas as pd
from matplotlib.figure import Figure

from pipeline.canonical_figures import CanonicalFigure, FigureInputs, counties, evalid, style
from pipeline.fia_evalid import Attribute

ATTRIBUTES = (Attribute.FOREST_AREA, Attribute.GROWING_STOCK)


def initial_state(inputs: FigureInputs) -> pd.DataFrame:
    """Per run county, and per state the run covers whole: model and FIA forest area (ac) and
    growing stock (M ft³), with FIA's sampling errors (`evalid.comparison`)."""
    unit_county = counties.run_counties(inputs.plan).set_axis(inputs.plan["unit_id"])
    start = inputs.table[inputs.table["cycle"] == inputs.table["cycle"].min()]
    model = pd.DataFrame({
        "model_forest_area_acres": inputs.plan["acres"].groupby(unit_county.values).sum(),
        "model_growing_stock_mcuft": start["standing_mcuft"].groupby(
            start["unit_id"].map(unit_county).values).sum() / evalid.CUFT_PER_MCUFT})
    return evalid.comparison(model, evalid.run_evalid(inputs), ATTRIBUTES)


PANELS = (("forest_area", "acres", "forest area, ac"),        # (column name, unit, axis)
          ("growing_stock", "mcuft", "growing stock, M ft³"))


def _subtitle(frame: pd.DataFrame) -> str:
    rows = frame[frame["geography"] == "county"]
    missing = int((rows["fia_status"] == evalid.FiaStatus.NO_FIA_ESTIMATE).sum())
    line = f"{len(rows)} counties" + (f", {missing} without an FIA estimate" if missing else "")
    states = frame[frame["geography"] == "state"]
    if states.empty:
        return line + ("\nNo state comparison: the run covers part of a state, and FIA's "
                       "state estimate is for the whole state")
    gaps = [f"{label.split(',')[0]} {_gap(states, name, unit)}" for name, unit, label in PANELS]
    return line + (f"\nState: model {', '.join(gaps)} vs FIA "
                   f"(eval group {';'.join(states['fia_eval_grp'])})")


def _gap(states: pd.DataFrame, name: str, unit: str) -> str:
    model, fia = states[f"model_{name}_{unit}"].sum(), states[f"fia_{name}_{unit}"].sum()
    se = (states[f"fia_{name}_se_{unit}"] ** 2).sum() ** 0.5
    return f"{100 * (model / fia - 1):+.1f}% (FIA ± {100 * se / fia:.1f}%)"


def draw(frame: pd.DataFrame) -> Figure:
    fig = Figure(figsize=(style.WIDTH, style.WIDTH * 0.5))
    axes = fig.subplots(1, 2)
    counties_ = frame[frame["geography"] == "county"]
    states = frame[frame["geography"] == "state"]
    for ax, (name, unit, label) in zip(axes, PANELS, strict=True):
        model, fia, se = (f"model_{name}_{unit}", f"fia_{name}_{unit}", f"fia_{name}_se_{unit}")
        for rows, marker, color, what in ((counties_, "o", style.CATEGORICAL[0], "county"),
                                          (states, "D", style.REFERENCE, "state")):
            rows = rows[(rows[fia] > 0) & (rows[model] > 0)]
            if rows.empty:
                continue
            low = rows[[se, fia]].min(axis=1).where(rows[se] < rows[fia], rows[fia] * 0.99)
            ax.errorbar(rows[fia], rows[model], xerr=[low, rows[se]], fmt=marker, color=color,
                        markersize=4 if what == "county" else 6, capsize=2, elinewidth=0.8,
                        label=f"{what} (FIA ± 1 SE)")
        shown = frame[[model, fia]].to_numpy().ravel()
        shown = shown[shown > 0]
        if shown.size:
            ends = [shown.min() / 1.5, shown.max() * 1.5]
            ax.plot(ends, ends, color=style.BASELINE, linewidth=1, label="model = FIA")
        ax.set_xscale("log")
        ax.set_yscale("log")
        ax.set_xlabel(f"FIA {label}")
        ax.set_ylabel(f"model {label}")
        ax.legend(loc="upper left")
    fig.suptitle("Initial state: model against FIA by county and for the state", x=0.01,
                 ha="left", fontsize=style.TITLE_SIZE)
    fig.text(0.01, 0.92, _subtitle(frame), ha="left", va="top", fontsize=style.SUBTITLE_SIZE,
             color=style.INK_SECONDARY)
    fig.text(0.01, 0.01, evalid.DEFINITION_GAP, fontsize=style.TICK_SIZE,
             color=style.INK_SECONDARY)
    fig.tight_layout(rect=(0, 0.04, 1, 0.84))
    return fig


FIGURE = CanonicalFigure(
    "j_initial_state",
    "Initial-state check: the model's forest area and growing stock against FIA's, by county "
    "and for the state, with FIA's sampling error. A state is compared only when the run "
    "covers all of it: part of a state against FIA's whole-state estimate is meaningless. "
    "FVS merchantable ft³ and FIA growing stock are different measures.",
    initial_state, draw)
