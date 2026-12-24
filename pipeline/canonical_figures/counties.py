"""County maps for the canonical figures: a run's counties, their boundaries, and choropleths.

The boundaries come from the configured county layer (``raw.counties.p010g_shp`` in
``config/data_paths.yaml``) through `pipeline.data_access`: the drive first, R2 after. Every
county key from every source, the layer's included, goes through
`tpo_nrum.current_fips`, so Miami-Dade joins whether a source keys it 12025 or 12086.

A map figure's frame carries each county's outline as WKT (``geometry_wkt``), simplified to
the figure's scale and in the run's CRS, so the CSV holds everything the PNG draws.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path

import geopandas as gpd
import pandas as pd
import shapely
from matplotlib.cm import ScalarMappable
from matplotlib.colors import Colormap, Normalize
from matplotlib.figure import Figure
from matplotlib.patches import Patch

from pipeline import data_access
from pipeline.canonical_figures import MissingFigureInput, style
from pipeline.s1_initial_state.run_counties import UnknownCounty, check_fips
from pipeline.s3_management.tpo_nrum import FIPS_RENAMED, current_fips

OUTLINE_POINTS = 1000           # an outline keeps detail down to 1/this of the map's extent
CYCLE_COLUMN = "cuft_cycle_"    # plan.csv.gz's planned harvest per cycle, ft³


def county_fips(keys: pd.Series) -> pd.Series:
    """Five-digit, current county FIPS from keys read as text, integers or floats."""
    return keys.map(lambda key: current_fips(f"{int(float(key)):05d}"))


def run_counties(plan: pd.DataFrame) -> pd.Series:
    """Each planned unit's county: the plan's ``county_fips`` (a survey-unit plan has it), else
    the FIPS a LETO unit id starts with (``12003-7``)."""
    keys = plan["county_fips"] if "county_fips" in plan else plan["unit_id"].str.split("-").str[0]
    return county_fips(keys)


def planned_harvest(plan: pd.DataFrame) -> pd.Series:
    """Each run county's planned harvest over the horizon (ft³), indexed by ``county_fips``."""
    cols = [c for c in plan.columns if c.startswith(CYCLE_COLUMN)]
    return plan[cols].sum(axis=1).groupby(run_counties(plan)).sum().rename_axis("county_fips")


def county_layer() -> Path:
    """The configured county layer, local: on the drive, or mirrored from R2."""
    declared = Path(data_access.data_paths()["raw"]["counties"]["p010g_shp"])
    folder = data_access.ensure_local_dir(declared.parent)    # a shapefile needs its siblings
    if folder is None:
        raise MissingFigureInput(f"the county maps need the county layer: "
                                 f"{data_access.unavailable_reason(declared)}")
    for cand in data_access.nested_candidates(Path(folder), declared.name):
        if cand.exists():
            return cand
    raise MissingFigureInput(f"the county maps need the county layer: no {declared.name} in "
                             f"{folder} or one level down")


def county_boundaries(fips: Iterable[str], crs: str) -> gpd.GeoDataFrame:
    """One row per county in ``fips`` (current codes, in that order): ``county_fips``,
    ``county`` (its name) and its geometry in ``crs``. A county the layer lacks is
    :class:`UnknownCounty`, never a silent gap in a map."""
    wanted = list(dict.fromkeys(current_fips(check_fips(f)) for f in fips))
    keys = wanted + [old for old, new in FIPS_RENAMED.items() if new in wanted]
    layer = county_layer()
    quoted = ", ".join(f"'{k}'" for k in keys)
    rows = gpd.read_file(layer, where=f"ADMIN_FIPS IN ({quoted})")
    rows["county_fips"] = county_fips(rows["ADMIN_FIPS"])
    missing = sorted(set(wanted) - set(rows["county_fips"]))
    if missing:
        raise UnknownCounty(f"county {', '.join(missing)} is not in {layer}")
    rows = rows.to_crs(crs).rename(columns={"NAME": "county"})
    rows = rows.dissolve(by="county_fips", aggfunc="first").reindex(wanted).reset_index()
    return rows[["county_fips", "county", "geometry"]]


