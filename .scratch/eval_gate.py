"""The land-use prototype gate on the v4 run: chips (the pivot first), CDL under them, acres by combination."""
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import rasterio
from scipy import ndimage

from pipeline.s1_initial_state.add_back_methods import METHOD_BIT, METHOD_PRIORITY
from pipeline.s1_initial_state.county_improvement import TreeMapProvenance as TP
from pipeline.s1_initial_state.landuse_prototype_gate import LandUse, PrototypeGate

S = Path(sys.argv[1])
run, out = S / "v4_full/aoi_5county", S / "landuse_gate"
gate = PrototypeGate.load(out / "landuse_gate.json")
with rasterio.open(run / "treemap2022_provenance.tif") as s:
    prov, t = s.read(1), s.transform
bits = rasterio.open(run / "add_back_method_bits.tif").read(1)
trailing, cls22 = rasterio.open(out / "landuse_gate.tif").read()
crop_y, hay_y = rasterio.open(out / "cdl_2019_2023_counts.tif").read()
gated = gate.gated(trailing)
AC = 0.2224
names = {int(c): c.name for c in LandUse}

added = TP.added_back(prov)
hole = np.isin(prov, (TP.UNMAPPED_LAND, TP.ADDED_BACK, TP.ADDED_BACK_YOUNG))
print(f"gate years N={gate.years}")
print(f"published TreeMap gated: {gated[prov == TP.PUBLISHED].mean():.1%}")
print(f"holes gated:             {gated[hole].mean():.1%}")
print(f"v4 added back gated:     {(gated & added).sum() * AC:,.0f} of {added.sum() * AC:,.0f} ac")
print("\ncombination              proposed_ac  gated%   added_ac  added gated_ac")
for combo in range(1, 8):
    name = " + ".join(str(m).split("_")[0] for m in METHOD_PRIORITY if combo & METHOD_BIT[m])
    m, a = hole & (bits == combo), added & (bits == combo)
    print(f"{name:24} {m.sum() * AC:11,.0f}  {gated[m].mean():6.1%}  {a.sum() * AC:9,.0f}  {(gated & a).sum() * AC:10,.0f}")

sites = pd.read_csv("docs/improved-rasters-fl/data/chip_sites.csv")
lab_add, _ = ndimage.label(added, structure=np.ones((3, 3)))
print("\nchip patches: gated%, nearest class 2022 (mode), CDL crop/hay years (median)")
for _, r in sites.iterrows():
    if r.use == "rejected_chip":
        bit = 2 if r.kind == "obata_alone" else 4
        lab, _ = ndimage.label((bits == bit) & (prov == TP.UNMAPPED_LAND), structure=np.ones((3, 3)))
    else:
        lab = lab_add
    c, rr = int((r.x - t.c) // 30), int((t.f - r.y) // 30)
    win = lab[rr - 15:rr + 16, c - 15:c + 16]
    ids, cnt = np.unique(win[win > 0], return_counts=True)
    mask = lab == ids[cnt.argmax()]
    tag = r.kind if isinstance(r.kind, str) else f"S{int(r.stratum)}"
    v, n = np.unique(cls22[mask], return_counts=True)
    print(f"  {r.use:15} {tag:13} {mask.sum() * AC:5.0f} ac  gated {gated[mask].mean():6.1%}  "
          f"2022 {names.get(int(v[n.argmax()]), v[n.argmax()]):20} trailing med {np.median(trailing[mask]):.0f}  "
          f"CDL crop {np.median(crop_y[mask]):.0f} hay {np.median(hay_y[mask]):.0f}")
