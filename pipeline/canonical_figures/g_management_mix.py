"""Figure G: planned acres by owner class group and prescription family.

Each planned unit's ``base_prescription`` takes the ``family`` the regime config declares
for it (`regime_assignment.prescription_families`); a grow-only unit (riparian or
non-timberland) is ``no_management`` whatever its prescription. A planned prescription that
the config does not list stops the figures, naming it. Owners are the ownership layer's owner
classes, grouped (`ownership`): family, corporate, public and other. Every group gets a row
per family, zero included, so the acres sum to the plan's acres per group.
"""

from __future__ import annotations

import pandas as pd
from matplotlib.figure import Figure
from matplotlib.ticker import FuncFormatter

from pipeline.canonical_figures import CanonicalFigure, FigureInputs, ownership, style
from pipeline.s3_management.regime_assignment import (
    CONFIG_PATH, GROW_ONLY_UNIT_CLASSES, PrescriptionFamily, PrescriptionWithoutFamily,
    load_regimes_config, prescription_families,
)

LABELS = {PrescriptionFamily.NO_MANAGEMENT: "No management",
          PrescriptionFamily.COMMERCIAL_THIN: "Commercial thin",
          PrescriptionFamily.REGENERATION_HARVEST: "Regeneration harvest"}
COLORS = dict(zip(PrescriptionFamily, style.FAMILY, strict=True))
LABEL_MIN_SHARE = 6.0                   # % of a bar below which a segment is left unlabelled
LABEL_MIN_WIDTH = 0.05                  # ... and its width below this share of the longest bar


def unit_families(plan: pd.DataFrame) -> pd.Series:
    """Each planned unit's prescription family, grow-only units ``no_management``."""
    families = prescription_families(load_regimes_config())
    unknown = sorted(set(plan["base_prescription"]) - families.keys())
    if unknown:
        raise PrescriptionWithoutFamily(f"figure G: planned prescriptions {unknown} are not in "
                                        f"{CONFIG_PATH.name}, so have no family")
    family = plan["base_prescription"].map({name: f.value for name, f in families.items()})
    return family.mask(plan["unit_class"].isin(GROW_ONLY_UNIT_CLASSES),
                       PrescriptionFamily.NO_MANAGEMENT.value)


def management_mix(inputs: FigureInputs) -> pd.DataFrame:
    """Per owner class group and family: planned acres and their share of the group's."""
    plan = inputs.plan
    groups = ownership.owner_class_groups(plan).rename("owner_class_group")
    acres = plan.groupby([groups, unit_families(plan).rename("family")])["acres"].sum()
    every = pd.MultiIndex.from_product(
        [ownership.present_in_order(groups), [f.value for f in PrescriptionFamily]],
        names=["owner_class_group", "family"])
    out = acres.reindex(every, fill_value=0.0).astype(float).reset_index()
    group_acres = out.groupby("owner_class_group")["acres"].transform("sum")
    out["share_pct"] = 100 * out["acres"] / group_acres.where(group_acres > 0)
    return out


def _acres(value: float, _pos=None) -> str:
    for scale, suffix in ((1e6, "M"), (1e3, "k")):
        if abs(value) >= scale:
            return f"{value / scale:.3g}{suffix}"
    return f"{value:g}"


def _subtitle(frame: pd.DataFrame) -> str:
    total = frame["acres"].sum()
    by_family = frame.groupby("family")["acres"].sum()
    shares = ", ".join(f"{LABELS[f].lower()} {100 * by_family.get(f.value, 0) / total:.0f}%"
                       for f in PrescriptionFamily) if total else "no planned acres"
    return f"{_acres(total)} ac planned: {shares}"


def draw(frame: pd.DataFrame) -> Figure:
    groups = list(dict.fromkeys(frame["owner_class_group"]))[::-1]          # first group on top
    fig = Figure(figsize=(style.WIDTH, 1.2 + 0.7 * len(groups)))
    ax = fig.subplots()
    left = pd.Series(0.0, index=groups)
    min_acres = LABEL_MIN_WIDTH * frame.groupby("owner_class_group")["acres"].sum().max()
    for family in PrescriptionFamily:
        rows = frame[frame["family"] == family.value].set_index("owner_class_group").reindex(groups)
        bars = ax.barh(groups, rows["acres"], left=left, color=COLORS[family], height=0.6,
                       label=LABELS[family])
        labels = [f"{s:.0f}%" if s >= LABEL_MIN_SHARE and a >= min_acres else ""
                  for s, a in zip(rows["share_pct"].fillna(0), rows["acres"], strict=True)]
        ax.bar_label(bars, labels=labels, label_type="center", fontsize=style.TICK_SIZE,
                     color=style.SURFACE if family is PrescriptionFamily.REGENERATION_HARVEST
                     else style.INK)
        left += rows["acres"].to_numpy()
    ax.xaxis.set_major_formatter(FuncFormatter(_acres))
    ax.set_xlabel("planned acres")
    ax.grid(axis="y", visible=False)
    ax.grid(axis="x", visible=True)
    ax.set_title(_subtitle(frame), fontsize=style.SUBTITLE_SIZE, color=style.INK_SECONDARY)
    fig.suptitle("Planned acres by owner class and prescription family", x=0.01, ha="left",
                 fontsize=style.TITLE_SIZE)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.25 - 0.1 / len(groups)), ncols=3)
    fig.tight_layout()
    return fig


FIGURE = CanonicalFigure(
    "g_management_mix",
    "Planned acres by owner class group and prescription family (no management, commercial "
    f"thin, regeneration harvest); riparian units count as no management. {ownership.CAPTION}.",
    management_mix, draw)
