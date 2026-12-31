"""LETO's `segment` in Rust, with the signature of `leto_ca.segment`.

The search and greedy kernels moved to `pipeline.s3_management.native_search`.
"""
from __future__ import annotations

import ctypes as C
import math

import numpy as np

from pipeline import leto_ca
from pipeline.leto_ca import SmallStandAction
from pipeline.s3_management.native_search import (  # noqa: F401 - search, greedy_seed: re-exported
    _in,
    _p,
    _struct,
    _z,
    greedy_seed,
    load,
    search,
)

Params = _struct("Params", ["shared_edge_bonus", "convergence", "min_improvement",
                            "max_similarity_difference"],
                 ["block_side", "min_cells", "max_cells", "max_iterations", "eight_neighbors",
                  "merge_similar", "similar_same_forest", "similar_min_edges",
                  "similar_max_passes", "small_action"])


def segment(features_raw, forest_type, ownership, valid_mask, cell_acres, cfg=None, *,
            similarity_raw=None) -> np.ndarray:
    cfg = {**leto_ca.DEFAULT_CFG, **(cfg or {})}
    names, weights = list(features_raw), cfg["variable_weights"]
    std = np.stack([np.where(valid_mask, np.nan_to_num(leto_ca.robust_standardize(
        features_raw[n], valid_mask, cfg["standardization_clip"])[0], nan=0.0), 0.0)
        for n in names]).astype(np.float32)
    gate = cfg["similar_merge_max_similarity_difference"]
    name = cfg["similar_merge_similarity_name"]
    source = similarity_raw if similarity_raw is not None else dict(zip(names, std))
    if name not in source:
        gate = None
    min_cells = max(1, math.ceil(cfg["minimum_stand_acres"] / cell_acres))
    params = Params(
        shared_edge_bonus=cfg["shared_edge_bonus"], convergence=cfg["convergence_threshold"],
        min_improvement=cfg["minimum_score_improvement"],
        max_similarity_difference=math.inf if gate is None else gate,
        block_side=max(1, round(math.sqrt(leto_ca.seed_cells(cfg["initial_seed_acres"],
                                                             cell_acres)))),
        min_cells=min_cells, max_cells=max(min_cells, int(cfg["maximum_stand_acres"] / cell_acres)),
        max_iterations=cfg["maximum_iterations"], eight_neighbors=cfg["use_eight_neighbors"],
        merge_similar=cfg["merge_similar_stands"],
        similar_same_forest=cfg["similar_merge_require_same_fortypcd"],
        similar_min_edges=cfg["similar_merge_min_shared_edges"],
        similar_max_passes=cfg["similar_merge_max_passes"],
        small_action={SmallStandAction.FORCE_MERGE: 1, SmallStandAction.DELETE: 2}.get(
            SmallStandAction(cfg["remaining_small_stand_action"]), 0))
    forest = _in(np.where(valid_mask, forest_type, 0), np.int32)
    valid, owner = _in(valid_mask, np.uint8), _in(ownership, np.int16)
    similarity = _in(source.get(name, np.zeros(forest.shape)), np.float64)
    w = _in([weights[n] for n in names], np.float64)
    labels = np.empty(forest.shape, dtype=np.int32)
    load().artemis_segment(_z(forest.shape[0]), _z(forest.shape[1]), _z(len(names)), _p(valid),
                         _p(forest), _p(owner), _p(std), _p(w), C.c_double(weights["FORTYPCD"]),
                         _p(similarity), C.byref(params), _p(labels))
    return labels
