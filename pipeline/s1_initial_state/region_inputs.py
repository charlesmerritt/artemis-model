"""One state's (or region's) inputs to the raster repair, prepared into a region folder.

:mod:`county_improvement` reads a region folder (:class:`county_improvement.Region`). This
module fills it, once per state:

    uv run python -m pipeline.s1_initial_state.region_inputs grid  --state ME --region-dir <inputs>/me
    uv run python -m pipeline.s1_initial_state.region_inputs model --region-dir <inputs>/me

``grid`` writes, on the state's counties snapped to TreeMap 2022's lattice and padded:

- ``treemap_strata.tif``: LANDFIRE 2016/2024 strata S1-S5 over TreeMap's holes inside the
  state, as :func:`county_improvement.hole_strata` decides them per county;
- ``hansen.tif``: Hansen GFC lossyear (band 1) and treecover2000 (band 2), warped nearest
  with exact pixel centres from the tiles covering the state (downloaded when missing);
- ``us_forest_ownership.tif``: Harris/NWOS 2022 warped onto the grid
  (:mod:`prepare_ownership_fl`, which takes any grid).

``zones`` writes ``zones.tif`` (uint16, 0 outside the state) and ``zones.csv``: one zone per
EPA Level IV ecoregion inside the state, numbered by code, each with its hole acres by stratum
and its sample supply, the interior pixels :mod:`sample_hole_points` could draw per role.
Each zone gets its own hole model unless a role falls short of ``--per-role`` points
(:func:`fold_zones`): it then folds into its Level III parent's model, fitted on the whole
parent inside the state, or into the region's model when the parent is short too. The
``model`` column names the model folder under ``models/``.

``model --hole-model zones`` fits one model per distinct ``zones.csv`` model
(:func:`zone_models`): on the zone's strata, or a Level III parent's on the whole parent in the
state, scored only over the zones folded into it. Each model's chain runs in ``models/<model>/``;
``hole_prob_similarity_zones.tif`` then takes each pixel's score from its zone's model
(:func:`merge_zone_scores`), the region's own scores for a zone folded to ``region``.

``model`` refits the AlphaEarth hole model on the state and scores it (Earth Engine;
``earthengine authenticate`` first): sample points from the strata, embed them, fit Stage A
and Stage B (:mod:`classify_holes`), then score every S3/S4 tile of the grid
(:mod:`score_holes_statewide`). The model is regional: Florida's FL5 fit passes no Maine
pixel. Maine's 72 tiles took about 90 minutes.

``obata --geepipe-data <GEE-raster-correct>/data`` writes ``obata.tif`` (geepipe ``lastDist``
on the grid), ``obata_scenes.tif`` and ``obata_scenes.json``: one geepipe run per Landsat
WRS-2 scene over the state, each pixel from its nearest-centre covering scene
(:mod:`obata_scenes`). It names the geepipe runs still missing. Recipe v5 reads it.

Each output already in the folder is kept, so a stage resumes (``obata`` rewrites its own).
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import numpy as np
import pandas as pd
import rasterio
from rasterio import features
from rasterio.transform import Affine
from rasterio.warp import Resampling, reproject, transform_bounds
from rasterio.windows import Window

from pipeline.s1_initial_state.bookends import ACRES_PER_PIXEL, legend_code_sets
from pipeline.s1_initial_state.county_improvement import (
    DATA_ROOT,
    Grid,
    Inputs,
    REGION_MODEL,
    HoleModel,
    Lattice,
    Region,
    county_grid,
    hole_strata,
    read_on_grid,
)
from pipeline.s1_initial_state.sample_hole_points import (
    CONFUSER_LIFEFORMS,
    ROLES,
    patch_filter,
    role_masks,
)
from pipeline.spatial_ref import project_crs

STATE_PAD_PX = 128            # past the widest county padding a patch has needed (<= 320 px is
                              # grown per county; the state grid only frames the inputs)
BAND_ROWS = 2048
GFC_RELEASE = "GFC-2025-v1.13"
HANSEN_LAYERS = ("lossyear", "treecover2000")
OWNERSHIP_CONUS = "RDS-2025-0045/Data/US_forest_ownership.tif"   # Harris/NWOS 2022, under the root
ECOREGIONS_L4 = "us_eco_l4/us_eco_l4_no_st.shp"                  # EPA Level IV, under the root
PER_ROLE = 1500            # sample_hole_points' default points per role
SAMPLE_MIN_ACRES = 5.0     # and its minimum mapping unit
L3_PREFIX = "l3_"          # a Level III parent model's name: l3_<US_L3CODE>
SCORED_TIF = "hole_prob_similarity.tif"


class ModelScope(StrEnum):
    """Whose hole model scores a zone."""
    L4 = "l4"            # the zone's own
    L3 = "l3"            # folded: its Level III parent's, fitted on the whole parent in the state
    REGION = "region"    # folded, the parent short too: the region's own model


def state_geometries(counties: Path, state: str):
    """The state's county polygons in EPSG:5070 (postal code or state FIPS)."""
    import geopandas as gpd

    column = "STATE_FIPS" if state.isdigit() else "STATE"
    rows = gpd.read_file(counties, where=f"{column} = '{state.upper()}'")
    if rows.empty:
        raise ValueError(f"no counties for state {state!r} in {counties}")
    return rows.to_crs(5070).geometry


