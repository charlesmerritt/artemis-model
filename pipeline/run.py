"""
The ARTEMIS runner: a run directory's stands, through the trajectory library, to a plan.

    uv run python -m pipeline.run leto     <run_dir> --repair <raster run>
                                           (--county FIPS ... | --state FIPS) [--workers N]
                                           [--layout plot|leto] [--backend auto|python|rust]
    uv run python -m pipeline.run library  <run_dir> [--workers N] [--layout plot|leto]
                                           [--engine fvssn_fortran|fvsjl]
    uv run python -m pipeline.run schedule <run_dir> [--restarts N] [--workers N]
                                           [--target-period 2022|2013_2024] [--targets <csv>]
                                           [--unit U ...] [--partition survey_unit|none]
                                           [--cost-form F]
                                           [--backend auto|python|rust|rust_fast]
    uv run python -m pipeline.run schedule-merge <run_dir> [--targets <csv>]
    uv run python -m pipeline.run outputs  <run_dir> [--rasters all|activity|vegetation|none]
                                                     [--qa full|tables|none] [--grid <raster>]
                                                     [--figures canonical|none]
                                                     [--figure-years Y ...]
    uv run python -m pipeline.run fia-evalid --state FIPS [--eval-grp GRP] [--out <csv>]

A run directory holds one landscape. Upstream stages write its inputs:

* ``stands.csv`` — one row per management unit, with the columns in :data:`STAND_COLUMNS`.
  ``PLT_CN`` names the FVS stand the unit's keyfiles read in ``FVS_Data.db``: a donor plot
  shared by many units (``--layout plot``), or the unit's own LETO inventory stand, its
  ``unit_id`` (``--layout leto``, `pipeline.leto_layout`). ``unit_class`` is ``riparian`` for
  a unit that may only grow.
* ``FVS_Data.db`` — the FVS input database those stands live in.

``leto`` (`pipeline.leto_stage`) writes ``stands.csv`` and the layout's ``FVS_Data.db`` from
a raster-repair run, county by county (in parallel with ``--workers``, resuming the counties
already done), so ``library`` runs straight on its run folder. Its ``leto.json`` records the
layout it built; ``library`` with another ``--layout`` fails closed (:class:`LayoutMismatch`).
The LETO layout reads the FVS species crosswalk (``--species-crosswalk``, default
``raw.fvs_species_crosswalk.xls``, fetched from R2 when the drive is not mounted).

``library`` enumerates every stand's regime-library options (`trajectory_library.OPEN_LIBRARY`)
and runs the FVS keyfiles not yet cached. It stops with an error when FVS is missing or its
first runs all fail; a few failed runs are a warning.

**Area and targets** (`pipeline.run_area`, ADR 0010). There is no default area: ``leto`` takes
``--county`` or ``--state``. A run holds whole FIA survey units, because TPO's owner-group
targets are per unit, so asking for part of one builds all of it and the later stages report
only the counties asked for. ``schedule`` finds the targets for the run's counties itself,
2022's unless ``--target-period`` says otherwise, and stops when the run holds only part of a
unit. It selects one trajectory per stand against them by simulated annealing
(`pipeline.s3_management.annealer`), one survey unit at a time, best of ``--restarts``, and
merges the units into ``plan.csv.gz`` (`pipeline.schedule_partition`). ``--unit`` schedules
some units and leaves the merge to ``schedule-merge``, which refuses a run with units missing
or scheduled under different configs or inputs.

``outputs`` (`pipeline.outputs_stage`) joins the plan to its FVS cycles and the
units layer: the per-unit, per-cycle trajectory table, an activity and a vegetation COG per
timestep, and the ``qa/outputs/`` report, each part behind its own flag. ``fia-evalid``
(`pipeline.fia_evalid`) fetches a state's FIA EVALID estimates into the committed table the
``outputs`` stage compares the plan with; it is the only step that needs the network.
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
import time
from enum import Enum
from pathlib import Path

import pandas as pd
import yaml

from pipeline import run_area
from pipeline.ids import as_id_series
from pipeline.native import Backend, KernelsUnavailable
from pipeline.run_area import AreaError
from pipeline.s3_management import annealer
from pipeline.s3_management.tpo_nrum import Period
from pipeline.s4_fvs import trajectory_library as tl
from pipeline.s4_fvs.fvsjl import FvsEngineKind
from pipeline.schedule_partition import Partition

STANDS = "stands.csv"
FVS_DATA = "FVS_Data.db"
LIBRARY = "library.csv"
LIBRARY_RECORD = "library.json"         # the FVS engine that grew it
CYCLES = "fvs_cycles.csv.gz"
FAILURES = "fvs_failures.csv"
PLAN = "plan.csv.gz"
DEVIATION = "deviation_by_cycle.csv"
SEEDS = "seeds.csv"
SUMMARY = "summary.json"
LETO_RECORD = "leto.json"      # what the leto stage built the run folder from, its layout too

STAND_COLUMNS = ("unit_id", "PLT_CN", "county", "owner_class", "OWN_CODE", "FORTYPCD",
                 "forest_branch", "stand_age", "acres", "unit_class")
ID_DTYPES = {"unit_id": str, "PLT_CN": str, "county_fips": str}   # FIPS keep a leading zero
PILOT_STATE = "12"             # config/tpo_targets.yaml names counties only; they are Florida's
COOLING = 0.98                 # 2026-09-28's converged setting, which every schedule since ran

log = logging.getLogger("artemis")


class InventoryLayout(Enum):
    """Which tables a run's ``FVS_Data.db`` holds its stands in."""
    PLOT = "plot"              # FIA per-plot StandInit/TreeInit, shared by every unit on a plot
    LETO = "leto"              # LETO v1 stage 5: one stand per management unit

    @property
    def tables(self) -> tl.FvsTables:
        return tl.PLOT_TABLES if self is InventoryLayout.PLOT else tl.LETO_TABLES


