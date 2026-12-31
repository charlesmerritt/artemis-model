"""
FVSjl, the Julia port of FVS, as an engine for the trajectory library.

A few Julia processes each run many keyfiles on their threads (`fvsjl_worker.jl`), where FVSsn
is one process per run. The keyfiles and the ``FVS_Summary2`` rows read back are the same for both
engines; `trajectory_library.run_fvs` treats their results alike.

FVSjl is a checkout of https://github.com/bahaelaila7/FVSjl, named by ``FVSJL_PROJECT`` and
prepared once for the Southern variant (`fvsjl variants SN`, a few minutes). ``JULIA`` names the
Julia program if it is not ``julia`` on the path.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from enum import Enum
from pathlib import Path
from typing import IO

log = logging.getLogger("trajectory_library")

WORKER = Path(__file__).with_name("fvsjl_worker.jl")
COLUMNS = ("Year", "RmvCode", "Age", "BA", "MCuFt", "RMCuFt")      # the worker's row
INTEGERS = frozenset({"Year", "RmvCode", "Age"})
SILENCE_SECONDS = 900          # FVSsn's limit per run: past this with no word, a run has hung
# Threads of one process wait on each other (SQLite's locks, garbage collection). Of 24 threads
# 1 x 24 did 108 runs/s, 4 x 6 and 8 x 3 310 (experiments/2026-12-30_fvsjl-rebaseline).
THREADS_PER_PROCESS = 6
RUNS_PER_PROCESS = 200         # a process takes about 9 s to start
MAX_STRIKES = 2                # a run in progress at this many crashes is the likely cause


Result = tuple[str, str | None, list[dict]]      # run hash, error, its FVS_Summary2 rows


class FvsEngineKind(Enum):
    FVSSN_FORTRAN = "fvssn_fortran"    # the Forest Service's program, one process per run
    FVSJL = "fvsjl"                    # the Julia port, many runs in one process


class FvsCannotRun(RuntimeError):
    """FVS itself is missing or broken, as opposed to a few stands it cannot grow."""


@dataclasses.dataclass(frozen=True)
class FvsjlInstall:
    """Where FVSjl and Julia are."""
    project: Path | None
    julia: str = "julia"

    @classmethod
    def from_environment(cls) -> FvsjlInstall:
        project = os.environ.get("FVSJL_PROJECT")
        return cls(Path(project).expanduser() if project else None,
                   os.environ.get("JULIA", "julia"))

    def check(self) -> None:
        if self.project is None or not (self.project / "src/FVSjl.jl").is_file():
            problem = "no FVSjl checkout" + (f" at {self.project}" if self.project else "")
        elif shutil.which(self.julia) is None:
            problem = f"no Julia program {self.julia!r}"
        else:
            return
        raise FvsCannotRun(f"{problem}\n  point to them with FVSJL_PROJECT and JULIA")

    def version(self) -> str:
        """``fvsjl <version> <commit>``: part of every run's hash, so another build reruns."""
        self.check()
        toml = (self.project / "Project.toml").read_text()
        number = re.search(r'^version = "(.+)"$', toml, re.MULTILINE).group(1)
        commit = subprocess.run(
            ["git", "-C", str(self.project), "describe", "--always", "--dirty", "--abbrev=12",
             "--exclude=*"], capture_output=True, text=True).stdout.strip()
        return " ".join(filter(None, ("fvsjl", number, commit)))


def parse_rows(text: str) -> list[dict]:
    """
    >>> parse_rows("2022,0,30,91.5,1200.25,0.0;2027,0,35,99.0,1500.0,0.0")[1]
    {'Year': 2027, 'RmvCode': 0, 'Age': 35, 'BA': 99.0, 'MCuFt': 1500.0, 'RMCuFt': 0.0}
    """
    return [{c: int(v) if c in INTEGERS else float(v)
             for c, v in zip(COLUMNS, row.split(","), strict=True)} for row in text.split(";")]


def _scratch() -> Path:
    """Memory-backed where there is one: each run writes a small database and deletes it."""
    shm = Path("/dev/shm")
    return Path(tempfile.mkdtemp(prefix="fvsjl_", dir=shm if os.access(shm, os.W_OK) else None))