def state_grid(counties: Path, state: str, treemap: Path, pad_px: int = STATE_PAD_PX) -> Grid:
    """The state's counties' bounding box on TreeMap's lattice, padded by ``pad_px``."""
    with rasterio.open(treemap) as src:
        transform = src.transform
    return county_grid(tuple(state_geometries(counties, state).total_bounds), transform, pad_px)


def write_strata(out: Path, grid: Grid, inputs: Inputs, inside: Iterable,
                 band_rows: int = BAND_ROWS) -> dict[str, float]:
    """Write the hole strata over ``grid`` band by band; return the acres in each stratum.

    Holes outside the ``inside`` polygons are 0, like every non-hole pixel.
    """
    inside = list(inside)
    with rasterio.open(inputs.treemap) as src:
        tm_nodata = src.nodata
    codes = {y: legend_code_sets(pd.read_csv(inputs.evt(y)[1])) for y in (2016, 2022, 2024)}
    evt_nodata = {}
    for year in codes:
        with rasterio.open(inputs.evt(year)[0]) as src:
            evt_nodata[year] = src.nodata
    height, width = grid.shape
    profile = dict(driver="GTiff", height=height, width=width, count=1, dtype="uint8",
                   crs=project_crs(), transform=grid.transform, nodata=0, compress="deflate",
                   tiled=True, blockxsize=512, blockysize=512, BIGTIFF="IF_SAFER")
    counts = np.zeros(6, dtype=np.int64)
    out.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(out, "w", **profile) as dst:
        for row0 in range(0, height, band_rows):
            rows = min(band_rows, height - row0)
            band = Grid(grid.transform * Affine.translation(0, row0), (rows, width))
            in_state = features.rasterize(((g, 1) for g in inside), out_shape=band.shape,
                                          transform=band.transform, fill=0, dtype="uint8")
            tm = read_on_grid(inputs.treemap, band, fill=tm_nodata)
            tm_ids = np.where(tm == tm_nodata, 0, tm)
            evt = {y: read_on_grid(inputs.evt(y)[0], band, fill=evt_nodata[y]) for y in codes}
            _, _, strata = hole_strata(tm_ids, evt, codes)
            strata[in_state == 0] = 0
            dst.write(strata, 1, window=Window(0, row0, width, rows))
            counts += np.bincount(strata.ravel(), minlength=6)[:6]
    return {f"S{k}_acres": round(float(counts[k]) * ACRES_PER_PIXEL, 1) for k in range(1, 6)}


