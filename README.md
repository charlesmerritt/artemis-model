# ARTEMIS Regional Timber Ecosystem Modeling & Inference System

A research prototype for reproducible, spatially explicit forest projection: TreeMap and FIA
tree lists initialise stands, the Forest Vegetation Simulator (FVS, Southern variant) projects
them, and a simulated-annealing scheduler chooses one management trajectory per stand. The pilot is five counties in north Florida;
the v1 extent is Florida.

## Read these, in this order

| | |
|---|---|
| [`docs/architecture/presentation.html`](docs/architecture/presentation.html) | The design of record, where each stage stands, and what the first annealed plan showed |
| [`docs/treemap-raster-correction/presentation.html`](docs/treemap-raster-correction/presentation.html) | Correcting the TreeMap raster the whole model starts from |
| [`artemis.txt`](artemis.txt) | The architecture on one page |
| [`docs/_template/presentation.html`](docs/_template/presentation.html) | How documentation is written here, and the template for a new deck |

Decks open straight from disk. Link to a slide as `presentation.html#slide-id`.

## How knowledge is kept

Prose goes stale without anyone noticing. Each kind of fact lives where staleness shows up
as a failure:

| Fact | Lives in | Checked by |
|---|---|---|
| A rule code must follow | a check | `uv run python scripts/check_conventions.py` |
| How to call a function | a doctest in its docstring | `uv run pytest` (with `tests/`) |
| A policy table | `config/*.yaml`, printed by `python -m <module>` | the loader |
| How to run a stage | `--help` | argparse |
| A finding or a design | a deck | `check_docs.py` (links, slide ids) |

`check_docs.py` also sets an advisory line budget for the markdown files that remain. New or
over-ceiling files print a warning but do not fail, and each existing file is marked keep, convert, code, record or generated. Checks run in CI and
pre-commit, pytest in CI and pre-push; each PR also gets CRAP and file-by-file mutation reports (`scripts/quality.py`).

## Quickstart

Python 3.14 with [`uv`](https://docs.astral.sh/uv/).

```bash
./scripts/setup-env.sh            # dependencies, git hooks, DuckDB sqlite extension, data-source report
git config merge.uv-lock.name "regenerate uv.lock from the merged pyproject.toml"
git config merge.uv-lock.driver "scripts/merge-uv-lock.sh %O %A %B"

uv run python scripts/check_conventions.py
uv run python scripts/check_docs.py
uv run python notes/check.py && uv run pytest && uv run ruff check .
```

The [`Dockerfile`](Dockerfile) and
[`scripts/claude-code-env-setup.sh`](scripts/claude-code-env-setup.sh) run the same bootstrap.
The comments in those two files explain why each step is there. Earth Engine workflows also
need `uv run earthengine authenticate`.

## Data

Production data is not in git. It lives on the workstation drive `/mnt/d` and, path for path,
in the Cloudflare R2 bucket `artemis-r2` (`/mnt/d/<path>` is `r2:artemis-r2/data/<path>`).
With rclone installed and the `RCLONE_CONFIG_R2_*` credentials in the gitignored `.env`,
[`pipeline/data_access.py`](pipeline/data_access.py) falls back to the bucket wherever the
drive is absent. On 2026-09-14 it resolved 29 of the 30 paths in
[`config/data_paths.yaml`](config/data_paths.yaml), listed all 5,773 objects (437 GB) in 2 s,
and pulled a 16 MB shapefile in 1.4 s. What we use from R2 is those declared inputs — 18
folders, 141 GB: TreeMap 2022, the FIA SQLite database, LANDFIRE EVT/VCC, the ownership
raster, the LETO FVS run, parcels, NHDPlus, roads, ecoregions, boundaries, and the TPO
workbook. The rest is provenance; [`data/index.md`](data/index.md) catalogs all of it.

## Run things

```bash
# Policy, printed from config
uv run python -m pipeline.spatial_ref                      # the CRS and its confusables
uv run python -m pipeline.s3_management.owner_classes       # owner classes -> TPO groups
uv run python -m pipeline.s3_management.regime_assignment   # default + regime library per owner
uv run python -m pipeline.s4_fvs.fallback_treelists         # fallback tree lists and their donors

# Management units, then sliver resolution (see --help on each)
uv run python -m pipeline.s3_management.sketch_management_units --pilot-five-county --dry-run
uv run python -m pipeline.s3_management.sliver_merge --help

# The first annealed plan, end to end (building FVSsn: weekly-artifact/2026-08-31/README.md)
uv run python weekly-artifact/2026-08-31/make_fvs_batch.py --workers 4 --allow-excluded-runs 1
uv run python weekly-artifact/2026-08-31/make_annealed_plan.py

# A whole run, stage by stage (python -m pipeline.run --help), on the fast engines
# `leto` and `schedule` run in Rust, built on first use if `cargo` is installed (rustup.rs);
# --backend python runs the slower Python, with the same results.
export FVSJL_PROJECT=<FVSjl checkout> JULIA=<julia>         # github.com/bahaelaila7/FVSjl; once: bin/fvsjl variants SN
uv run python -m pipeline.run library <run_dir> --workers 24    # --engine fvssn_fortran for the Forest Service's FVS
uv run python -m pipeline.run schedule <run_dir>

# FVS output painted onto TreeMap pixels
uv run python -m pipeline.s4_fvs.paint_fvs_to_raster

# NAIP and embeddings over an extent, then the map viewer
uv run python -m pipeline.s5_imagery.naip_acquire --help
uv run python -m pipeline.s5_imagery.embeddings --help
uv run python viewer/serve_viewer.py
```

## Repository map

```text
artemis.txt          architecture on one page
config/              every policy and path, as YAML; the authority modules read
docs/                decks (architecture, treemap-raster-correction, _template) and references
gee/                 Earth Engine export scripts
notebooks/           exploratory notebooks; see notebooks/README.md
notes/               executable policy and evidence checks: uv run python notes/check.py
pipeline/            s1 initial state · s3 management · s4 FVS · s5 imagery · ids · spatial_ref
r/                   the TreeMap/FIA R scripts and their guards
research/            spikes: restart fidelity, management units, FIA-vs-TreeMap by forest type
scripts/             checks, environment setup, git merge and hook helpers
viewer/              map-viewer side panel
weekly-artifact/     dated deliverables, each with the drivers that produced it
```

## Primary datasets

- Houtman et al. (2025), TreeMap 2022 CONUS, doi:10.2737/RDS-2025-0032
- Harris, Caputo & Butler (2025), forest ownership circa 2022, doi:10.2737/RDS-2025-0045
- USFS Forest Inventory and Analysis (FIA) DataMart
- USFS Forest Vegetation Simulator, Southern variant
- LCMS v2024.10 · PRISM 1991–2020 normals · POLARIS soils · USGS 3DEP terrain

Methodological references: [`docs/references/`](docs/references/).
