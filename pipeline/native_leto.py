"""
`leto_ca.segment`'s automaton and merges in Rust, from the standardised features on.

The labels are the Python's to the last cell. LETO visits undersized segments in the order of
`np.argsort`, whose default leaves ties unspecified and to the CPU, so the kernel asks NumPy
for that order instead of sorting itself.
"""

from __future__ import annotations

import ctypes as C
import math

import numpy as np

from pipeline.native import array, load, pointer, size, struct

Params = struct("Params", ["shared_edge_bonus", "convergence", "min_improvement",
                           "max_similarity_difference"],
                ["block_side", "min_cells", "max_cells", "max_iterations", "eight_neighbors",
                 "merge_similar", "similar_same_forest", "similar_min_edges",
                 "similar_max_passes", "small_action"])
SMALL_ACTIONS = {"force_merge": 1, "delete": 2}       # the others keep every segment


@C.CFUNCTYPE(None, C.c_size_t, C.POINTER(C.c_int64), C.POINTER(C.c_int64))
def _numpy_order(n, counts, order):
    np.ctypeslib.as_array(order, (n,))[:] = np.argsort(np.ctypeslib.as_array(counts, (n,)).copy())


def segment(std: dict[str, np.ndarray], forest_type, ownership, valid_mask, cfg: dict, *,
            similarity: dict[str, np.ndarray], cells_per_seed: int, min_cells: int,
            max_cells: int) -> tuple[np.ndarray, int]:
    """The parent-stand labels, and how many segments the ``delete`` action removed."""
    names, weights = list(std), cfg["variable_weights"]
    gate, name = cfg["similar_merge_max_similarity_difference"], cfg["similar_merge_similarity_name"]
    if name not in similarity:
        gate = None
    params = Params(
        shared_edge_bonus=cfg["shared_edge_bonus"], convergence=cfg["convergence_threshold"],
        min_improvement=cfg["minimum_score_improvement"],
        max_similarity_difference=math.inf if gate is None else gate,
        block_side=max(1, int(round(math.sqrt(cells_per_seed)))),
        min_cells=min_cells, max_cells=max_cells, max_iterations=cfg["maximum_iterations"],
        eight_neighbors=cfg["use_eight_neighbors"], merge_similar=cfg["merge_similar_stands"],
        similar_same_forest=cfg["similar_merge_require_same_fortypcd"],
        similar_min_edges=cfg["similar_merge_min_shared_edges"],
        similar_max_passes=cfg["similar_merge_max_passes"],
        small_action=SMALL_ACTIONS.get(str(cfg["remaining_small_stand_action"]), 0))
    valid = array(valid_mask, np.uint8)
    forest = array(np.where(valid_mask, forest_type, 0), np.int32)
    owner = array(np.where(valid_mask, ownership, 0), np.int16)
    raw = array(similarity.get(name, np.zeros(valid.shape)), np.float64)
    features = array(np.stack([std[n] for n in names]), np.float32)
    w = array([weights[n] for n in names], np.float64)
    labels = np.empty(valid.shape, dtype=np.int32)
    deleted = load().artemis_segment(
        size(valid.shape[0]), size(valid.shape[1]), size(len(names)), pointer(valid),
        pointer(forest), pointer(owner), pointer(features), pointer(w),
        C.c_double(weights["FORTYPCD"]), pointer(raw), C.byref(params), _numpy_order,
        pointer(labels))
    return labels, deleted