def hansen_tiles(lonlat_bounds: Sequence[float]) -> list[str]:
    """The 10-degree GFC tiles covering (west, south, east, north), named by top-left corner."""
    west, south, east, north = lonlat_bounds
    tops = range(math.ceil(south / 10) * 10, math.ceil(north / 10) * 10 + 1, 10)
    lefts = range(math.floor(west / 10) * 10, math.floor(east / 10) * 10 + 1, 10)

    def name(top: int, left: int) -> str:
        return (f"{abs(top):02d}{'N' if top >= 0 else 'S'}_"
                f"{abs(left):03d}{'E' if left >= 0 else 'W'}")

    return sorted(name(top, left) for top in tops for left in lefts)


def hansen_url(layer: str, tile: str) -> str:
    return ("https://storage.googleapis.com/earthenginepartners-hansen/"
            f"{GFC_RELEASE}/Hansen_{GFC_RELEASE}_{layer}_{tile}.tif")


def fetch_hansen(tiles_dir: Path, tiles: Sequence[str]) -> dict[str, list[Path]]:
    """Each layer's tiles under ``tiles_dir``, downloading the missing ones.

    A tile GFC does not publish (open ocean) is skipped: there is no land in it.
    """
    out: dict[str, list[Path]] = {}
    tiles_dir.mkdir(parents=True, exist_ok=True)
    for layer in HANSEN_LAYERS:
        out[layer] = []
        for tile in tiles:
            path = tiles_dir / f"Hansen_{GFC_RELEASE}_{layer}_{tile}.tif"
            if not path.exists():
                part = path.with_suffix(".part")
                try:
                    urllib.request.urlretrieve(hansen_url(layer, tile), part)
                except urllib.error.HTTPError as e:
                    if e.code != 404:
                        raise
                    print(f"no GFC tile {layer} {tile}: skipped", flush=True)
                    continue
                part.rename(path)
            out[layer].append(path)
    return out


def warp_hansen(tiles: Mapping[str, Sequence[Path]], dst: Path, grid: Grid,
                threads: int = 8) -> None:
    """Nearest-neighbour warp of each layer's tiles into one band of ``dst`` on ``grid``.

    The tiles do not overlap, so each warps into the same band in turn without reinitialising
    it. ``tolerance=0`` transforms every pixel centre exactly: GDAL's default approximate
    transformer sampled a neighbouring source pixel for 3.3 % of treecover2000 on the FL5
    window, where exact centres match the Earth Engine export the FL5 releases read.
    Outside every tile both bands are 0: no loss, no cover.
    """
    height, width = grid.shape
    dst.parent.mkdir(parents=True, exist_ok=True)
    profile = dict(driver="GTiff", width=width, height=height, count=len(HANSEN_LAYERS),
                   dtype="uint8", crs=project_crs(), transform=grid.transform, tiled=True,
                   blockxsize=512, blockysize=512, compress="deflate", predictor=2,
                   BIGTIFF="IF_SAFER")
    with rasterio.open(dst, "w", **profile) as out:
        for band, layer in enumerate(HANSEN_LAYERS, 1):
            out.set_band_description(band, layer)
            for path in tiles[layer]:
                with rasterio.open(path) as src:
                    reproject(rasterio.band(src, 1), rasterio.band(out, band),
                              resampling=Resampling.nearest, init_dest_nodata=False,
                              tolerance=0, num_threads=threads, warp_mem_limit=1024)


def role_supply(strata: np.ndarray, confuser: np.ndarray,
                min_acres: float = SAMPLE_MIN_ACRES) -> dict[str, int]:
    """Interior pixels per role that :mod:`sample_hole_points` could draw points from."""
    return {role: int(patch_filter(mask, min_acres)[0].sum())
            for role, mask in role_masks(strata, confuser).items()}


