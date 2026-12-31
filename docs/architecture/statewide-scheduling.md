# Statewide harvest scheduling, one county at a time

Status: **adopted** (2026-11-19; drafted 2026-11-16). Tracked as GitHub issues (see §8). Extends `pipeline/s3_management/annealer.py`;
it does not replace it. **Amendment A (§0) adopted 2026-11-30** by the architect, with these
decisions: targets from the NRUM download on R2 (not the online tool), period `2013_2024`,
`#183` before the statewide run, `#187` deferred. **Amended 2026-12-24** (ADR 0010): the default
period is `2022`, and `schedule` finds its targets from the run's counties, runs whole survey units
and merges them itself. Built as `pipeline/schedule_partition.py`
(`schedule --partition survey_unit`, `schedule-merge`), `pipeline/s3_management/tpo_nrum.py`
(`config/tpo_targets_fl.csv`) and `pipeline/s3_management/federal_split.py`.

## 0. Amendment A (proposed 2026-11-19, adopted 2026-11-30): partition by FIA survey unit

As built:

- `--partition survey_unit|none`, survey units by default since ADR 0010 and `none` only for the
  published five-county plan; the target table has rows at three `level`s: `county`
  (all owners), `survey_unit` (per owner group) and `state` (per owner group, reconciliation
  only). Each county row also carries its `unitcd`, from FIADB `COUNTY`. The check passed:
  in 2013 and 2022, each unit has exactly one NRUM owner-share vector.
- FIA and NRUM key Miami-Dade by its pre-1997 FIPS 12025; the table uses 12086, as the stands
  do (`tpo_nrum.FIPS_RENAMED`).
- Cost form: every form is `((v - T) / s)^2`; `chi_squared` normalises by the dimension's
  total target, so the term stays a fraction and the 6 : 1 weights keep their meaning
  (`annealer.CostForm`). `relative_squared` is bit-identical to the FL5 objective: FL5's
  greedy start re-scores to the recorded 298.95132423311156 exactly.
- #183 uses the USFS LSRS administrative-forest boundary (R2) in place of PAD-US
  `Mang_Name`: a federal unit at least half inside it is `Federal (NF)`, any other is
  `Other public`. Florida: 1.01M ac NF, 1.24M ac other federal (Big Cypress and Everglades
  in Collier and Monroe, Eglin in Okaloosa).

The TPO county x owner cells exist (§3.2), but in Florida they are each **county total x
its FIA survey unit's owner shares**. Every county in a survey unit carries the same owner
split. So a county's owner-group target is not a county measurement:

- Hamilton and Union are assigned 2.86% National Forest in 2022, though Osceola NF lies in
  Baker and Columbia.
- A county landscape with no NF land cannot reach its NF cell at all.

What the data does measure is a **county total** (mills report the county of origin), and an
**owner-group total per survey unit**. Scoring exactly those two:

    cost = sum over counties c in the unit, cycles t of   f(v[c,t],   T_county[c])
         + sum over owner groups g,        cycles t of   f(v[u,g,t], T_unit[u,g])

Every term is contained in one survey unit, and survey units are unions of whole counties.
So the problem separates **by survey unit** exactly, by the same argument as §2, one level up.

Changes from the adopted design if accepted:

| § | adopted | amended |
|---|---|---|
| 1, 2 | partition by county; (county, owner group) cells | partition by survey unit; county totals + (unit, owner group) |
| 3.1 | one row per (county, owner group) | rows at two levels, with a `level` enum: `county` (all owners) and `survey_unit` (per owner group) |
| 6 | `--partition none\|county` | `--partition none\|survey_unit`; seeds `hash(base_seed, statecd, unitcd)`; resume per unit |
| 7.1 | two-county toy equals the sum of the county objectives | two-unit toy equals the sum of the unit objectives |
| 8.2 | FL5 cells by IPF | FL5 is wholly inside the Northeast unit (§3.2): FL5 county totals + FL5's prorated owner totals, which is today's marginal objective |

What stays: counties remain the unit of work for `leto` and `library`; the cost-form enum
(§5.1), the zero-target floor (§5.2), the merge and reconciliation (§6.3), and the PAD-US
split (§3.3 q3).

Cost: Florida becomes 4 scheduling jobs rather than 67. The Northeast unit (21 counties, 60%
of 2022 roundwood) is about 5x FL5. FL5 scheduled 49,363 units in 49 min wall with 11
parallel restarts at cooling 0.98 (`experiments/2026-11-09_fl5-acceptance/outputs/summary.json`),
so the largest unit should run in hours per restart, overnight on local hardware.

