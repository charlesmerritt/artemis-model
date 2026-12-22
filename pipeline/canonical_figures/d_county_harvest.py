"""Figure D: mean annual planned harvest by county, a choropleth over the run's counties.

A county's harvest is ``plan.csv.gz``'s ``cuft_cycle_<c>`` summed over its units and the
horizon, per year: ÷ (cycles × the projection's cycle length), in million ft³. The counties
sum to the plan's total. Outlines come from `counties`.
"""

from __future__ import annotations

import pandas as pd
from matplotlib.colors import Normalize
from matplotlib.figure import Figure

from pipeline.canonical_figures import CanonicalFigure, FigureInputs, counties, style

CUFT_PER_MCUFT = 1e6


def county_harvest(inputs: FigureInputs) -> pd.DataFrame:
    """Per run county: its name, outline and mean annual planned harvest (M ft³/yr)."""
    n_cycles = sum(c.startswith(counties.CYCLE_COLUMN) for c in inputs.plan.columns)
    harvest = counties.planned_harvest(inputs.plan) / (
        n_cycles * inputs.cycle_years * CUFT_PER_MCUFT)
    frame = harvest.rename("harvest_mcuft_per_yr").reset_index()
    return counties.with_outlines(frame, inputs.grid.crs)


def draw(frame: pd.DataFrame) -> Figure:
    values = frame["harvest_mcuft_per_yr"]
    return counties.county_map(
        frame, values, style.SEQUENTIAL, Normalize(0, max(values.max(), 1e-9)),
        title="Mean annual planned harvest by county", label="M ft³/yr",
        subtitle=f"{len(frame)} counties, run total {values.sum():,.2f} M ft³/yr")


FIGURE = CanonicalFigure(
    "d_county_harvest",
    "Mean annual planned harvest by county over the horizon (M ft³/yr).",
    county_harvest, draw)