def fold_zones(zones: pd.DataFrame, l3_supply: Mapping[str, Mapping[str, int]],
               per_role: int = PER_ROLE) -> pd.DataFrame:
    """``zones`` (``l4_code``, ``l3_code`` and a supply column per role) with the model each
    uses: its own, its Level III parent's, or the region's (:class:`ModelScope`)."""
    def fits(supply: Mapping[str, int]) -> bool:
        return bool(supply) and all(supply[role] >= per_role for role in ROLES)

    scopes, models = [], []
    for row in zones.itertuples(index=False):
        if fits({role: getattr(row, role) for role in ROLES}):
            scopes.append(ModelScope.L4)
            models.append(row.l4_code)
        elif fits(l3_supply.get(row.l3_code, {})):
            scopes.append(ModelScope.L3)
            models.append(f"{L3_PREFIX}{row.l3_code}")
        else:
            scopes.append(ModelScope.REGION)
            models.append(REGION_MODEL)
    return zones.assign(model_scope=pd.Series(scopes, index=zones.index, dtype=object),
                        model=models)


def zone_ids(ecoregions, state: Iterable):
    """The Level IV ecoregions overlapping the state (EPSG:5070), one row each, numbered 1..n
    by code: ``zone_id``, ``l4_code``, ``l4_name``, ``l3_code``, ``l3_name``, geometry."""
    from shapely.ops import unary_union

    outline = unary_union(list(state))
    eco = ecoregions.rename(columns={"US_L4CODE": "l4_code", "US_L4NAME": "l4_name",
                                     "US_L3CODE": "l3_code", "US_L3NAME": "l3_name"})
    eco = eco.dissolve("l4_code", aggfunc="first", as_index=False)
    eco = eco[eco.geometry.intersection(outline).area > 0].sort_values("l4_code")
    eco.insert(0, "zone_id", np.arange(1, len(eco) + 1, dtype=np.uint16))
    return eco[["zone_id", "l4_code", "l4_name", "l3_code", "l3_name", "geometry"]].reset_index(drop=True)


def rasterize_zones(zones, state: Iterable, grid: Grid) -> np.ndarray:
    """Zone ids on ``grid`` (uint16), 0 outside the state."""
    ids = features.rasterize(zip(zones.geometry, zones["zone_id"].astype(int)), out_shape=grid.shape,
                             transform=grid.transform, fill=0, dtype="uint16")
    in_state = features.rasterize(((g, 1) for g in state), out_shape=grid.shape,
                                  transform=grid.transform, fill=0, dtype="uint8")
    ids[in_state == 0] = 0
    return ids


def _subgrid(grid: Grid, bounds: Sequence[float]) -> tuple[Window, Grid]:
    """The window of ``grid`` covering ``bounds``, clipped to the grid."""
    window, _ = Lattice(grid.transform.c, grid.transform.f).window(bounds)
    height, width = grid.shape
    c0, r0 = max(window.col_off, 0), max(window.row_off, 0)
    c1, r1 = min(window.col_off + window.width, width), min(window.row_off + window.height, height)
    window = Window(c0, r0, max(c1 - c0, 0), max(r1 - r0, 0))
    return window, Grid(grid.transform * Affine.translation(c0, r0), (window.height, window.width))


def _supply_over(region: Region, grid: Grid, inputs: Inputs, ids: Sequence[int], bounds,
                 confuser_codes: np.ndarray) -> dict[str, int]:
    """:func:`role_supply` over the strata of zones ``ids``, inside ``bounds``."""
    window, sub = _subgrid(grid, bounds)
    if 0 in sub.shape:
        return dict.fromkeys(ROLES, 0)
    with rasterio.open(region.zones) as src:
        zone = src.read(1, window=window)
    with rasterio.open(region.strata) as src:
        strata = src.read(1, window=window)
    strata[~np.isin(zone, ids)] = 0
    del zone
    with rasterio.open(inputs.evt(2022)[0]) as src:
        evt_nodata = src.nodata
    confuser = np.isin(read_on_grid(inputs.evt(2022)[0], sub, fill=evt_nodata), confuser_codes)
    return role_supply(strata, confuser)


