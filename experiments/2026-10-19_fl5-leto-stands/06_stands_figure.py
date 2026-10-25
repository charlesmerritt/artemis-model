"""Step 6 — the deck's stand figure: LETO units against 2026-10-12's pixel classes, in Suwannee.

Left: one 6 x 6 km window of Suwannee, each pixel coloured by its 2026-10-12 pixel class
(TreeMap plot x owner; the v4 raster), which is what the earlier schedule treated as one stand.
Right: the same window as LETO management units, outlined, with add-back young-plot units and
riparian units filled. Writes `outputs/leto-v4/fig_stands_suwannee.png` and
`outputs/leto-v4/fig_stands_suwannee.json` (window, counts).

    uv run python experiments/2026-10-19_fl5-leto-stands/06_stands_figure.py
"""

from __future__ import annotations

import json

import geopandas as gpd
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import rasterio  # noqa: E402
from rasterio.windows import from_bounds  # noqa: E402
from shapely.geometry import box  # noqa: E402

import common as C  # noqa: E402

OUT = C.OUTPUTS / C.SET_NAME
BG, INK, MUTED = "#f6f4ee", "#1f2a24", "#4a514c"
YOUNG, RIPARIAN, EDGE = "#f2a33a", "#2b5c8a", "#1f2a24"
HALF_M = 3000.0


def window_centre(units: gpd.GeoDataFrame) -> tuple[float, float]:
    """The Suwannee 6 km square holding the most units (dense, varied ground for the figure)."""
    suw = units[units["county"] == "Suwannee"]
    c = suw.geometry.centroid
    xs, ys = (c.x // (2 * HALF_M)).astype(int), (c.y // (2 * HALF_M)).astype(int)
    cell = (xs.astype(str) + "_" + ys.astype(str)).value_counts().index[0]
    i, j = (int(v) for v in cell.split("_"))
    return (i + 0.5) * 2 * HALF_M, (j + 0.5) * 2 * HALF_M


def main() -> None:
    units = gpd.read_file(C.UNITS_GPKG, layer="management_units")
    cx, cy = window_centre(units)
    bounds = (cx - HALF_M, cy - HALF_M, cx + HALF_M, cy + HALF_M)
    clip = units[units.intersects(box(*bounds))].clip(box(*bounds))

    with rasterio.open(C.V4 / "treemap2022_improved.tif") as src:
        win = from_bounds(*bounds, transform=src.transform)
        tm = src.read(1, window=win)
        nodata = src.nodata
    with rasterio.open(C.NWOS_TIF) as src:
        own = src.read(1, window=from_bounds(*bounds, transform=src.transform))
    with rasterio.open(C.V4 / "treemap2022_provenance.tif") as src:
        young_px = src.read(1, window=from_bounds(*bounds, transform=src.transform)) == 4
    valid = tm != nodata
    # 2026-10-12's class key within one county: plot, young or not (`YTM`), Harris owner.
    key = np.where(valid, (tm.astype(np.int64) * 2 + young_px) * 10 + own, -1)
    classes, inverse = np.unique(key[valid], return_inverse=True)
    rng = np.random.default_rng(7)
    palette = rng.uniform(0.25, 0.85, size=(len(classes), 3))
    img = np.ones(tm.shape + (3,)) * np.array(matplotlib.colors.to_rgb("#e4e0d5"))
    img[valid] = palette[inverse]

    fig, axes = plt.subplots(1, 2, figsize=(13.09, 6.6), dpi=100, facecolor=BG)
    extent = (bounds[0], bounds[2], bounds[1], bounds[3])
    axes[0].imshow(img, extent=extent, interpolation="nearest")
    axes[0].set_title(f"Pixel classes: {len(classes):,} in view", color=INK, fontsize=15, loc="left")
    young = clip["ADD_BACK_SHARE"].fillna(0) >= 0.5
    rip = clip["RIPARIAN"] == 1
    clip[~young & ~rip].plot(ax=axes[1], facecolor="#c5d3bd", edgecolor=EDGE, linewidth=0.35)
    clip[young & ~rip].plot(ax=axes[1], facecolor=YOUNG, edgecolor=EDGE, linewidth=0.35)
    clip[rip].plot(ax=axes[1], facecolor=RIPARIAN, edgecolor=RIPARIAN, linewidth=0.2)
    axes[1].set_title(f"LETO management units: {len(clip):,} in view", color=INK, fontsize=15, loc="left")
    for ax in axes:
        ax.set_xlim(bounds[0], bounds[2])
        ax.set_ylim(bounds[1], bounds[3])
        ax.set_xticks([])
        ax.set_yticks([])
        ax.set_facecolor("#e4e0d5")
        for s in ax.spines.values():
            s.set_visible(False)
    fig.tight_layout(rect=(0, 0, 1, 0.95))
    OUT.mkdir(parents=True, exist_ok=True)
    fig.savefig(OUT / "fig_stands_suwannee.png", facecolor=BG)
    info = {"window_5070": bounds, "pixel_classes_in_view": int(len(classes)),
            "units_in_view": int(len(clip)), "young_units_in_view": int((young & ~rip).sum()),
            "riparian_units_in_view": int(rip.sum())}
    (OUT / "fig_stands_suwannee.json").write_text(json.dumps(info, indent=2))
    print(json.dumps(info, indent=2))


if __name__ == "__main__":
    main()