class LayoutMismatch(ValueError):
    """``library`` asked for a layout other than the one the ``leto`` stage built the run with."""


def check_layout(run_dir: Path, layout: InventoryLayout) -> None:
    """Fail closed when ``run_dir``'s ``leto.json`` records another layout; a run without one passes."""
    record = Path(run_dir) / LETO_RECORD
    if not record.exists():
        return
    built = InventoryLayout(json.loads(record.read_text())["layout"])
    if built is not layout:
        raise LayoutMismatch(
            f"{run_dir} was built with the {built.value} layout ({record}): its {FVS_DATA} holds "
            f"{built.tables.stand}, not {layout.tables.stand}, so `library --layout "
            f"{layout.value}` would run keyfiles against tables that are not there. Pass "
            f"--layout {built.value}, or rebuild the run with `leto --layout {layout.value}`")


def read_stands(run_dir: Path) -> pd.DataFrame:
    stands = pd.read_csv(run_dir / STANDS, dtype=ID_DTYPES)
    missing = [c for c in STAND_COLUMNS if c not in stands.columns]
    if missing:
        raise ValueError(f"{run_dir / STANDS} lacks {missing}")
    stands["PLT_CN"] = as_id_series(stands["PLT_CN"], column="PLT_CN")
    if not stands["unit_id"].is_unique:
        raise ValueError(f"{run_dir / STANDS} repeats a unit_id")
    return stands


def default_engine() -> FvsEngineKind:
    return FvsEngineKind(yaml.safe_load(annealer.PROJECTION.read_text())["fvs"]["engine"])


