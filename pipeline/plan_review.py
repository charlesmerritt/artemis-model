"""Questions a finished plan should survive, answered from its run folder.

    uv run python -m pipeline.plan_review <run_dir> --out <dir> [--sample N]

``outputs`` checks that a run agrees with itself. This module asks whether what it says is
believable: which land it cuts, whose, of which forest types, how fast the forest has to grow
to supply it, and what a person should look at on imagery. It reads ``plan.csv.gz``,
``stands.csv`` and ``outputs/trajectories.csv.gz``, writes small CSVs to ``--out`` (which must
be outside the run folder), and changes nothing the run wrote. It needs pandas only: no
polygon, raster or FVS run.

Written for the Florida statewide review (`experiments/2026-12-31_florida-review`), but no
county, owner or state is named in the code except the :data:`WATCH_COUNTIES` default.
"""

from __future__ import annotations

import argparse
import json
import logging
from collections.abc import Iterable, Mapping
from itertools import pairwise
from pathlib import Path

import numpy as np
import pandas as pd

from pipeline import fia_evalid
from pipeline.s3_management.regime_assignment import (
    GROW_ONLY_UNIT_CLASSES,
    PrescriptionFamily,
    load_regimes_config,
    prescription_families,
)

log = logging.getLogger("artemis.review")

REPO = Path(__file__).resolve().parents[1]
CYCLE_PREFIX = "cuft_cycle_"
CYCLE_LENGTH = 5                                               # years; config/projection.yaml
NONE, THINNING, CLEARCUT = "none", "thinning", "clearcut"      # outputs_stage.Activity labels
PLAN_DTYPES = {"stand_id": str, "PLT_CN": str, "county_fips": str, "survey_unit": str}
STAND_COLUMNS = ["unit_id", "FORTYPCD", "forest_branch", "stand_age", "origin"]
TRAJECTORY_COLUMNS = ["unit_id", "run_hash", "cycle", "owner_class", "unit_class", "acres",
                      "Age", "activity", "standing_mcuft", "removed_cuft"]
AGE_EDGES = (0, 15, 20, 25, 30, 40, 50, 60, 80, 100, np.inf)
# Counties holding Everglades National Park and Big Cypress National Preserve: FIA measures no
# harvest removals in any of them.
WATCH_COUNTIES = {"12021": "Collier", "12086": "Miami-Dade", "12087": "Monroe"}
FOREST_TYPE_GROUPS = (       # FIA forest type group: first code, last code, name
    (100, 139, "other softwoods"), (140, 149, "longleaf / slash pine"),
    (160, 169, "loblolly / shortleaf pine"), (170, 199, "other softwoods"),
    (400, 409, "oak / pine"), (500, 520, "oak / hickory"), (600, 609, "oak / gum / cypress"),
    (700, 722, "elm / ash / cottonwood"), (960, 976, "other hardwoods"),
    (980, 989, "tropical hardwoods"), (990, 995, "exotic hardwoods"), (999, 999, "nonstocked"))


class ReviewInputError(ValueError):
    """The run folder's tables cannot be joined into one landscape."""


def forest_type_group(code: float) -> str:
    """
    >>> [forest_type_group(c) for c in (142, 161, 609, 982, 992, 999, float("nan"))]
    ['longleaf / slash pine', 'loblolly / shortleaf pine', 'oak / gum / cypress', 'tropical hardwoods', 'exotic hardwoods', 'nonstocked', 'unknown']
    """
    if pd.isna(code):
        return "unknown"
    for first, last, name in FOREST_TYPE_GROUPS:
        if first <= int(code) <= last:
            return name
    return f"type {int(code)}"


def cycle_columns(plan: pd.DataFrame) -> list[str]:
    return sorted((c for c in plan if c.startswith(CYCLE_PREFIX)),
                  key=lambda c: int(c.removeprefix(CYCLE_PREFIX)))


def landscape(plan: pd.DataFrame, stands: pd.DataFrame,
              families: Mapping[str, str]) -> pd.DataFrame:
    """The plan with each unit's forest type, age, prescription family and ``eligible`` flag.

    ``eligible`` is whether the unit may be cut at all: not riparian, not non-timberland. A
    planned unit with no row in ``stands`` stops the review.
    """
    out = plan.rename(columns={"stand_id": "unit_id"}).merge(
        stands[[c for c in STAND_COLUMNS if c in stands]], on="unit_id", how="left",
        validate="1:1", indicator="_found")
    lost = out.loc[out["_found"] != "both", "unit_id"]
    if len(lost):
        raise ReviewInputError(f"{len(lost)} planned units are not in stands.csv: "
                               f"{lost.head(3).tolist()}")
    unknown = sorted(set(out["base_prescription"]) - set(families))
    if unknown:
        raise ReviewInputError(f"prescriptions with no declared family: {unknown}")
    out["eligible"] = ~out["unit_class"].isin(GROW_ONLY_UNIT_CLASSES)
    family = out["base_prescription"].map({k: str(v) for k, v in families.items()})
    out["family"] = family.where(out["eligible"], PrescriptionFamily.NO_MANAGEMENT.value)
    out["forest_type_group"] = out["FORTYPCD"].map(forest_type_group)
    return out.drop(columns="_found")


