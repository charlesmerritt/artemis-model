"""Figure A: standing merchantable volume (FVS ``MCuFt``, ft³/ac) mapped at the stage years.

Each panel is the stage's own vegetation COG for that year (``outputs_stage.VEGETATION_DIR``),
read through a decimated read sized to the figure (GDAL takes the COG's overviews), never a
second rasterisation. Masked land, cells with no planned management unit, is the COG's
nodata: it is left out of every statistic and drawn as the background, apart from zero volume
(a clearcut), which is the scale's lightest green.

The CSV gives, per stage year, the mapped volume's mean, minimum, percentiles and maximum and
its forested acres (the mapped cells' area), all over the COG's full grid, read block by block:
never at the map's resolution, because the COGs' overviews are averaged and an overview cell is
valid wherever any cell under it is, which inflates the area. It also gives the one colour
scale every panel shares: 0 to the 99th percentile of the pooled stage years' cells. The
maps themselves travel to ``draw`` in the frame's ``attrs``, not the CSV.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import rasterio
from matplotlib.colors import Normalize
from matplotlib.figure import Figure
from rasterio.enums import Resampling

from pipeline import outputs_stage
from pipeline.canonical_figures import CanonicalFigure, FigureInputs, MissingFigureInput, style
from pipeline.leto_riparian import SQUARE_METERS_PER_ACRE

MEASURE = "MCuFt"
MAP_PIXELS = 800                    # a panel's longer side, in cells read
PERCENTILES = (10, 25, 50, 75, 90)
SCALE_PERCENTILE = 99               # the shared scale's cap, over the pooled stage years
MAPS, EXTENT = "maps", "extent"     # the frame's attrs: {year: masked array}, (l, r, b, t)


def _read(path) -> tuple[np.ma.MaskedArray, tuple[float, float, float, float]]:
    """``path``'s volume band, decimated to at most :data:`MAP_PIXELS` a side, and its extent."""
    if not path.exists():
        raise MissingFigureInput(f"figure A needs the vegetation COG {path}")
    with rasterio.open(path) as src:
        factor = max(1, math.ceil(max(src.width, src.height) / MAP_PIXELS))
        shape = (math.ceil(src.height / factor), math.ceil(src.width / factor))
        values = src.read(src.descriptions.index(MEASURE) + 1, out_shape=shape, masked=True,
                          resampling=Resampling.nearest)
        left, bottom, right, top = src.bounds
    return values, (left, right, bottom, top)


def _full_grid(path) -> tuple[np.ndarray, float]:
    """Every mapped cell's volume in ``path`` at full resolution, read block by block, and a
    cell's acres."""
    with rasterio.open(path) as src:
        band = src.descriptions.index(MEASURE) + 1
        cells = [src.read(band, window=window, masked=True).compressed()
                 for _, window in src.block_windows(band)]
        cell_acres = abs(src.res[0] * src.res[1]) / SQUARE_METERS_PER_ACRE
    return np.concatenate(cells), cell_acres


def _summary(year: int, values: np.ndarray, cell_acres: float) -> dict:
    return {"calendar_year": year, "mean_cuft_per_ac": values.mean(),
            "min_cuft_per_ac": values.min(),
            **{f"p{p}_cuft_per_ac": np.percentile(values, p) for p in PERCENTILES},
            "max_cuft_per_ac": values.max(), "forested_acres": values.size * cell_acres}


def standing_volume(inputs: FigureInputs) -> pd.DataFrame:
    """Per stage year: the mapped volume's statistics and the shared scale, ft³/ac."""
    maps, cells, rows, extent = {}, [], [], None
    for year in inputs.stage_years:
        path = inputs.run_dir / outputs_stage.VEGETATION_DIR / f"vegetation_{year}.tif"
        maps[year], extent = _read(path)
        values, cell_acres = _full_grid(path)
        rows.append(_summary(year, values, cell_acres))
        cells.append(values)
    pooled = np.concatenate(cells)
    frame = pd.DataFrame(rows).assign(scale_min_cuft_per_ac=0.0,
                                      scale_max_cuft_per_ac=np.percentile(pooled, SCALE_PERCENTILE))
    frame.attrs[MAPS], frame.attrs[EXTENT] = maps, extent
    return frame


def draw(frame: pd.DataFrame) -> Figure:
    maps, (left, right, bottom, top) = frame.attrs[MAPS], frame.attrs[EXTENT]
    norm = Normalize(frame["scale_min_cuft_per_ac"].iloc[0], frame["scale_max_cuft_per_ac"].iloc[0])
    cmap = style.SEQUENTIAL.with_extremes(bad=style.SURFACE)        # masked land: background
    panel_width = style.WIDTH / len(frame)
    fig = Figure(figsize=(style.WIDTH, panel_width * (top - bottom) / (right - left) + 1.2))
    axes = fig.subplots(1, len(frame), squeeze=False)[0]
    for ax, row in zip(axes, frame.itertuples()):
        image = ax.imshow(maps[row.calendar_year], cmap=cmap, norm=norm,
                          extent=(left, right, bottom, top), interpolation="nearest")
        ax.set_title(str(row.calendar_year), fontsize=style.LABEL_SIZE, fontweight="bold", pad=16)
        ax.text(0, 1.02, f"mean {row.mean_cuft_per_ac:,.0f} ft³/ac on "
                         f"{row.forested_acres:,.0f} ac", transform=ax.transAxes,
                fontsize=style.TICK_SIZE, color=style.INK_SECONDARY)
        ax.set_axis_off()
    fig.colorbar(image, ax=list(axes), orientation="horizontal", extend="max", shrink=0.5,
                 aspect=40, label="merchantable volume, ft³/ac; white: no planned management unit")
    fig.suptitle("Standing merchantable volume at the stage years", x=0.01, ha="left",
                 fontsize=style.TITLE_SIZE)
    return fig


FIGURE = CanonicalFigure(
    "a_standing_volume",
    "Standing merchantable volume (FVS ft³/ac) at the stage years, on one shared scale.",
    standing_volume, draw)