def prepare_zones(state: str, region: Region, inputs: Inputs, ecoregions: Path,
                  per_role: int = PER_ROLE, band_rows: int = BAND_ROWS) -> pd.DataFrame:
    """``zones``: ``zones.tif`` and ``zones.csv`` on the region's strata grid (module doc)."""
    import geopandas as gpd

    state_geoms = state_geometries(inputs.counties, state)
    with rasterio.open(region.strata) as src:
        grid = Grid(src.transform, (src.height, src.width))
    eco = gpd.read_file(ecoregions, bbox=state_geoms.envelope).to_crs(5070)
    zones = zone_ids(eco, list(state_geoms))
    n = len(zones)
    counts = np.zeros((n + 1, 6), dtype=np.int64)
    height, width = grid.shape
    profile = dict(driver="GTiff", height=height, width=width, count=1, dtype="uint16",
                   crs=project_crs(), transform=grid.transform, nodata=0, compress="deflate",
                   tiled=True, blockxsize=512, blockysize=512, BIGTIFF="IF_SAFER")
    with rasterio.open(region.zones, "w", **profile) as dst:
        for row0 in range(0, height, band_rows):
            rows = min(band_rows, height - row0)
            band = Grid(grid.transform * Affine.translation(0, row0), (rows, width))
            ids = rasterize_zones(zones, list(state_geoms), band)
            strata = read_on_grid(region.strata, band, fill=0)
            dst.write(ids, 1, window=Window(0, row0, width, rows))
            counts += np.bincount((ids.astype(np.int64) * 6 + strata).ravel(), minlength=(n + 1) * 6
                                  ).reshape(n + 1, 6)
    for k in range(1, 6):
        zones[f"S{k}_acres"] = (counts[zones["zone_id"].astype(int), k] * ACRES_PER_PIXEL).round(1)

    legend = pd.read_csv(inputs.evt(2022)[1])
    confuser_codes = legend.loc[legend["EVT_LF"].isin(CONFUSER_LIFEFORMS), "VALUE"].to_numpy()
    supply = [_supply_over(region, grid, inputs, [z.zone_id], z.geometry.bounds, confuser_codes)
              for z in zones.itertuples()]
    zones = pd.concat([zones, pd.DataFrame(supply, columns=list(ROLES))], axis=1)
    short = (zones[list(ROLES)] < per_role).any(axis=1)
    l3_supply = {}
    for l3 in sorted(zones.loc[short, "l3_code"].unique()):
        members = zones[zones["l3_code"] == l3]
        l3_supply[l3] = _supply_over(region, grid, inputs, members["zone_id"].astype(int).tolist(),
                                     members.total_bounds, confuser_codes)
    table = fold_zones(pd.DataFrame(zones.drop(columns="geometry")), l3_supply, per_role)
    table.to_csv(region.zone_table, index=False)
    (region.dir / "zones.json").write_text(json.dumps(
        {"state": state, "ecoregions": str(ecoregions), "per_role": per_role,
         "l3_supply": l3_supply}, indent=2))
    return table


@dataclass(frozen=True)
class ZoneModel:
    fit: list[int]     # the zones whose strata it is fitted on
    score: list[int]   # the zones it scores


def zone_models(table: pd.DataFrame) -> dict[str, ZoneModel]:
    """Each model ``zones.csv`` names, but the region's: a zone's own fits and scores that
    zone; a Level III parent fits on all its zones and scores only those folded into it."""
    models = {}
    for model in dict.fromkeys(table["model"]):
        if model == REGION_MODEL:
            continue
        score = table.loc[table["model"] == model, "zone_id"].astype(int).tolist()
        fit = (table.loc[table["l3_code"].astype(str) == model.removeprefix(L3_PREFIX), "zone_id"]
               .astype(int).tolist() if model.startswith(L3_PREFIX) else score)
        models[model] = ZoneModel(fit, score)
    return models


