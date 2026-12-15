# Notes for agents working in this repo

## Data access
Data may be available on an external hard drive under /mnt/d/ symlinked to data on the work laptop, otherwise it is available in Cloudflare R2.
The entire FIADB is on R2 (`artemis-r2/data/sources/fia/SQLite_FIADB_ENTIRE/`, 70.7 GB): fetch it into
`data/r2_cache/` (see `config/data_paths.yaml`) rather than building region inputs from the
five-county consolidated DB, which ADR 0004 rules out.

## Gotchas
### Regeneration has multiple paths; a rendered clearcut does not prove reestablishment

`regime_templates` emits establishment defaults, while `regime_library` passes explicit
harvests without regeneration. Configured `regen_slot`, `delay_years`, and `repeats` do not
establish that a restart loop consumes them. See `research/regeneration_audit/README.md`
and its runnable probes before changing this policy. Reusing an original stand after a
clearcut must distinguish a seedling configuration from restoring mature DBH/height;
resetting age alone would restore mature biomass. In a run folder's own rasters, add-back
pixels (provenance 2, 4) carry the neighbour plot's `TM_ID`: never join it to trees. Use
`<run>/young_plots/` (`add_back_ids`): new IDs from 1,000,000, in its VAT/tree extensions (ADR 0003).

### FIA control numbers (`PLT_CN`, `STAND_CN`, etc.) must not be cast via `str(int(...))`

`PLT_CN` and the other FIA control numbers (`STAND_CN`, `COND_CN`, `PLOT_CN`, `TREE_CN`, `SUBP_CN`, …) are up to 19-digit integers.
Any time one of these passes through a float64 (e.g. a numeric field read out of a GeoPackage/DBF via geopandas), it can silently lose digits — an IEEE-754 double only carries 15–17 significant digits.

`str(int(x))` typecast to int = BAD

This was flagged as a real bug in PR #40 (`make_leto_figure.py` in the LETO CA research demo), where `str(int(rec.PLT_CN))` was used to join TreeMap VAT records to `fvs_trajectory.csv` instead of `as_id_series`.

### LANDFIRE disturbance: Clearcut and Harvest barely cover Florida's private harvests

