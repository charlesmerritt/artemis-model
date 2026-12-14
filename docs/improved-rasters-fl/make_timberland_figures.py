"""Figures and numbers for the timberland slides of docs/improved-rasters-fl/presentation.html (ADR 0006).

Reads two statewide ``leto`` runs, the one before the timberland rule (``--before``, run under
what ``all_forest`` now names) and the one after (``--after``), and writes small committed files
next to the deck: ``data/timberland_*.csv`` and ``figures/fig16_*.png``.

    uv run python docs/improved-rasters-fl/make_timberland_figures.py --before <run> --after <run>
    uv run python docs/improved-rasters-fl/make_timberland_figures.py ... --only reserved \\
        --treemap <TreeMap2022_CONUS.tif> --ownership <us_forest_ownership_fl.tif> --fiadb <FIADB.db>

``reserved`` is the check behind ADR 0006's rejection of FIA's RESERVCD: the acres whose donor
plot's dominant forest condition is reserved, by the pixel's owner class. It reads published
TreeMap 2022 (not a run), every third pixel each way, and FIADB's COND table.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # run as a script from anywhere

import geopandas as gpd  # noqa: E402
import matplotlib  # noqa: E402

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import rasterio  # noqa: E402
from matplotlib.patches import Patch  # noqa: E402
from PIL import Image  # noqa: E402
from rasterio.windows import from_bounds  # noqa: E402

from pipeline import leto_attributes as la  # noqa: E402
from pipeline.ids import as_id_series  # noqa: E402
from pipeline.leto_qa import UNIT_CLASS_LEGEND  # noqa: E402

HERE = Path(__file__).resolve().parent
FIG, DATA = HERE / "figures", HERE / "data"
SOUTH_FLORIDA = {"12021": "Collier", "12086": "Miami-Dade", "12087": "Monroe"}
CLASS_LABEL = {"managed": "Managed", "riparian": "Riparian (grow only)",
               "non_timberland": "Non-timberland (grow only)", "masked": "Masked (non-forest, water)"}
ACCOUNTING_PARTS = {"managed_acres": "managed", "unknown_flagged_acres": "managed",
                    "riparian_acres": "riparian", "non_timberland_acres": "non_timberland",
                    "masked_acres": "masked"}
OWNER_NAMES = {0: "unknown", 1: "nonforest", 2: "water", 3: "family", 4: "corporate", 5: "tribal",
               6: "federal", 7: "state", 8: "local"}
STRIDE = 3                                   # reserved check: every third pixel each way
PAPER, INK, LINE = "#f6f5ef", "#1b221c", "#d0d0c3"
plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 11, "axes.edgecolor": LINE,
                     "figure.facecolor": PAPER, "axes.facecolor": PAPER, "savefig.facecolor": PAPER})


def save_png(fig, name: str, colors: int = 64) -> Path:
    path = FIG / name
    fig.savefig(path, dpi=160, bbox_inches="tight")
    plt.close(fig)
    Image.open(path).convert("RGB").quantize(colors=colors, method=Image.Quantize.MEDIANCUT) \
        .save(path, optimize=True)
    return path


def area_by_class(run: Path) -> pd.Series:
    """A run's statewide unit acres by unit class, from its area accounting."""
    table = pd.read_csv(run / "qa" / "leto" / "area_accounting.csv")
    out = pd.Series(0.0, index=list(CLASS_LABEL))
    for column, unit_class in ACCOUNTING_PARTS.items():
        if column in table:
            out[unit_class] += table[column].sum()
    return out


def class_table(before: Path, after: Path) -> pd.DataFrame:
    table = pd.DataFrame({"before_acres": area_by_class(before), "after_acres": area_by_class(after)})
    table["change_acres"] = table["after_acres"] - table["before_acres"]
    table.index.name = "unit_class"
    table = table.round(0)
    table.to_csv(DATA / "timberland_area_by_class.csv")
    return table


def south_florida_units(run: Path) -> gpd.GeoDataFrame:
    frames = [gpd.read_file(run / "leto" / fips / "units.gpkg", layer="units")
              for fips in SOUTH_FLORIDA]
    units = pd.concat(frames, ignore_index=True)
    units["unit_class"] = np.where(units["owner_class"] == "masked", "masked", units["unit_class"])
    return gpd.GeoDataFrame(units, crs=frames[0].crs)


def south_florida_table(units: gpd.GeoDataFrame, names: pd.Series) -> pd.DataFrame:
    units = units.assign(federal=units["owner_class"] == "federal")
    table = (units.groupby(["FORTYPCD", "unit_class"])["Acres"].sum().unstack(fill_value=0.0))
    fed = units[units["federal"]].groupby(["FORTYPCD", "unit_class"])["Acres"].sum() \
        .unstack(fill_value=0.0).add_prefix("federal_")
    table = table.join(fed, how="left").fillna(0.0)
    table.insert(0, "forest_type", names.reindex(table.index).fillna("—").to_numpy())
    table["total_acres"] = table[[c for c in CLASS_LABEL if c in table]].sum(axis=1)
    table = table.sort_values("total_acres", ascending=False).round(0)
    table.to_csv(DATA / "timberland_south_florida.csv")
    return table


