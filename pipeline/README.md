# Pipeline

Stage numbers follow the architecture. A missing number is planned work, not a missing
directory. Where each stage stands, and what is not yet built:
[`docs/architecture/presentation.html#status`](../docs/architecture/presentation.html#status).

Every module documents itself. Read the docstring, run `--help`, and treat the doctests as
the usage examples. `uv run pytest` runs those doctests alongside `tests/`.

```bash
uv run python -c "import pipeline.s4_fvs.build_fvs_inputs as m; help(m)"   # any module
uv run python main.py --help   # the runner (pipeline/run.py): leto, library, schedule, then outputs
```

| Stage | Modules | Entry point |
|---|---|---|
| shared | `ids` (exact-string join keys), `spatial_ref` (the one CRS), `data_access` (drive, then R2), `raster_clip`, `raster_windows`, `leto_*` (LETO v1 stages 1-5, `research/leto_parity/README.md`), `leto_stage` (the `leto` stage: a raster-repair run's counties, in parallel and resumable via `leto.json`, to `stands.csv`, the layout's `FVS_Data.db` and `management_units.gpkg`, ADR 0004, `config/leto.yaml`), `leto_layout` (the LETO layout: one FVS stand per unit, LETO stages 4-5, its QA in `qa/leto/`), `leto_speckle` (units under 1 ac merged into a neighbour, ADR 0005) | `python -m pipeline.spatial_ref` |
| outputs | `outputs_stage` (the `outputs` stage: `plan.csv.gz` joined to its FVS cycles and keyfiles and to `management_units.gpkg`: `outputs/trajectories.csv.gz`, one row per unit and cycle; an activity and a vegetation COG per timestep; the `qa/outputs/` report; `--rasters`, `--qa`, `--grid`), `outputs_figures` (its charts and per-timestep map previews), `qa_report` (any stage's `qa/<stage>/index.html`) | `python main.py outputs --help` |
| qa | `qa_suite` (every stage's checks on a run folder: `qa/<stage>/checks.csv`, then `qa/index.html` over all of them; `library`, `schedule` and `outputs` check themselves when they end), `qa_checks` (a check's verdict and limits, `config/qa_checks.yaml`), `qa_report` (the page writer the stages share) | `python main.py qa --help` |
| `s1_initial_state/` | the raster repair: `region_inputs` (a state's strata, Hansen, ownership, EPA Level IV zones, hole-model refit), then `county_improvement` (`--recipe v4 v5` on a county set or `--state`, each recipe in its own folder; `compare` sets their holes before and after side by side); hole stratification, sampling, embedding, classification; young plots; FIA validation; `region_prep` (a region's FIA extract from the full FIADB and its hydrography, built once per state) | each module's `--help` |
| `s3_management/` | `sketch_management_units` → `sliver_merge` → `assign_plt_cn`; `owner_classes`, `regime_assignment`, `tpo_targets`, `harvest_scheduler` (greedy baseline), `annealer` (simulated-annealing selection) | `python -m pipeline.s3_management.regime_assignment` |
| `s4_fvs/` | `trajectory_library` (regime-library options, FVS runs), `build_fvs_inputs`, `regime_templates` / `regime_library` (keyfiles), `fallback_treelists`, `paint_fvs_to_raster` | `python -m pipeline.s4_fvs.fallback_treelists` |
| `s5_imagery/` | NAIP acquisition with a per-year coverage check, embedding clustering inside vs outside an AOI, raster correction, viewer catalog | `python -m pipeline.s5_imagery.naip_acquire --help` |

Rules that apply to every module, enforced by `scripts/check_conventions.py`:

- Identifier columns (`PLT_CN`, `STAND_CN`, `TM_ID`, `MU_ID`, …) stay exact strings. Pass them
  through `pipeline.ids.as_id_series`, and never use `.astype(str)` or `str(int(...))` on them.
  The doctests in `pipeline/ids.py` show why.
- The CRS comes from `pipeline.spatial_ref.project_crs()`. Never hardcode it.

Two invariants the modules enforce themselves, by failing the run:

- `sketch_management_units` writes `area_accounting.csv` and exits non-zero when
  `Σ managed + Σ riparian` drifts from `(forest ∩ parcels) − (waterbodies ∪ road buffer)` by more
  than 1e-6.
- `sliver_merge` never merges across `unit_class`, so riparian acres never end up inside a
  harvest unit.
