# A run holds whole survey units and reports the counties asked for

**Status:** decided by the architect, 2026-12-24; this wording is a draft for review. Replaces the
proposed ADR 0009 (`streamline/plan`), which dropped owner-group targets from a partial unit.
Builds on Amendment A of `docs/architecture/statewide-scheduling.md`.

A plan is always scored against the targets of the counties it holds. TPO measures a total per
county and an owner-group total per FIA survey unit, so part of a unit has no owner-group target
of its own. Scored against the unit's, or against the five-county pilot's (the old default), a
one-county plan is pushed to cut other counties' harvest from its own land, and nothing says so.

- **No default area.** `leto` needs `--county` or `--state`; the raster repair needs `--counties`
  or `--state`. The later stages read their area from the run folder.
- **Whole units run.** Asked for part of a survey unit, `leto` builds all of it, and `library` and
  `schedule` run all of it. `leto.json`'s `report_counties` keeps the counties asked for.
- **Only the counties asked for are reported.** `plan.csv.gz`, the deviations, the maps, the QA and
  the figures hold those counties. The unit's own plan and its owner-group fit stay in
  `schedule/<unitcd>/`: that fit describes the unit, not a part of it.
- **Targets are found, not named.** `schedule` reads `config/tpo_targets_<state>.csv` for the run's
  state. A state without one stops, naming `tpo_nrum`, which builds it. `--targets` remains for
  scenario tables.
- **2022 is the default period** (`state_target_period` in `config/projection.yaml`). The
  2013-2024 average is `--target-period 2013_2024`; the Florida run started in December 2026 uses it.

A run folder that holds only part of a unit is refused, with the `leto` command that completes it.
`--partition none` reproduces the published five-county plan against its own table, and refuses
any other area.

## Consequences

- One county costs its whole unit: Union (12125) means the 21 counties of Florida's Northeast unit,
  through `leto`, FVS and the annealer. ADR 0009 rejected this for that cost.
- The raster repair a run reads must hold the whole unit, so the five-county pilot repair no longer
  feeds a new run; the statewide one does.
- In 2022, 4 of the Central unit's 20 counties and 7 of the South's 10 report no roundwood, and
  Central has no National Forest harvest. Any cut there is priced against `min_target_cuft`.

## Considered options

- **Drop the owner-group terms** (ADR 0009's `PARTIAL`). Cheap, but the plan is not comparable with
  any other, and an owner group could take the county's whole harvest.
- **Prorate the unit's owner totals to the counties present.** A number no survey measured.
