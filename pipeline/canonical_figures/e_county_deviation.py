"""Figure E: each county's planned harvest against its TPO target over the horizon, in %.

The target is the merged deviation file's county rows (``level == "county"``, written by
`schedule_partition.merge`), summed over the cycles; the volume is ``plan.csv.gz``'s, as in
figure D. Deviation = volume / target − 1. A county without a target (no county row, or a
target of 0, as four Florida counties have) is ``no_target``: no deviation, hatched on the map,
never drawn as 0 %. A deviation file with no county level (a single-landscape ``schedule``
run) gives every county ``no_target`` and the map says so.
"""

from __future__ import annotations

from enum import StrEnum

import pandas as pd
from matplotlib.colors import Normalize
from matplotlib.figure import Figure

from pipeline import outputs_stage
from pipeline.canonical_figures import (CanonicalFigure, FigureInputs, MissingFigureInput,
                                        counties, style)

CUFT_PER_MCUFT = 1e6
COUNTY_LEVEL = "county"
SCALE_QUANTILE = 0.95     # the colour scale spans this quantile of |deviation|: a county with
                          # a tiny target (+565 % in Florida) would wash out the rest


class TargetStatus(StrEnum):
    TPO_TARGET = "tpo_target"         # a positive horizon target: a deviation is drawn
    NO_TARGET = "no_target"           # no county row, or a target of 0: hatched, no deviation


def county_targets(run_dir) -> pd.Series:
    """Horizon target (ft³) per county FIPS: the deviation file's county rows; empty if none."""
    path = run_dir / outputs_stage.DEVIATION
    if not path.exists():
        raise MissingFigureInput(f"figure E needs the schedule's {outputs_stage.DEVIATION} "
                                 f"in {run_dir}")
    dev = pd.read_csv(path, dtype={"county_fips": str})
    if "level" not in dev:
        return pd.Series(dtype=float)
    rows = dev[dev["level"] == COUNTY_LEVEL]
    return rows["target_cuft"].groupby(counties.county_fips(rows["county_fips"])).sum()


def county_deviation(inputs: FigureInputs) -> pd.DataFrame:
    """Per run county: horizon volume and target (M ft³), % deviation and its target status."""
    volume = counties.planned_harvest(inputs.plan)
    target = county_targets(inputs.run_dir).reindex(volume.index)
    has_target = target > 0
    frame = pd.DataFrame({
        "county_fips": volume.index,
        "volume_mcuft": volume.values / CUFT_PER_MCUFT,
        "target_mcuft": target.values / CUFT_PER_MCUFT,
        "deviation_pct": (100 * (volume / target.where(has_target) - 1)).values,
        "target_status": has_target.map({True: TargetStatus.TPO_TARGET.value,
                                         False: TargetStatus.NO_TARGET.value}).values})
    return counties.with_outlines(frame, inputs.grid.crs)


def _subtitle(frame: pd.DataFrame) -> str:
    targeted = frame[frame["target_status"] == TargetStatus.TPO_TARGET]
    if targeted.empty:
        return "No county TPO targets: this run's deviation file has no county level"
    untargeted = len(frame) - len(targeted)
    return (f"median county {targeted['deviation_pct'].median():+.1f}% over the horizon; "
            f"{untargeted} of {len(frame)} counties without a TPO target")


def draw(frame: pd.DataFrame) -> Figure:
    pct = frame["deviation_pct"]
    limit = max(pct.abs().quantile(SCALE_QUANTILE), 1.0) if pct.notna().any() else 1.0
    return counties.county_map(
        frame, pct, style.DIVERGING, Normalize(-limit, limit),        # centred: grey at 0 %
        title="County planned harvest against TPO target over the horizon",
        label="plan vs TPO target (%)", subtitle=_subtitle(frame), no_value="no TPO target")


FIGURE = CanonicalFigure(
    "e_county_deviation",
    "Each county's planned harvest against its TPO target over the horizon (% deviation); "
    "hatched counties have no TPO target.",
    county_deviation, draw)
