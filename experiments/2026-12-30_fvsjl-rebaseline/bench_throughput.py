"""Runs per second on one spread of production keyfiles: FVSsn, and FVSjl by processes x threads.

    python bench_throughput.py fvsjl:8x3 fvsjl:1x24 fvssn:24 [--runs 1500]

One JSON line per arm. `startup_s` is until the first run finished; the rate counts only what
came after it, and `total_s` counts everything.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from rebaseline import archive

from pipeline.s4_fvs import fvsjl
from pipeline.s4_fvs import trajectory_library as tl


def fvsjl_arm(jobs: list[tuple[str, Path]], procs: int, threads: int) -> list[float]:
    install = fvsjl.FvsjlInstall.from_environment()
    done: list[float] = []

    def drive(k: int) -> None:
        d = Path(tempfile.mkdtemp(prefix="fvsbench_", dir="/dev/shm"))
        (d / "jobs.tsv").write_text("".join(f"{h}\t{p}\n" for h, p in jobs[k::procs]))
        proc = subprocess.Popen(
            [install.julia, "--startup-file=no", f"--threads={threads}",
             f"--project={install.project}", str(fvsjl.WORKER), str(d / "jobs.tsv"),
             str(archive() / "FVS_Data.db"), str(d)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            env={**os.environ, "FVSJL_DB_NOSYNC": "1"})
        done.extend(time.perf_counter() for line in proc.stdout if line.startswith("R\t"))
        proc.wait()
        shutil.rmtree(d)

    pool = [threading.Thread(target=drive, args=(k,)) for k in range(procs)]
    for t in pool:
        t.start()
    for t in pool:
        t.join()
    return done


def fvssn_arm(jobs: list[tuple[str, Path]], workers: int) -> list[float]:
    fvs = archive().parent / "fvs/bin/FVSsn"
    tasks = [(h, str(p), str(archive() / "FVS_Data.db"), str(fvs)) for h, p in jobs]
    with ProcessPoolExecutor(workers) as pool:
        return [time.perf_counter() for _, err, _ in pool.map(tl.run_one, tasks) if err is None]


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("arms", nargs="+")
    ap.add_argument("--runs", type=int, default=1500)
    a = ap.parse_args()
    keys = sorted((archive() / "keyfiles").glob("*.key"))
    keys = keys[::len(keys) // a.runs][:a.runs]
    jobs = [(k.stem, k) for k in keys]
    for arm in a.arms:
        engine, _, size = arm.partition(":")
        start = time.perf_counter()
        done = sorted(fvsjl_arm(jobs, *map(int, size.split("x"))) if engine == "fvsjl"
                      else fvssn_arm(jobs, int(size)))
        end = time.perf_counter()
        print(json.dumps({"arm": arm, "runs": len(jobs), "ok": len(done),
                          "startup_s": round(done[0] - start, 1), "total_s": round(end - start, 1),
                          "runs_per_s": round((len(done) - 1) / (done[-1] - done[0]), 1)}))
        sys.stdout.flush()
