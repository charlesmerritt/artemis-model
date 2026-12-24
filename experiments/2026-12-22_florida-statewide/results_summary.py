"""One small JSON of the Florida run's results, for the results page.

Reads only what the run wrote: the base run folder and every scheduled scenario folder
under it. Nothing is recomputed or estimated; a number the run did not write is absent.

    uv run python experiments/2026-12-22_florida-statewide/results_summary.py \
        data/runs/fl_v4_statewide_timberland > fl_results.json
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from pipeline import scenarios as sc  # noqa: E402
from pipeline.s3_management.annealer import CYCLE_YEARS, INV_YEAR  # noqa: E402
from pipeline.s3_management.regime_assignment import (  # noqa: E402
    load_regimes_config, prescription_families)

PLAN_DTYPES = {"stand_id": str, "PLT_CN": str, "county_fips": str, "survey_unit": str}


def r(x, nd=0):
    return None if pd.isna(x) else round(float(x), nd)


def scenario(run_dir: Path, families: dict, ref_name: str) -> dict:
    plan = pd.read_csv(run_dir / "plan.csv.gz", dtype=PLAN_DTYPES)
    name, mult = sc._scenario_name(run_dir, ref_name)
    record = json.loads((run_dir / sc.RECORD).read_text()) if (run_dir / sc.RECORD).exists() else {}
    fam = sc._families(plan, families)
    cycles = sorted((c for c in plan if c.startswith("cuft_cycle_")),
                    key=lambda c: int(c.rsplit("_", 1)[1]))
    out = {"scenario": name, "label": record.get("label", "Base run (TPO 2013-2024 average)"),
           "multiplier": mult, "practice_limit": record.get("practice_limit", ""),
           "excluded_prescriptions": record.get("excluded_prescriptions", {}),
           "stands": len(plan), "acres": r(plan["acres"].sum()),
           "removed_cuft_50yr": r(plan["total_removed_cuft"].sum()),
           "ending_standing_cuft": r(plan["ending_standing_cuft"].sum())}
    summ = run_dir / "summary.json"
    if summ.exists():
        s = json.loads(summ.read_text())
        out["target_cuft_50yr"] = r(s.get("target_cuft_50yr"))
        out["units_missing"] = s.get("units_missing")
        out["schedule_hours"] = r((s.get("wall_seconds_total") or 0) / 3600, 2)
        out["peak_memory_gb"] = r((s.get("peak_pss_bytes_max") or 0) / 1e9, 1)
        out["per_unit"] = {u: {"stands": v.get("stands"), "acres": r(v.get("acres")),
                               "hours": r(v.get("wall_seconds", 0) / 3600, 2),
                               "objective_best": r(v.get("objective_best"), 4),
                               "objective_greedy": r(v.get("objective_greedy"), 4)}
                           for u, v in (s.get("per_unit") or {}).items()}
    out["acres_by_family"] = {f: r(plan.loc[fam == f, "acres"].sum()) for f in sorted(set(fam))}
    oc = plan.assign(family=fam).groupby(["owner_class", "family"])["acres"].sum()
    out["acres_by_owner_class_and_family"] = {f"{o}|{f}": r(v) for (o, f), v in oc.items()}
    rem = plan.groupby("owner_class")["total_removed_cuft"].sum()
    out["removed_cuft_by_owner_class"] = {k: r(v) for k, v in rem.items()}
    by_cycle = plan.groupby("owner_group")[cycles].sum()
    out["removed_cuft_by_owner_group_and_cycle"] = {
        g: [r(v) for v in row] for g, row in by_cycle.iterrows()}
    out["calendar_years"] = [INV_YEAR + CYCLE_YEARS * int(c.rsplit("_", 1)[1]) for c in cycles]
    dev = run_dir / "deviation_by_cycle.csv"
    if dev.exists():
        d = pd.read_csv(dev, dtype={"county_fips": str, "survey_unit": str})
        st = d[d["level"] == "state_owner_group"]
        out["state_target_by_owner_group_and_cycle"] = {
            g: [r(v) for v in grp.sort_values("cycle")["target_cuft"]]
            for g, grp in st.groupby("owner_group")}
        u = d[d["level"] == "survey_unit_owner_group"].groupby(["survey_unit", "owner_group"])[
            ["volume_cuft", "target_cuft"]].sum()
        out["survey_unit_50yr"] = {f"{s}|{g}": {"removed": r(v["volume_cuft"]),
                                                "target": r(v["target_cuft"])}
                                   for (s, g), v in u.iterrows()}
        c = d[d["level"] == "county"].groupby("county_fips")[["volume_cuft", "target_cuft"]].sum()
        out["county_50yr"] = {k: {"removed": r(v["volume_cuft"]), "target": r(v["target_cuft"])}
                              for k, v in c.iterrows()}
    names = plan.drop_duplicates("county_fips").set_index("county_fips")["county"]
    out["county_names"] = names.to_dict()
    return out


def outputs_listing(run_dir: Path) -> dict:
    """Files the outputs stage wrote: count and size per folder, figures by name."""
    out = {}
    for sub in ("outputs", "qa/outputs"):
        base = run_dir / sub
        if not base.is_dir():
            continue
        for folder in sorted({p.parent for p in base.rglob("*") if p.is_file()}):
            files = [p for p in folder.iterdir() if p.is_file()]
            out[str(folder.relative_to(run_dir))] = {
                "files": len(files), "mb": round(sum(p.stat().st_size for p in files) / 1e6, 1)}
    figs = run_dir / "outputs" / "figures"
    if figs.is_dir():
        out["figure_names"] = sorted(p.name for p in figs.rglob("*") if p.is_file())
    return out


def main(run_dir: str) -> None:
    run_dir = Path(run_dir).resolve()
    families = prescription_families(load_regimes_config())
    ref = sc.reference_level()
    dirs = [run_dir] + sorted(d for d in (run_dir / sc.SCENARIO_DIR).glob("*")
                              if (d / "plan.csv.gz").exists())
    fails = run_dir / "fvs_failures.csv"
    result = {
        "run": run_dir.name,
        "fvs_failed_runs": (sum(1 for _ in fails.open()) - 1) if fails.exists() else None,
        "scenarios": [scenario(d, families, ref) for d in dirs if (d / "plan.csv.gz").exists()],
        "scenarios_not_finished": sorted(d.name for d in (run_dir / sc.SCENARIO_DIR).glob("*")
                                         if d.is_dir() and not (d / "plan.csv.gz").exists()),
        "outputs": outputs_listing(run_dir),
    }
    json.dump(result, sys.stdout, separators=(",", ":"))
    sys.stdout.write("\n")


if __name__ == "__main__":
    main(sys.argv[1])
