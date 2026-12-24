"""
#183: split Harris ``federal`` by managing agency, National Forest or not.

TPO's ``Federal (NF)`` group is National Forest removals only; non-NF federal land (Eglin and
Tyndall AFB, Avon Park, the national wildlife refuges) falls in ``Other public``
(`docs/architecture/statewide-scheduling.md` §3.3 q3). Harris ``federal`` does not tell them
apart, so ``config/ownership_policy.yaml`` sends every federal unit to ``Federal (NF)``
(``known_limitations.federal_non_nf``).

A federal unit is National Forest when at least half its area lies inside the USFS Land
Status Record System administrative-forest boundary (``BdyAdm_LSRS_AdministrativeForest``,
R2): USFS-managed land, the PAD-US ``Mang_Name = USFS`` subset. Every other federal unit
goes to ``Other public``. The result is a per-unit override, ``tpo_owner_group``, written
beside the run's ``stands.csv``:

    uv run python -m pipeline.s3_management.federal_split <run_dir> [--boundary <gdb>]

Without ``--boundary`` the declared boundary (``config/data_paths.yaml`` ``raw.usfs_admin``)
is read from the drive, else mirrored from R2. The boundary is read only inside the federal
units' extent, given in the boundary's own CRS (#214), and the split prints each group's
units and acres.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pyogrio
import shapely
from pyproj import CRS, Transformer

from pipeline.s3_management.owner_classes import load_ownership_policy, tpo_group_for

FEDERAL_OWN_CODE = 6
NF, OTHER_PUBLIC = "Federal (NF)", "Other public"
MAJORITY = 0.5
OVERRIDES = "tpo_owner_groups.csv"


def split_federal(units: gpd.GeoDataFrame, boundary: gpd.GeoDataFrame) -> pd.DataFrame:
    """``unit_id``, ``nf_share`` and ``tpo_owner_group`` for each federal unit.

    The boundary is dissolved, so overlapping forests count once, then split into its parts
    and indexed: a unit is intersected only with the parts it touches, and a unit inside a
    part is wholly National Forest without an intersection. Statewide that is the
    difference between minutes and hours for ~190,000 federal units.
    """
    fed = units[units["OWN_CODE"] == FEDERAL_OWN_CODE][["unit_id", "geometry"]]
    geoms = fed.geometry.to_numpy()
    area = shapely.area(geoms)
    inside = np.zeros(len(geoms))
    if len(geoms) and len(boundary):
        nf = boundary.to_crs(units.crs).union_all()
        parts = np.asarray(shapely.get_parts(nf))
        shapely.prepare(parts)
        tree = shapely.STRtree(parts)
        within_u, _ = tree.query(geoms, predicate="within")
        whole = np.zeros(len(geoms), dtype=bool)
        whole[within_u] = True
        inside[whole] = area[whole]
        cand_u, cand_p = tree.query(geoms, predicate="intersects")
        keep = ~whole[cand_u]
        cand_u, cand_p = cand_u[keep], cand_p[keep]
        pieces = shapely.area(shapely.intersection(geoms[cand_u], parts[cand_p]))
        inside += np.bincount(cand_u, weights=pieces, minlength=len(geoms))
    share = np.where(area > 0, np.minimum(inside / np.where(area > 0, area, 1.0), 1.0), 0.0)
    return pd.DataFrame({
        "unit_id": fed["unit_id"].to_numpy(),
        "nf_share": share,
        "tpo_owner_group": [NF if s >= MAJORITY else OTHER_PUBLIC for s in share],
    })


def bbox_in_source_crs(units: gpd.GeoDataFrame, source: Path,
                       layer: str | None = None) -> tuple[float, float, float, float]:
    """The units' extent in ``source``'s own CRS, which is what an OGR bbox filter reads (#214).

    A bbox in any other CRS selects the wrong area: degrees read against a projected
    boundary select a sliver near the origin, and every federal unit falls to Other public.
    """
    info = pyogrio.read_info(source, layer=layer)
    src_crs = CRS.from_user_input(info["crs"]) if info.get("crs") else CRS.from_epsg(4326)
    xmin, ymin, xmax, ymax = units.total_bounds
    t = Transformer.from_crs(units.crs, src_crs, always_xy=True)
    return tuple(t.transform_bounds(xmin, ymin, xmax, ymax, densify_pts=21))


def default_boundary() -> Path:
    """The declared USFS boundary: on the drive, else mirrored from R2 into the cache."""
    from pipeline.data_access import data_paths, ensure_local_dir, unavailable_reason
    declared = data_paths()["raw"]["usfs_admin"]["gdb"]
    local = ensure_local_dir(declared)
    if local is None:
        raise FileNotFoundError(f"USFS boundary {declared}: {unavailable_reason(declared)}. "
                                "Pass --boundary <gdb>.")
    return openable_gdb(Path(local))


def openable_gdb(path: Path) -> Path:
    """``path``, or its same-named inner folder when R2 stores the gdb one level deeper."""
    from pipeline.data_access import nested_candidates
    for cand in nested_candidates(Path(path)):
        try:
            pyogrio.list_layers(cand)
            return cand
        except Exception:      # pyogrio raises its own DataSourceError family
            continue
    raise FileNotFoundError(f"USFS boundary {path} does not open as a geodatabase, nor does "
                            f"{Path(path) / Path(path).name}. Move it aside and rerun to fetch "
                            "it again from R2.")


def check_coverage(routed: pd.DataFrame, stands: pd.DataFrame) -> None:
    """Every federal stand in ``stands.csv`` has an override, or the split stops now.

    The scheduler would stop on the same gap (`apply_overrides`), but only after loading the
    whole landscape; this says so in seconds, naming the units the layer lacks.
    """
    federal = set(stands.loc[stands["owner_class"] == "federal", "unit_id"])
    missing = sorted(federal - set(routed["unit_id"]))
    if missing:
        raise ValueError(f"{len(missing)} federal stands in stands.csv are not federal units in "
                         f"management_units.gpkg, e.g. {missing[:5]}")


def apply_overrides(stands: pd.DataFrame, routed: pd.DataFrame) -> pd.DataFrame:
    """``stands`` with ``tpo_owner_group``: the override where routed, the policy elsewhere.

    A federal stand with no override stops the run: it would silently fall back to the
    policy's ``Federal (NF)``, the very error this split exists to remove.
    """
    policy = load_ownership_policy()
    by_policy = stands["owner_class"].map(lambda c: tpo_group_for(c, policy))
    override = stands["unit_id"].map(dict(zip(routed["unit_id"], routed["tpo_owner_group"])))
    missed = stands.loc[(stands["owner_class"] == "federal") & override.isna(), "unit_id"]
    if len(missed):
        raise ValueError(f"{len(missed)} federal stands have no NF/other-public override, "
                         f"e.g. {list(missed[:5])}")
    return stands.assign(tpo_owner_group=override.fillna(by_policy))


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Route a run's federal units to Federal (NF) or "
                                            "Other public.")
    p.add_argument("run_dir", type=Path)
    p.add_argument("--boundary", type=Path, default=None,
                   help="USFS administrative-forest boundary (gdb or any OGR source); "
                        "default: the declared one, from the drive or R2")
    p.add_argument("--layer", default=None, help="the boundary's layer, if it has several")
    a = p.parse_args(argv)
    boundary_path = openable_gdb(a.boundary) if a.boundary else default_boundary()
    units = gpd.read_file(a.run_dir / "management_units.gpkg", layer="units",
                          where=f"OWN_CODE = {FEDERAL_OWN_CODE}",
                          columns=["unit_id", "OWN_CODE", "Acres"])
    boundary = gpd.read_file(boundary_path, layer=a.layer,
                             bbox=bbox_in_source_crs(units, boundary_path, a.layer))
    out = split_federal(units, boundary)
    out = out.merge(units[["unit_id", "Acres"]], on="unit_id")
    stands_csv = a.run_dir / "stands.csv"
    if stands_csv.exists():
        check_coverage(out, pd.read_csv(stands_csv, usecols=["unit_id", "owner_class"],
                                        dtype={"unit_id": str}))
    tmp = a.run_dir / (OVERRIDES + ".tmp")
    out.to_csv(tmp, index=False)
    tmp.replace(a.run_dir / OVERRIDES)
    summary = out.groupby("tpo_owner_group").agg(units=("unit_id", "size"), acres=("Acres", "sum"))
    print(f"{len(boundary)} boundary features read from {boundary_path}")
    print(summary.round(0).to_string())


if __name__ == "__main__":
    main()