def build_library(run_dir: Path, workers: int, layout: InventoryLayout, fvs_bin: Path,
                  engine: FvsEngineKind = FvsEngineKind.FVSSN_FORTRAN) -> None:
    check_layout(run_dir, layout)
    paths = tl.RunPaths(work=run_dir, data_db=run_dir / FVS_DATA, fvs_bin=fvs_bin, engine=engine)
    if not (paths.cycles.exists() or paths.parts.exists()):
        paths.check_engine()           # nothing cached: FVS is needed, so say so before the wait
    stands = read_stands(run_dir)
    with sqlite3.connect(run_dir / FVS_DATA) as con:
        trees = pd.read_sql(f"SELECT * FROM {layout.tables.tree}", con)
        inventory = tl.inventory_fingerprints(con, layout.tables)
    sdi = tl.stand_sdi_tables(trees)
    keyfiles: dict[str, str] = {}
    lib = tl.enumerate_library(tl.OPEN_LIBRARY, stands, sdi, keyfiles, tables=layout.tables,
                               inventory=inventory, engine_tag=paths.engine_tag())
    lib.to_csv(run_dir / LIBRARY, index=False)
    (run_dir / LIBRARY_RECORD).write_text(json.dumps(
        {"engine": engine.value, "program": paths.engine_tag() or str(fvs_bin)}, indent=2))
    plt_of = dict(zip(lib["run_hash"], lib["PLT_CN"]))
    tl.run_fvs(keyfiles, plt_of, paths, workers)


def schedule_config(cooling: float, cost_form: str | None) -> dict:
    cfg = annealer.load_config()
    cfg["anneal"] = {**cfg["anneal"], "cooling_factor": cooling}
    if cost_form is not None:
        cfg["cost_form"] = annealer.CostForm(cost_form)
    return cfg


def check_pilot(stands: pd.DataFrame, targeted: set[str]) -> None:
    """Stop unless ``stands`` are exactly the pilot counties ``targeted``, the only ones paired
    with ``config/tpo_targets.yaml``."""
    counties = set(stands["county"].map(annealer.tpo_county))
    florida = ("county_fips" not in stands      # Georgia has a Baker, a Columbia and a Union too
               or stands["county_fips"].str.startswith(PILOT_STATE).all())
    if counties != targeted or not florida:
        raise AreaError("--partition none only reproduces the five-county pilot's plan: its "
                        f"targets are for {', '.join(sorted(targeted))} together\n"
                        "  drop it, and schedule finds the targets for this run's counties")


def schedule(run_dir: Path, restarts: int, workers: int, cooling: float,
             cost_form: str | None = None,
             backend: annealer.SearchBackend = annealer.SearchBackend.AUTO) -> dict:
    backend = backend.resolve()
    stands = read_stands(run_dir)
    cfg = schedule_config(cooling, cost_form)
    caps = annealer.tpo_caps(cfg["target_period"])
    check_pilot(stands, set(caps["county"]))
    library = pd.read_csv(run_dir / LIBRARY, dtype=ID_DTYPES)
    cycles = pd.read_csv(run_dir / CYCLES, dtype={"PLT_CN": str})

    land, obj, greedy = annealer.build_landscape(stands, library, cycles, cfg, caps,
                                                 backend=backend)
    del library, cycles   # the landscape holds what the search needs; don't fork them
    obj.reset(greedy)
    greedy_objective = obj.total()
    seeds = [cfg["seed"] + i for i in range(restarts)]
    t = time.perf_counter()
    best, results = annealer.search(land, obj, cfg, greedy, seeds, workers, backend)
    viol = obj.violation_vector(best["choice"])

    annealer.plan_frame(land, best["choice"], stands).to_csv(run_dir / PLAN, index=False)
    viol.to_csv(run_dir / DEVIATION, index=False)
    pd.DataFrame([{k: r[k] for k in ("seed", "objective", "levels", "seconds")}
                  for r in results]).to_csv(run_dir / SEEDS, index=False)
    summary = {
        "stands": land.n, "acres": sum(land.acres), "restarts": restarts,
        "cooling_factor": cooling, "wall_seconds": time.perf_counter() - t,
        "options_per_stand": sum(map(len, land.options)) / land.n,
        "best_seed": best["seed"], "objective_best": best["objective"],
        "objective_greedy": greedy_objective, "evenflow_cost": annealer.evenflow_cost(viol),
        "target_period": cfg["target_period"], "cost_form": cfg["cost_form"].value,
        "backend": backend.value,
    }
    (run_dir / SUMMARY).write_text(json.dumps(summary, indent=2))
    log.info("plan: objective %.4f (greedy %.4f), even-flow cost %.4f over %d stands",
             summary["objective_best"], greedy_objective, summary["evenflow_cost"], land.n)
    return summary


