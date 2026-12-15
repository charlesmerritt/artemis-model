"""Figure K: the plan's harvest against FIA net growth and removals, by county.

Per run county, the plan's harvest is its mean annual planned harvest over the horizon (as in
figure D), and its first cycle's for the near term; FIA's net growth, removals and harvest
removals on forest land are its EVALID county rows (`evalid.comparison`). The map draws the
harvest/growth ratio on a diverging scale centred at 1: above 1 the plan cuts more than FIA
measures the forest growing. The ratio is defined only where FIA's net growth is positive
(:class:`RatioStatus`); a county where it is not (Florida's panhandle after Hurricane Michael)
or that has no EVALID row (Broward) is its own category on the map, never a number.

A state row, from FIA's own state row, is added only when the run covers the whole state
(`evalid.StateScope`); it is in the CSV and the subtitle, not on the map.
"""

from __future__ import annotations

from enum import StrEnum

import numpy as np
import pandas as pd
from matplotlib.colors import FuncNorm
from matplotlib.figure import Figure

from pipeline.canonical_figures import CanonicalFigure, FigureInputs, counties, evalid, style
from pipeline.fia_evalid import Attribute

ATTRIBUTES = (Attribute.NET_GROWTH, Attribute.REMOVALS, Attribute.HARVEST_REMOVALS)
GROWTH = "fia_net_growth_mcuft_per_yr"


class RatioStatus(StrEnum):
    RATIO = "ratio"                                       # FIA net growth > 0: a ratio
    NET_GROWTH_NOT_POSITIVE = "net_growth_not_positive"   # FIA net growth <= 0: undefined
    NO_FIA_ESTIMATE = "no_fia_estimate"                   # no EVALID row for the county


def harvest_vs_growth(inputs: FigureInputs) -> pd.DataFrame:
    """Per run county (outlined), and per state the run covers whole: the plan's mean annual
    and first-cycle harvest, FIA's net growth and removals (M ft³/yr), and their ratio."""
    cycle_cols = sorted((c for c in inputs.plan.columns if c.startswith(counties.CYCLE_COLUMN)),
                        key=lambda c: int(c.removeprefix(counties.CYCLE_COLUMN)))
    per_year = inputs.cycle_years * evalid.CUFT_PER_MCUFT
    unit_county = counties.run_counties(inputs.plan)
    model = pd.DataFrame({
        "harvest_mcuft_per_yr": counties.planned_harvest(inputs.plan) / (
            len(cycle_cols) * per_year),
        "first_cycle_harvest_mcuft_per_yr": inputs.plan[cycle_cols[0]].groupby(
            unit_county.values).sum() / per_year})
    frame = evalid.comparison(model, evalid.run_evalid(inputs), ATTRIBUTES)
    growth = frame[GROWTH]
    status = pd.Series(RatioStatus.RATIO.value, index=frame.index)
    status[growth <= 0] = RatioStatus.NET_GROWTH_NOT_POSITIVE.value
    status[growth.isna()] = RatioStatus.NO_FIA_ESTIMATE.value
    frame["harvest_to_growth_ratio"] = (frame["harvest_mcuft_per_yr"] / growth).where(
        status == RatioStatus.RATIO)
    frame["ratio_status"] = status
    is_county = frame["geography"] == "county"
    outlined = counties.with_outlines(frame[is_county].drop(columns="county"),
                                      inputs.grid.crs)
    return pd.concat([outlined, frame[~is_county]], ignore_index=True)


SCALE_QUANTILE = 0.95     # the colour scale spans this quantile of a ratio's fold from 1
TINY = 1e-12             # a ratio of 0 is drawn at the scale's low end
FLAGS = {   # a county without a ratio: its legend label, and its phrase in the subtitle
    RatioStatus.NET_GROWTH_NOT_POSITIVE: ("FIA net growth ≤ 0: no ratio",
                                          "with FIA net growth ≤ 0"),
    RatioStatus.NO_FIA_ESTIMATE: ("no FIA estimate", "without an FIA estimate")}


def _subtitle(frame: pd.DataFrame) -> str:
    rows = frame[frame["geography"] == "county"]
    ratio = rows["harvest_to_growth_ratio"].dropna()
    counts = rows["ratio_status"].value_counts()
    line = (f"{len(rows)} counties: median harvest/growth {ratio.median():.2f}, "
            f"{int((ratio > 1).sum())} above 1"
            if len(ratio) else f"{len(rows)} counties, none with a ratio")
    for status, (_label, phrase) in FLAGS.items():
        if counts.get(status.value, 0):
            line += f"; {counts[status.value]} {phrase}"
    states = frame[frame["geography"] == "state"]
    if states.empty:
        return line + ("\nNo state comparison: the run covers part of a state, and FIA's "
                       "state estimate is for the whole state")
    harvest, growth = states["harvest_mcuft_per_yr"].sum(), states[GROWTH].sum()
    ratio = f", ratio {harvest / growth:.2f}" if growth > 0 else ""
    return line + (f"\nState: plan {harvest:,.1f} M ft³/yr against FIA net growth "
                   f"{growth:,.1f}{ratio} (eval group {';'.join(states['fia_eval_grp'])})")


def _log2(x):
    """log2 that maps 0 (a county without harvest) below the scale instead of to -inf."""
    return np.log2(np.maximum(x, TINY))


def draw(frame: pd.DataFrame) -> Figure:
    rows = frame[frame["geography"] == "county"].reset_index(drop=True)
    ratio = rows["harvest_to_growth_ratio"]
    positive = ratio[ratio > 0]
    fold = pd.concat([positive, 1 / positive])
    limit = max(fold.quantile(SCALE_QUANTILE), 2.0) if len(fold) else 2.0
    norm = FuncNorm((_log2, np.exp2), vmin=1 / limit, vmax=limit)       # centred: grey at 1
    fig = counties.county_map(
        rows, ratio.clip(lower=TINY), style.DIVERGING, norm,
        title="Planned harvest against FIA net growth by county",
        subtitle=_subtitle(frame), label="plan harvest / FIA net growth",
        flags={label: rows["ratio_status"] == status for status, (label, _) in FLAGS.items()})
    powers = range(-int(np.log2(limit)), int(np.log2(limit)) + 1)          # ½, 1, 2, ...
    fig.axes[-1].set_yticks([2.0 ** p for p in powers],
                            [f"{2.0 ** p:g}" if p >= 0 else f"1/{2 ** -p}" for p in powers])
    return fig


FIGURE = CanonicalFigure(
    "k_harvest_vs_growth",
    "The plan's mean annual harvest against FIA net growth by county: the harvest/growth "
    "ratio, centred at 1. Counties where FIA net growth is not positive, or with no FIA "
    "estimate, have no ratio. The CSV adds the first cycle's harvest and FIA removals, and "
    "the state's row when the run covers the whole state; part of a state is never compared "
    "with FIA's state estimate. FVS merchantable ft³ and FIA growing stock are different "
    "measures.",
    harvest_vs_growth, draw)
