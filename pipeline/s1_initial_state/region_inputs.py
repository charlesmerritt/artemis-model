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

``model`` refits the AlphaEarth hole model on the state and scores it (Earth Engine;
``earthengine authenticate`` first): sample points from the strata, embed them, fit Stage A
and Stage B (:mod:`classify_holes`), then score every S3/S4 tile of the grid
(:mod:`score_holes_statewide`). The model is regional: Florida's FL5 fit passes no Maine
pixel. Maine's 72 tiles took about 90 minutes.

Each output already in the folder is kept, so a stage resumes.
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
    Region,
    county_grid,
    hole_strata,
    read_on_grid,
)
from pipeline.spatial_ref import project_crs

STATE_PAD_PX = 128            # past the widest county padding a patch has needed (<= 320 px is
                              # grown per county; the state grid only frames the inputs)
BAND_ROWS = 2048
GFC_RELEASE = "GFC-2025-v1.13"
HANSEN_LAYERS = ("lossyear", "treecover2000")
OWNERSHIP_CONUS = "RDS-2025-0045/Data/US_forest_ownership.tif"   # Harris/NWOS 2022, under the root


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


def model_commands(region: Region) -> list[list[str]]:
    """The hole-model refit on ``region``: sample, embed, fit, score."""
    def module(name: str) -> list[str]:
        return [sys.executable, "-m", f"pipeline.s1_initial_state.{name}"]

    return [
        [*module("sample_hole_points"), "--strata-tif", str(region.strata),
         "--out-dir", str(region.dir)],
        [*module("embed_holes"), "sample", "--points-csv", str(region.sample_points),
         "--out-csv", str(region.embeddings)],
        [*module("classify_holes"), "--embeddings", str(region.embeddings),
         "--out-dir", str(region.dir)],
        [*module("score_holes_statewide"), "--model-json", str(region.model),
         "--strata-tif", str(region.strata), "--out-tif", str(region.scored)],
    ]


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
    parser.add_argument("stage", choices=["grid", "model"])
    parser.add_argument("--region-dir", type=Path, required=True)
    parser.add_argument("--state", help="postal code or state FIPS (grid)")
    parser.add_argument("--hansen-tiles-dir", type=Path, default=None,
                        help="GFC tiles, downloaded here when missing (default: <region-dir>/gfc)")
    parser.add_argument("--data-root", type=Path, default=DATA_ROOT,
                        help="TreeMap, LANDFIRE, counties and RDS-2025-0045 under it")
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
    for command in model_commands(region):
        print(" ".join(command), flush=True)
        subprocess.run(command, check=True)


if __name__ == "__main__":
    main()