def species_lookup(path: Path | None, data_root: Path | None) -> dict[str, str]:
    """The FVS species crosswalk: ``path``, or the declared one (under ``data_root``, else from R2)."""
    from pipeline.data_access import data_paths, ensure_local, under_data_root
    from pipeline.s1_initial_state.data_sources import SPECIES_CROSSWALK_SHEET
    from pipeline.s1_initial_state.leto_initial_state import load_species_lookup

    if path is None:
        declared = data_paths()["raw"]["fvs_species_crosswalk"]["xls"]
        path = under_data_root(declared, data_root)
        path = ensure_local(path) if data_root is None else path
        if path is None:
            raise FileNotFoundError(f"{declared} is on neither the drive nor R2: pass "
                                    "--species-crosswalk")
    return load_species_lookup(path, SPECIES_CROSSWALK_SHEET)


def run_leto_stage(args: argparse.Namespace) -> None:
    from pipeline.data_access import data_paths, under_data_root
    from pipeline.leto_stage import run_leto
    from pipeline.s1_initial_state.add_back_ids import read_vat

    from pipeline.s1_initial_state.run_counties import manifest_counties

    area = run_area.leto_area(args.county, args.state, manifest_counties(args.repair))
    raw = data_paths()["raw"]
    vat = read_vat(args.vat or under_data_root(raw["treemap_2022"]["tif"] + ".vat.dbf", args.data_root))
    species = (species_lookup(args.species_crosswalk, args.data_root)
               if args.layout is InventoryLayout.LETO else None)
    result = run_leto(args.run_dir, repair=args.repair, fips=area.run, report=area.report, vat=vat,
                      counties=args.counties or under_data_root(raw["counties"]["p010g_shp"],
                                                                args.data_root),
                      region_dir=args.region_dir, workers=args.workers, layout=args.layout,
                      species_lookup=species, backend=args.backend)
    for line in result.accounting.itertuples():
        log.info("leto: county %s (%s), %d units, %.1f ac (drift %.2f ac)", line.county_fips,
                 result.outcomes[line.county_fips], line.units, line.unit_acres,
                 line.drift_acres)