Fallback if a unit is too large: keep `--partition county` with cells from IPF. Seed the
IPF with each county's own attainable volume by owner group, so cells are zero where a
county has no land in that group. Rake to the county totals and the unit's owner totals.

A throwaway prototype (2026-11-19, not kept) took a 9-unit toy
survey unit to its exact optimum under all three objectives. Results (chi-squared;
relative-squared picks the same plans):

- **Adopted cells:** cut no National Forest or Other public at all (0 vs targets of 74 and
  37), because one NF clearcut (80–100) overshoots Baker's 32 cell by more than it costs to
  miss it. Baker's 2027–32 total was 0 vs 160.
- **Amendment A:** NF 80/100 vs 74, Other public 50/40 vs 37, and county totals held.
- **Fallback IPF cells:** fixed NF, but cut no Other public. Its cells (~18) are smaller than
  any one clearcut (40–50).

So **the fallback fails wherever a cell is smaller than a single cut**, a weakness the
adopted cells share. Only Amendment A pools small owner groups across counties.

## 1. The idea in one paragraph

For each county in a state, the annealer selects one trajectory (regime x timing offset) per
management unit, so that each cycle's removed volume matches a TPO target for every
**(county, owner group)** cell. Over the 10-cycle, 50-year horizon, every cycle's target is
the cell's annual TPO volume x 5. Each county is solved on its own, on local hardware, with
counties running in parallel. The state plan is the union of the county plans. Rolled up to
owner groups, it is checked (not optimised) against the state's own TPO totals.

## 2. Why county-by-county is exact, not an approximation

The current objective (`Objective._dim_cost`) scores two *marginals*: county totals and owner
group totals. Each is summed over the whole landscape. The owner-group term couples every
county, so splitting the problem by county would change the answer.

Scoring **cells** removes that coupling:

    cost = sum over counties c, owner groups g, cycles t of  f(v[c,g,t], T[c,g])

- Every unit belongs to exactly one county, because ADR 0004 makes county lines hard edges
  for units.
- Each `v[c,g,t]` depends only on county `c`'s units.

So the state objective is a sum of independent county objectives, and the county optima add
up to the state optimum. That holds as long as no term crosses a county line:

| Term | Crosses county lines? | Consequence |
|---|---|---|
| (county, owner group) even-flow | no | separable |
| standing volume (maximise) | no, if normalised per county (see section 5.3) | separable |
| state-total even-flow | **yes** | must stay a *report*, never an objective term |
| adjacency / green-up | only along a county line | already unavailable; when added, accept the seam |
| mill capacity / procurement zone | yes | out of scope; a later state-level pass (section 9) |

**Rule:** a county run never reads another county's state.

## 3. Targets

### 3.1 What we need

A tidy table, `config/tpo_targets_<state>.csv` (or parquet):

| column | notes |
|---|---|
| `state_fips`, `county_fips` | join key. **FIPS, not names**: this retires `TPO_COUNTY_SPELLING` |
| `owner_group` | `Private`, `Federal (NF)`, `Other public` (and the industry/NIPF split, if the source has one) |
| `period` | `2022`, `2013_2024`, … (an explicit scenario key, as today) |
| `cuft_per_year` | roundwood output, county of origin |
| `source`, `source_table` | provenance |

### 3.2 What the current workbook holds (checked 2026-11-19)

`Harvest_level_guidance_from_TPO_reports_1999-2024.xlsx` (sha256 `a90c2b77…93cc7`) is
the file `config/tpo_targets.yaml` was parsed from. It was compiled from the TPO interactive
reporting tool (research.fs.usda.gov, timber-products-output-tpo-interactive-reporting-tool):

| sheet | rows | columns | split by |
|---|---|---|---|
| `ByOwnerGroup` | 16 survey years, 1999–2024 (biennial to 2017, then annual) | Federal (NF), Other public, Private, Total | softwood / hardwood / total; thousand cuft and tons |
| `ByCounty` | the same years | Baker, Columbia, Hamilton, Suwanee, Union, Total | total only; thousand cuft and tons |

What that means:

- **No county x owner group cells.** The owner split exists only for the five-county total.
- **Private is not split** into forest industry and non-industrial private.
- **Five counties only.** A statewide run needs a new pull from the TPO tool. It is not a
  re-parse of this file.