def fig_south_florida(units: gpd.GeoDataFrame, counties: gpd.GeoDataFrame) -> None:
    fig, ax = plt.subplots(figsize=(11, 9))
    for unit_class, color in UNIT_CLASS_LEGEND.items():
        part = units[units["unit_class"] == str(unit_class)]
        if len(part):
            part.plot(ax=ax, color=color, linewidth=0)
    counties.boundary.plot(ax=ax, color=INK, linewidth=0.7)
    for _, row in counties.iterrows():
        p = row.geometry.representative_point()
        ax.text(p.x, p.y, row["NAME"], ha="center", va="center", fontsize=11, fontweight="bold",
                color=INK, bbox=dict(boxstyle="round,pad=0.25", fc=PAPER, ec="none", alpha=0.85))
    ax.set_axis_off()
    ax.set_title("South Florida management units by unit class, timberland rule", loc="left",
                 fontsize=14, color=INK, fontweight="bold")
    ax.legend(handles=[Patch(color=c, label=CLASS_LABEL[str(k)]) for k, c in UNIT_CLASS_LEGEND.items()],
              loc="lower left", frameon=True, facecolor=PAPER, edgecolor=LINE, fontsize=10)
    save_png(fig, "fig16_south_florida_unit_class.png")


def reserved_check(treemap: Path, ownership: Path, fiadb: Path, vat: pd.DataFrame) -> pd.DataFrame:
    """Acres by owner class and the donor plot's status: reserved, site class 7, or neither."""
    with rasterio.open(ownership) as own, rasterio.open(treemap) as tm:
        window = from_bounds(*own.bounds, tm.transform).round_offsets().round_lengths()
        values = tm.read(1, window=window)[::STRIDE, ::STRIDE]
        owners = own.read(1)[::STRIDE, ::STRIDE]
        tm_nodata, own_nodata = tm.nodata, own.nodata
    rows, cols = min(values.shape[0], owners.shape[0]), min(values.shape[1], owners.shape[1])
    values, owners = values[:rows, :cols], owners[:rows, :cols]
    keep = (values > 0) & (values != tm_nodata) & (owners != own_nodata)
    cells = pd.DataFrame({"Value": values[keep].astype(np.int64), "own": owners[keep]}) \
        .value_counts().rename("cells").reset_index()
    plots = vat[["Value", "PLT_CN"]].assign(Value=lambda f: pd.to_numeric(f["Value"]).astype(np.int64))
    cells = cells.merge(plots, on="Value", how="left")
    wanted = sorted(set(cells["PLT_CN"].dropna()))
    con = sqlite3.connect(f"{fiadb.resolve().as_uri()}?mode=ro", uri=True)
    try:
        con.execute("CREATE TEMP TABLE wanted (PLT_CN TEXT PRIMARY KEY)")
        con.executemany("INSERT INTO wanted VALUES (?)", [(cn,) for cn in wanted])
        cond = pd.read_sql("SELECT CAST(PLT_CN AS TEXT) AS PLT_CN, CONDID, COND_STATUS_CD, "
                           "CONDPROP_UNADJ, RESERVCD, SITECLCD FROM COND WHERE CAST(PLT_CN AS TEXT) "
                           "IN (SELECT PLT_CN FROM wanted)", con)
    finally:
        con.close()
    dominant = la.dominant_conditions(cond).set_index("PLT_CN")
    cells = cells.join(dominant[["RESERVCD", "SITECLCD"]], on="PLT_CN")
    cells["donor_status"] = np.select(
        [cells["RESERVCD"] == 1, cells["SITECLCD"] == 7, cells["SITECLCD"].between(1, 6)],
        ["reserved", "site_class_7", "timberland"], "unjudged")
    cells["owner_class"] = cells["own"].map(OWNER_NAMES)
    cells["acres"] = cells["cells"] * (30 * 30 / 4046.8564224) * STRIDE * STRIDE
    table = cells.pivot_table(index="owner_class", columns="donor_status", values="acres",
                              aggfunc="sum", fill_value=0.0).round(-3)
    table.to_csv(DATA / "timberland_reserved_donor.csv")
    return table


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--before", type=Path, required=True)
    parser.add_argument("--after", type=Path, required=True)
    parser.add_argument("--vat", type=Path, required=True, help="TreeMap2022_CONUS.tif.vat.dbf")
    parser.add_argument("--counties", type=Path, required=True, help="countyp010g.shp")
    parser.add_argument("--treemap", type=Path)
    parser.add_argument("--ownership", type=Path)
    parser.add_argument("--fiadb", type=Path)
    parser.add_argument("--only", nargs="+", choices=["classes", "south", "reserved"],
                        default=["classes", "south"])
    args = parser.parse_args(argv)
    FIG.mkdir(exist_ok=True)
    DATA.mkdir(exist_ok=True)
    vat = gpd.read_file(args.vat, columns=["Value", "PLT_CN", "FORTYPCD", "ForTypName"],
                        ignore_geometry=True)
    vat["PLT_CN"] = as_id_series(vat["PLT_CN"], column="PLT_CN")
    if "classes" in args.only:
        print(class_table(args.before, args.after).to_string())
    if "south" in args.only:
        names = vat.drop_duplicates("FORTYPCD").set_index(
            pd.to_numeric(vat.drop_duplicates("FORTYPCD")["FORTYPCD"]))["ForTypName"]
        units = south_florida_units(args.after)
        print(south_florida_table(units, names).head(12).to_string())
        counties = gpd.read_file(args.counties).query("STATE == 'FL'")
        counties = counties[counties["ADMIN_FIPS"].isin(SOUTH_FLORIDA)].dissolve("NAME") \
            .reset_index().to_crs(units.crs)
        fig_south_florida(units, counties)
    if "reserved" in args.only:
        print(reserved_check(args.treemap, args.ownership, args.fiadb, vat).to_string())


if __name__ == "__main__":
    main()