def _layout_argument(parser: argparse.ArgumentParser, *flags: str) -> None:
    parser.add_argument(*flags, dest="layout", type=InventoryLayout, default=InventoryLayout.PLOT,
                        choices=list(InventoryLayout), metavar="{plot,leto}",
                        help="the FVS_Data.db tables: a stand per representative plot (plot) or "
                             "per management unit (leto)")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="artemis", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    stages = parser.add_subparsers(dest="stage", required=True)

    lib = stages.add_parser("library", help="enumerate options and run FVS")
    lib.add_argument("run_dir", type=Path)
    lib.add_argument("--workers", type=int, default=4)
    _layout_argument(lib, "--layout", "--inventory")
    lib.add_argument("--engine", type=FvsEngineKind, default=None,
                     choices=list(FvsEngineKind),
                     metavar="{" + ",".join(e.value for e in FvsEngineKind) + "}",
                     help="the FVS program: the Forest Service's (fvssn_fortran), or its Julia "
                          "port (fvsjl; FVSJL_PROJECT and JULIA say where). Their runs never "
                          "share a hash. Default: fvssn_fortran with --fvs-bin, else fvs.engine in "
                          "config/projection.yaml")
    lib.add_argument("--fvs-bin", type=Path, default=None,
                     help="fvssn_fortran's program; default: FVSSN_BIN, else fvs/bin/FVSsn")

    leto = stages.add_parser("leto", help="a raster-repair run's counties to management units")
    leto.add_argument("run_dir", type=Path)
    leto.add_argument("--repair", type=Path, required=True,
                      help="a raster-repair run folder (and its young_plots/)")
    where = leto.add_mutually_exclusive_group()
    where.add_argument("--county", nargs="+", default=None, metavar="FIPS",
                       help="5-digit county FIPS, e.g. 12125 12077; their whole survey units "
                            "run, and only these counties are reported")
    where.add_argument("--state", default=None, metavar="FIPS",
                       help="every county of a state, by 2-digit FIPS, e.g. 12")
    leto.add_argument("--workers", type=int, default=1, help="counties run at once")
    leto.add_argument("--backend", type=Backend, default=Backend.AUTO, choices=list(Backend),
                      metavar="{" + ",".join(b.value for b in Backend) + "}",
                      help="the segmentation's implementation; both give the same stands. "
                           "auto (default) is rust where kernels/ is or can be built")
    _layout_argument(leto, "--layout")
    leto.add_argument("--species-crosswalk", type=Path, default=None,
                      help="the FVS species crosswalk, for --layout leto; default: "
                           "raw.fvs_species_crosswalk.xls")
    leto.add_argument("--region-dir", type=Path, default=None,
                      help="region inputs (fia_extract.db, hydrography.gpkg); "
                           "default: the region's in config/leto.yaml")
    leto.add_argument("--vat", type=Path, default=None,
                      help="TreeMap's value table; default: raw.treemap_2022.tif + .vat.dbf")
    leto.add_argument("--counties", type=Path, default=None,
                      help="the county layer; default: raw.counties.p010g_shp")
    leto.add_argument("--data-root", type=Path, default=None,
                      help="stands in for the drive in every default path, e.g. data/r2_cache")

    sch = stages.add_parser("schedule", help="anneal one trajectory per stand against the TPO "
                                             "targets of the run's counties")
    sch.add_argument("run_dir", type=Path)
    sch.add_argument("--restarts", type=int, default=11)
    sch.add_argument("--workers", type=int, default=11)
    sch.add_argument("--cooling", type=float, default=COOLING)
    sch.add_argument("--target-period", type=Period, default=None, choices=list(Period),
                     metavar="{" + ",".join(p.value for p in Period) + "}",
                     help="the TPO survey years to match; default: harvest."
                          "state_target_period in config/projection.yaml")
    sch.add_argument("--targets", type=Path, default=None,
                     help="another TPO target table, e.g. a scenario's; default: the committed "
                          "one for the run's state, config/tpo_targets_<state>.csv")
    sch.add_argument("--unit", nargs="+", default=None, metavar="UNITCD",
                     help="schedule only these survey units and skip the merge; default: every "
                          "unit in the run, merged")
    sch.add_argument("--partition", type=Partition, default=Partition.SURVEY_UNIT,
                     choices=list(Partition), metavar="{survey_unit,none}",
                     help="survey_unit (default), or none: the five-county pilot's one "
                          "landscape, to reproduce its published plan")
    sch.add_argument("--cost-form", default=None,
                     choices=[f.value for f in annealer.CostForm],
                     help="default: harvest_volume.cost_form in config/projection.yaml")
    sch.add_argument("--backend", type=annealer.SearchBackend,
                     default=annealer.SearchBackend.AUTO, choices=list(annealer.SearchBackend),
                     metavar="{" + ",".join(b.value for b in annealer.SearchBackend) + "}",
                     help="the search's implementation: python and rust give the same plan; "
                          "rust_fast is faster still and gives another plan of like quality; "
                          "auto (default) is rust where kernels/ is or can be built")

    mrg = stages.add_parser("schedule-merge", help="merge survey-unit plans into the state's")
    mrg.add_argument("run_dir", type=Path)
    mrg.add_argument("--targets", type=Path, default=None,
                     help="default: the table the units were scheduled against")

    out = stages.add_parser("outputs", help="the plan's trajectory table, per-timestep maps and QA")
    out.add_argument("run_dir", type=Path)
    from pipeline.outputs_stage import FigureSet, QaLevel, RasterSet
    out.add_argument("--rasters", default=RasterSet.ALL.value, choices=[r.value for r in RasterSet],
                     help="which per-timestep COGs to write (default: all)")
    out.add_argument("--qa", default=QaLevel.FULL.value, choices=[q.value for q in QaLevel],
                     help="qa/outputs/: tables, figures and maps with index.html (full), the "
                          "tables only, or nothing (default: full)")
    out.add_argument("--grid", type=Path, default=None,
                     help="a raster whose cell size and alignment the maps take; default: the "
                          "leto stage's parent_stands.tif, else the TreeMap snap grid")
    out.add_argument("--figures", default=FigureSet.NONE.value, choices=[f.value for f in FigureSet],
                     help="outputs/figures/: the canonical presentation figures, each a PNG and "
                          "its CSV, with index.html; canonical needs --rasters all or "
                          "vegetation (default: none)")
    out.add_argument("--figure-years", type=int, nargs="+", default=None, metavar="YEAR",
                     help="the calendar years figure A maps, each a cycle's (default: the "
                          "first, middle and last cycle years)")

    fia = stages.add_parser("fia-evalid", help="a state's FIA EVALID estimates, by county and "
                                               "for the state, into config/")
    fia.add_argument("--state", required=True, metavar="FIPS", help="2-digit state FIPS, e.g. 12")
    fia.add_argument("--eval-grp", default=None, metavar="GRP",
                     help="EVALIDator evaluation group, e.g. 122025; default: the state's "
                          "latest with growth accounting")
    fia.add_argument("--out", type=Path, default=None,
                     help="default: config/fia_evalid_<state>.csv")

    args = parser.parse_args(argv)
    if args.stage == "schedule" and args.partition is Partition.NONE and (
            args.targets or args.unit or args.target_period):
        sch.error("--partition none runs the pilot against its own targets: it takes no "
                  "--targets, --target-period or --unit")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        run_stage(parser, args)
    except (tl.FvsCannotRun, AreaError, KernelsUnavailable) as e:
        sys.exit(f"error: {e}")