def eligibility(land: pd.DataFrame, by: list[str]) -> pd.DataFrame:
    """Per ``by``: acres, the acres that may be cut, those given a cutting prescription or a
    clearcut, those cut on paper but losing no merchantable wood, and the volume removed."""
    cutting = land["eligible"] & (land["family"] != PrescriptionFamily.NO_MANAGEMENT.value)
    acres = land["acres"]
    frame = land[by].assign(
        acres=acres, eligible_acres=acres.where(land["eligible"], 0.0),
        cutting_acres=acres.where(cutting, 0.0),
        clearcut_acres=acres.where(
            cutting & (land["family"] == PrescriptionFamily.REGENERATION_HARVEST.value), 0.0),
        cut_without_volume_acres=acres.where(cutting & (land["total_removed_cuft"] <= 0), 0.0),
        removed_cuft=land["total_removed_cuft"])
    out = frame.groupby(by, as_index=False, dropna=False).sum()
    out["cutting_share_of_eligible"] = (out["cutting_acres"] / out["eligible_acres"]).where(
        out["eligible_acres"] > 0)
    return out


def implied_growth(start: float, end: float, removed: float, years: int) -> float:
    """The net growth a year that a plan's own totals imply: what is left at the end, plus what
    was taken, less what was there.

    >>> implied_growth(start=100.0, end=150.0, removed=50.0, years=50)
    2.0
    """
    return (end + removed - start) / years


def growth_against_fia(land: pd.DataFrame, start: pd.Series, evalid: pd.DataFrame,
                       years: int) -> pd.DataFrame:
    """Per county and for the state: the plan's implied net growth and its harvest, beside FIA's
    net growth, harvest removals and growing stock.

    ``start`` is standing volume in the inventory year by ``county_fips``. The state row uses
    FIA's own state estimate, and only when the plan covers every county FIA has a row for.
    FVS merchantable volume and FIA growing stock are different measures, so a ratio near 1 is
    not proof and a ratio of 2 is not rounding.
    """
    model = land.groupby("county_fips").agg(end=("ending_standing_cuft", "sum"),
                                            removed=("total_removed_cuft", "sum"),
                                            acres=("acres", "sum"))
    model["start"] = start.reindex(model.index)
    fia = evalid[evalid["geography"] == "county"].pivot(index="county_fips", columns="attribute",
                                                        values="estimate")
    if set(fia.index) <= set(model.index):
        model.loc["state"] = model.sum()
        fia.loc["state"] = evalid[evalid["geography"] == "state"].set_index("attribute")["estimate"]
    out = model.join(fia, how="left")
    out["implied_net_growth_cuft_per_year"] = implied_growth(out["start"], out["end"],
                                                             out["removed"], years)
    out["harvest_cuft_per_year"] = out["removed"] / years
    growth = out[fia_evalid.Attribute.NET_GROWTH.value]
    positive = growth.where(growth > 0)
    out["implied_growth_to_fia"] = out["implied_net_growth_cuft_per_year"] / positive
    out["harvest_to_fia_growth"] = out["harvest_cuft_per_year"] / positive
    out["harvest_50yr_to_fia_stock"] = out["removed"] / out[fia_evalid.Attribute.GROWING_STOCK.value]
    return out.rename_axis("county_fips").reset_index()


def trajectory_summaries(chunks: Iterable[pd.DataFrame], county_of: Mapping[str, str]
                         ) -> dict[str, pd.DataFrame]:
    """One pass over the per-cycle table, in chunks that may split a unit:

    ``growth``  per unit class and cycle: acres, standing and removed volume, and the net growth
                per acre and year since the cycle before;
    ``age``     acres and volume cut by activity, owner class and stand age at the cut;
    ``runs``    each unit's ``run_hash``, for :func:`selected_runs`;
    ``start``   standing volume in cycle 0 by county.

    Age is what FVS reports after the cut, so a clearcut's is taken from the cycle before, plus
    the cycle length: the rows of a unit must be in cycle order, as ``outputs`` writes them.
    """
    growth, ages, runs, start = [], [], [], []
    carry = pd.DataFrame()
    for chunk in chunks:
        part = pd.concat([carry, chunk], ignore_index=True)
        last = part["unit_id"].iloc[-1]
        whole, carry = part[part["unit_id"] != last], part[part["unit_id"] == last]
        _summarize(whole, county_of, growth, ages, runs, start)
    _summarize(carry, county_of, growth, ages, runs, start)

    g = pd.concat(growth).groupby(["unit_class", "cycle"], as_index=False).sum()
    everything = g.groupby("cycle", as_index=False)[["acres", "standing_mcuft", "removed_cuft"]].sum()
    g = pd.concat([g, everything.assign(unit_class="all")], ignore_index=True)
    before = g.groupby("unit_class")["standing_mcuft"].shift()
    g["net_growth_cuft_per_ac_yr"] = (g["standing_mcuft"] + g["removed_cuft"] - before) / (
        g["acres"] * CYCLE_LENGTH)
    a = pd.concat(ages).groupby(["activity", "owner_class", "age_class"], as_index=False,
                                observed=True).sum()
    s = pd.concat(start).groupby(level=0).sum()
    return {"growth": g, "age": a, "runs": pd.concat(runs, ignore_index=True),
            "start": s.rename("start")}


