# Raster repair pipeline: handoff (2026-10-31)

**Goal (user):** one pipeline stage where you say *where* (a county set or a state) and *which
ruleset* (v1, v2, v3, v4, ...), and it produces the improved input rasters plus a comparison of
TreeMap holes before and after. Code that does not serve that single pipeline is listed below.

## State (end of session 2, 2026-10-31; uncommitted on top of a6fb8aa)

- `county_improvement`: `--recipe` takes one or more (`--recipe v4 v5`); each runs in
  `<out-root>/<recipe>/`. `min_acres` is part of `RecipeSettings` (`--min-acres` is gone).
  Stage `compare` (in `all`) writes `<out-root>/compare/<stitch>/holes_before.tif`,
  `holes_after_<recipe>.tif`, `holes_by_county_zone_stratum.csv`, `holes_summary.json`.
- `v5` is defined (v4 rule and window; gate `..._ALL_DEVELOPED_..._V5`, which is v4's plus every
  EVT_PHYS Developed class; `min_acres` 0; `HoleModel.ZONES`) and refuses to run
  until the region has `zones.tif`, `zones.csv` and `hole_prob_similarity_zones.tif` (its own
  merged scores, so v4's `hole_prob_similarity.tif` never changes). `GatedScores.per_zone`
  gives per-pixel thresholds; `zone_gates` reads each zone's `models/<model>/hole_model.json`.
- `region_inputs zones --state FL`: L4 rasterized on the region grid; a zone folds when a role
  has fewer than `--per-role` interior pixels (the sampler's own MMU + erosion). FL: 20 zones,
  11 own models; 65p -> l3_65; 75g, 75i, 75k, 75l -> l3_75; 76a-d -> l3_76. The binding role is
  `anchor_clearcut`: all of L3 76 (South FL) has only 2,284 px of it. No zone fell to `region`.
- Verified statewide FL (local mirror): v4 from frozen HEAD = reference exactly (446,097.6 ac,
  18,379 patches, 4 min 20 s with stitch). `compare` 29 s: 18,704,412 ac of holes before,
  18,258,314.1 after; per-stratum before acres equal the region strata. S2 is unconditional
  but only 40k of its 206k ac pass the 5 ac MMU.

| What | Where |
|---|---|
| R2 mirror (`--data-root`), now with `us_eco_l4/` | `~/Projects/work/artemis-data/mnt_d` |
| FL region (model, scores, ownership linked from mirror `improved-rasters/inputs/`; strata, Hansen, zones built) | `~/Projects/work/artemis-data/regions/fl` |
| Statewide runs (`v4/`, `compare/`) | `~/Projects/work/artemis-data/runs/fl` |
| Obata p17/r39 | mirror `gee_raster_correct_data/runs/disturbance-2010-2023-p17-r39-*/lastDist-*.tif` |
| GFC tiles | `~/Projects/work/artemis-data/downloads/hansen` |
| Obata repo | `~/Projects/work/GEE-raster-correct` |

## Decisions (user, 2026-10-31)

1. Refit the AlphaEarth hole model per EPA Level IV ecoregion; fold a short zone into its L3
   parent model and record the folds (done: `zones.csv` `model_scope`, `model`).
2. Extend v4 with statewide Obata and no minimum patch area (0 ac).
3. Proposed, adopted in code: the extension is recipe `v5`, so v4 stays reproducible.

## Next

1. **Zone model chain** (done): `region_inputs model --hole-model zones` runs each model in
   `models/<m>/` (fit strata; `score_strata.tif` for an L3 parent: only its folded zones), skips
   any step whose output exists, then merges `hole_prob_similarity_zones.tif`. FL ran
   2026-10-31 19:05 to 11-01 00:28 (5h23m sequential; log `regions/fl/models.log`). Checked:
   on every zone the merged raster equals its model's raster, and no S3/S4 pixel is unscored.
   Before the minimum area, the zone gates pass 683,933 ac of S3/S4, against 227,094 ac for the
   region gate. 90% of the region gate's pixels also pass. Almost all of the gain is on the
   peninsula, where the thresholds are lower (0.86-0.89 vs the region's 0.907):
   75b 304 -> 100,239 ac, 75c 4,278 -> 84,500, 75d 14,276 -> 147,610, and 76a-d 0 -> 27,883.
   l3_76 is fit on the thinnest supply (2,284 clearcut px). Look at 76a (Everglades) and 75b
   adds before trusting v5 there. (The check was a one-off script, not committed.)
2. **Statewide Obata** as in session 1's design: WRS-2 path/rows over FL, geepipe on
   `perseus-gee`, `lastDist` on the TreeMap lattice, mosaicked as the region's `obata.tif`.
   Superseded 2026-12-07 (user): the mosaic takes each pixel from its nearest-centre scene, not
   the latest year, and v5 reads it (`region_inputs obata`, `ObataCoverage`).
3. `county_improvement --state FL --recipe v4 v5 --out-root runs/fl`: v4 resumes, v5 runs,
   compare writes both. Run 2026-11-02 on the p17/r39 Obata scene: with v4's gate, v5 added
   954,151 ac, 168,091 of it developed/urban tree, shrub and herb classes (88% in patches
   under 5 ac), so v5 now gates EVT_PHYS Developed and `runs/fl/v5` was rerun with it. Then
   run LETO on the output. (Done since for v4: `pipeline/leto_stage.py` wrote
   `runs/fl_v4_statewide_leto`. The per-county experiment named here before,
   `experiments/2026-10-19_fl-statewide-leto`, was never merged; its code is in tag
   `archive/per-87-wip`.)

## Stale code: not yet part of one pipeline

Raster repair:
- `experiments/2026-10-12_statewide-v1-v4` (`01_hansen`, `02_rasters`) and Maine's
  `01_grid_inputs`/`03_improve`: superseded by `region_inputs` + `county_improvement`.
- `sample_hole_points`, `embed_holes`, `classify_holes`, `stratify_treemap_holes`: CLI defaults
  point at FL5's `data/interim/treemap_holes`; they should default to a region. `embed_holes
  apply` (AOI scoring) is superseded by `score_holes_statewide`; the `stratify_treemap_holes`
  CLI duplicates `bookends.stratify_block` (keep its strata constants).
- `prepare_ownership_fl`: a generic warp under a Florida name, defaulting to `data/r2_cache`.
- `add_back_stand_age`, `add_back_ids`: second passes with their own CLIs; should be stages.
- `county_dir` names non-FL5 counties `<fips>_<fips>`; the Maine branch uses county names.
- `ConsensusRule.AT_LEAST_TWO`: no recipe uses it.
- Data: main checkout `data/processed/statewide_repair/STALE_*`; R2 FL inputs' pre-region names.

Wider pipeline (flagged, not audited):
- Two LETO paths: `s1_initial_state/leto_initial_state.py` + `segmentation/` vs `pipeline/leto_*`
  (the v1 port FL5 and Maine used). `s3_management/sketch_management_units.py` is a third MU path.
- `s3_management/harvest_scheduler.py`, the greedy baseline beside `annealer`.
- `s5_imagery/raster_correction.py`, a separate vector-guided correction importing `classify_holes`.
- `pipeline/run.py` runs only library and schedule; repair and LETO drivers live in experiments.

The main checkout has uncommitted AGENTS.md edits on another branch; this branch adds one gotcha.