def _lines(proc: subprocess.Popen, silence: float, stop: threading.Event) -> Iterator[str]:
    """The worker's lines until it ends, falls silent for ``silence`` seconds, or ``stop`` is set."""
    lines: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    heard = time.monotonic()
    while not stop.is_set():
        try:
            line = lines.get(timeout=min(0.5, silence))
        except queue.Empty:
            if time.monotonic() - heard >= silence:
                log.warning("FVSjl gave no sign of life for %.0f s; stopping it", silence)
                return
            continue
        if line is None:
            return
        heard = time.monotonic()
        yield line


def _run_shard(left: dict[str, Path], data_db: Path, install: FvsjlInstall, threads: int,
               err: IO, silence: float, stop: threading.Event) -> Iterator[Result]:
    """One process's share of the jobs, started again for as long as a crash leaves some."""
    strikes: dict[str, int] = {}
    scratch = _scratch()
    try:
        while left:
            todo = scratch / "jobs.tsv"
            todo.write_text("".join(f"{h}\t{Path(k).resolve()}\n" for h, k in left.items()))
            running: set[str] = set()
            finished = 0
            with subprocess.Popen(
                    [install.julia, "--startup-file=no", f"--threads={threads}",
                     f"--project={install.project}", str(WORKER), str(todo),
                     str(Path(data_db).resolve()), str(scratch)],
                    stdout=subprocess.PIPE, stderr=err, text=True,
                    env={**os.environ, "FVSJL_DB_NOSYNC": "1"}) as proc:
                try:
                    for line in _lines(proc, silence, stop):
                        kind, h, *rest = line.rstrip("\n").split("\t")
                        if kind == "S":
                            running.add(h)
                            continue
                        running.discard(h)
                        del left[h]
                        finished += 1
                        yield (h, None, parse_rows(rest[0])) if kind == "R" else (h, rest[0], [])
                finally:
                    if left:
                        proc.kill()            # stopped early, silent, or already dead
            if not left or stop.is_set():
                return
            if not running and not finished:
                raise FvsCannotRun(f"FVSjl stopped before its first run (exit {proc.returncode}); "
                                   f"see {err.name}")
            log.warning("FVSjl died (exit %s) with %d runs left; starting it again",
                        proc.returncode, len(left))
            for h in running:
                strikes[h] = strikes.get(h, 0) + 1
                if strikes[h] >= MAX_STRIKES:
                    del left[h]
                    yield h, f"FVSjl crashed {MAX_STRIKES} times while running it", []
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def processes_for(workers: int, jobs: int) -> int:
    """How many processes share ``workers`` threads: none for fewer runs than repay its start.

    >>> [processes_for(w, 10_000) for w in (1, 6, 10, 24, 32)], processes_for(24, 300)
    ([1, 1, 2, 4, 5], 2)
    """
    return max(1, min(round(workers / THREADS_PER_PROCESS), -(-jobs // RUNS_PER_PROCESS)))


def run_jobs(jobs: list[tuple[str, Path]], data_db: Path, install: FvsjlInstall, workers: int,
             log_path: Path, silence: float = SILENCE_SECONDS) -> Iterator[Result]:
    """``(run_hash, error, rows)`` for each ``(run_hash, keyfile)``, as they finish.

    A crash takes its whole process down, so what that process had not finished runs again in a
    new one. A run in progress at `MAX_STRIKES` crashes is given up as their cause.
    """
    install.check()
    n = processes_for(workers, len(jobs))
    results: queue.Queue[Result | BaseException | None] = queue.Queue()
    stop = threading.Event()

    def drive(k: int, err: IO) -> None:
        threads = workers // n + (k < workers % n)
        try:
            for result in _run_shard(dict(jobs[k::n]), data_db, install, threads, err, silence, stop):
                results.put(result)
        except BaseException as e:  # noqa: BLE001 - raised again in the caller's thread
            results.put(e)
        results.put(None)

    with open(log_path, "a") as err:
        shards = [threading.Thread(target=drive, args=(k, err)) for k in range(n)]
        for t in shards:
            t.start()
        try:
            alive = n
            while alive:
                result = results.get()
                if result is None:
                    alive -= 1
                elif isinstance(result, BaseException):
                    raise result
                else:
                    yield result
        finally:
            stop.set()
            for t in shards:
                t.join()
