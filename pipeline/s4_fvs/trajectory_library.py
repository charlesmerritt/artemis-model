"""
The trajectory library: every stand's eligible options, rendered to FVS keyfiles and run.

A stand's options are its owner class's regime library (`config/management_regimes.yaml`),
filtered by forest type, each at every timing offset (Diaz et al.'s delayed starts). Riparian
stands get only ``no_management``. Each option renders to one single-stand keyfile; options
whose keyfile text is identical share one FVS run (``run_hash``), so stands on the same donor
plot share runs. :func:`run_fvs` runs whatever is not yet cached, fail-closed, and appends
each run's per-cycle state and removed volume to ``fvs_cycles.csv.gz``. That table and the
library frame are what `pipeline.s3_management.annealer.Landscape` reads.

Promoted from `experiments/2026-10-08_permissive-menus` (`menus.py`, `01_fvs_library.py`,
`fvs_runner.py`; tag `archive/fl5-leto-stands`) and two helpers of `weekly-artifact/2026-09-14/make_timing_library.py`
(`stand_sdi_tables`, `merge_harvest_year_rows`). :data:`OPEN_LIBRARY` is that sweep's
`repeat_offsets_25` variant, the one the FL5 deck (`deck/` beside it, same tag) and the 2026-10-19
LETO-stand schedule ran. The sweep's pre-2026-10-08 baseline library stays with the experiment.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import hashlib
import logging
import os
import shutil
import sqlite3
import subprocess
import tempfile
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor, as_completed
from enum import Enum
from pathlib import Path

import pandas as pd

from pipeline.ids import as_id_series
from pipeline.s3_management.regime_assignment import (
    GROW_ONLY_UNIT_CLASSES,
    assign_prescription,
    eligible_prescriptions,
    load_regimes_config,
)
from pipeline.s4_fvs import fvsjl
from pipeline.s4_fvs.fvsjl import FvsCannotRun, FvsEngineKind, FvsjlInstall
from pipeline.s4_fvs.regime_templates import (
    _KEYFILE,
    DEFAULT_INV_YEAR,
    Regeneration,
    ThinDBH,
    build_regeneration,
    build_thins,
    render_estab_block,
    render_schedule_block,
)
from pipeline.s4_fvs.sn_species import FIA_TO_SN, SN_JSP

log = logging.getLogger("trajectory_library")

REPO = Path(__file__).resolve().parents[2]

INV_YEAR = DEFAULT_INV_YEAR            # 2022
CYCLE_YEARS = 5
LAST_ENTRY_YEAR = INV_YEAR + 50        # 2072: the last scored cycle
NUM_CYCLE = 11                         # one carrier cycle so a 2072 entry executes
OFFSET_SEP = "@+"                      # `{prescription}@+{offset}`
FVS_OK_RETURNCODES = frozenset({0, 10})
REMOVAL_COLS = ("RTpa", "RTCuFt", "RMCuFt", "RBdFt")
CYCLE_COLUMNS = ["run_hash", "PLT_CN", "cycle", "calendar_year", "Age", "BA", "MCuFt",
                 "removed_merch_cuft_per_ac"]
CYCLE_ORDER = ["PLT_CN", "run_hash", "calendar_year"]   # the order one pass wrote rows in
CHECKPOINT_RUNS = 2000
REDUCE_RUNS = 200                      # FVSjl runs reduced to cycle rows in one pass
TRIAL_RUNS = 5                         # this many failures and no success: is it FVS itself?

OFFSETS_0_15 = (0, 5, 10, 15)          # 2026-09-14's grid
OFFSETS_0_25 = (0, 5, 10, 15, 20, 25)  # AGENTS.md's 5-25 year offsets


class RotationMode(Enum):
    SINGLE = "single"      # one rotation per keyfile
    REPEAT = "repeat"      # honour `repeats: true` inside the horizon


class ForestTypeRule(Enum):
    FILTER = "filter"      # a prescription's `forest_types` restricts who may take it
    IGNORE = "ignore"      # any stand may take any prescription (e.g. pine on hardwood)


@dataclasses.dataclass(frozen=True)
class LibraryPolicy:
    rotations: RotationMode
    forest_types: ForestTypeRule
    offsets: tuple[int, ...]
    exclude: tuple[str, ...] = ()


OPEN_LIBRARY = LibraryPolicy(RotationMode.REPEAT, ForestTypeRule.FILTER, OFFSETS_0_25)


@dataclasses.dataclass(frozen=True)
class FvsTables:
    """The input-database tables a keyfile reads its stand and trees from."""
    stand: str
    tree: str


SN_ALPHA = frozenset(SN_JSP)
PLOT_TABLES = FvsTables("FVS_StandInit_Plot", "FVS_TreeInit_Plot")   # FIA per-plot inputs
LETO_TABLES = FvsTables("FVS_StandInit", "FVS_TreeInit")             # `leto_database`


def regimes_for(policy: LibraryPolicy, config: dict, owner_class: str, branch: str) -> list[str]:
    """The prescriptions a managed stand of this owner and forest branch may take."""
    branch_arg = branch if policy.forest_types is ForestTypeRule.FILTER else None
    regimes = eligible_prescriptions(owner_class, branch_arg, config=config)
    return [p for p in regimes if p not in policy.exclude]


# --------------------------------------------------------------------------------------
# Operations
# --------------------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class Entry:
    """One harvest operation and the regeneration it causes (empty unless stand-replacing)."""
    thin: ThinDBH
    regen: tuple[Regeneration, ...] = ()


def resolve_first_rotation(config: dict, prescription: str, stand_age: float) -> tuple[str, dict]:
    """`(template, params)` through the repository's resolver, for any owner and branch.

    `assign_prescription` resolves an owner's *default*. Writing the prescription into every
    default slot of a config copy resolves it through that same path — minimum harvest age,
    horizon clipping and template downgrade included — whoever the stand's owner is.
    """
    cfg = copy.deepcopy(config)
    for spec in cfg["owner_classes"].values():
        spec["default"] = {b: prescription for b in spec["default"]}
    p = assign_prescription({"OWN_CODE": 3, "FORTYPCD": 161, "stand_age": stand_age,
                             "SMZ_Pct": 0.0}, config=cfg)
    return p.template, p.params


def _snap(years: float) -> int:
    return int(-(-years // CYCLE_YEARS) * CYCLE_YEARS)


def _regen_for(template: str, year: int, stand_sdi: dict | None) -> tuple[Regeneration, ...]:
    params: dict = {"clearcut_year" if template == "plantation_rotation" else "year": year}
    if stand_sdi:
        params["stand_sdi"] = stand_sdi
    return tuple(build_regeneration(template, params))


def build_entries(config: dict, prescription: str, stand_age: float, rotations: RotationMode,
                  stand_sdi: dict | None) -> list[Entry]:
    """Every operation of one prescription on one stand, unshifted, inside the horizon."""
    template, params = resolve_first_rotation(config, prescription, stand_age)
    if template == "no_management":
        return []
    regen_params = {**params, "stand_sdi": stand_sdi} if stand_sdi else params
    regen = tuple(build_regeneration(template, regen_params))
    thins = build_thins(template, params)
    last_cut = max((t.year for t in thins if t.proportion >= 1.0), default=None)
    entries = [Entry(t, regen if t.year == last_cut else ()) for t in thins]

    spec = config["prescriptions"][prescription]
    if rotations is RotationMode.REPEAT and spec.get("repeats") and last_cut is not None:
        entries += _later_rotations(spec, last_cut, stand_sdi)
    return entries


def _later_rotations(spec: dict, cut: int, stand_sdi: dict | None) -> list[Entry]:
    """The next rotations after a clearcut in `cut`, until the horizon ends.

    A replanted stand is age 0 at the cut. Its thin falls at `first_thin_age` and its
    clearcut at `rotation_years`, both snapped up to a cycle; both are at least 15 years
    after the cut, so the minimum harvest age holds. A thin whose clearcut would fall past
    the horizon is kept: it happens inside the horizon whether or not the rotation finishes.
    """
    schedule, template = spec["schedule"], spec["template"]
    rotation = _snap(schedule["rotation_years"])
    out: list[Entry] = []
    while True:
        if "first_thin_age" in schedule:
            year = cut + _snap(schedule["first_thin_age"])
            if year > LAST_ENTRY_YEAR:
                break
            thin = build_thins("plantation_rotation", {"thin_year": year, "clearcut_year": year,
                                                       **spec.get("params", {})})[0]
            out.append(Entry(thin))
        cut += rotation
        if cut > LAST_ENTRY_YEAR:
            break
        out.append(Entry(ThinDBH(cut, 1.0), _regen_for(template, cut, stand_sdi)))
    return out


def shift_entries(entries: list[Entry], offset: int) -> list[Entry]:
    """Start the whole sequence `offset` years later; drop what leaves the horizon.

    A regeneration record moves with the harvest that caused it, and goes when it goes.
    """
    out = []
    for e in entries:
        year = e.thin.year + offset
        if year > LAST_ENTRY_YEAR:
            continue
        regen = tuple(dataclasses.replace(r, year=r.year + offset) for r in e.regen)
        out.append(Entry(dataclasses.replace(e.thin, year=year), regen))
    return out


def variant_label(prescription: str, offset: int) -> str:
    return prescription if prescription == "no_management" else f"{prescription}{OFFSET_SEP}{offset}"


def split_label(label: str) -> tuple[str, int]:
    """`"public_thin_restore@+10"` -> `("public_thin_restore", 10)`. Unoffset labels give 0."""
    if OFFSET_SEP not in label:
        return label, 0
    base, off = label.rsplit(OFFSET_SEP, 1)
    return base, int(off)


def render(stand_cn: str, template: str, entries: list[Entry], *,
           tables: FvsTables = PLOT_TABLES) -> str:
    """A single-stand keyfile: the operations, then one `Estab` packet per clearcut.

    With one packet this is byte-identical to `regime_templates.render_keyfile`.
    """
    blocks = [e.thin.render() for e in entries]
    blocks += [render_estab_block(list(e.regen)) for e in entries if e.regen]
    return _KEYFILE.format(
        stand_id=f"S{stand_cn}", stand_cn=stand_cn, regime=template, mgmt_id="A001",
        schedule_block=render_schedule_block(INV_YEAR, CYCLE_YEARS, NUM_CYCLE),
        activity_block="\n".join(blocks), out_db="FVS_Out.db", in_db="FVS_Data.db",
        stand_table=tables.stand, tree_table=tables.tree, sp_label="ARTEMIS",
    )


# --------------------------------------------------------------------------------------
# The library
# --------------------------------------------------------------------------------------

def stand_sdi_tables(trees: pd.DataFrame) -> dict[str, dict[str, float]]:
    """Per-stand species SDI shares (SN alpha codes) for natural regeneration.

    Natural regeneration is apportioned across the stand's own species by SDI share (Diaz et
    al. 2015), rather than one loblolly record that would regenerate every bottomland hardwood
    clearcut as pine plantation. Keyed by the exact ``STAND_CN`` (`as_id_series`). ``SPECIES``
    is an FIA code (the plot layout) or an SN alpha code (the LETO layout's crosswalk).
    """
    t = trees.copy()
    t["STAND_CN"] = as_id_series(t["STAND_CN"], column="STAND_CN")
    species = t["SPECIES"].astype(str).str.strip()
    alpha = species.isin(SN_ALPHA)
    t["SN_SP"] = species.where(alpha, species.str.split(".").str[0].str.zfill(3).map(FIA_TO_SN))
    t = t.dropna(subset=["SN_SP"])
    history = t["HISTORY"].fillna(1) if "HISTORY" in t else 1    # LETO's TreeInit has none: live
    live = t[(history <= 5) & (t["TREE_COUNT"] > 0)]
    live = live.assign(
        SDI=live["TREE_COUNT"] * (live["DIAMETER"].fillna(1.0).clip(lower=0.5) / 10.0) ** 1.6
    )
    out: dict[str, dict[str, float]] = {}
    for stand_cn, grp in live.groupby("STAND_CN"):
        by_sp = grp.groupby("SN_SP")["SDI"].sum()
        table = {sp: float(v) for sp, v in by_sp.items() if v > 0}
        if table:
            out[stand_cn] = table
    return out


def inventory_fingerprints(con: sqlite3.Connection, tables: FvsTables) -> dict[str, str]:
    """Per FVS stand (``STAND_CN``), a digest of its StandInit and TreeInit rows, in any order.

    A run's identity is its keyfile *and* the inventory the keyfile reads: rebuilding
    ``FVS_Data.db`` under the same stand IDs (a ``leto`` rerun) must not reuse the old runs.
    """
    digests: dict[str, hashlib._Hash] = {}
    for table in (tables.stand, tables.tree):
        frame = pd.read_sql(f"SELECT * FROM {table}", con)
        frame["STAND_CN"] = as_id_series(frame["STAND_CN"])
        frame = frame[sorted(frame.columns)].astype("string")
        frame["_row"] = pd.util.hash_pandas_object(frame, index=False).to_numpy()
        for cn, rows in frame.sort_values("_row").groupby("STAND_CN", sort=False)["_row"]:
            digest = digests.setdefault(cn, hashlib.sha256())
            digest.update(table.encode() + rows.to_numpy().tobytes())
    return {cn: d.hexdigest()[:20] for cn, d in digests.items()}


def enumerate_library(policy: LibraryPolicy, stands: pd.DataFrame, sdi: dict,
                      keyfiles: dict[str, str], *, config: dict | None = None,
                      tables: FvsTables = PLOT_TABLES, entry_cache: dict | None = None,
                      inventory: dict[str, str] | None = None,
                      engine_tag: str = "") -> pd.DataFrame:
    """One row per (stand, option): the label the scheduler sees and the run it reads.

    ``stands`` carries ``unit_id``, ``PLT_CN`` (the FVS stand the keyfile reads),
    ``stand_age``, ``unit_class``, ``owner_class`` and ``forest_branch``. Rendered keyfiles are
    added to ``keyfiles`` by hash. ``inventory`` (:func:`inventory_fingerprints`) joins each
    plot's inventory digest to its runs' hash, so a changed inventory is a new run, and
    ``engine_tag`` (`RunPaths.engine_tag`) does the same for the program that grows it.
    """
    config = load_regimes_config() if config is None else config
    entry_cache = {} if entry_cache is None else entry_cache
    plots = stands.drop_duplicates("PLT_CN").set_index("PLT_CN")

    # Per plot, the union of what its stands may take; per (plot, prescription), its runs.
    runs: dict[tuple[str, str], list[tuple[str, str]]] = {}

    def runs_for(plt: str, prescription: str) -> list[tuple[str, str]]:
        key = (plt, prescription)
        if key in runs:
            return runs[key]
        age = float(plots.at[plt, "stand_age"])
        ekey = (policy.rotations, prescription, plt)
        if ekey not in entry_cache:
            template, _ = resolve_first_rotation(config, prescription, age)
            entry_cache[ekey] = (template, build_entries(
                config, prescription, age, policy.rotations, sdi.get(plt)))
        template, entries = entry_cache[ekey]
        out = []
        offsets = (0,) if prescription == "no_management" else policy.offsets
        for off in offsets:
            shifted = shift_entries(entries, off)
            if not shifted and prescription != "no_management":
                continue          # collapsed to no entry: `no_management` already covers it
            text = render(plt, template, shifted, tables=tables)
            ident = text if inventory is None else f"{inventory.get(plt, '')}\n{text}"
            ident = f"{engine_tag}\n{ident}" if engine_tag else ident
            h = hashlib.sha256(ident.encode()).hexdigest()[:20]
            keyfiles.setdefault(h, text)
            out.append((variant_label(prescription, off), h))
        runs[key] = out
        return out

    # Columns, not a dict per row: a statewide library is tens of millions of rows, and a
    # dict each would cost several times the frame they become.
    cols: dict[str, list[str]] = {c: [] for c in ("unit_id", "PLT_CN", "prescription",
                                                  "base_prescription", "run_hash")}
    for s in stands.itertuples(index=False):
        regimes = (["no_management"] if s.unit_class in GROW_ONLY_UNIT_CLASSES
                   else regimes_for(policy, config, s.owner_class, s.forest_branch))
        for prescription in regimes:
            for label, h in runs_for(s.PLT_CN, prescription):
                cols["unit_id"].append(s.unit_id)
                cols["PLT_CN"].append(s.PLT_CN)
                cols["prescription"].append(label)
                cols["base_prescription"].append(prescription)
                cols["run_hash"].append(h)
    lib = pd.DataFrame(cols)
    if lib.duplicated(["unit_id", "prescription"]).any():
        raise AssertionError("a stand carries the same option twice")
    log.info("%d options over %d stands (%.1f per stand), %d distinct runs", len(lib),
             lib["unit_id"].nunique(), len(lib) / lib["unit_id"].nunique(),
             lib["run_hash"].nunique())
    return lib


# --------------------------------------------------------------------------------------
# Running FVS
# --------------------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class RunPaths:
    """Where one library's runs read from and write to."""
    work: Path
    data_db: Path
    fvs_bin: Path = Path(os.environ.get("FVSSN_BIN", REPO / "fvs/bin/FVSsn"))
    engine: FvsEngineKind = FvsEngineKind.FVSSN_FORTRAN
    fvsjl: FvsjlInstall = dataclasses.field(default_factory=FvsjlInstall.from_environment)

    @property
    def keyfiles(self) -> Path:
        return self.work / "keyfiles"

    @property
    def cycles(self) -> Path:
        return self.work / "fvs_cycles.csv.gz"

    @property
    def failures(self) -> Path:
        return self.work / "fvs_failures.csv"

    @property
    def fvsjl_log(self) -> Path:
        return self.work / "fvsjl.log"

    def check_engine(self) -> None:
        """Stop before any work when the engine cannot be started."""
        if self.engine is FvsEngineKind.FVSJL:
            self.fvsjl.check()
        else:
            check_fvs_bin(self.fvs_bin)

    def engine_tag(self) -> str:
        """What a run's hash carries of its engine: nothing for FVSsn, whose hashes predate it."""
        return self.fvsjl.version() if self.engine is FvsEngineKind.FVSJL else ""

    @property
    def parts(self) -> Path:
        """Checkpoints of a `run_fvs` call not yet folded into `cycles`."""
        return self.work / "fvs_cycles.parts"


def check_fvs_bin(fvs_bin: Path) -> None:
    """Stop before any work when ``fvs_bin`` is not a program that can be started."""
    if not fvs_bin.is_file():
        problem = "no FVS program at"
    elif not os.access(fvs_bin, os.X_OK):
        problem = "the FVS program is not executable:"
    else:
        return
    raise FvsCannotRun(f"{problem} {fvs_bin}\n"
                       "  build it, or point to it with --fvs-bin or FVSSN_BIN")


def run_one(args: tuple[str, str, str, str]) -> tuple[str, str | None, list[dict]]:
    """One FVS run in an isolated directory, fail-closed.

    A run killed by a signal or ending on an unexpected stop code is a failure however many
    summary rows it wrote.
    """
    run_hash, keyfile, data_db, fvs_bin = args
    tmp = Path(tempfile.mkdtemp(prefix="fvs_"))
    try:
        shutil.copy(keyfile, tmp / "run.key")
        os.symlink(data_db, tmp / "FVS_Data.db")
        proc = subprocess.run([fvs_bin, "--keywordfile=run.key"], cwd=tmp,
                              capture_output=True, text=True, timeout=900)
        if proc.returncode not in FVS_OK_RETURNCODES:
            return run_hash, f"FVS stop code {proc.returncode}", []
        out_db = tmp / "FVS_Out.db"
        if not out_db.exists():
            return run_hash, f"no FVS_Out.db (rc={proc.returncode})", []
        con = sqlite3.connect(out_db)
        try:
            rows = pd.read_sql("SELECT * FROM FVS_Summary2", con).to_dict("records")
        finally:
            con.close()
        if not rows:
            return run_hash, "empty FVS_Summary2", []
        return run_hash, None, rows
    except Exception as exc:  # noqa: BLE001 - reported per run, never silently dropped
        return run_hash, f"{type(exc).__name__}: {exc}", []
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def merge_harvest_year_rows(df: pd.DataFrame) -> pd.DataFrame:
    """Collapse each `(run, year)` to one row: removals from the cut, state from after it.

    A non-harvest year has a single `RmvCode = 0` row and passes through unchanged. A
    harvest year has `RmvCode = 1` (removals + pre-cut state) and `RmvCode = 2` (post-cut
    state, removals zeroed); the merged row takes the removal columns from the first and the
    state from the second, which is the only combination that describes the cycle.
    """
    key = ["PLT_CN", "prescription", "Year"]
    df = df.sort_values([*key, "RmvCode"], kind="stable")
    post = df.drop_duplicates(key, keep="last")
    removals = (df.sort_values([*key, "RMCuFt"], ascending=[True, True, True, False],
                               kind="stable")
                  .drop_duplicates(key, keep="first"))
    merged = post.set_index(key).copy()
    rem = removals.set_index(key)
    for col in REMOVAL_COLS:
        if col in merged.columns and col in rem.columns:
            merged[col] = rem[col]
    return merged.reset_index()


def cycles_of_runs(runs: list[tuple[str, str, list[dict]]]) -> dict[str, pd.DataFrame | None]:
    """Each ``(run_hash, PLT_CN, FVS_Summary2 rows)`` as its cycle rows, `None` if one is missing.

    Many runs share one pass over a frame: a frame per run costs more than FVSjl's growing it.
    """
    df = pd.DataFrame([{**row, "run_hash": h, "PLT_CN": plt} for h, plt, rows in runs
                       for row in rows])
    df["prescription"] = df["run_hash"]    # merge_harvest_year_rows keys on this column
    df = merge_harvest_year_rows(df)
    df = df[df["Year"] >= INV_YEAR].copy()
    df["cycle"] = ((df["Year"] - INV_YEAR) // CYCLE_YEARS).astype(int)
    df = df.rename(columns={"Year": "calendar_year", "RMCuFt": "removed_merch_cuft_per_ac"})[
        CYCLE_COLUMNS]
    grid = set(range(NUM_CYCLE + 1))
    whole = {h: g for h, g in df.groupby("run_hash", sort=False) if set(g["cycle"]) == grid}
    return {h: whole.get(h) for h, _, _ in runs}


def cycles_of_run(run_hash: str, plt: str, rows: list[dict]) -> pd.DataFrame | None:
    """One run's `FVS_Summary2` rows as its cycle rows, or `None` if a cycle is missing."""
    return cycles_of_runs([(run_hash, plt, rows)])[run_hash]


def _run_and_reduce(args: tuple[str, str, str, str, str]) -> tuple[str, str | None,
                                                                     pd.DataFrame | None]:
    """`run_one`, reduced in the worker to the run's cycle rows."""
    run_hash, plt, *rest = args
    h, err, rows = run_one((run_hash, *rest))
    if err:
        return h, err, None
    cycles = cycles_of_run(h, plt, rows)
    return h, (None if cycles is not None else "incomplete cycle grid"), cycles


Result = tuple[str, str | None, pd.DataFrame | None]      # run hash, error, its cycle rows


def _fortran_results(tasks: list[tuple[str, str, str, str, str]], workers: int) -> Iterator[Result]:
    pool = ProcessPoolExecutor(max_workers=workers)
    try:
        # No list of futures is kept: a finished future holds its run's rows, so keeping them
        # all would hold every run in memory however often the rows are checkpointed.
        for fut in as_completed([pool.submit(_run_and_reduce, t) for t in tasks]):
            result = fut.result()
            del fut
            yield result
            del result
    finally:
        pool.shutdown(cancel_futures=True)     # nothing is left to cancel unless we stopped early


def _fvsjl_results(tasks: list[tuple[str, str, str, str, str]], paths: RunPaths,
                   workers: int) -> Iterator[Result]:
    plt = {t[0]: t[1] for t in tasks}
    batch: list[tuple[str, str, list[dict]]] = []

    def reduced() -> Iterator[Result]:
        for h, cycles in cycles_of_runs(batch).items() if batch else ():
            yield h, None if cycles is not None else "incomplete cycle grid", cycles
        batch.clear()

    runs = fvsjl.run_jobs([(t[0], Path(t[2])) for t in tasks], paths.data_db, paths.fvsjl,
                          workers, paths.fvsjl_log)
    with contextlib.closing(runs):
        for n, (h, err, rows) in enumerate(runs, start=1):
            if err:
                yield h, err, None
            else:
                batch.append((h, plt[h], rows))
            if n <= TRIAL_RUNS or len(batch) >= REDUCE_RUNS:      # the trial runs are not kept waiting
                yield from reduced()
        yield from reduced()


def _results(tasks: list, paths: RunPaths, workers: int) -> Iterator[Result]:
    if paths.engine is FvsEngineKind.FVSJL:
        return _fvsjl_results(tasks, paths, workers)
    return _fortran_results(tasks, workers)


def _read_cycles(path: Path) -> pd.DataFrame:
    # `round_trip` parses each float back to the double that was written, so folding a
    # checkpoint into the cycles file never perturbs a value.
    return pd.read_csv(path, dtype={"PLT_CN": str}, float_precision="round_trip")


def _write_part(parts: Path, frames: list[pd.DataFrame]) -> Path:
    """Write one checkpoint atomically: a crash leaves the part whole or absent."""
    parts.mkdir(parents=True, exist_ok=True)
    path = parts / f"part-{len(list(parts.glob('part-*.csv.gz'))):06d}.csv.gz"
    tmp = path.with_suffix(".tmp")
    pd.concat(frames, ignore_index=True).to_csv(tmp, index=False, compression="gzip")
    tmp.rename(path)
    return path


def _fold_parts(paths: RunPaths) -> None:
    """Append every checkpoint to `cycles`, in one pass's order, then drop the checkpoints."""
    parts = sorted(paths.parts.glob("part-*.csv.gz")) if paths.parts.exists() else []
    if parts:
        new = (pd.concat([_read_cycles(p) for p in parts], ignore_index=True)
                 .sort_values(CYCLE_ORDER, kind="stable"))
        out = (pd.concat([_read_cycles(paths.cycles), new], ignore_index=True)
               if paths.cycles.exists() else new)
        out.to_csv(paths.cycles, index=False)
    if paths.parts.exists():
        shutil.rmtree(paths.parts)


def _cached_runs(paths: RunPaths) -> set[str]:
    have = (set(pd.read_csv(paths.cycles, usecols=["run_hash"])["run_hash"])
            if paths.cycles.exists() else set())
    if paths.parts.exists():
        for part in paths.parts.glob("part-*.csv.gz"):
            have |= set(pd.read_csv(part, usecols=["run_hash"])["run_hash"])
    return have


def _record_failures(paths: RunPaths, failures: list[dict]) -> None:
    prev_fail = pd.read_csv(paths.failures) if paths.failures.exists() else pd.DataFrame()
    pd.concat([prev_fail, pd.DataFrame(failures, columns=["run_hash", "error"])]).to_csv(
        paths.failures, index=False)


def _still_works(task: tuple[str, str, str, str, str], paths: RunPaths) -> bool:
    return all(err is None for _, err, _ in _results([task], paths, 1))


def run_fvs(keyfiles: dict[str, str], plt_of: dict[str, str], paths: RunPaths,
            workers: int, checkpoint_runs: int = CHECKPOINT_RUNS) -> None:
    """Run every keyfile not yet in ``paths.cycles``; append its cycles and any failures.

    Each worker returns only its run's cycle rows, and every ``checkpoint_runs`` finished
    runs are written to ``paths.parts``, so memory stays bounded by one checkpoint and a
    killed call resumes where it stopped. The finished cycles file is the one a single
    pass would write: earlier cycles first, then this call's rows by plot, run and year.

    A few failed runs are normal: they are recorded and warned about. When the first
    `TRIAL_RUNS` all fail, FVS itself is suspect and the call stops with `FvsCannotRun`,
    unless a run that worked before still does. That exception is a finished library
    retrying only the runs that failed last time.
    """
    have = _cached_runs(paths)
    todo = sorted(set(keyfiles) - have)
    log.info("FVS (%s): %d distinct runs, %d cached, %d to run on %d workers",
             paths.engine.value, len(keyfiles), len(set(keyfiles) & have), len(todo), workers)
    if not todo:
        _fold_parts(paths)
        return
    paths.check_engine()
    paths.keyfiles.mkdir(parents=True, exist_ok=True)

    def task(h: str) -> tuple[str, str, str, str, str]:
        path = paths.keyfiles / f"{h}.key"
        path.write_text(keyfiles[h])
        # Absolute: each run symlinks the database into its own temporary directory, where
        # a relative path dangles and FVS stops with code 20 on every run.
        return (h, plt_of[h], str(path.resolve()), str(paths.data_db.resolve()),
                str(paths.fvs_bin.resolve()))

    tasks = [task(h) for h in todo]
    worked_before = min(set(keyfiles) & have, default=None)

    failures, incomplete, pending = [], [], []
    proven = False                         # FVS has worked at least once in this call
    with contextlib.closing(_results(tasks, paths, workers)) as results:
        for n, (h, err, cycles) in enumerate(results, start=1):
            if err == "incomplete cycle grid":
                incomplete.append(h)
            elif err:
                failures.append({"run_hash": h, "error": err})
            else:
                pending.append(cycles)
                proven = True
            del cycles
            if not proven and n == min(TRIAL_RUNS, len(tasks)):
                if worked_before is None or not _still_works(task(worked_before), paths):
                    failures += [{"run_hash": i, "error": "incomplete cycle grid"}
                                 for i in incomplete]
                    _record_failures(paths, failures)
                    raise FvsCannotRun(
                        f"FVS is not working: the first {n} of {len(tasks)} runs all failed "
                        f"({failures[-1]['error']})\n"
                        f"  stopped there; the failures are in {paths.failures}")
                proven = True
            if len(pending) >= checkpoint_runs:
                _write_part(paths.parts, pending)
                pending = []
            if n % 2000 == 0:
                log.info("  %d/%d runs (%d failed)", n, len(tasks),
                         len(failures) + len(incomplete))
    if pending:
        _write_part(paths.parts, pending)
    _fold_parts(paths)

    failures += [{"run_hash": h, "error": "incomplete cycle grid"} for h in sorted(incomplete)]
    _record_failures(paths, failures)
    log.log(logging.WARNING if failures else logging.INFO,
            "FVS done: %d runs added, %d failed%s", len(todo) - len(failures), len(failures),
            f" of {len(todo)}, listed in {paths.failures}" if failures else "")
