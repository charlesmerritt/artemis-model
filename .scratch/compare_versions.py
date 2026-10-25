"""Land-use prototype gate applied to each add-back version v1-v4 on FL5: acres, FIA, EVT classes, test patches."""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import rasterio
from scipy import ndimage

from pipeline.s1_initial_state.county_improvement import Grid, Inputs, TreeMapProvenance as TP, read_on_grid
from pipeline.s1_initial_state.landuse_prototype_gate import LandUse, PrototypeGate

S = Path(sys.argv[1])
RUNS = {v: S / "gated" / v / "aoi_5county" for v in ("v1g", "v2g", "v3g", "v4g")} if "--gated" in sys.argv else {"v1": S / "published_v1", "v2": S / "v2_full/aoi_5county",
        "v3": S / "v3_full/aoi_5county", "v4": S / "v4_full/aoi_5county"}
V4 = S / "v4_full/aoi_5county"   # the test patches are located on the v4 run
AC, FIA, FIA_SE = 0.2224, 1_255_424, 0.06
gate = PrototypeGate.load(S / "landuse_gate/landuse_gate.json")
trailing, cls22 = rasterio.open(S / "landuse_gate/landuse_gate.tif").read()
gated = gate.gated(trailing)
with rasterio.open(V4 / "treemap2022_provenance.tif") as s:
    prov4, t = s.read(1), s.transform
published_ac = (prov4 == TP.PUBLISHED).sum() * AC
tif, csv = Inputs(landfire=S / "inputs/landfire").evt(2022)
evt = read_on_grid(tif, Grid(t, prov4.shape), fill=-9999)
GROUPS = {"pasture/hay 7997": [7997], "roads 7299": [7299], "developed 7296-98": [7296, 7297, 7298],
          "quarry 7295": [7295], "crop 7993-96": [7993, 7994, 7995, 7996]}

def fia(added_ac):
    total = published_ac + added_ac
    return f"{total / FIA:.1%}, {(total - FIA) / (FIA * FIA_SE):+.2f} SE"

added = {v: TP.added_back(rasterio.open(p / "treemap2022_provenance.tif").read(1)) for v, p in RUNS.items()}
rows = []
for v, a in added.items():
    g = a & gated
    row = {"version": v, "added_ac": a.sum() * AC, "gated_ac": g.sum() * AC,
           "gated_pct": g.sum() / a.sum(), "kept_ac": (a & ~gated).sum() * AC,
           "fia_before": fia(a.sum() * AC), "fia_after": fia((a & ~gated).sum() * AC)}
    for name, codes in GROUPS.items():
        on = a & np.isin(evt, codes)
        row[f"{name} before"] = on.sum() * AC
        row[f"{name} after"] = (on & ~gated).sum() * AC
    for c in LandUse:
        if c.group.value == "non_forest":
            row[f"gated as {c.name.lower()}"] = (g & (cls22 == c)).sum() * AC
    rows.append(row)
table = pd.DataFrame(rows).set_index("version")
pd.set_option("display.width", 200, "display.float_format", "{:,.0f}".format)
print(f"published TreeMap {published_ac:,.0f} ac = {fia(0)}; gate N={gate.years}; MMU not re-run\n")
print(table[["added_ac", "gated_ac", "gated_pct", "kept_ac", "fia_before", "fia_after"]]
      .to_string(formatters={"gated_pct": "{:.1%}".format}))
print("\nadd-back on EVT 2022 land-use classes, before -> after the gate (ac)")
for name in GROUPS:
    print(f"  {name:20}" + "".join(f"  {v}: {table.loc[v, f'{name} before']:7,.0f} -> {table.loc[v, f'{name} after']:6,.0f}"
                                   for v in RUNS))
print("\ngated acres by the nearest class in 2022")
print(table[[c for c in table if c.startswith("gated as")]].to_string())

# Test patches, located on the v4 run as eval_gate.py does.
bits4 = rasterio.open(V4 / "add_back_method_bits.tif").read(1)
lab_add, _ = ndimage.label(TP.added_back(prov4), structure=np.ones((3, 3)))
sites = pd.read_csv("docs/improved-rasters-fl/data/chip_sites.csv")
print("\ntest patches: % of the patch added back, before -> after the gate")
for _, r in sites.iterrows():
    if r.use == "rejected_chip":
        bit = 2 if r.kind == "obata_alone" else 4
        lab, _ = ndimage.label((bits4 == bit) & (prov4 == TP.UNMAPPED_LAND), structure=np.ones((3, 3)))
    else:
        lab = lab_add
    c, rr = int((r.x - t.c) // 30), int((t.f - r.y) // 30)
    win = lab[rr - 15:rr + 16, c - 15:c + 16]
    ids, cnt = np.unique(win[win > 0], return_counts=True)
    mask = lab == ids[cnt.argmax()]
    tag = r.kind if isinstance(r.kind, str) else f"S{int(r.stratum)}"
    cells = "".join(f"  {v}: {added[v][mask].mean():4.0%} -> {(added[v] & ~gated)[mask].mean():4.0%}" for v in RUNS)
    print(f"  {r.use:15} {tag:12} {mask.sum() * AC:4.0f} ac{cells}")
