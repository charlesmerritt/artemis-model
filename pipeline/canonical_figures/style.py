"""The canonical figures' look, defined once: palette, inks, font and sizes.

A lab template replaces this module and nothing else. The values are the dataviz skill's
validated reference palette (light mode, on a white surface). Owner groups take the first
categorical slots in a fixed order, so a run without one group does not repaint the others;
the first three slots also pass the all-pairs colour-vision checks, so they stay apart on
maps and small multiples. Magnitudes (volume) use one green hue light to dark; signed
deviations use blue and red with a grey midpoint. Every figure draws inside :data:`RC`,
which sets the font, inks, surface and grid, so a figure function sets only its data.
"""

from __future__ import annotations

from cycler import cycler
from matplotlib.colors import LinearSegmentedColormap

SURFACE = "#ffffff"                     # the chart surface
INK = "#191919"                         # titles, values
INK_SECONDARY = "#666666"               # subtitles, axis titles, ticks, legends
GRID = "#e7e7e7"                        # hairline gridlines
BASELINE = "#c2c2c2"                    # axes
NEUTRAL = "#efefef"                     # the diverging midpoint; "no data"
REFERENCE = INK                         # a target or reference line drawn over the data
TOTAL = INK_SECONDARY                   # an all-groups total, never an owner group's hue

CATEGORICAL = ("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2",
               "#ec4647")
OWNER_GROUP_ORDER = ("Private", "Federal (NF)", "Other public")   # config/tpo_targets.yaml's

SEQUENTIAL = LinearSegmentedColormap.from_list(                    # volume: one green hue
    "volume", ["#e3f3e5", "#a6d9ad", "#5bb86a", "#008a17", "#00611a", "#003d10"])
DIVERGING = LinearSegmentedColormap.from_list(                     # below / above, grey at 0
    "deviation", ["#1757ac", "#6aabf1", NEUTRAL, "#f08a8a", "#dc3c3d"])
OWNER_CLASS_GROUP = ("#257de0", "#6a4ce2", "#00b894", "#a6a6a6")   # family, corporate, public,
                                                                  # other: ownership.OwnerClassGroup
FAMILY = ("#a6a6a6", "#5bb86a", "#00611a")  # prescription families: none, thin, regeneration

FONT = "DejaVu Sans"                    # ships with matplotlib: the same glyphs everywhere
TITLE_SIZE, SUBTITLE_SIZE, LABEL_SIZE, TICK_SIZE = 13, 9.5, 9, 8
WIDTH = 10.0                            # inches: a 16:9 slide's content width
PANEL_HEIGHT = 3.0
DPI = 200

RC = {
    "font.family": FONT, "font.size": LABEL_SIZE, "text.color": INK,
    "figure.facecolor": SURFACE, "axes.facecolor": SURFACE, "savefig.facecolor": SURFACE,
    "figure.dpi": DPI, "savefig.dpi": DPI,
    "axes.edgecolor": BASELINE, "axes.labelcolor": INK_SECONDARY, "axes.labelsize": LABEL_SIZE,
    "axes.titlesize": LABEL_SIZE, "axes.titlecolor": INK, "axes.titlelocation": "left",
    "axes.spines.top": False, "axes.spines.right": False,
    "axes.grid": True, "axes.grid.axis": "y", "axes.axisbelow": True,
    "grid.color": GRID, "grid.linewidth": 0.6,
    "xtick.color": INK_SECONDARY, "ytick.color": INK_SECONDARY,
    "xtick.labelsize": TICK_SIZE, "ytick.labelsize": TICK_SIZE,
    "legend.frameon": False, "legend.fontsize": TICK_SIZE,
    "axes.prop_cycle": cycler(color=CATEGORICAL),
}


def owner_group_colors(groups) -> dict[str, str]:
    """Each of ``groups``' fixed hue, in the fixed order: the known owner groups, then any
    other by name in the slots after them.

    >>> owner_group_colors(["Other public", "Private"])
    {'Private': '#257de0', 'Other public': '#00b894'}
    """
    present = set(groups)
    order = [*OWNER_GROUP_ORDER, *sorted(present - set(OWNER_GROUP_ORDER))]
    return {g: CATEGORICAL[i] for i, g in enumerate(order) if g in present}