- **The two sheets cover the same volume.** Their year totals agree to rounding (2022: 68,072
  vs 68,073 thousand cuft), so they are consistent margins to rake to.
- Over 2013–2024 the pilot's owner shares are about 2.6% Federal (NF), 5.8% Other public, and
  91.6% Private.

#### The NRUM data download: the statewide source (checked 2026-11-19)

The interactive tool is a Tableau Public viz (`public.tableau.com/views/TPOREPORTINGTOOL`).
- Its tables are by county x product x species (Table 5) and by ownership x product
  (Table 6). None crosses county with ownership.
- It has no CSV export, and it sits behind bot protection.

The same data comes as flat files from the NRUM data download (a public Box share). Florida's
files, 1997–2024, are mirrored on R2 at `r2:artemis-r2/data/sources/tpo/TPO_NRUM_Data_Download/`, with the
data dictionary, `SOURCE.md` and `SHA256SUMS`.

- **`County Production`** is long format: `COUNTYCD` (FIPS) x `OWNCD` x `SPGRPCD` x
  `REMCLASSCD` x `SOURCECD` x `PRODCD`, with `MCFVOL` in **thousand** cubic feet. The
  dictionary says "cubic feet", but the values match the workbook's thousand-cuft figures.
- **It reproduces the workbook.** 2022 roundwood (`REMCLASSCD = 1`, all sources) for Baker
  (12,815) and Columbia (13,488) matches exactly.
  - Hamilton, Suwannee and Union differ by up to 17% (Hamilton: 11,150 vs 13,375).
  - The owner groups also differ (NF: 1,833 vs 2,287).
  - The tool may carry later refinements than the download. NRUM is the documented,
    versioned source, so it is the source of truth; the difference is recorded, not
    reconciled.
- **Owner codes:** 1 National Forest, 2 Other Public, 3 Forest Industry, 4 Other Private.
  - In `County Production`, 3 is folded into 4 for confidentiality.
  - `State Production` keeps it: 22,399 MCF of Florida's 2022 private roundwood, 5.8%.
  - So there is no county-level industry / family split, only a state-level report.
- **County owner shares are a survey-unit proration.** The dictionary: "In the East,
  ownership is not one of the data variables normally collected during TPO studies," so
  county volumes "have been prorated into ownership classes based on average annual removals
  data" from FIA.
  - Measured: in 2013 and in 2022, Florida's counties collapse to exactly **four** owner-share
    vectors. These are its four FIA survey units:

    | unit (2022) | counties | 2022 roundwood MCF | NF / Other public / Private |
    |---|--:|--:|---|
    | Northeast (incl. all of FL5) | 21 | 266,565 | 2.86 / 8.57 / 88.57 % |
    | Northwest (Panhandle) | 16 | 163,056 | 0.38 / 12.04 / 87.58 % |
    | Central | 16 | 16,794 | 0 / 49.57 / 50.43 % |
    | South | 3 | 1,603 | 0 / 4.33 / 95.67 % |

  - The shares are unstable across inventories. For example, Central's NF share was 14.5% in
    2013 and 0 in 2022. That is another reason to average over years (q2).
  - Take the county-to-unit map from the FIADB `COUNTY` table (`UNITCD`), not from the shares.
    The share clustering is the test that the map is right.
- **Sources.** Roundwood is 60.5% growing-stock sawtimber (`SOURCECD 1`), 33.6% growing-stock
  poletimber (2), and 5.9% non-growing stock (3). The workbook's "all products" figure
  includes source 3. FVS merchantable removals are closer to sources 1+2 (q4).

### 3.3 Open questions on the data (verify before writing a parser)

1. **Can the TPO tool cross county by owner group?** **Answered: yes in form, no in
   substance** (§3.2). The cells exist, but they are county totals x survey-unit shares. See
   Amendment A (§0) for the proposed response. Under the adopted design, the IPF fallback
   below still applies, with survey-unit owner totals as its owner margin.
   - Original fallback: derive cells by iterative proportional fitting (IPF/raking). Seed with
     FIADB EVALID removals by county x `OWNGRPCD` (the full FIADB is on R2), and rake to the
     county totals and the owner-group totals. Record `derivation = ipf` per row.
