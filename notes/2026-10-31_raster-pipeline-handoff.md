# Raster repair pipeline: handoff (2026-10-31)

**Goal (user):** one pipeline stage where you say *where* (a county set or a state) and *which
ruleset* (v1, v2, v3, v4, ...), and it produces the improved input rasters plus a comparison of
TreeMap holes before and after. Code that does not serve that single pipeline is listed below.

## State

- Branch `pipeline/statewide-repair` (worktree `~/Projects/work/artemis-model-statewide`), commit
  76aa034, stacked on `pipeline/canonical` (PR #125). Not pushed.
- `county_improvement`: `--recipe v1..v4` (default v4), `--counties` or `--state`, `--workers`,
  `--region-dir`, `--data-root`, stages `counties|stitch|check|all`, resumable `run_log.jsonl`.
- `region_inputs grid|model`: a state's strata, Hansen (exact centres), ownership, hole-model refit.
- Verified on the mirror: v4 reproduces the released FL5 v4 rasters exactly
  (`tests/test_county_improvement_evt_gate_regression.py`, env-gated); a Maine county and Maine's
  strata/ownership match `experiment/maine-v4-leto` exactly.

Data on this laptop (`/mnt/d` is absent):

| What | Where |
|---|---|
| R2 mirror (TreeMap, LANDFIRE, counties, RDS ownership, Obata p17/r39) | `~/Projects/work/artemis-data/mnt_d` (`--data-root`) |
| FL hole model, scores, ownership (FL5 fit, pre-region names) | mirror `improved-rasters/inputs/` |
| FL5 Hansen EE export | R2 `data/raster_improvement_data/interim/aoi/hansen_aoi.tif` |
| Released FL5 v4 | main checkout `data/processed/improved-rasters-evt2022-gate-v4/aoi_5county` |
| Maine region inputs and model (not on R2) | Maine worktree `experiments/2026-10-19_maine-v4-leto/work/{inputs,model}` |
| EPA ecoregions | R2 `data/us_eco_l3/`, `data/us_eco_l4/` |
| Earth Engine | `~/.config/earthengine/credentials` present |

## Decisions (user, 2026-10-31)

1. Refit the AlphaEarth hole model **per EPA Level IV ecoregion**. Florida has 20: 75d Eastern
   Florida Flatwoods 7.2M ac down to 65p Southeastern Floodplains 150k ac. Seven are under 350k ac
   (coastal marsh, barrier islands, Okefenokee, Tifton Upland) and may not yield 1,500 points per
   role: fold a short zone into its L3 parent model and record which zones were folded.
2. Extend v4 with **statewide Obata** and **no minimum patch area** (0 ac; Maine found 5 ac
   dropped half the accepted add-back and LETO handles stand size).
3. Proposed, not yet confirmed: the extension is a new recipe `v5`, so v4 stays reproducible.

## Design for the next session

**Zone models.** Rasterize L4 onto the region grid (`zones.tif`, int ids, folded zones mapped to
their parent). Per zone, mask the strata to the zone and run the existing chain
(`region_inputs.model_commands`) into `models/<zone>/`; `score_holes_statewide` only requests
tiles holding S3/S4, so per-zone strata keep Earth Engine cost proportional. Score bands are
model-specific and thresholds differ by zone, so merge one scored raster (each pixel scored by
its zone's model) and give `bookends.scored_add_back` per-pixel thresholds (zone lookup arrays
broadcast through the existing comparisons). `Region` grows `zones` and `models/`. Maine's
72 tiles took ~90 min: run zones in the background, resumably.

**Statewide Obata.** Obata is a geepipe run from `charlesmerritt/GEE-raster-correct` (outside
this repo); FL has one scene, `disturbance-2010-2023-p17-r39-MovAvgRange3-mif4-tol3`. Find the
WRS-2 path/rows covering FL (~20 per the 2026-10-12 notes), run each on EE (`perseus-gee`),
export `lastDist` on the TreeMap lattice, mosaic into the region's `obata.tif` (decide the
overlap rule: latest year). Until then v4 off p17/r39 is bookends only (~46k ac missed).

**v5.** v4's rule, gate and window; `min_acres` 0 moved into `RecipeSettings` (it is outside the
recipe today, so a run can still mix it); zone models; the region's statewide Obata.

**Holes before/after (end-goal output).** Summaries already hold hole, stratum, added-back and
rejected acres. Missing: a `compare` stage over stitched runs of several recipes on the same
counties, writing holes-before/holes-after rasters (provenance 2|3|4 vs 3) and a table by
county x zone x stratum x recipe (before, added, remaining acres). Give each recipe its own
`--out-root` subfolder by default; recipes share one today.

**Statewide FL run.**
1. Region `fl/`: FL model, scores and ownership under region names;
   `region_inputs grid --state FL --data-root <mirror>` (strata, Hansen with 4 GFC tiles,
   ownership).
2. `county_improvement --state FL --recipe v4 --region-dir <fl> --obata-tif <p17r39 lastDist>
   --data-root <mirror> --out-root <runs>/v4 --workers 4`: ~4 min of counties, stitch ~8 GB.
3. Check against `experiment/statewide-v1-v4` `outputs/02_stitch_v4.json` (446,097.6 ac, 18,379
   patches). Then refit by zone, add v5, rerun, compare.
4. `experiments/2026-10-19_fl-statewide-leto` (main checkout) built stands on the stale
   `statewide_repair` raster: rerun it on this output.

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
