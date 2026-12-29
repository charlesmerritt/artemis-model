"""The bookend add-back method: LANDFIRE 2016/2024 strata and the AlphaEarth S3/S4 gate.

A TreeMap 2022 hole is labelled by the forest evidence LANDFIRE EVT gives at its two
bookend vintages (:func:`stratify_block`; the strata are defined in
:mod:`stratify_treemap_holes`):

    S1 LF2016 "Recently Logged"  -> LF2024 tree
    S2 LF2016 natural tree       -> LF2024 tree
    S3 LF2016 forest evidence    -> LF2024 still non-tree
    S4 no LF2016 evidence        -> LF2024 tree
    S5 neither bookend is tree

S1/S2 are added back outright: the regrowth proves the ground was never converted. S3/S4
are added back only where both fitted AlphaEarth stages pass (:func:`scored_add_back`).
The stages are fitted per state or region (:mod:`classify_holes`), and the scores come from
:mod:`score_holes_statewide` over that region's strata grid
(:mod:`pipeline.s1_initial_state.region_inputs`).

>>> import numpy as np
>>> unconditional_add_back(np.array([1, 2, 3, 4, 5], dtype=np.uint8)).tolist()
[True, True, False, False, False]
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import ndimage

from pipeline.s1_initial_state.stratify_treemap_holes import NON_FIA_TREE_PREFIXES

ACRES_PER_PIXEL = 0.2224
UNCONDITIONAL_STRATA = (1, 2)   # S1, S2: proven by LANDFIRE regrowth, not by the model
CONDITIONAL_STRATA = (3, 4)     # S3, S4: must clear both AlphaEarth stages


@dataclass(frozen=True)
class LegendCodes:
    tree: np.ndarray    # EVT codes that count as FIA-forest tree cover
    logged: np.ndarray  # the three "Recently Logged" classes
    water: int          # the Open Water class code


def legend_code_sets(legend: pd.DataFrame) -> LegendCodes:
    """Integer code sets for the string-based rules in ``stratify_treemap_holes``."""
    names = legend["EVT_NAME"].astype(str)
    life = legend["EVT_LF"].astype(str)
    excluded = np.zeros(len(legend), dtype=bool)
    for prefix in NON_FIA_TREE_PREFIXES:
        excluded |= names.str.startswith(prefix).to_numpy()
    tree = legend.loc[(life == "Tree").to_numpy() & ~excluded, "VALUE"].to_numpy(dtype=np.int64)
    logged = legend.loc[names.str.startswith("Recently Logged").to_numpy(), "VALUE"].to_numpy(
        dtype=np.int64)
    water_rows = legend.loc[names == "Open Water", "VALUE"].to_numpy(dtype=np.int64)
    if water_rows.size != 1:
        raise ValueError(f"expected exactly one Open Water class, found {water_rows.tolist()}")
    return LegendCodes(tree, logged, int(water_rows[0]))


def stratify_block(evt16: np.ndarray, evt24: np.ndarray,
                   codes16: LegendCodes, codes24: LegendCodes) -> np.ndarray:
    """S1-S5 for one block; identical semantics to ``stratify_treemap_holes.stratify``.

    Each vintage is read against its own legend: 2016 supplies the cut evidence (tree
    lifeform and the three ``Recently Logged`` classes), 2024 the regrowth test.
    """
    logged16 = np.isin(evt16, codes16.logged)
    tree16 = np.isin(evt16, codes16.tree)
    tree24 = np.isin(evt24, codes24.tree)
    evidence16 = tree16 | logged16

    out = np.zeros(evt16.shape, dtype=np.uint8)
    out[logged16 & tree24] = 1
    out[tree16 & ~logged16 & tree24] = 2
    out[evidence16 & ~tree24] = 3
    out[~evidence16 & tree24] = 4
    out[~evidence16 & ~tree24] = 5
    return out


def unconditional_add_back(strata: np.ndarray) -> np.ndarray:
    """S1/S2 only: proven by LANDFIRE regrowth at both vintages, not by a model."""
    return np.isin(strata, UNCONDITIONAL_STRATA)


@dataclass(frozen=True)
class GatedScores:
    """A region's fitted Stage A / Stage B thresholds, applied to S3/S4: one pair for the
    region, or a pair per pixel from its zone's model (:meth:`per_zone`)."""

    similarity_threshold: float | np.ndarray
    decision_threshold: float | np.ndarray

    @classmethod
    def per_zone(cls, zone: np.ndarray, gates: dict[int, GatedScores]) -> GatedScores:
        """Each pixel's zone's thresholds; a pixel in no zone, or a zone without a model,
        passes nothing (infinite thresholds)."""
        size = max(int(zone.max()), *gates) + 1 if gates else int(zone.max()) + 1
        similarity, decision = np.full(size, np.inf), np.full(size, np.inf)
        for z, gate in gates.items():
            similarity[z], decision[z] = gate.similarity_threshold, gate.decision_threshold
        return cls(similarity[zone], decision[zone])

    @classmethod
    def from_model_json(cls, path) -> GatedScores:
        model = json.loads(Path(path).read_text())
        return cls(model["similarity_threshold"], model["decision_threshold"])


def scored_add_back(strata: np.ndarray, hole: np.ndarray, scored: np.ndarray,
                    gate: GatedScores, min_acres: float = 5.0) -> np.ndarray:
    """S1/S2 outright, S3/S4 only where both fitted stages pass, then the minimum area.

    ``scored`` is the two-band fixed-point raster :mod:`score_holes_statewide` writes
    (band 1 = probability x SCORE_SCALE, band 2 = (cosine + 1) x SCORE_SCALE), already read
    onto the same grid as ``strata``.
    """
    from pipeline.s1_initial_state.embed_holes import SCORE_SCALE

    probability = scored[0].astype(float) / SCORE_SCALE
    similarity = scored[1].astype(float) / SCORE_SCALE - 1.0
    conditional = (np.isin(strata, CONDITIONAL_STRATA)
                   & (similarity >= gate.similarity_threshold)
                   & (probability >= gate.decision_threshold))
    raw = (unconditional_add_back(strata) | conditional) & hole
    return apply_mmu(raw, min_acres) & hole


def apply_mmu(mask: np.ndarray, min_acres: float) -> np.ndarray:
    """``mask`` without its 8-connected patches smaller than ``min_acres``."""
    labels, _ = ndimage.label(mask, structure=np.ones((3, 3)))
    sizes = np.bincount(labels.ravel())
    keep = np.nonzero(sizes * ACRES_PER_PIXEL >= min_acres)[0]
    return np.isin(labels, keep[keep != 0])
