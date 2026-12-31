"""Real FL5 inputs for the Rust port benchmark, read from the R2 cache (see README.md)."""
from __future__ import annotations

import os
import pickle
import subprocess
from pathlib import Path

import numpy as np
import pandas as pd
import rasterio
from rasterio.windows import from_bounds

from pipeline import run
from pipeline.s3_management import annealer

HERE = Path(__file__).resolve().parent


def _cache() -> Path:
    """The main checkout's data/r2_cache, shared by every worktree; ARTEMIS_R2_CACHE overrides."""
    if env := os.environ.get("ARTEMIS_R2_CACHE"):
        return Path(env)
    common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            cwd=HERE, capture_output=True, text=True, check=True).stdout.strip()
    return Path(common).parent / "data/r2_cache"


CACHE = _cache()
GOLDEN = CACHE / "legacy/archive/fl5-leto-stands/work"
LETO = CACHE / "Artemis_data/runs/fl_v4_statewide_leto/leto"
HARRIS = CACHE / "repair/runs/fl/v4/fl_statewide/nwos2022_improved.tif"
COUNTIES = {"12003": "Baker", "12023": "Columbia", "12047": "Hamilton",
            "12121": "Suwannee", "12125": "Union"}


def landscape(pickle_path: Path):
    """The golden FL5 landscape (land, objective, cfg, greedy seed), cached as a pickle."""
    cfg = run.schedule_config(run.COOLING, None)
    caps = annealer.tpo_caps(cfg["target_period"])
    if pickle_path.exists():
        land, greedy = pickle.loads(pickle_path.read_bytes())
        return land, annealer.Objective(land, caps, cfg), cfg, greedy
    ids = {"unit_id": str, "PLT_CN": str, "run_hash": str}
    stands = pd.read_csv(GOLDEN / "leto-v4/carved_stands.csv", dtype=ids)
    library = pd.read_csv(GOLDEN / "leto-v4/library_repeat_offsets_25.csv", dtype=ids)
    cycles = pd.read_csv(GOLDEN / "fvs_cycles.csv.gz", dtype=ids)
    land, obj, greedy = annealer.build_landscape(stands, library, cycles, cfg, caps)
    land.volumes = land.standing = None      # lambdas; the search never reads them
    pickle_path.write_bytes(pickle.dumps((land, greedy)))
    return land, obj, cfg, greedy


def county(fips: str) -> dict:
    """One county's automaton inputs as `leto_stage.segment` passes them, and the recorded labels.

    `qa_cells.tif` stores missing attributes as 0, so STDAGE/BALIVE/QMD/TPA gaps are 0 here,
    not NaN: both implementations read the same arrays, but labels can differ from the record.
    """
    with rasterio.open(LETO / fips / "qa/qa_cells.tif") as src:
        bands = {d: src.read(i) for i, d in enumerate(src.descriptions, start=1)}
        bounds, shape = src.bounds, src.shape
        cell_acres = abs(src.transform.a * src.transform.e) / 4046.8564224
    with rasterio.open(LETO / fips / "parent_stands.tif") as src:
        recorded = src.read(1).astype(np.int32)
    with rasterio.open(HARRIS) as src:
        window = from_bounds(*bounds, transform=src.transform).round_offsets().round_lengths()
        harris = src.read(1, window=window)
        harris = np.where(harris == src.nodata, 0, harris).astype(np.int16)
    assert harris.shape == shape == recorded.shape
    valid = recorded > 0
    forest = np.where(valid, bands.pop("forest type"), 0).astype(np.int32)
    bands.pop("add-back")
    return {"features": bands, "forest": forest, "valid": valid, "recorded": recorded,
            "ownership": np.where(valid, harris, -1).astype(np.int16), "cell_acres": cell_acres,
            "similarity": {"STDAGE": bands["STDAGE"]}}