def run_stage(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.stage == "leto":
        run_leto_stage(args)
    elif args.stage == "library":
        if args.fvs_bin and args.engine is FvsEngineKind.FVSJL:
            parser.error("--fvs-bin is fvssn_fortran's program; --engine fvsjl does not run it")
        engine = args.engine or (FvsEngineKind.FVSSN_FORTRAN if args.fvs_bin else default_engine())
        build_library(args.run_dir, args.workers, args.layout,
                      args.fvs_bin or tl.RunPaths.fvs_bin, engine)
    elif args.stage == "outputs":
        from pipeline import outputs_stage as stage
        try:
            stage.check_figure_rasters(stage.RasterSet(args.rasters), stage.FigureSet(args.figures))
            stage.stage_years(args.figure_years)
        except (stage.FiguresNeedVegetation, stage.UnknownStageYear) as e:
            parser.error(str(e))
        stage.run_outputs(args.run_dir, rasters=stage.RasterSet(args.rasters),
                          qa=stage.QaLevel(args.qa), grid=args.grid,
                          figures=stage.FigureSet(args.figures), figure_years=args.figure_years)
    elif args.stage == "fia-evalid":
        from pipeline import fia_evalid
        log.info("fia-evalid: wrote %s",
                 fia_evalid.write_table(args.state, args.eval_grp, args.out))
    elif args.stage == "schedule-merge":
        from pipeline import schedule_partition as sp
        sp.merge(args.run_dir, args.targets)
    elif args.partition is Partition.SURVEY_UNIT:
        from pipeline import schedule_partition as sp
        cfg = schedule_config(args.cooling, args.cost_form)
        cfg["target_period"] = (args.target_period.value if args.target_period
                                else cfg["state_target_period"])
        sp.schedule_survey_units(args.run_dir, args.targets, cfg, args.restarts, args.workers,
                                 args.unit, args.backend)
    else:
        schedule(args.run_dir, args.restarts, args.workers, args.cooling, args.cost_form,
                 args.backend)


if __name__ == "__main__":
    main()
