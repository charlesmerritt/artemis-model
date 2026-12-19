# A run that holds part of a survey unit drops its owner-group targets, rather than prorating them

**Status:** proposed, 2026-12-04. Builds on Amendment A of
`docs/architecture/statewide-scheduling.md`.

TPO measures county totals and, per FIA survey unit, owner-group totals. A run whose counties
are not whole survey units (Union alone is about 1/21 of the Northeast unit) has no measured
owner-group target. Scored against the unit's, it is silently wrong: Union scored an objective
of 91.0 where FL5 scored 0.017.

The schedule takes a `TargetScope`. `EXACT`, the default, fails closed when a survey unit's
counties are not all in the run. `PARTIAL` scores only the county totals of the counties
present, drops the unit's owner-group terms, and marks the plan as not comparable in
`summary.json` and the QA report.

## Considered options

- **Prorate the unit's owner-group totals to the counties present.** It produces a number no
  survey measured: the proration Amendment A was adopted to avoid (county owner splits in the
  East are the survey unit's, `statewide-scheduling.md` §0).
- **Require whole survey units.** Exact, but the smallest schedulable run becomes a survey
  unit, and the one-county acceptance run (Union) could never reach `outputs`.
