"""Step 5 — every scheduled cut, and the cut-by-cut frames painted stand by stand.

The deck's step 5 (`experiments/2026-10-08_permissive-menus/04_deck_frames.py`) painted each
pixel by its pixel class's plan. Here each pixel takes its LETO management unit's plan: the
units are rasterised (`MU_ID`) on the v4 grid, which is the deck's grid. Cut events are the
deck's `cut_events` (the cut type read from the operations rendered into the stand's keyfile),
with this experiment's SDI tables for the replanting. Riparian units grow untreated. Masked
units (Harris unknown) are not scheduled and show as non-forest.

Writes `outputs/leto-v4/events.csv.gz`, `landscape_by_cycle.csv`, `frames/cut_<year>.png` and
`frames.json`.

    uv run python experiments/2026-10-19_fl5-leto-stands/05_frames.py
"""

from __future__ import annotations

import json
import sqlite3

import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio
from rasterio.features import rasterize

import common as C
from pipeline.ids import as_id_series

DECK = C.REPO / "experiments/2026-10-05_fl5-harvest-deck"
VIZ = C.REPO / "experiments/2026-08-24_leto-ca-forest-viz"
import sys  # noqa: E402

# The FL5 deck's map helpers import 2026-08-24's own `common`; lend them that name while they load.
sys.modules.pop("common")
sys.path[:0] = [str(DECK), str(VIZ)]
import deck_maps as M  # noqa: E402

sys.path.remove(str(VIZ))
sys.modules["common"] = C

DS = C.load("deck_schedule", C.PERMISSIVE / "03_deck_schedule.py")
TL = C.load("timing_library_20260914", C.REPO / "weekly-artifact/2026-09-14/make_timing_library.py")
FRAMES = C.OUTPUTS / C.SET_NAME / "frames"
OUT = C.OUTPUTS / C.SET_NAME
CLEARCUT, PARTIAL = "#b3261e", "#f2a33a"
VOL_MAX = 5000.0
N_CYCLES = 10
INV_YEAR = 2022


def unit_raster(transform, shape) -> np.ndarray:
    units = gpd.read_file(C.UNITS_GPKG, layer="management_units", columns=["MU_ID"])
    return rasterize(((g, int(m)) for g, m in zip(units.geometry, units["MU_ID"])),
                     out_shape=shape, transform=transform, fill=0, dtype="int32")