2. **Single year (2022) or an average? Answered by the workbook: an average.**
   - County volumes swing hard from year to year: over 2013–2024 the coefficient of variation
     is 0.14 (Union) to 0.31 (Columbia).
   - 2022 is atypical: 0.88 of the 2013–2024 mean for the five counties, from 0.68 (Columbia)
     to 1.12 (Baker). A 2022-only target would ask Columbia for a third less than its recent
     normal.
   - Default at adoption: `2013_2024`, with `2022` kept as a named scenario.
   - **Changed 2026-12-24 by the architect (ADR 0010): the default is `2022`**
     (`state_target_period` in `config/projection.yaml`), and `2013_2024` is
     `--target-period 2013_2024`. The run logs its period and records it in `summary.json`.
     Against the average, 2022 asks Florida for 9% less in all: Northeast -6%, Northwest -16%,
     Central +44%, South -62%.
   - Averaging over years matters more as cells get smaller, since a county x owner group cell
     varies more than either total.
3. **Does "Other public" include non-NF federal land?** It probably does. Statewide this stops
   being immaterial (`known_limitations.federal_non_nf`): Eglin AFB, Tyndall, Avon Park, and
   the national wildlife refuges are federal but not National Forest, and Eglin runs a real
   timber program. The fix is to split Harris `federal` by managing agency (PAD-US
   `Mang_Name`), routing USFS land to `Federal (NF)` and the rest to `Other public`.
   **This blocks a statewide run.**
4. **Units: TPO roundwood output vs FVS removed merchantable volume.** These differ by
   utilisation (residue, cull, non-growing-stock sources, non-forest land). A pre-schedule
   check should compare county TPO output with FIA removals for the same years, and the
   ratio should be reported. If it is far from 1 and consistent, apply it as a declared
   `utilisation_factor` in config, never inline.
   - The download makes part of this a selection, not a factor. Declare the `SOURCECD` set
     the target counts as an enum: `all_sources` (today's workbook) or `growing_stock`
     (sources 1+2, 94% of the volume). Keep the utilisation check for the rest.
5. **Does the sum of the county cells equal the state total?** TPO can suppress or leave
   volume unattributed. Store the state rows too, so the gap is a known quantity.
   - 2022: county roundwood by owner sums exactly to `State Production`'s (NF 8,243; Other
     Public 50,871; Private 388,904 = Forest Industry 22,399 + Private 366,505).
   - DOE residential fuelwood (`REMCLASSCD 4`) is statewide only (`COUNTYCD 0`), and is
     excluded.
   - In 2022, 56 of the 67 counties have roundwood rows. A county with no row has a target
     of 0, not a missing one.

## 4. Decision space

No change: each unit has its owner class's eligible regimes x offsets {0, 5, 10, 15, 20, 25},
`no_management` is always present, and riparian units have exactly {`no_management`}
(enforced structurally, `verify_riparian_structural`). Owner *classes* choose regimes; owner
*groups* carry targets. Several classes charge one group (`tpo_group_for`).

## 5. Objective

### 5.1 The cost form is an enum

`harvest_volume.cost_form` in `config/projection.yaml`, following the repo's
"enums over booleans" rule:

| value | per-cell cost | behaviour |
|---|---|---|
| `relative_squared` (today) | `((v - T) / T)^2` | every cell weighs the same, whatever its size |
| `chi_squared` (**proposed default**) | `(v - T)^2 / T` | a miss weighs by cell size; small cells cannot dominate |
| `absolute_squared` | `(v - T)^2 / T_scale^2` | only volume matters; small owner groups are ignored |

Why change the default: with 67 counties x 3 groups, many cells are tiny (for example
Federal (NF) in a county with a sliver of national forest). Under `relative_squared`, a 30%
miss on a 50,000 cuft cell costs as much as a 30% miss on a 20 million cuft one. A single
clearcut is a large *relative* step in a small cell, so the search would spend its effort
there. `chi_squared` keeps the small cells in play without letting them take over.

### 5.2 Zero and near-zero targets

`T = 0` divides by zero today. Rule: a cell with `T < min_target_cuft` (in config) is scored
as `v^2 / min_target_cuft`. Harvest there is penalised, not forbidden. A cell with units but
no TPO row is a configuration error and stops the run. A TPO row with no units is reported
(volume the landscape cannot produce).

### 5.3 Standing volume

Normalise per county by that county's own attainable maximum, as `Objective` already does
per landscape. Each county's objective is then self-contained.

### 5.4 Weights

`harvest_volume` 6, `standing_volume` 1, as today (after Diaz et al.). Because of the change
in section 5.1, the weights need recalibrating on FL5 before statewide numbers mean
anything. Check that FL5 under `chi_squared` still lands within today's per-cell deviations.