def _summarize(rows: pd.DataFrame, county_of: Mapping[str, str], growth: list, ages: list,
               runs: list, start: list) -> None:
    if rows.empty:
        return
    growth.append(rows.groupby(["unit_class", "cycle"], as_index=False)[
        ["acres", "standing_mcuft", "removed_cuft"]].sum())
    before = rows.groupby("unit_id", sort=False)["Age"].shift()
    cut = rows["activity"] != NONE
    at = (before + CYCLE_LENGTH)[cut]
    labels = [f"{int(lo)}-{int(hi) - 1}" if np.isfinite(hi) else f"{int(lo)}+"
              for lo, hi in pairwise(AGE_EDGES)]
    ages.append(pd.DataFrame({
        "activity": rows.loc[cut, "activity"], "owner_class": rows.loc[cut, "owner_class"],
        "age_class": pd.cut(at, AGE_EDGES, right=False, labels=labels).astype(object).fillna("unknown"),
        "acres": rows.loc[cut, "acres"], "removed_cuft": rows.loc[cut, "removed_cuft"]}
    ).groupby(["activity", "owner_class", "age_class"], as_index=False).sum())
    first = rows[rows["cycle"] == 0]
    runs.append(first[["unit_id", "run_hash"]])
    start.append(first.groupby(first["unit_id"].map(county_of))["standing_mcuft"].sum())


def selected_runs(land: pd.DataFrame, runs: pd.DataFrame) -> pd.DataFrame:
    """Each FVS run the plan selected, with its acres and removals by owner group and survey
    unit: what `harvest_products` reruns and weights by."""
    joined = land.merge(runs, on="unit_id", how="left", validate="1:1")
    if joined["run_hash"].isna().any():
        raise ReviewInputError(f"{int(joined['run_hash'].isna().sum())} planned units have no run "
                               "in trajectories.csv.gz")
    return joined.groupby(["run_hash", "PLT_CN", "owner_group", "survey_unit"], as_index=False)[
        ["acres", "total_removed_cuft"]].sum().rename(columns={"total_removed_cuft": "removed_cuft"})


# ── the imagery check ──────────────────────────────────────────────────────────────────

NAIP_ANSWERS = {      # stratum -> the question a person answers from the picture
    "clearcut in 2027": "Is this a stand of trees big enough to clearcut now?",
    "watch county, may be cut": "Is this forest that could be cut, and not mangrove?",
    "watch county, grow only": "Is this mangrove, melaleuca, palm or scrub that should not be cut?",
    "young stand": "Is this a young or recently cut stand?",
    "old stand": "Is this a mature stand?",
    "grow only": "Is this streamside, or forest too poor to manage?"}


