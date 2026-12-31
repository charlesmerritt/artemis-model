# Rust port trial: what would a rewrite buy?

**Port the scheduler, not the project.** Three hot loops were ported (`kernels/` at the repository root, no crate
dependencies, called through ctypes) and run on the real FL5 inputs. The search gains 10-21x.
FVS then dominates, and FVSjl shortens that (`../2026-12-30_fvsjl-rebaseline`).

Both are now what the pipeline runs: `leto` and `schedule` take `--backend auto|python|rust`, and
`auto` builds and uses the kernels wherever `cargo` is installed. `pipeline/native.py` never runs
a library built from other source.

| Step | Python | Rust | Gain | Output |
| --- | --- | --- | --- | --- |
| Search, 11 restarts to convergence | 57 min (archived log) | 5.5 min exact, 2.7 min fast | 10x, 21x | exact: identical in every check |
| Greedy seed | 4 min 15 s (archived log) | 2.5 s, 1.7 s of it policy lookups left in Python | 100x | identical |
| LETO `segment`, five counties | 6.9-19.2 s | 0.8-2.3 s | 7.5-8.7x | identical: no cell differs in any of the five |

Landscape: the golden FL5 run, 102,109 stands and 3,201,852 options. Machine: i9-14900HX, 11 workers.

- **Baseline.** The 57 min is from the 2026-10-19 `schedule.log`; its machine and restart count are not
  in the log. Python's rate here, measured over one temperature level at 11 workers, projects to
  about 97 min, so 10x is the cautious figure.
- **Exact and fast.** Exact repeats CPython's random draws and `x ** 2` rounding. Checked against
  Python over 2M proposals from a hot start and 2M from a later one: same plan, objective and accept
  count. A whole Python search was not re-run; exact's best objective is 0.1033, the log's 0.103.
  Fast rounds differently, so it finds different plans: best 0.1004, median 0.1052 (exact 0.1092).
- **`segment` inputs** come from `qa_cells.tif`, which stores missing attributes as 0. Python and Rust
  read the same arrays, but the labels are not those of the recorded run.

## The whole pipeline

FL5. "Before" is as recorded in `2026-11-09_fl5-acceptance`; `library` and `schedule` were then run
whole here, `leto` was not:

| Stage | Before | Now | With |
| --- | --- | --- | --- |
| `leto` (one worker) | 7 min | about 5 min (estimate) | `segment` in Rust; it was 35% of the stage |
| `library` | 42 min | 4 min | `--engine fvsjl --workers 24` |
| `schedule` | 49 min + greedy seed | 6 min | `--backend rust`, exact |
| Total | about 1 h 40 min | about 15 min | |

The rest of `leto` is mostly maps, riparian overlays and donor weights. Those were not ported or profiled.

## Found on the way

- **The greedy seed is slow for a fixable reason**: `allocate_cycle` walks a DataFrame with
  `iterrows`, 100 passes over. Plain arrays should fix most of it without Rust (not tried).
- **LETO's stands depend on an unstable sort.** `merge_small_segments` orders ties with `np.argsort`'s
  default, which NumPy leaves unspecified and may vary by CPU. A stable sort changes 0.6-2.3% of
  stands, holding 3-8% of forest cells. The kernel therefore asks NumPy for its order, so Rust and
  Python agree on one machine. `kind="stable"` would make machines agree too, but moves every
  published LETO result slightly.

## Run it

    export PYTHONPATH=$PWD:$PWD/experiments/2026-12-30_rust-port
    python experiments/2026-12-30_rust-port/bench_leto.py 12125
    python experiments/2026-12-30_rust-port/check_anneal.py /tmp/land.pkl hot 2

The first use of the pickle builds the landscape, about 5 min. `inputs.py` lists the files it reads
from `data/r2_cache/`. Results are in `outputs/`.