## 6. Execution

### 6.1 Command

    uv run python -m pipeline.run schedule <run_dir> --partition county [--county FIPS ...] \
        [--workers N] [--restarts R]

`--partition` is an enum: `none` (today's single landscape) or `county`.

### 6.2 Per county

For each county `c`, as an independent task:

1. Load the stands, library, and cycles filtered to `c`. Read the cycles from the DuckDB
   trajectory store once it exists (step 2 of AGENTS.md); until then, read `fvs_cycles.csv.gz`.
   Read IDs with `as_id_series` throughout.
2. Build the `Landscape` and a `CellObjective` over (owner group x cycle).
3. Seed from the greedy plan, run R restarts, and keep the best.
4. Write `<run_dir>/schedule/<fips>/plan.csv.gz`, `deviation_by_cycle.csv`,
   `attainable_envelope.csv`, `seeds.csv`, and `summary.json`.

Requirements:

- **Seeds:** derive each county's seed as `seed_c = hash(base_seed, fips)`. Re-running one
  county then reproduces it exactly and leaves every other county unchanged.
- **Resume:** skip a county whose `summary.json` matches the current config hash and inputs
  hash, as the leto stage resumes.
- **Parallelism:** counties in a process pool, restarts serial within a county. That keeps
  memory at one county's landscape per worker. Florida's largest county landscapes should be
  sized from the statewide LETO run before choosing `--workers`.

### 6.3 Merge

`schedule/merge` runs after the last county. It refuses a run with a survey unit still to
schedule, or with units scheduled under different configs or inputs (#213). It writes:

- `plan.csv.gz`: the concatenated county plans. `trajectory_id` is unchanged, so the
  outputs stage needs no change.
- `deviation_by_cycle.csv` at three levels: cell, county, and state x owner group.
- `reconciliation.csv`: per owner group and cycle, the state TPO target, the sum of the
  county targets, and the sum of the county plans, with the two gaps kept separate:
  - **target gap** = state TPO minus the sum of county TPO (the data's gap)
  - **plan gap** = the sum of county TPO minus the sum of county plans (the search's or the
    library's gap)
- `unreachable_cells.csv`: cells where `target_within_envelope = False` in any cycle. These
  are proven misses that no search can fix, so they are reported as findings.

## 7. Acceptance tests (TDD order)

1. `CellObjective` over a toy with two counties: its total equals the sum of two
   single-county objectives, and the partitioned run gives the same choice as the
   unpartitioned one under the cell objective.
2. `chi_squared` and `relative_squared` give the expected values on hand-computed cells, and
   `min_target_cuft` handles `T = 0` without dividing by zero.
3. A county with units but no target row stops the run, and the message names the cell.
4. Seed derivation: re-running county A alone gives a plan byte-identical to A's slice of
   the full run.
5. Merge: the concatenated plan has no duplicate `unit_id`, and the reconciliation's target
   gap plus plan gap equals state TPO minus the plan total.
6. The target loader joins on FIPS. A `PLT_CN`/`unit_id` that comes through a numeric column
   survives (19-digit IDs, `as_id_series`).
7. FL5 regression: `--partition county --cost-form relative_squared` with the marginal
   dimensions reproduces today's `fl5_v4_leto_173` objective within tolerance, so the
   refactor itself is shown to be neutral before the objective changes.

## 8. Staged rollout

1. **FL5, partitioned, existing marginal targets:** proves the plumbing (test 7).
2. **FL5, cell targets** (IPF from the workbook marginals and FIA removals), with
   `chi_squared`.
3. **One full Florida county** outside FL5 with a federal non-NF holding (Okaloosa for Eglin),
   after the PAD-US split (section 3.3, question 3).
4. **Florida, all 67 counties:** review the reconciliation and the unreachable cells.
5. **Another state:** only the target table and the ownership split are new.

## 9. Not in scope (but designed not to block)

- **A state-level coupling pass** (mill capacity, procurement-zone flows, a state-total
  term). If needed, run it as a second annealing over county plans, with moves restricted to
  re-timing offsets, starting from the merged plan. Partitioning first does not prevent it.
- **Spatial adjacency.** This is blocked on unit adjacency, as today.
- **Species-group targets** (softwood/hardwood). TPO has them. This would add a fourth cell
  axis, still separable.
- **Minimum harvestable %** (AGENTS.md, not yet enforced) belongs in library eligibility,
  not the objective.