def naip_sample(land: pd.DataFrame, per_stratum: int, seed: int, min_acres: float = 5.0,
                watch: Iterable[str] = tuple(WATCH_COUNTIES)) -> pd.DataFrame:
    """Units for a person to check on imagery: ``per_stratum`` from each question's stratum,
    drawn with chance proportional to acres, so the answers speak for land and not for units.

    A unit is drawn once at most, and one under ``min_acres`` is too small to judge. The draw
    depends only on the plan and ``seed``.
    """
    if per_stratum < 1:
        raise ValueError(f"per_stratum must be at least 1, got {per_stratum}")
    pool = land[land["acres"] >= min_acres].sort_values("unit_id").set_index("unit_id")
    watched = pool["county_fips"].isin(list(watch))
    first = pool[f"{CYCLE_PREFIX}1"] > 0
    regen = pool["family"] == PrescriptionFamily.REGENERATION_HARVEST.value
    strata = {"clearcut in 2027": first & regen & ~watched,
              "watch county, may be cut": watched & pool["eligible"],
              "watch county, grow only": watched & ~pool["eligible"],
              "young stand": ~watched & pool["eligible"] & (pool["stand_age"] < 10),
              "old stand": ~watched & pool["eligible"] & (pool["stand_age"] >= 60),
              "grow only": ~watched & ~pool["eligible"]}
    rng = np.random.default_rng(seed)
    taken: set[str] = set()
    out = []
    for stratum, mask in strata.items():
        members = pool[mask & ~pool.index.isin(taken)]
        n = min(per_stratum, len(members))
        if not n:
            continue
        chosen = rng.choice(members.index.to_numpy(), size=n, replace=False,
                            p=(members["acres"] / members["acres"].sum()).to_numpy())
        taken |= set(chosen)
        out.append(members.loc[chosen].assign(stratum=stratum, question=NAIP_ANSWERS[stratum],
                                              stratum_acres=members["acres"].sum()))
    keep = ["stratum", "question", "county", "county_fips", "owner_class", "unit_class", "acres",
            "FORTYPCD", "forest_type_group", "stand_age", "prescription", "stratum_acres"]
    frame = pd.concat(out)[keep].rename_axis("unit_id").reset_index()
    return frame.assign(answer="", note="")


def review(run_dir: Path, out: Path, per_stratum: int, seed: int) -> dict:
    """Write every table to ``out`` and return the headline numbers."""
    plan = pd.read_csv(run_dir / "plan.csv.gz", dtype=PLAN_DTYPES)
    stands = pd.read_csv(run_dir / "stands.csv", dtype={"unit_id": str},
                         usecols=lambda c: c in STAND_COLUMNS)
    land = landscape(plan, stands, prescription_families(load_regimes_config()))
    del plan, stands
    years = len(cycle_columns(land)) * CYCLE_LENGTH
    county_of = dict(zip(land["unit_id"], land["county_fips"]))
    chunks = pd.read_csv(run_dir / "outputs" / "trajectories.csv.gz", usecols=TRAJECTORY_COLUMNS,
                         dtype={"unit_id": str, "run_hash": str}, chunksize=1_100_000)
    seen = trajectory_summaries(chunks, county_of)

    out.mkdir(parents=True, exist_ok=True)
    states = sorted(set(land["county_fips"].str[:2]))
    evalid = pd.concat([pd.read_csv(fia_evalid.table_path(s), dtype={"county_fips": str})
                        for s in states], ignore_index=True)
    watch = land[land["county_fips"].isin(list(WATCH_COUNTIES))]
    tables = {
        "eligibility_by_owner": eligibility(land, ["owner_class", "unit_class"]),
        "eligibility_by_county": eligibility(land, ["county_fips", "county"]),
        "harvest_by_forest_type": eligibility(land, ["owner_group", "forest_type_group"]),
        "watch_counties": eligibility(watch, ["county", "owner_class", "owner_group",
                                              "unit_class", "FORTYPCD"]),
        "watch_prescriptions": eligibility(watch, ["county", "owner_class", "base_prescription"]),
        "growth_against_fia": growth_against_fia(land, seen["start"], evalid, years),
        "growth_by_cycle": seen["growth"], "age_at_cut": seen["age"],
        "naip_sample": naip_sample(land, per_stratum, seed)}
    for name, table in tables.items():
        table.to_csv(out / f"{name}.csv", index=False)
    runs = selected_runs(land, seen["runs"])
    runs.to_csv(out / "selected_runs.csv.gz", index=False)

    whole = eligibility(land.assign(all="all"), ["all"]).iloc[0]
    start = float(seen["start"].sum())
    head = {"run": run_dir.name, "units": len(land),
            **{k: float(whole[k]) for k in ("acres", "eligible_acres", "cutting_acres",
                                            "clearcut_acres", "cut_without_volume_acres",
                                            "removed_cuft", "cutting_share_of_eligible")},
            "start_cuft": start, "end_cuft": float(land["ending_standing_cuft"].sum()),
            "implied_net_growth_cuft_per_year": implied_growth(
                start, float(land["ending_standing_cuft"].sum()), float(whole["removed_cuft"]), years),
            "selected_runs": int(runs["run_hash"].nunique())}
    (out / "headline.json").write_text(json.dumps(head, indent=2) + "\n")
    return head


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("run_dir", type=Path, help="the finished run; read only")
    p.add_argument("--out", type=Path, required=True, help="a folder outside the run")
    p.add_argument("--sample", type=int, default=10, help="imagery sites per stratum")
    p.add_argument("--seed", type=int, default=42)
    a = p.parse_args(argv)
    if a.out.resolve().is_relative_to(a.run_dir.resolve()):
        p.error("--out must be outside the run folder, which this command only reads")
    print(json.dumps(review(a.run_dir, a.out, a.sample, a.seed), indent=2))


if __name__ == "__main__":
    main()
