"""Figure B: planned harvest per cycle by owner class group, M ft³/yr.

The plan's ``cuft_cycle_<c>`` summed per owner class group (`ownership`: family, corporate,
public, other), per year: the cycle's volume / the projection's cycle length. TPO sets no
target by owner class, so there is none here; figure C compares with the targets by TPO owner
group. The groups sum to the plan's harvest every cycle.
"""

from __future__ import annotations

import pandas as pd
from matplotlib.figure import Figure

from pipeline.canonical_figures import CanonicalFigure, FigureInputs, ownership, style

CUFT_PER_MCUFT = 1e6
CYCLE_COLUMN = "cuft_cycle_"
COLORS = dict(zip((g.value for g in ownership.OwnerClassGroup), style.OWNER_CLASS_GROUP,
                  strict=True))


def harvest_by_owner_class(inputs: FigureInputs) -> pd.DataFrame:
    """Per owner class group and cycle: planned harvest, M ft³/yr."""
    plan = inputs.plan
    groups = ownership.owner_class_groups(plan).rename("owner_class_group")
    cols = [c for c in plan.columns if c.startswith(CYCLE_COLUMN)]
    out = (plan.groupby(groups)[cols].sum().reset_index()
           .melt(id_vars="owner_class_group", var_name="cycle", value_name="harvest_cuft"))
    out["cycle"] = out["cycle"].str.removeprefix(CYCLE_COLUMN).astype(int)
    years = inputs.table.groupby("cycle")["calendar_year"].first()
    out = pd.DataFrame({
        "owner_class_group": out["owner_class_group"], "cycle": out["cycle"],
        "calendar_year": out["cycle"].map(years).astype(int),
        "harvest_mcuft_per_yr": out["harvest_cuft"] / (inputs.cycle_years * CUFT_PER_MCUFT)})
    order = ownership.present_in_order(groups)
    out["owner_class_group"] = pd.Categorical(out["owner_class_group"], categories=order,
                                              ordered=True)
    return out.sort_values(["owner_class_group", "cycle"]).astype({"owner_class_group": str})


def _subtitle(frame: pd.DataFrame) -> str:
    totals = frame.groupby("owner_class_group", sort=False)["harvest_mcuft_per_yr"].sum()
    if not totals.sum():
        return "no planned harvest"
    shares = ", ".join(f"{g.lower()} {100 * v / totals.sum():.0f}%" for g, v in totals.items())
    return f"share of the horizon's harvest: {shares}"


def draw(frame: pd.DataFrame) -> Figure:
    fig = Figure(figsize=(style.WIDTH, style.PANEL_HEIGHT * 1.4))
    ax = fig.subplots()
    years = sorted(frame["calendar_year"].unique())
    width = 0.7 * (pd.Series(years).diff().median() if len(years) > 1 else 5)
    bottom = pd.Series(0.0, index=years)
    for group in dict.fromkeys(frame["owner_class_group"]):
        rows = frame[frame["owner_class_group"] == group].set_index("calendar_year").reindex(years)
        values = rows["harvest_mcuft_per_yr"].fillna(0)
        ax.bar(years, values, bottom=bottom, width=width, color=COLORS[group], label=group)
        bottom += values
    ax.set_xlabel("cycle start year")
    ax.set_ylabel("M ft³/yr")
    ax.set_title(_subtitle(frame), fontsize=style.SUBTITLE_SIZE, color=style.INK_SECONDARY,
                 loc="left")
    fig.suptitle("Planned harvest per cycle by owner class", x=0.01, ha="left",
                 fontsize=style.TITLE_SIZE)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.2), ncols=4)
    fig.tight_layout()
    return fig


FIGURE = CanonicalFigure(
    "b_harvest_by_owner_class",
    f"Planned harvest per cycle by owner class group (M ft³/yr), no targets. {ownership.CAPTION}.",
    harvest_by_owner_class, draw)
