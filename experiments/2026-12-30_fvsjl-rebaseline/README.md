# Rebaseline on FVSjl

**FVSjl is now the default engine** (`fvs.engine` in `config/projection.yaml`). It grows the
five-county library in under 4 minutes, and its growth is FVSsn's to the bit in all but 7 of 39,458
runs. Its merchantable volume differs slightly because it follows a newer Forest Service release.
A library grown with FVSsn is grown again on its next `library` run; `--engine fvssn_fortran`
(or `--fvs-bin`) keeps the old one.

## Speed (i9-14900HX, 24 workers, same 1,200 production keyfiles)

| Engine | Runs/s |
| --- | --- |
| FVSsn, one process per run | 67 |
| FVSjl, 1 process x 24 threads | 104 |
| FVSjl, 4 processes x 6 threads (what `--workers 24` starts) | 303 |

The real command, `pipeline.run library --engine fvsjl --workers 24`, took 3 min 42 s for the FL5
library: 57,802 runs, 3,201,858 options, none failed. The archived FVSsn log ran at 38 runs/s on 10 workers.

## Agreement with the archived FVSsn run (39,461 keyfiles, 473,496 rows)

| | FVSjl as released | FVSjl with the old 0.5 ft trim |
| --- | --- | --- |
| Runs identical in age, BA, volume and removals | 15,011 | 39,451 |
| Runs whose BA differs | 7 | 7 |
| Total standing volume | +0.030% | +0.0001% |
| Total removed volume | +0.015% | 0 |
| Rows within 1% on volume | 97.5% | 99.999% |

- **The volume change is one constant.** The National Volume Estimator Library of 2026-12-10 cut the
  Region 8 log trim from 0.5 to 0.3 ft (`mrules.f`). FVSjl 0.4.1 has it; our FVSsn is from June. Slightly
  shorter stems now count as merchantable, so a young dense stand can jump (35 to 1,689 cuft/ac in
  one cycle of one run) and agree again a cycle later. A newer FVSsn should change the same way.
- **7 runs grow differently, cause unknown.** All are stands replanted after a clearcut, 20 years or more
  on; BA differs by up to 17 sq ft/ac. FVSsn repeats its own answer every time, so this is a port
  difference or an upstream change, not noise. A December FVSsn build would tell which.
- **3 runs that FVSsn cannot finish** (stop code -8, every time) finish in FVSjl. Nothing checks them.

## Effect on the schedule

The same 11-restart search on each library: best objective 0.1029 on FVSjl, 0.1033 on FVSsn. Seeds
alone spread from 0.103 to 0.117, so the engines cannot be told apart here.

## A crash, fixed

SQLite.jl 1.8.1 can free a statement twice when the garbage collector and a closing database meet
on different threads, which kills the process. The pipeline recovered both times it happened in
the library run, at no cost to the results. `pipeline/s4_fvs/sqlite_close_race.jl` now prevents
it: `stress_sqlite_close.jl` dies within seconds without the patch and runs clean with it. The fix belongs in
SQLite.jl; it has not been reported there.

## Run it

    git clone https://github.com/bahaelaila7/FVSjl && FVSjl/bin/fvsjl variants SN    # once, ~5 min
    export FVSJL_PROJECT=<that checkout> JULIA=<julia 1.13> PYTHONPATH=$PWD
    cd experiments/2026-12-30_fvsjl-rebaseline
    python bench_throughput.py fvssn:24 fvsjl:4x6 --runs 1200
    python rebaseline.py run /tmp/rb --threads 24 && python rebaseline.py compare /tmp/rb
    python compare_library.py <FVSsn run dir> <FVSjl run dir>

The inputs are `legacy/archive/fl5-leto-stands/` on R2, fetched into `data/r2_cache/`. For the old trim,
set `_R8_MRULES_TRIM` to `0.5f0` in `src/engine/r8clark_vol.jl`. Results are in `outputs/`.