`landfire_disturbance.py` dates a cut only from `DIST_TYPE` Clearcut or Harvest (#171).
Over Florida, LANDFIRE labels almost all forest change Unknown or Fire, so it dates 74 of
~35,000 undated add-back acres in the v4 statewide run (`experiments/2026-11-09_landfire-cut-year/`).
Codes, grids and nodata vary by product version: read each product's own legend.

### Under `proximity_merge` a unit's `SEG_ID` is only its first part's parent stand
A multipart unit spans several parent stands (`SEG_IDS`; the `segments` layer of
`management_units.gpkg` has each piece). Combine donor weights per unit
(`leto_proximity.unit_weights`), never by joining the units layer's `SEG_ID` to parent weights.

### TPO county x owner volumes are a survey-unit proration, not a county measurement
NRUM `County Production` (`r2:artemis-r2/data/sources/tpo/TPO_NRUM_Data_Download/`) carries `OWNCD` per
county. In the East, though, each county's owner split is its FIA survey unit's, from FIA
removals: Florida has four share vectors, one per unit. Never score a county's owner groups
against it. `MCFVOL` is thousand cuft. See `docs/architecture/statewide-scheduling.md` §0, §3.2.

### The AlphaEarth hole model is regional; Obata is calibrated per Landsat scene
`county_improvement` reads one region folder (`--region-dir`, written by `region_inputs`): strata,
Hansen, ownership, `hole_model.json` and its scores. Never run a region on another's model:
Florida's (fit on FL5 only) passes no Maine pixel. v1-v4 read `--obata-tif`, released as Landsat
p17/r39 alone: it reads 0 off that scene, so v4 is bookends only there. v5 reads the region's
`obata.tif` (`region_inputs obata`): one geepipe run per scene, each pixel from its nearest-centre
scene. Never union or take the latest year across scenes: same-path overlaps see the same images
yet agree on only 12-18% of flagged pixels. Warp Hansen with `region_inputs` (exact centres);
`gdalwarp` defaults moved 2% of Maine's treecover pixels.

### Mutation runs require successful collection and a fresh cache
After collection fails or tests change, rebuild the `mutants/` workspace before measuring.
`scripts/quality.py mutate` can exit successfully with an undefined score after failure;
verify collection and status counts. See `research/code_quality/hardening.txt`.

## What Artemis should do, step by step

1. A LETO pipeline initializes state
- Repaired TreeMap connects with FIADB for spatial tree data
- LETO Cellular Automata runs to create management units
- Repaired National Woodland Ownership layer maps management units to the vegetation layer
- Riparian and other SMZ's are applied over top of the final management layer and a proportional amount of vegetation is removed and assigned to those regions, which can not be managed, only grown.

2. The ARTEMIS pipeline runs roughly following the procedure of the Ecotrust paper (Diaz et al). 
- We decide sensible management regimes a priori for each class of owner type, using the classes from the ownership database. No management is always an option (as universally applied to riparian zones for instance), the rest can be described in config. To give a few more examples, corporate land owners (the Harris `corporate` class) will be running some form of an optimal economic rotation, short rotation on pine plantations. While state/federal lands have flexibility to manage for a variety of objectives, not just economic. They may manage for recreation or ecological preservation, while also scheduling some harvests in pockets of their forested land.
- Every regime is run through FVS, for every management unit. First at smaller scales, then larger, until a map for the entire Eastern US can be run. I.e. locally, we run a single county in Florida, then we run the canonical five county area in Florida, then we run the entire state of Florida, then another state, and so on. This may involve moving from local hardware to more powerful machines and alternative architectures for parallelism. Luckily, FVS is embarrassingly parallelizable. These trajectories should be stored in a SQL database, managed by DuckDB. Remember to preserve CN/ID floating point accuracy.

3. A simulated annealing process is used to optimize the selection of trajectory for each management unit wrt even-flow following TPO harvest reports PER OWNER GROUP.
- It has been observed that classes of landowner generally harvest the same amounts of timber each year, despite being a tapestry of separate entities. Hence each owner class has its own eligible regimes, and each regime can be offset in a number of 5 year intervals (5, 10, 15, 20, 25) to allow for flexible management activities to find the landscape level optimal outcome.
- The basic management actions are the most important, thinnings, and clearcut harvests. 
- No management is ever applied to riparian zones or other buffers.
- When land is clearcut, we use nearest neighbor imputation to reestablish those management units with an initial treelist, age 0, following the pattern of nearby, similar units. If needed, we can manually prescribe initial conditions such as planting density, species, etc. for owner classes.
- There are common sense heuristics in place such as minimum harvest age (15, enforced before FVS by `harvest_eligibility` in config/management_regimes.yaml; raw templates, dated experiments and saved schedules bypass it, see docs/harvest-eligibility.html), minimum harvestable % (25%, not yet enforced).

4. With the optimal trajectory for each management unit selected, we should produce a final output table with the trajectory for each management unit and it's vegetation data from FVS for a 50 year time horizon. Our focus output is a number of maps, and other visualization outcomes, mainly in the form of Cloud optimized GeoTifs rasters for each timestep in the simulation.
- A TreeMap like raster for each management unit in the simulation, going forward in time, reflecting the state of vegetation across the landscape.
- A separate map, which indicates management activities across the landscape.
- Comparison to FIA EVALID to speculate across the landscape as to the sustainability of evenflow harvesting at current levels.

## Guiding references
Diaz et al -> docs/references/Climate_FVS_Simulation_Report_20150306_SUBMITTED.pdf

We are using regular FVS, not climate FVS, but most of the methods are similar. We run the southern variant of FVS (FVSsn) to generate trajectories per management unit for each eligible management "scenario" and then a simulated annealing selects a trajectory for each management unit to optimize the trajectories at the state level, perhaps working up from the counties first, then the state. Key here is the use of timing offsets in the management trajectories, which comes directly out of this work, to allow management units to begin rotation at different times in order to optimize at the landscape level.

Optimization in this sense is wrt to even woodflow as based on the TPO reporting in config.

## Agentic principles
Close the loop, verify code rather than relying on plaintext assumptions or out of context code.

Enums over booleans always, as they are extensible!

Use test-driven development, for any given feature, write a failing test, then implement the feature to pass the test.

Automated quality gauntlets to generate code, a specifier subagent defines requirements of the code, a coder subagent implements that spec, a cleaner fixes mess and reduces unnecessary complexity, and a hardener which runs mutation testing.

Lean on rigorous CI/CD for deterministic tests for code quality. Code that doesn't meet the quality threshold doesn't merge. Full scale mutation testing (something like https://github.com/unclebob/clj-mutate). Use hard metrics like CRAP score (Change Risk Anti-Patterns) which combine test coverage and cyclomatic complexity. Enforce dependency structures as defined only by the human architect. Birth and death lifecycle for agents to optimize for the "smart zone" of the context window between 0-250k tokens. If the context window exceeds 250k tokens, stop, don't implement any code changes, and suggest a new session to begin. Lean on Agile iteration, not spec-driven development. Agents handle small stories/sprints, followed by manual and automated reorganization. 

Record critical gotchas in the above "gotchas" section.
