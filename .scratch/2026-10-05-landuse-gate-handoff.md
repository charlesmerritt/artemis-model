# Handoff: AlphaEarth land-use prototype gate on FL5 (2026-10-05, second session)

Worktree `/home/chazm/Projects/work/artemis-model-evtgate`, branch `add-back-stand-age` (PR #94).
Don't touch the main checkout's uncommitted files. Nothing below is pushed.

## Done and committed
- `ad9c4a0` v4 decision: `ConsensusRule.BOOKENDS_OR_OBATA_AND_HANSEN`, `EvtGatePolicy` v4
  (quarry 7295 patch rule), `DisturbanceWindow` 2012-2022. Defaults. v1 regression passes.
- `971e6d0` FL5 deck rebuilt on v4. Run uploaded to R2 `improved-rasters-evt2022-gate-v4/`.
- `0e023db` `alphaearth_hole_detector.py`: TreeMap forest vs holes, 2022 embeddings, threshold
  fitted on 10 km block CV. AUC 0.93, threshold 0.489. Diagnostic only: it calls young pine
  hole-like, so it cannot screen alone.

## Uncommitted (tests pass: 23 in the two test files; full suite not re-run)
- `pipeline/s1_initial_state/landuse_prototype_gate.py` + `tests/test_landuse_prototype_gate.py`.
- `alphaearth_hole_detector.py` refactor: `pixel_points`, `grid_region`, multi-band `download_on_grid`.
Review, run the full suite, commit.

## The gate (the user's decisions)
- Fully automated, per pixel; no patch-by-patch decisions. "TreeMap but better": extent by forest
  land use (FIA's definition), not LANDFIRE forest cover.
- AlphaEarth prototypes per land use as the gate. Labels are automatic: TreeMap + LANDFIRE
  2016/2022/2024 (mature forest), S1 or dated cut and tree by 2024 (regenerating), CDL 2019-2023
  crop >= 3 yrs (crop), 7997 all vintages + CDL hay/pasture (pasture/hay), 7295 any vintage
  (quarry), 7296-7299 all vintages (developed), USPVDB v4 polygons (solar). k=4 per class.
- Nearest class per year 2017-2022; gate if non-forest for the last N years. Fitted N = 3.
- Block CV (3,500 points, 116 blocks): forest passes 92% (mature 94%, regenerating 90%);
  land use gated 89% (crop 98, quarry 98, pasture 94, developed 85, solar 70).

## In flight
`uv run python -m pipeline.s1_initial_state.landuse_prototype_gate` was downloading
`landuse_gate.tif` (band 1 trailing non-forest years, band 2 class 2022) into
`/tmp/claude-1000/-home-chazm-Projects-work-artemis-model/9970a22c-d96e-4556-ae93-9be20096af97/scratchpad/fl5/landuse_gate/`.
Its log is block-buffered (run with `python -u` next time). If the tif is missing, rerun: the CDL
tif and `landuse_sample.csv` are cached, so only the fit and the raster repeat.

## Next
1. Evaluate: `PYTHONPATH=. uv run python <session scratch>/eval_gate.py <fl5 dir>` (copy below if
   gone). Headline question from the user: does it gate the center pivot, slide 5 chip 4
   (105 ac, Obata + Hansen, CDL row crop)? Also: sand mine (38 ac), solar array next to the
   133 ac S1 chip, 2022 plantation cuts (36/39 ac Obata-alone, must pass), S1/S4 pine (must pass).
2. Update the artifact https://claude.ai/artifact/8yscYjA2XrowbeUVAE6R7M (its "Methods tried"
   section, row 8 and the "Prototype gate" column of the known-cases table). Local source:
   `/tmp/claude-1000/-home-chazm-Projects-work-artemis-model/f53205df-b8ca-497a-a7dc-4eb62b121af7/scratchpad/fl5_addback.html`;
   if gone, read the artifact first.
3. Then wire it in: a `county_improvement` input that ANDs `trailing < N` into eligibility, and
   consider recovering the Hansen canopy-2000 rejects (11,745 ac Obata-alone with Hansen loss).

## Gotchas
- `annual_embedding` defaults to `AOI_BOUNDS_5070`, ~6 km short of the stitched run's west
  edge: always pass `grid_region(ee, like)`.
- Embeddings stop at 2022: labels read LANDFIRE 2024 and CDL 2023.
- `priority_reduce` ranks in uint8: list only codes present, never `range(256)`.

## Session 3 update (2026-10-05)
- Committed `6122983` (gate module + grid helpers) and `3e59ad5` (`--landuse-gate` in county_improvement,
  off by default; EVT rejections counted first; uncovered county raises). Full suite 623 passed.
- `landuse_gate.tif` landed. Chips: pivot gated 100%, sand mine 100%, solar polygons by S1 chip 100%;
  95 ac strip, S1-S4 pine, 36 ac cut pass; 39 ac cut passes 80% (2022 mode SOLAR).
- v4 add-back gated 6,269 of 80,204 ac (4,589 Obata+Hansen). 2,011 ac gated as SOLAR but only 221 ac
  inside USPVDB polygons: spot-check those on NAIP. Artifact v5 updated.
- Next: re-run county_improvement on FL5 with `--landuse-gate <dir>/landuse_gate.json` for post-MMU acres
  and AOI-vs-FIA; then consider recovering the 11,745 ac Hansen canopy-2000 rejects.
- Gated re-runs v1g-v4g (driver `<fl5>/run_gated_versions.py`, outputs `<fl5>/gated/<v>/aoi_5county`):
  125,971 / 115,683 / 98,942 / 73,182 ac; strictly nested. Validation package for manual
  scoring at `<fl5>/validation_package/` (COGs, addback_by_version.tif, 500 blind points,
  score_validation.py, README). Not uploaded yet.
