# One run, one command: region inputs shared, repairs per county, stages resumed by hash

**Status:** proposed, 2026-12-04; clarified after review, 2026-12-29. Once accepted, it amends
ADR 0004: that ADR's one `leto` stage becomes four (`repair`, `veg`, `ca`, `inventory`). Its
per-county work, plot layout, input and unknown-owner rules stand.

A **run** is one landscape in one folder, taken through LETO's stages `repair → veg → ca →
inventory` and ARTEMIS's `library → schedule → outputs` by `artemis run <run>`, from a `run.yaml` that says what the run is
(counties or a state, repair recipe, inventory layout, target period, workers, restarts,
partition). Machine facts (data root, FVS binary) stay out of it, and a flag overrides it for
one call without writing back.

What is expensive and shared is cached outside the run. **Region inputs** (FIA extract,
hydrography, grid and hole strata, the calibrated hole methods, ownership) are
built once per region, normally a state, by `artemis leto prep` into `data/regions/<state>/`.
TPO targets are not among them: they are small and committed, in `config/tpo_targets_<state>.csv`.
The raster repair is cached there too, per county and recipe (`repair/<recipe>/<FIPS>/`). A
run's `repair` stage only makes sure its counties exist under its recipe and stitches them into
`<run>/repair/`, so a county is repaired once however many runs read it, and the run still holds
exactly what it read. A county repair is
written to a temporary folder and renamed into place when complete, so two runs repairing the
same county cannot mix their files, and a half-written county never counts as present.

Every stage writes `<stage>.json` with the hash of its inputs and config, and skips itself when
the hash matches. The hash covers every file the stage read, including the region inputs and the
cached county repairs, so rebuilding a county makes each run that stitched it stale. `artemis run`
reruns each stale stage in order; `--from <stage>` forces that stage and every later one.

## Considered options

- **Each run repairs its own counties.** Simplest, but a statewide run and every county run
  would repair the same counties again, and nothing would say two runs read the same repair.
- **A shared repair folder that runs point at** (how FL5 and Liberty ran, with `--repair`). The
  run did not hold what it read, and the repair's manifest could point at a deleted scratch
  folder.
- **Stages that refuse to run when stale.** Safer against surprise reruns, but it makes the
  one-command run a sequence of `--force` calls; FVS runs are cached by `run_hash` anyway, so
  a rerun costs only what changed.
