"""Obata (geepipe ``lastDist``) over a whole region, one Landsat WRS-2 scene at a time.

geepipe calibrates each scene on its own: 1,000 TreeMap 2016 forest points drawn in the
footprint and one reference image from the scene set the IFZ forest statistics. A region
takes one geepipe run per scene that holds part of it (:func:`plan`) and mosaics them.

Scenes overlap. A pixel takes the covering scene whose centre is nearest
(:func:`scene_assignment`), never a union of scenes and never the latest year across them:
calibration decides most of what a scene flags. Florida's same-path overlaps see the very
same images, yet agree on only 12-18% of the pixels either scene flags, so a union would
roughly double the flags in every overlap. The edge between two scenes' calibrations stays
visible; one calibration per pixel is the price.

geepipe runs outside this module (Earth Engine), with ``config/geepipe/scenes-2010-2023.yaml``
as its overlay: ``require_runs`` names the command for each scene a region still needs. :mod:`region_inputs` ``obata`` writes the mosaic into the region
folder, where recipe v5 reads it (:class:`county_improvement.ObataCoverage`).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from rasterio import features
from rasterio.transform import Affine

from pipeline.s1_initial_state.county_improvement import Grid, read_on_grid

NODATA = -9999.0      # geepipe's float32 lastDist nodata: no disturbance, or off the scene
NO_SCENE = 255
YEARS = "2010-2023"   # the overlay window: 2007-2025 imagery dates disturbances 2010-2023
SUFFIX = "MovAvgRange3-mif4-tol3"
OVERLAY = Path(__file__).resolve().parents[2] / "config/geepipe/scenes-2010-2023.yaml"


@dataclass(frozen=True, order=True)
class Scene:
    path: int
    row: int

    def __str__(self) -> str:
        return f"p{self.path}r{self.row}"


@dataclass(frozen=True)
class SceneFootprint:
    scene: Scene
    footprint: object   # shapely geometry in the grid's CRS (EPSG:5070)


@dataclass(frozen=True)
class ScenePlan:
    scenes: list[SceneFootprint]   # index i is assignment value i
    assignment: np.ndarray         # uint8 scene index per pixel, NO_SCENE where none covers
    land_px: list[int]             # land pixels each scene is nearest for
    uncovered_land_px: int


def run_name(scene: Scene) -> str:
    return f"disturbance-{YEARS}-p{scene.path}-r{scene.row}-{SUFFIX}"


def lastdist_path(runs: Path, scene: Scene) -> Path:
    return runs / run_name(scene) / f"lastDist-{YEARS}-p{scene.path}-r{scene.row}-{SUFFIX}.tif"


def scene_assignment(transform: Affine, shape: tuple[int, int], scenes: Sequence[SceneFootprint],
                     block_rows: int = 1024) -> np.ndarray:
    """Index into ``scenes`` of the nearest-centre covering scene per pixel; NO_SCENE if none."""
    if len(scenes) >= NO_SCENE:
        raise ValueError(f"{len(scenes)} scenes do not fit a uint8 assignment")
    height, width = shape
    centres = [s.footprint.centroid for s in scenes]
    out = np.full(shape, NO_SCENE, dtype=np.uint8)
    xs = transform.c + (np.arange(width) + 0.5)[None, :] * transform.a
    for r0 in range(0, height, block_rows):
        n = min(block_rows, height - r0)
        ys = transform.f + (np.arange(r0, r0 + n) + 0.5)[:, None] * transform.e
        block_t = transform * Affine.translation(0, r0)
        best = np.full((n, width), np.inf)
        for i, (s, c) in enumerate(zip(scenes, centres)):
            covered = features.geometry_mask([s.footprint], (n, width), block_t, invert=True)
            d2 = (xs - c.x) ** 2 + (ys - c.y) ** 2
            take = covered & (d2 < best)
            best[take] = d2[take]
            out[r0:r0 + n][take] = i
    return out


def plan(grid: Grid, land: Iterable, candidates: Sequence[SceneFootprint]) -> ScenePlan:
    """The scenes that are nearest-centre for some land pixel, and the assignment over them."""
    candidates = sorted(candidates, key=lambda s: s.scene)
    on_land = features.geometry_mask(list(land), grid.shape, grid.transform, invert=True)
    first = scene_assignment(grid.transform, grid.shape, candidates)
    counts = np.bincount(first[on_land], minlength=256)
    used = [s for i, s in enumerate(candidates) if counts[i] > 0]
    # Re-assign over the used scenes only, so indices are dense.
    assignment = scene_assignment(grid.transform, grid.shape, used)
    counts = np.bincount(assignment[on_land], minlength=256)
    return ScenePlan(used, assignment, [int(c) for c in counts[:len(used)]],
                     int(counts[NO_SCENE]))


def wrs2_candidates(wrs2_shp: Path, land: Iterable) -> list[SceneFootprint]:
    """WRS-2 descending scenes (EPSG:5070) whose footprint touches ``land``."""
    import geopandas as gpd
    from shapely.ops import unary_union

    union = unary_union(list(land))
    wrs = gpd.read_file(wrs2_shp).to_crs(5070)
    hit = wrs[wrs.intersects(union)]
    return [SceneFootprint(Scene(int(r.PATH), int(r.ROW)), r.geometry) for r in hit.itertuples()]


def geepipe_command(scene: Scene) -> str:
    return (f"uv run geepipe disturbance --path {scene.path} --row {scene.row} --snap-treemap "
            f"--config-overlay {OVERLAY} --start  # then: uv run geepipe fetch {run_name(scene)}")


def require_runs(runs: Path, scenes: Sequence[Scene]) -> list[Path]:
    """Each scene's lastDist under ``runs``; raise naming the geepipe runs still missing."""
    paths = [lastdist_path(runs, s) for s in scenes]
    missing = [s for s, p in zip(scenes, paths) if not p.exists()]
    if missing:
        lines = "\n".join(f"  {s}: {geepipe_command(s)}" for s in missing)
        raise FileNotFoundError(f"{len(missing)} scenes have no lastDist under {runs}; in "
                                f"geepipe's checkout run:\n{lines}")
    return paths


def mosaic_block(grid: Grid, assignment: np.ndarray, rasters: Sequence[Path]) -> np.ndarray:
    """lastDist on ``grid``, each pixel read from the scene ``assignment`` gives it."""
    out = np.full(grid.shape, NODATA, dtype=np.float32)
    for i, path in enumerate(rasters):
        mine = assignment == i
        if mine.any():
            out[mine] = read_on_grid(path, grid, fill=NODATA)[mine]
    return out


def calibration(runs: Path, scene: Scene) -> dict:
    """What calibrated a scene's run: its image count and each sensor's reference image."""
    import json

    m = json.loads((runs / run_name(scene) / "manifest.json").read_text())
    reference = {}
    for sensor, stats in (m.get("forest_stats") or {}).items():
        counts = [v for k, v in stats.items() if k.endswith("_count")]
        reference[sensor] = {"image": stats.get("reference_image"),
                             "window": stats.get("reference_window"),
                             "samples": min(counts) if counts else None}
    return {"scene_count": m["scene_count"], "repo_commit": m.get("repo_commit"),
            "reference": reference}
