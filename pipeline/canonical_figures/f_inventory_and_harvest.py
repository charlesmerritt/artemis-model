"""Figure F: standing inventory and harvest over the horizon, on a shared time axis.

Both come from the trajectory table: the inventory is ``MCuFt × acres`` summed over the
planned units per cycle, the harvest is the cycle's removals / the projection's cycle length.
Volumes are in million ft³. Cycle 0 is the initial state, so it has no harvest.

FIA's growing stock is marked at the inventory year (cycle 0): the state rows of the EVALID
tables of the run's states (`pipeline.canonical_figures.evalid`), never a sum of county rows.
It is the state's whole forest land, so a run over part of a state starts below it. FVS
merchantable ft³ and FIA growing stock are different measures (:data:`DEFINITION_GAP`).
"""

from __future__ import annotations

import pandas as pd
from matplotlib.figure import Figure

from pipeline.canonical_figures import CanonicalFigure, FigureInputs, evalid, style
from pipeline.fia_evalid import Attribute

CUFT_PER_MCUFT = 1e6


def inventory_and_harvest(inputs: FigureInputs) -> pd.DataFrame:
    """Per cycle: the standing inventory (M ft³) and the harvest (M ft³/yr)."""
    per_cycle = inputs.table.groupby("cycle").agg(
        calendar_year=("calendar_year", "first"), standing=("standing_mcuft", "sum"),
        removed=("removed_cuft", "sum")).reset_index()
    harvest = per_cycle["removed"] / (inputs.cycle_years * CUFT_PER_MCUFT)
    fia = evalid.state_total(evalid.run_evalid(inputs), Attribute.GROWING_STOCK)
    start = per_cycle["cycle"] == 0                 # the inventory year: FIA's point

    def at_start(value) -> pd.Series:
        return pd.Series(value, index=start.index).where(start)

    return pd.DataFrame({
        "cycle": per_cycle["cycle"], "calendar_year": per_cycle["calendar_year"].astype(int),
        "inventory_mcuft": per_cycle["standing"] / CUFT_PER_MCUFT,
        "harvest_mcuft_per_yr": harvest.where(~start),
        "fia_growing_stock_mcuft": at_start(fia.estimate / CUFT_PER_MCUFT),
        "fia_se_mcuft": at_start(fia.se / CUFT_PER_MCUFT),
        "fia_se_pct": at_start(fia.se_pct), "fia_eval_grp": at_start(fia.eval_grp)})


DEFINITION_GAP = ("The model's inventory is FVS merchantable ft³; FIA growing stock is the "
                  "bole volume of growing-stock trees ≥ 5 in d.b.h. The two are not the same "
                  "measure.")


def _subtitle(frame: pd.DataFrame) -> str:
    point = frame.dropna(subset=["fia_growing_stock_mcuft"]).iloc[0]
    gap = 100 * (point["inventory_mcuft"] / point["fia_growing_stock_mcuft"] - 1)
    return (f"{int(point['calendar_year'])} model inventory {gap:+.1f}% vs FIA growing stock "
            f"(eval group {point['fia_eval_grp']}, ± {point['fia_se_pct']:.1f}% sampling error)")


def draw(frame: pd.DataFrame) -> Figure:
    fig = Figure(figsize=(style.WIDTH, style.PANEL_HEIGHT * 2))
    top, bottom = fig.subplots(2, 1, sharex=True)
    top.plot(frame["calendar_year"], frame["inventory_mcuft"], color=style.TOTAL, marker="o",
             markersize=3.5, label="model: standing inventory")
    fia = frame.dropna(subset=["fia_growing_stock_mcuft"])
    top.errorbar(fia["calendar_year"], fia["fia_growing_stock_mcuft"], yerr=fia["fia_se_mcuft"],
                 color=style.REFERENCE, marker="D", markersize=5, capsize=4, linestyle="none",
                 label="FIA growing stock ± 1 SE")
    top.set_ylabel("standing inventory, M ft³")
    top.set_ylim(bottom=0)
    top.legend(loc="lower right")
    top.text(0, 1.03, _subtitle(frame), transform=top.transAxes, fontsize=style.TICK_SIZE,
             color=style.INK_SECONDARY)
    harvest = frame.dropna(subset=["harvest_mcuft_per_yr"])
    width = 0.7 * harvest["calendar_year"].diff().median() if len(harvest) > 1 else 3.5
    bottom.bar(harvest["calendar_year"], harvest["harvest_mcuft_per_yr"], width=width,
               color=style.TOTAL)
    bottom.set_ylabel("harvest, M ft³/yr")
    bottom.set_xlabel("year (harvest: cycle start year)")
    fig.suptitle("Standing inventory and harvest over the horizon", x=0.01, ha="left",
                 fontsize=style.TITLE_SIZE)
    fig.text(0.01, 0.01, DEFINITION_GAP, fontsize=style.TICK_SIZE, color=style.INK_SECONDARY)
    fig.tight_layout(rect=(0, 0.04, 1, 0.97))
    return fig


FIGURE = CanonicalFigure(
    "f_inventory_and_harvest",
    "Standing inventory (M ft³) and harvest (M ft³/yr) per cycle, with FIA's state growing "
    "stock and its sampling error at the inventory year. The model's FVS merchantable ft³ "
    "and FIA growing stock are different measures.",
    inventory_and_harvest, draw)
