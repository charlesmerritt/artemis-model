"""Timberland: which forest may be harvested, judged by a pixel's plot (ADR 0006).

A plot is timberland when its dominant condition (:func:`pipeline.leto_attributes.dominant_conditions`:
the largest forest condition, ``CONDID`` breaking ties) has site class 1-6, and its forest type
is not a non-timber forest type (mangrove, melaleuca, palms). FIA's ``RESERVCD`` is not read:
reserved status describes the land, and the owner class is ARTEMIS's one authority on land.

Forest that is not timberland stays forest; LETO gives it its own parent stands and units of
unit class ``non_timberland``, which only grow. A plot this test cannot judge (no COND row, no
forest condition, a dominant condition without a site class) stops the run.

``ForestEligibility.ALL_FOREST`` treats every plot as timberland, reproducing runs made before
the rule.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

import pandas as pd

from pipeline import leto_attributes as la
from pipeline.ids import as_id_series

PRODUCTIVE_SITE_CLASSES = range(1, 7)          # SITECLCD 1-6: at least 20 ft³/ac/yr
COND_COLUMNS = "CONDID, COND_STATUS_CD, CONDPROP_UNADJ, SITECLCD"


class ForestEligibility(StrEnum):
    """Which forest may take a harvest prescription."""

    ALL_FOREST = "all_forest"                  # every forest pixel: runs before ADR 0006
    TIMBERLAND = "timberland"                  # FIA's productivity test on the plot


class Timber(StrEnum):
    """A plot's (and so a pixel's) standing under the rule."""

    TIMBERLAND = "timberland"
    NON_TIMBERLAND = "non_timberland"


class MissingTimberlandPlots(ValueError):
    """Plots the timberland rule cannot judge: no COND row, no forest condition or no site class."""


@dataclass(frozen=True)
class TimberlandPolicy:
    eligibility: ForestEligibility
    non_timber_forest_types: frozenset[int]

    @classmethod
    def from_config(cls, spec: dict) -> TimberlandPolicy:
        try:
            eligibility = ForestEligibility(spec["policy"])
        except ValueError:
            allowed = ", ".join(e.value for e in ForestEligibility)
            raise ValueError(f"forest_eligibility.policy {spec['policy']!r} is not one of: "
                             f"{allowed}") from None
        return cls(eligibility, frozenset(int(t) for t in spec["non_timber_forest_types"]))

    def record(self) -> dict:
        return {"policy": self.eligibility.value,
                "non_timber_forest_types": sorted(self.non_timber_forest_types)}


def plot_timber(cond: pd.DataFrame, forest_types: pd.Series, policy: TimberlandPolicy) -> pd.Series:
    """Each plot's :class:`Timber`, indexed like ``forest_types`` (PLT_CN -> FORTYPCD).

    ``cond`` holds the plots' COND rows with ``PLT_CN`` and :data:`COND_COLUMNS`.
    """
    plots = as_id_series(pd.Series(forest_types.index), column="PLT_CN")
    if policy.eligibility is ForestEligibility.ALL_FOREST:
        return pd.Series(Timber.TIMBERLAND, index=forest_types.index, dtype=object)
    dominant = la.dominant_conditions(cond).set_index("PLT_CN")["SITECLCD"]
    unjudged = sorted(set(plots) - set(dominant.index))
    if unjudged:
        raise MissingTimberlandPlots(f"{len(unjudged)} plots have no forest condition in COND: "
                                     f"{unjudged[:10]}")
    site = pd.to_numeric(dominant.reindex(plots), errors="coerce")
    no_site = sorted(site.index[site.isna()])
    if no_site:
        raise MissingTimberlandPlots(f"{len(no_site)} plots' dominant condition has no site class "
                                     f"(SITECLCD): {no_site[:10]}")
    productive = site.isin(PRODUCTIVE_SITE_CLASSES).to_numpy()
    timber_type = ~pd.Series(forest_types.to_numpy()).isin(policy.non_timber_forest_types).to_numpy()
    out = [Timber.TIMBERLAND if ok else Timber.NON_TIMBERLAND for ok in productive & timber_type]
    return pd.Series(out, index=forest_types.index, dtype=object)