def with_outlines(frame: pd.DataFrame, crs: str) -> pd.DataFrame:
    """``frame`` (one row per ``county_fips``) with its counties' names and ``geometry_wkt``."""
    bounds = county_boundaries(frame["county_fips"], crs)
    minx, miny, maxx, maxy = bounds.total_bounds
    outline = bounds.geometry.simplify(max(maxx - minx, maxy - miny) / OUTLINE_POINTS)
    shapes = bounds[["county_fips", "county"]].assign(
        geometry_wkt=shapely.to_wkt(outline.values, rounding_precision=0))
    return shapes.merge(frame, on="county_fips")


def county_map(frame: pd.DataFrame, values: pd.Series, cmap: Colormap, norm: Normalize, *,
               title: str, subtitle: str, label: str, no_value: str | None = None,
               flags: Mapping[str, pd.Series] | None = None) -> Figure:
    """A choropleth of ``frame``'s outlines coloured by ``values`` on ``cmap``/``norm``, with a
    colour bar named ``label``. A county without a value is hatched, never coloured, and the
    legend names it ``no_value``. ``flags`` (legend label -> mask of counties without a value)
    draws each such category in a pattern of its own instead."""
    fig = Figure(figsize=(style.WIDTH * 0.7, style.WIDTH * 0.62))
    ax = fig.subplots()
    shapes = gpd.GeoSeries(shapely.from_wkt(frame["geometry_wkt"]), index=frame.index)
    filled = values.notna()
    if filled.any():
        shapes[filled].plot(ax=ax, color=[cmap(norm(v)) for v in values[filled]],
                            edgecolor=style.SURFACE, linewidth=0.5)
    legend = []
    flagged = pd.Series(False, index=frame.index)
    for (flag, mask), pattern in zip((flags or {}).items(), _FLAGGED, strict=False):
        mask = mask & ~filled
        flagged |= mask
        if mask.any():
            shapes[mask].plot(ax=ax, **pattern, linewidth=0.5)
        legend.append(Patch(**pattern, label=flag))
    if (~filled & ~flagged).any():
        shapes[~filled & ~flagged].plot(ax=ax, **_HATCHED, linewidth=0.5)
    if no_value is not None:
        legend.insert(0, Patch(**_HATCHED, label=no_value))
    if legend:
        ax.legend(handles=legend, loc="lower left")
    ax.set_aspect("equal")
    ax.set_axis_off()
    over, under = bool(values.max() > norm.vmax), bool(values.min() < norm.vmin)
    fig.colorbar(ScalarMappable(norm, cmap), ax=ax, shrink=0.7, label=label,
                 extend=_EXTEND[over, under])
    fig.suptitle(title, x=0.01, y=0.99, ha="left", va="top", fontsize=style.TITLE_SIZE)
    fig.text(0.01, 0.93, subtitle, ha="left", va="top", fontsize=style.SUBTITLE_SIZE,
             color=style.INK_SECONDARY)
    fig.tight_layout(rect=(0, 0, 1, 0.9))
    return fig


_EXTEND = {(False, False): "neither", (True, False): "max", (False, True): "min",
           (True, True): "both"}     # (values above the scale, values below it): the bar's arrows
_HATCHED = {"facecolor": style.SURFACE, "edgecolor": style.INK_SECONDARY, "hatch": "////"}
_FLAGGED = ({"facecolor": style.NEUTRAL, "edgecolor": style.INK_SECONDARY, "hatch": "...."},
            {"facecolor": style.SURFACE, "edgecolor": style.INK_SECONDARY, "hatch": "xxxx"},
            {"facecolor": style.NEUTRAL, "edgecolor": style.INK_SECONDARY, "hatch": "\\\\"})
# ``flags``' patterns, in order: each apart from the others and from the no-value hatch
