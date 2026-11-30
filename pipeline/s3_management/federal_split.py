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

    uv run python -m pipeline.s3_management.federal_split <run_dir> --boundary <gdb>
"""

from __future__ import annotations

import argparse
from pathlib import Path

import geopandas as gpd
import pandas as pd

from pipeline.s3_management.owner_classes import load_ownership_policy, tpo_group_for

FEDERAL_OWN_CODE = 6
NF, OTHER_PUBLIC = "Federal (NF)", "Other public"
MAJORITY = 0.5
OVERRIDES = "tpo_owner_groups.csv"


def split_federal(units: gpd.GeoDataFrame, boundary: gpd.GeoDataFrame) -> pd.DataFrame:
    """``unit_id``, ``nf_share`` and ``tpo_owner_group`` for each federal unit."""
    fed = units[units["OWN_CODE"] == FEDERAL_OWN_CODE][["unit_id", "geometry"]]
    nf = boundary.to_crs(units.crs).union_all()
    area = fed.geometry.area
    inside = fed.geometry.intersection(nf).area
    share = (inside / area).where(area > 0, 0.0)
    return pd.DataFrame({
        "unit_id": fed["unit_id"].to_numpy(),
        "nf_share": share.to_numpy(),
        "tpo_owner_group": [NF if s >= MAJORITY else OTHER_PUBLIC for s in share],
    })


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
    p.add_argument("--boundary", type=Path, required=True,
                   help="USFS administrative-forest boundary (gdb or any OGR source)")
    a = p.parse_args(argv)
    units = gpd.read_file(a.run_dir / "management_units.gpkg", layer="units",
                          where=f"OWN_CODE = {FEDERAL_OWN_CODE}",
                          columns=["unit_id", "OWN_CODE", "Acres"])
    boundary = gpd.read_file(a.boundary, bbox=tuple(units.to_crs(4326).total_bounds))
    out = split_federal(units, boundary)
    out = out.merge(units[["unit_id", "Acres"]], on="unit_id")
    out.to_csv(a.run_dir / OVERRIDES, index=False)
    print(out.groupby("tpo_owner_group").agg(units=("unit_id", "size"), acres=("Acres", "sum")))


if __name__ == "__main__":
    main()
