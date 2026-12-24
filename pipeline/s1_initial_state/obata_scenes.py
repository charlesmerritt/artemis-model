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
as its overlay: :func:`require_runs` names the command for each scene a region still needs.
:mod:`region_inputs` ``obata`` writes the mosaic into the region folder, where recipe v5 reads
it (:class:`county_improvement.ObataCoverage`).

``lastDist``'s nodata means both "no disturbance" and "off the scene", and geepipe exports no
valid-data band to tell them apart. :func:`off_raster_land_px` counts the land pixels a scene
is assigned beyond its raster's extent, the part of that ambiguity this side can measure.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import rasterio
from rasterio import features
from rasterio.transform import Affine
from shapely.geometry.base import BaseGeometry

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
    footprint: BaseGeometry   # the scene's WRS-2 polygon in the grid's CRS (EPSG:5070)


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
    """Index into ``scenes`` of the nearest-centre covering scene per pixel; NO_SCENE if none.

    Ties go to the lower index. Distances are relative to the grid's origin, in float32: a
    state is a few hundred km across, well inside float32's exact range at 30 m.
    """
    if len(scenes) >= NO_SCENE:
        raise ValueError(f"{len(scenes)} scenes do not fit a uint8 assignment")
    height, width = shape
    centres = [s.footprint.centroid for s in scenes]
    out = np.full(shape, NO_SCENE, dtype=np.uint8)
    xs = ((np.arange(width) + 0.5) * transform.a).astype(np.float32)[None, :]
    for r0 in range(0, height, block_rows):
        n = min(block_rows, height - r0)
        ys = ((np.arange(r0, r0 + n) + 0.5) * transform.e).astype(np.float32)[:, None]
        block_t = transform * Affine.translation(0, r0)
        block_box = _bounds(block_t, (n, width))
        best = np.full((n, width), np.inf, dtype=np.float32)
        for i, (s, c) in enumerate(zip(scenes, centres)):
            if not s.footprint.intersects(block_box):
                continue
            covered = features.geometry_mask([s.footprint], (n, width), block_t, invert=True)
            d2 = (xs - np.float32(c.x - transform.c)) ** 2 + (ys - np.float32(c.y - transform.f)) ** 2
            take = covered & (d2 < best)
            best[take] = d2[take]
            out[r0:r0 + n][take] = i
    return out


def _bounds(transform: Affine, shape: tuple[int, int]) -> BaseGeometry:
    from shapely.geometry import box

    west, north = transform.c, transform.f
    east, south = transform * (shape[1], shape[0])
    return box(min(west, east), min(south, north), max(west, east), max(south, north))


def plan(grid: Grid, land: Iterable, candidates: Sequence[SceneFootprint]) -> ScenePlan:
    """The scenes that are nearest-centre for some land pixel, and the assignment over them.

    A candidate nearest for no land pixel is dropped and its index removed, so indices stay
    dense. Off land, its pixels go to no scene rather than to the next covering one: the
    mosaic is only read on land.
    """
    candidates = sorted(candidates, key=lambda s: s.scene)
    on_land = features.geometry_mask(list(land), grid.shape, grid.transform, invert=True)
    first = scene_assignment(grid.transform, grid.shape, candidates)
    counts = np.bincount(first[on_land], minlength=NO_SCENE + 1)
    keep = np.flatnonzero(counts[:len(candidates)])
    lut = np.full(NO_SCENE + 1, NO_SCENE, dtype=np.uint8)
    lut[keep] = np.arange(len(keep), dtype=np.uint8)
    return ScenePlan([candidates[i] for i in keep], lut[first], [int(counts[i]) for i in keep],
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


def off_raster_land_px(grid: Grid, assignment: np.ndarray, land: np.ndarray,
                       rasters: Sequence[Path]) -> list[int]:
    """Land pixels each scene is assigned that lie beyond its raster's extent.

    The mosaic reads them as nodata, which is also "no disturbance". Pixels inside the extent
    but outside the scene's real footprint stay unmeasured: geepipe exports no valid-data band.
    """
    rows = np.arange(grid.shape[0])[:, None]
    cols = np.arange(grid.shape[1])[None, :]
    counts = []
    for i, path in enumerate(rasters):
        mine = land & (assignment == i)
        if not mine.any():
            counts.append(0)
            continue
        with rasterio.open(path) as src:
            col0 = round((src.transform.c - grid.transform.c) / grid.transform.a)
            row0 = round((src.transform.f - grid.transform.f) / grid.transform.e)
            inside = ((rows >= row0) & (rows < row0 + src.height)
                      & (cols >= col0) & (cols < col0 + src.width))
        counts.append(int((mine & ~inside).sum()))
    return counts


def calibration(runs: Path, scene: Scene) -> dict:
    """What calibrated a scene's run: its image count and each sensor's reference image."""
    m = json.loads((runs / run_name(scene) / "manifest.json").read_text())
    reference = {}
    for sensor, stats in (m.get("forest_stats") or {}).items():
        counts = [v for k, v in stats.items() if k.endswith("_count")]
        reference[sensor] = {"image": stats.get("reference_image"),
                             "window": stats.get("reference_window"),
                             "samples": min(counts) if counts else None}
    return {"scene_count": m["scene_count"], "repo_commit": m.get("repo_commit"),
            "reference": reference}