def main() -> None:
    FRAMES.mkdir(parents=True, exist_ok=True)
    stands = pd.read_csv(C.STANDS_CSV, dtype={"PLT_CN": str, "unit_id": str, "tm_id": str})
    plan = pd.read_csv(OUT / "plan.csv.gz", dtype={"PLT_CN": str})
    plan["PLT_CN"] = as_id_series(plan["PLT_CN"], column="PLT_CN")
    plan = plan.merge(stands[["unit_id", "stand_age", "forest_branch"]],
                      left_on="stand_id", right_on="unit_id").drop(columns="unit_id")

    con = sqlite3.connect(C.FVS_DATA_DB)
    sdi = TL.stand_sdi_tables(pd.read_sql("SELECT * FROM FVS_TreeInit_Plot", con))
    con.close()
    plot_age = stands.drop_duplicates("PLT_CN").set_index("PLT_CN")["stand_age"]
    config = DS.menus.load_variant_config(next(v for v in DS.menus.VARIANTS if v.name == DS.VARIANT))
    events = DS.cut_events(plan, config, sdi, plot_age)
    events.to_csv(OUT / "events.csv.gz", index=False)

    viol = pd.read_csv(OUT / "deviation_by_cycle.csv")
    target = float(json.loads((OUT / "summary.json").read_text())["target_cuft_per_cycle"])
    by_cycle = (viol[viol["dimension"] == "county"].groupby("cycle", as_index=False)["volume_cuft"]
                .sum().assign(target_cuft=target))
    by_cycle["deviation_pct"] = 100 * (by_cycle["volume_cuft"] - target) / target
    by_cycle.to_csv(OUT / "landscape_by_cycle.csv", index=False)
    by_cycle = by_cycle.set_index("cycle")

    lib = pd.read_csv(C.WORK / C.SET_NAME / "library_repeat_offsets_25.csv",
                      dtype={"PLT_CN": str, "unit_id": str})
    run_of = lib.set_index(["unit_id", "prescription"])["run_hash"]
    plan["run_hash"] = run_of.reindex(list(zip(plan["stand_id"], plan["prescription"]))).to_numpy()
    if plan["run_hash"].isna().any():
        raise SystemExit("a plan stand has no run in the library")
    cyc = pd.read_csv(C.WORK / "fvs_cycles.csv.gz", usecols=["run_hash", "cycle", "MCuFt"])
    standing = cyc.pivot_table(index="run_hash", columns="cycle", values="MCuFt", aggfunc="first")

    with rasterio.open(C.TREEMAP_TIF) as src:
        transform, shape = src.transform, src.shape
    mu = unit_raster(transform, shape)
    pos = pd.Series(np.arange(len(plan)), index=plan["stand_id"].str.removeprefix("MU").astype(int))
    lookup = np.full(int(mu.max()) + 1, -1, dtype=np.int64)
    lookup[pos.index.to_numpy()] = pos.to_numpy()
    ix = lookup[mu]
    in_plan = ix >= 0
    riparian = np.zeros(shape, dtype=bool)
    riparian[in_plan] = (plan["unit_class"].to_numpy() == "riparian")[ix[in_plan]]
    stand_pos = pd.Series(np.arange(len(plan)), index=plan["stand_id"])

    stats = {"pixels_in_plan_acres": round(float(in_plan.sum() * C.CELL_ACRES)), "cycles": []}
    for k in range(N_CYCLES + 1):
        year = INV_YEAR + 5 * k
        vol = standing[k].reindex(plan["run_hash"]).to_numpy()
        vol_px = np.zeros(shape, dtype=np.float32)
        vol_px[in_plan] = vol[ix[in_plan]]
        rgb = M.base_rgb()
        M.paint_greens(rgb, in_plan, vol_px, VOL_MAX)
        row = {"cycle": k, "year": year,
               "mean_standing_cuft_ac": round(float(vol_px[in_plan].mean()), 1)}
        if k >= 1:
            ev = events[events["cycle"] == k]
            for cut, colour in (("partial", PARTIAL), ("clearcut", CLEARCUT)):
                flag = np.zeros(len(plan), dtype=bool)
                flag[stand_pos.reindex(ev.loc[ev["cut"] == cut, "stand_id"].unique()).to_numpy()] = True
                px = np.zeros(shape, dtype=bool)
                px[in_plan] = flag[ix[in_plan]]
                px &= ~riparian
                rgb[px] = M.hex_rgb(colour)
                row[f"{cut}_acres_painted"] = round(float(px.sum() * C.CELL_ACRES))
                row[f"{cut}_acres_plan"] = round(float(ev.loc[ev["cut"] == cut]
                                                        .drop_duplicates("stand_id")["acres"].sum()))
                row[f"{cut}_stands"] = int(ev.loc[ev["cut"] == cut, "stand_id"].nunique())
            b = by_cycle.loc[k]
            row.update(planned_cuft=float(b["volume_cuft"]), target_cuft=float(b["target_cuft"]),
                       deviation_pct=round(float(b["deviation_pct"]), 1))
            top = (ev.drop_duplicates("stand_id").groupby("base_prescription")["acres"].sum()
                   .sort_values(ascending=False).head(3).round(0))
            row["top_prescriptions_acres"] = top.to_dict()
        M.render_one(rgb, FRAMES / f"cut_{year}.png", labels=False, stamp=str(year))
        stats["cycles"].append(row)
        print(row, flush=True)
    (OUT / "frames.json").write_text(json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()