def write_model_strata(region: Region, ids: Sequence[int], out: Path) -> None:
    """The region's strata on zones ``ids`` (0 elsewhere), cropped to their bounding box."""
    with rasterio.open(region.zones) as src:
        transform = src.transform
        mask = np.isin(src.read(1), ids)
    rows, cols = np.flatnonzero(mask.any(axis=1)), np.flatnonzero(mask.any(axis=0))
    r0, r1, c0, c1 = int(rows[0]), int(rows[-1]) + 1, int(cols[0]), int(cols[-1]) + 1
    with rasterio.open(region.strata) as src:
        strata = src.read(1, window=Window(c0, r0, c1 - c0, r1 - r0))
    strata[~mask[r0:r1, c0:c1]] = 0
    out.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(out, "w", driver="GTiff", height=r1 - r0, width=c1 - c0, count=1,
                       dtype="uint8", crs=project_crs(), transform=transform * Affine.translation(c0, r0),
                       nodata=0, compress="deflate", tiled=True, blockxsize=512, blockysize=512,
                       BIGTIFF="IF_SAFER") as dst:
        dst.write(strata, 1)


def merge_zone_scores(region: Region, table: pd.DataFrame, band_rows: int = BAND_ROWS) -> None:
    """``hole_prob_similarity_zones.tif``: each pixel's two score bands from its zone's model."""
    sources = {REGION_MODEL: region.scored,
               **{m: region.model_dir(m) / SCORED_TIF for m in zone_models(table)}}
    zone_model = dict(zip(table["zone_id"].astype(int), table["model"]))
    with rasterio.open(region.zones) as src:
        transform, height, width = src.transform, src.height, src.width
    profile = dict(driver="GTiff", height=height, width=width, count=2, dtype="uint16",
                   crs=project_crs(), transform=transform, compress="deflate", tiled=True,
                   blockxsize=512, blockysize=512, BIGTIFF="IF_SAFER")
    with rasterio.open(region.zones) as zsrc, rasterio.open(region.zone_scored, "w", **profile) as dst:
        for row0 in range(0, height, band_rows):
            rows = min(band_rows, height - row0)
            window = Window(0, row0, width, rows)
            band = Grid(transform * Affine.translation(0, row0), (rows, width))
            zones = zsrc.read(1, window=window)
            out = np.zeros((2, rows, width), dtype=np.uint16)
            for model, path in sources.items():
                here = np.isin(zones, [z for z, m in zone_model.items() if m == model])
                if here.any():
                    out[:, here] = read_on_grid(path, band, fill=0, indexes=[1, 2])[:, here]
            dst.write(out, window=window)


def model_commands(region: Region, landfire: Path | None = None,
                   score_strata: Path | None = None) -> list[list[str]]:
    """The hole-model refit on ``region``: sample, embed, fit, score. ``landfire`` is the data
    root's, for the sampler; ``score_strata`` (default the fit strata) is what gets scored."""
    def module(name: str) -> list[str]:
        return [sys.executable, "-m", f"pipeline.s1_initial_state.{name}"]

    return [
        [*module("sample_hole_points"), "--strata-tif", str(region.strata),
         "--out-dir", str(region.dir), *(["--landfire", str(landfire)] if landfire else [])],
        [*module("embed_holes"), "sample", "--points-csv", str(region.sample_points),
         "--out-csv", str(region.embeddings)],
        [*module("classify_holes"), "--embeddings", str(region.embeddings),
         "--out-dir", str(region.dir)],
        [*module("score_holes_statewide"), "--model-json", str(region.model),
         "--strata-tif", str(score_strata or region.strata), "--out-tif", str(region.scored)],
    ]


def run_chain(region: Region, commands: list[list[str]]) -> None:
    """Each refit step whose output the folder does not hold yet, in order."""
    outputs = (region.sample_points, region.embeddings, region.model, region.scored)
    for command, output in zip(commands, outputs, strict=True):
        if output.exists():
            continue
        print(" ".join(command), flush=True)
        subprocess.run(command, check=True)


def fit_zone_models(region: Region, landfire: Path) -> None:
    """``model --hole-model zones``: every zone model's chain, then the merged scores."""
    table = pd.read_csv(region.zone_table, dtype={"l4_code": str, "l3_code": str, "model": str})
    for name, zm in zone_models(table).items():
        model = Region(region.model_dir(name))
        if not model.strata.exists():
            write_model_strata(region, zm.fit, model.strata)
        score_strata = model.strata
        if zm.score != zm.fit:
            score_strata = model.dir / "score_strata.tif"
            if not score_strata.exists():
                write_model_strata(region, zm.score, score_strata)
        print(f"== {name}: fit on zones {zm.fit}, score zones {zm.score}", flush=True)
        run_chain(model, model_commands(model, landfire, score_strata))
    merge_zone_scores(region, table)


def write_obata(region: Region, grid: Grid, land: Iterable, candidates: Sequence,
                runs: Path, block_rows: int = BAND_ROWS) -> dict:
    """``obata``: the region's Obata, each pixel from its nearest-centre scene's geepipe run.

    Nothing is written until every scene's raster and manifest are there. Both rasters are
    written beside their final names and moved into place only when complete, then
    ``obata_scenes.json`` is written: a run that dies part-way leaves the folder as it was,
    never a partial ``obata.tif`` for v5 to read.
    """
    from pipeline.s1_initial_state import obata_scenes as obs

    land = list(land)
    plan = obs.plan(grid, land, candidates)
    rasters = obs.require_runs(runs, [s.scene for s in plan.scenes])
    calibrations = [obs.calibration(runs, s.scene) for s in plan.scenes]
    profile = dict(driver="GTiff", width=grid.shape[1], height=grid.shape[0], count=1,
                   crs=project_crs(), transform=grid.transform, tiled=True, blockxsize=512,
                   blockysize=512, compress="deflate", BIGTIFF="IF_SAFER")
    scenes_tmp, obata_tmp = _partial(region.obata_scenes), _partial(region.obata)
    off_raster = np.zeros(len(plan.scenes), dtype=np.int64)
    try:
        with rasterio.open(scenes_tmp, "w", dtype="uint8", nodata=obs.NO_SCENE, **profile) as dst:
            dst.write(plan.assignment, 1)
        with rasterio.open(obata_tmp, "w", dtype="float32", nodata=obs.NODATA, predictor=3,
                           **profile) as dst:
            for r0 in range(0, grid.shape[0], block_rows):
                n = min(block_rows, grid.shape[0] - r0)
                block = Grid(grid.transform * Affine.translation(0, r0), (n, grid.shape[1]))
                assignment = plan.assignment[r0:r0 + n]
                dst.write(obs.mosaic_block(block, assignment, rasters), 1,
                          window=Window(0, r0, grid.shape[1], n))
                on_land = features.geometry_mask(land, block.shape, block.transform, invert=True)
                off_raster += obs.off_raster_land_px(block, assignment, on_land, rasters)
        scenes_tmp.replace(region.obata_scenes)
        obata_tmp.replace(region.obata)
    finally:
        scenes_tmp.unlink(missing_ok=True)
        obata_tmp.unlink(missing_ok=True)
    record = {"rule": "nearest covering scene centre", "uncovered_land_px": plan.uncovered_land_px,
              "scenes": [{"index": i, "scene": str(s.scene), "run": obs.run_name(s.scene),
                          "land_acres": round(px * ACRES_PER_PIXEL, 1),
                          "off_raster_land_px": int(off), **calib}
                         for i, (s, px, off, calib)
                         in enumerate(zip(plan.scenes, plan.land_px, off_raster, calibrations))]}
    region.obata_record.write_text(json.dumps(record, indent=2))
    return record


def _partial(path: Path) -> Path:
    """Where ``path`` is written before it is moved into place."""
    return path.with_name(path.name + ".partial")


def prepare_obata(state: str, region: Region, inputs: Inputs, geepipe_data: Path) -> dict:
    """``obata`` on the region's strata grid, from geepipe's runs over the state's scenes."""
    from pipeline.s1_initial_state import obata_scenes as obs

    with rasterio.open(region.strata) as src:
        grid = Grid(src.transform, src.shape)
    land = list(state_geometries(inputs.counties, state))
    candidates = obs.wrs2_candidates(geepipe_data / "raw/wrs2/WRS2_descending.shp", land)
    return write_obata(region, grid, land, candidates, geepipe_data / "runs")


def prepare_grid(state: str, region: Region, inputs: Inputs, tiles_dir: Path,
                 ownership_conus: Path) -> dict:
    """``grid``: the strata, Hansen and ownership rasters the region lacks."""
    grid = state_grid(inputs.counties, state, inputs.treemap)
    record: dict = {"state": state, "grid": {"transform": list(grid.transform)[:6],
                                             "shape": list(grid.shape)}}
    if not region.strata.exists():
        record["strata_acres"] = write_strata(region.strata, grid, inputs,
                                              state_geometries(inputs.counties, state))
    if not region.hansen.exists():
        west, north = grid.transform.c, grid.transform.f
        east, south = west + grid.shape[1] * grid.transform.a, north + grid.shape[0] * grid.transform.e
        lonlat = transform_bounds(project_crs(), "EPSG:4326", west, south, east, north)
        tiles = hansen_tiles(lonlat)
        record["hansen_tiles"] = tiles
        warp_hansen(fetch_hansen(tiles_dir, tiles), region.hansen, grid)
    if not region.ownership.exists():
        subprocess.run([sys.executable, "-m", "pipeline.s1_initial_state.prepare_ownership_fl",
                        "--ownership-tif", str(ownership_conus),
                        "--ownership-vat", f"{ownership_conus}.vat.dbf",
                        "--grid-tif", str(region.strata), "--out", str(region.ownership)],
                       check=True)
    (region.dir / "region.json").write_text(json.dumps(record, indent=2))
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("stage", choices=["grid", "zones", "model", "obata"])
    parser.add_argument("--region-dir", type=Path, required=True)
    parser.add_argument("--state", help="postal code or state FIPS (grid)")
    parser.add_argument("--hansen-tiles-dir", type=Path, default=None,
                        help="GFC tiles, downloaded here when missing (default: <region-dir>/gfc)")
    parser.add_argument("--data-root", type=Path, default=DATA_ROOT,
                        help="TreeMap, LANDFIRE, counties, RDS-2025-0045 and us_eco_l4 under it")
    parser.add_argument("--hole-model", type=HoleModel, default=HoleModel.REGION,
                        choices=list(HoleModel),
                        help="model: one for the region, or one per zone (run zones first)")
    parser.add_argument("--geepipe-data", type=Path, default=None,
                        help="obata: geepipe's data/ folder (runs/ and raw/wrs2/)")
    parser.add_argument("--per-role", type=int, default=PER_ROLE,
                        help="zones: sample points every role needs for a zone's own model")
    args = parser.parse_args()
    region = Region(args.region_dir)
    region.dir.mkdir(parents=True, exist_ok=True)
    if args.stage == "grid":
        if not args.state:
            parser.error("grid needs --state")
        tiles_dir = args.hansen_tiles_dir or region.dir / "gfc"
        record = prepare_grid(args.state, region, Inputs.at(args.data_root), tiles_dir,
                              args.data_root / OWNERSHIP_CONUS)
        print(json.dumps(record, indent=2))
        return
    if not region.strata.exists():
        parser.error(f"{region.strata} is missing: run grid first")
    if args.stage == "zones":
        if not args.state:
            parser.error("zones needs --state")
        table = prepare_zones(args.state, region, Inputs.at(args.data_root),
                              args.data_root / ECOREGIONS_L4, args.per_role)
        print(table.drop(columns=["l4_name", "l3_name"]).to_string(index=False))
        return
    if args.stage == "obata":
        if not (args.state and args.geepipe_data):
            parser.error("obata needs --state and --geepipe-data")
        print(json.dumps(prepare_obata(args.state, region, Inputs.at(args.data_root),
                                       args.geepipe_data), indent=2))
        return
    landfire = args.data_root / "landfire"
    if args.hole_model is HoleModel.ZONES:
        if not region.zone_table.exists():
            parser.error(f"{region.zone_table} is missing: run zones first")
        fit_zone_models(region, landfire)
    else:
        run_chain(region, model_commands(region, landfire))


if __name__ == "__main__":
    main()
