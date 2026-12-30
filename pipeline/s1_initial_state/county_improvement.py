"""County-by-county improvement of TreeMap 2022 and the Harris/NWOS 2022 ownership raster.

The raster repair runs on a set of counties or a whole state, one county per process, and
stitches them into one mosaic:

    uv run python -m pipeline.s1_initial_state.county_improvement --state FL \
        --region-dir <inputs>/fl --obata-tif <lastDist.tif> --workers 4

A region folder holds one state's prepared inputs (:class:`Region`, written by
:mod:`pipeline.s1_initial_state.region_inputs`): its hole strata, Harris ownership and Hansen
on the TreeMap grid, and the AlphaEarth hole model fitted on that region with its scores.
The model is fitted per region; Florida's passes no Maine pixel. ``--recipe`` (default
``v4``) names the whole decision: consensus rule, EVT gate, disturbance window and minimum
patch area (:class:`Recipe`). Each recipe runs in its own folder, ``<out-root>/<recipe>/``;
``--recipe v4 v5`` runs both. Counties already done under the recipe are skipped, so a run
resumes; ``run_log.jsonl`` in the recipe's folder records each county's time, peak memory or
traceback. ``compare`` sets the recipes' holes before and after side by side.
Deck: ``docs/improved-rasters-fl/presentation.html``.

Per county:

1. **Grid.** The county's bounding box on TreeMap 2022's own 30 m grid, padded
   by ``PAD_PX``. The padding lets a patch that crosses the county line keep its full
   area for the minimum-patch-area test and its full ring for the donor search. A patch
   reaching from the county to within ``PAD_PX`` of the grid edge grows the padding and
   the county is decided again (:func:`required_pad`), so both counties a patch crosses
   see all of it. Outputs are cropped back to the unpadded box and masked to the county.
2. **Holes.** Land (LANDFIRE EVT 2022 is not water) where TreeMap has no plot.
3. **Methods.** Each method in :mod:`add_back_methods` proposes hole pixels. Bookends
   (LANDFIRE 2016/2024 strata plus the AlphaEarth gate) always runs. Obata and Hansen
   run when their rasters are supplied (``--obata-tif``, ``--hansen-tif``); otherwise
   they are pending.
4. **Decision.** The recipe's EVT 2022 gate (:mod:`evt_gate`) limits every method's
   proposals to eligible LANDFIRE 2022 classes. Its ``ConsensusRule`` then combines them, and
   its minimum patch area applies (5 ac for v1-v4). A gate with a patch veto (v4: quarries) then rejects
   whole patches. Its disturbance window sets the years Obata and Hansen cuts must fall in.
   Obata covers Landsat p17/r39 only; elsewhere it proposes nothing, so v4 is bookends only.
5. **Vegetation.** Each accepted patch takes the modal TreeMap plot (``TM_ID``) in the
   nearest ring that has any (:func:`impute_establishment.donor_assignments`). Its
   bookend stratum sets the establishment mode (``config/establishment.yaml``): a cut
   or regrowing patch (S1, S3, S4) is ``scaled_young``, provenance 4, and takes only
   type and species mix from the donor; standing forest (S2) is ``donor_as_is``,
   provenance 2.
6. **Ownership.** Improved-forest pixels NWOS does not carry as forest take the nearest
   known owner (:mod:`ownership_repair`).

Outputs, one folder per county under ``<out-root>/<recipe>/counties/<fips>_<name>/``:
``treemap2022_{published,improved,provenance}.tif``,
``nwos2022_{published,improved,provenance}.tif``, ``add_back_method_bits.tif`` (after the
gate) and ``add_back_method_bits_raw.tif`` (before it), ``evt2022_add_back_eligible.tif``,
``evt2022_gate_rejected.tif``, ``evt2022_gate_rejections.csv``, ``bookend_strata.tif``,
``establishment_patches.csv`` and ``summary.json``. ``stitch`` writes the same rasters and
rejections under ``<state>_statewide/`` or ``aoi_<n>county/``, a ``manifest.json`` naming the
recipe and inputs, plus
``establishment_tree_lists.csv`` keyed by ``(TM_ID, establishment_mode)`` and, in its
``summary.json``, the live basal area and TPA the added-back acres carry with mature
donors vs. as established, and any donor that establishes nothing. Its ``patches`` counts
the stitched raster's added-back patches, so one crossing a county line counts once. ``check`` compares the mosaic with TreeMap and its summary.
``compare`` writes, under ``<out-root>/compare/<stitch name>/``, ``holes_before.tif`` (1 where
TreeMap left a hole: provenance 2, 3 or 4), ``holes_after_<recipe>.tif`` (1 where one is left:
provenance 3), ``holes_by_county_zone_stratum.csv`` (before, added and remaining acres by
county x zone x stratum x recipe; the zone is the region's ``zones.tif`` id, ``none`` without
one) and ``holes_summary.json``.

Dating and aging the add-back pixels (ADR 0003) is a second pass over a run folder:
:mod:`pipeline.s1_initial_state.add_back_stand_age`, then
:mod:`pipeline.s1_initial_state.add_back_ids`, which gives each a young plot under a new ID.

A consumer must not join this module's ``treemap2022_improved.tif`` to TreeMap's tree table
on add-back pixels: on provenance 2 and 4 the ``TM_ID`` names the neighbour plot, for
forest type and species mix only. ``<run>/young_plots/`` holds the IDs that join.
"""

from __future__ import annotations

import argparse
import json
import re
import resource
import sys
import time
import traceback
from collections.abc import Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from pathlib import Path

import numpy as np
import pandas as pd
import rasterio
from rasterio import features
from scipy import ndimage
from rasterio.transform import Affine
from rasterio.windows import Window, from_bounds

from pipeline.ids import as_id_series, read_id_csv_rows
from pipeline.spatial_ref import assert_project_crs, project_crs, resolution_m, to_project_crs
from pipeline.s1_initial_state.add_back_methods import (
    METHOD_PRIORITY,
    AddBackMethod,
    ConsensusRule,
    MethodMasks,
    method_bits,
    priority_attribution,
)
from pipeline.s1_initial_state.bookends import (
    ACRES_PER_PIXEL,
    GatedScores,
    LegendCodes,
    apply_mmu,
    legend_code_sets,
    scored_add_back,
    stratify_block,
)
from pipeline.s1_initial_state.evt_gate import EvtGatePolicy, eligibility
from pipeline.s1_initial_state.impute_establishment import (
    EstablishmentMode,
    donor_assignments,
    establishment_effect,
    label_patches,
    load_establishment_policy,
    mode_for_stratum,
    scaled_establishment_lists,
    unestablished_donors,
)
from pipeline.s1_initial_state.ownership_repair import (
    MAX_DISTANCE_PX,
    NODATA as NWOS_NODATA,
    OwnershipProvenance,
    OwnershipRepairScope,
    repair_ownership,
)

AOI_COUNTIES = {"12003": "Baker", "12023": "Columbia", "12047": "Hamilton",
                "12121": "Suwannee", "12125": "Union"}
DATA_ROOT = Path("/mnt/d")   # the data drive; R2 ``artemis-r2/data`` mirrors it
OUT_ROOT = DATA_ROOT / "improved-rasters"
AOI_NAME = "aoi_5county"
PAD_PX = 64          # wider than the widest donor ring (63 px) and any sub-MMU patch
OUTSIDE = 255        # uint8 nodata outside the county
PIXEL = float(resolution_m())

OBATA_YEARS = (2010, 2022)   # cut dated inside the run's window, capped at the TreeMap vintage
HANSEN_LOSSYEAR = (1, 22)    # 2001-2022, stored as years since 2000
HANSEN_TREECOVER_MIN = 30    # only ground that carried canopy in 2000


class DisturbanceWindow(StrEnum):
    """The years an Obata cut or Hansen loss must fall in for the method to propose a pixel."""
    PUBLISHED = "obata2010_hansen2001_2022"  # v1-v3: OBATA_YEARS and HANSEN_LOSSYEAR
    Y2012_2022 = "2012_2022"                 # v4: both detectors 2012-2022

    @property
    def obata_years(self) -> tuple[int, int]:
        return OBATA_YEARS if self is DisturbanceWindow.PUBLISHED else (2012, 2022)

    @property
    def hansen_lossyear(self) -> tuple[int, int]:
        """Years since 2000, as Hansen stores them."""
        return HANSEN_LOSSYEAR if self is DisturbanceWindow.PUBLISHED else (12, 22)


class HoleModel(StrEnum):
    """Which fitted AlphaEarth model gates a pixel's S3/S4 add-back."""
    REGION = "region"   # the region's one model
    ZONES = "zones"     # its zone's model (region_inputs zones; a short zone folded upward)


class ObataCoverage(StrEnum):
    """Which Obata (geepipe lastDist) raster a recipe reads."""
    SCENE = "scene"          # the --obata-tif given: FL5's releases read Landsat p17/r39 alone
    REGION = "region"        # the region's obata.tif: one run per scene, nearest-centre (obata_scenes)


@dataclass(frozen=True)
class RecipeSettings:
    rule: ConsensusRule
    evt_gate: EvtGatePolicy
    window: DisturbanceWindow
    min_acres: float   # accepted patches smaller than this are dropped
    hole_model: HoleModel = HoleModel.REGION
    obata: ObataCoverage = ObataCoverage.SCENE


class Recipe(StrEnum):
    """A complete set of add-back decision settings, so no run mixes parts of two."""
    V1 = "v1"   # union of the three methods; EVT gate v1 (agriculture); the published window
    V2 = "v2"   # v1 with EVT gate v2 (and developed)
    V3 = "v3"   # v1 with EVT gate v3 (and 7997 pasture)
    V4 = "v4"   # bookends, or Obata and Hansen together; gate v3 and the quarry veto; 2012-2022
    V5 = "v5"   # v4 with no minimum patch area, a hole model per EPA Level IV zone and
                #   statewide Obata

    @property
    def rule(self) -> ConsensusRule:
        return RECIPES[self].rule

    @property
    def evt_gate(self) -> EvtGatePolicy:
        return RECIPES[self].evt_gate

    @property
    def window(self) -> DisturbanceWindow:
        return RECIPES[self].window

    @property
    def min_acres(self) -> float:
        return RECIPES[self].min_acres

    @property
    def hole_model(self) -> HoleModel:
        return RECIPES[self].hole_model

    @property
    def obata(self) -> ObataCoverage:
        return RECIPES[self].obata

    def require(self, inputs: Inputs) -> None:
        """Raise unless ``inputs`` names every raster the recipe reads.

        Every recipe reads all three methods: a pending method would silently change the
        decision (``union`` without Obata) or fail deep in a county (``v4``'s rule).
        """
        needed = (REQUIRED_INPUTS + (OBATA_INPUT[self.obata],)
                  + (ZONE_INPUTS if self.hole_model is HoleModel.ZONES else ()))
        missing = [name for name in needed if getattr(inputs, name) is None]
        if missing:
            raise ValueError(f"recipe {self} needs {', '.join(missing)}: none given")


RECIPES = {
    Recipe.V1: RecipeSettings(ConsensusRule.UNION, EvtGatePolicy.AGRICULTURE_V1,
                              DisturbanceWindow.PUBLISHED, min_acres=5.0),
    Recipe.V2: RecipeSettings(ConsensusRule.UNION, EvtGatePolicy.AGRICULTURE_DEVELOPED_V2,
                              DisturbanceWindow.PUBLISHED, min_acres=5.0),
    Recipe.V3: RecipeSettings(ConsensusRule.UNION, EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_V3,
                              DisturbanceWindow.PUBLISHED, min_acres=5.0),
    Recipe.V4: RecipeSettings(ConsensusRule.BOOKENDS_OR_OBATA_AND_HANSEN,
                              EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_QUARRY_V4,
                              DisturbanceWindow.Y2012_2022, min_acres=5.0),
    # LETO decides stand size; Maine's 5 ac dropped half the accepted add-back. Without the
    # minimum, v4's gate let in developed/urban tree cover as tiny patches, so v5 gates it.
    Recipe.V5: RecipeSettings(ConsensusRule.BOOKENDS_OR_OBATA_AND_HANSEN,
                              EvtGatePolicy.AGRICULTURE_ALL_DEVELOPED_PASTURE_QUARRY_V5,
                              DisturbanceWindow.Y2012_2022, min_acres=0.0,
                              hole_model=HoleModel.ZONES, obata=ObataCoverage.REGION),
}
# The bookends' AlphaEarth scores and model, the ownership repaired alongside, the detectors.
REQUIRED_INPUTS = ("scored", "model", "ownership", "hansen")
OBATA_INPUT = {ObataCoverage.SCENE: "obata", ObataCoverage.REGION: "region_obata"}
ZONE_INPUTS = ("zones", "zone_table", "zone_scored")   # and each zone's model under models/
REGION_MODEL = "region"                 # zones.csv's model name for the region's own model


class Stage(StrEnum):
    ALL = "all"            # run the counties not yet done, stitch, check, compare
    COUNTIES = "counties"  # run the counties not yet done
    STITCH = "stitch"      # stitch the county outputs already saved
    CHECK = "check"        # compare the stitched mosaic with TreeMap and its summary
    COMPARE = "compare"    # the recipes' holes before and after, side by side


class TreeMapProvenance(IntEnum):
    WATER = 0             # LANDFIRE 2022 water; never a hole
    PUBLISHED = 1         # TreeMap 2022 as published
    ADDED_BACK = 2        # accepted hole, donor_as_is (ADR 0002, retiring): the neighbour plot's TM_ID
    UNMAPPED_LAND = 3     # land TreeMap does not map and no accepted method adds back
    ADDED_BACK_YOUNG = 4  # accepted hole carrying a young plot under a new TM_ID (ADR 0003, add_back_ids).
                          # A run's own raster still holds the neighbour plot's TM_ID on 2 and 4, for
                          # forest type and species mix only: never join it to trees

    @classmethod
    def added_back(cls, provenance: np.ndarray) -> np.ndarray:
        """Pixels added back under either establishment mode."""
        return np.isin(provenance, (cls.ADDED_BACK, cls.ADDED_BACK_YOUNG))


PROVENANCE_BY_MODE = {EstablishmentMode.SCALED_YOUNG: TreeMapProvenance.ADDED_BACK_YOUNG,
                      EstablishmentMode.DONOR_AS_IS: TreeMapProvenance.ADDED_BACK}
PROVENANCE_DESCRIPTION = ("0 water, 1 published, 2 added back (donor as is), 3 unmapped land, "
                          "4 added back young; on 2 and 4 the TM_ID is the neighbour plot's, "
                          "add_back_ids gives them young plots")


@dataclass(frozen=True)
class Region:
    """One state's or region's prepared inputs, in one folder, by fixed names.

    :mod:`pipeline.s1_initial_state.region_inputs` writes the strata, Hansen and ownership
    and runs the hole-model refit that writes the rest.
    """
    dir: Path

    @property
    def strata(self) -> Path:          # LANDFIRE 2016/2024 strata S1-S5 over the region's holes
        return self.dir / "treemap_strata.tif"

    @property
    def hansen(self) -> Path:          # band 1 lossyear, band 2 treecover2000
        return self.dir / "hansen.tif"

    @property
    def ownership(self) -> Path:       # Harris/NWOS 2022
        return self.dir / "us_forest_ownership.tif"

    @property
    def sample_points(self) -> Path:   # sample_hole_points
        return self.dir / "hole_sample_points.csv"

    @property
    def embeddings(self) -> Path:      # embed_holes sample
        return self.dir / "hole_embeddings.csv"

    @property
    def model(self) -> Path:           # classify_holes: the region's Stage A / Stage B fit
        return self.dir / "hole_model.json"

    @property
    def scored(self) -> Path:          # score_holes_statewide over the strata grid
        return self.dir / "hole_prob_similarity.tif"

    @property
    def zones(self) -> Path:           # zone id per pixel (0 none); each zone has its own hole model
        return self.dir / "zones.tif"

    @property
    def zone_table(self) -> Path:      # zone_id -> l4_code and the zone whose model it uses
        return self.dir / "zones.csv"

    def zone_labels(self) -> dict[int, str]:
        """Zone id -> its EPA Level IV code; empty when the region has no zones."""
        if not self.zone_table.exists():
            return {}
        table = pd.read_csv(self.zone_table, dtype={"l4_code": str})
        return dict(zip(table["zone_id"].astype(int), table["l4_code"]))

    @property
    def zone_scored(self) -> Path:     # each pixel scored by its zone's model (v4 reads ``scored``)
        return self.dir / "hole_prob_similarity_zones.tif"

    @property
    def obata(self) -> Path:           # obata_scenes' mosaic of one geepipe run per WRS-2 scene
        return self.dir / "obata.tif"

    @property
    def obata_scenes(self) -> Path:    # which scene each pixel's Obata came from
        return self.dir / "obata_scenes.tif"

    @property
    def obata_record(self) -> Path:    # each scene's run, calibration and land, written last
        return self.dir / "obata_scenes.json"

    def model_dir(self, model: str) -> Path:   # a zone model's sample, fit and scores
        return self.dir / "models" / model

    def missing_for_run(self) -> list[str]:
        """The files a county run reads that the folder does not have yet."""
        return sorted(p.name for p in (self.hansen, self.model, self.scored, self.ownership)
                      if not p.exists())


SHARED_SOURCES = {   # under the data root, the same for every region
    "treemap": "TreeMap-2022/Data/TreeMap2022_CONUS.tif",
    "tree_table": "TreeMap-2022/Data/TreeMap2022_CONUS_Tree_Table.csv",
    "landfire": "landfire",
    "counties": "county_p010g.shp_nt00934/countyp010g.shp",
}


@dataclass(frozen=True)
class Inputs:
    treemap: Path = DATA_ROOT / SHARED_SOURCES["treemap"]
    tree_table: Path = DATA_ROOT / SHARED_SOURCES["tree_table"]
    landfire: Path = DATA_ROOT / SHARED_SOURCES["landfire"]
    counties: Path = DATA_ROOT / SHARED_SOURCES["counties"]
    # Per region (Region): the AlphaEarth S3/S4 scores and fitted thresholds, and NWOS on the
    # TreeMap grid. No default: a region must never read another region's model by accident.
    scored: Path | None = None
    model: Path | None = None
    ownership: Path | None = None
    obata: Path | None = None    # geepipe lastDist (disturbance year) on the TreeMap grid
    region_obata: Path | None = None   # Region.obata, for ObataCoverage.REGION
    hansen: Path | None = None   # band 1 lossyear, band 2 treecover2000, on the TreeMap grid
    zones: Path | None = None        # Region.zones and Region.zone_table, for HoleModel.ZONES
    zone_table: Path | None = None
    zone_scored: Path | None = None

    @classmethod
    def at(cls, data_root: Path, **paths: Path | None) -> Inputs:
        """The shared sources under ``data_root`` (the drive or a mirror of it)."""
        return cls(**{name: Path(data_root) / rel for name, rel in SHARED_SOURCES.items()}, **paths)

    @classmethod
    def for_region(cls, region_dir: Path, *, obata: Path | None, hansen: Path | None = None,
                   **paths: Path) -> Inputs:
        """A region folder's inputs; ``hansen`` overrides its ``hansen.tif`` (the FL5 gate
        reads the Earth Engine export the releases read)."""
        region = Region(Path(region_dir))
        return cls(scored=region.scored, model=region.model, ownership=region.ownership,
                   obata=obata, region_obata=region.obata, hansen=hansen or region.hansen,
                   zones=region.zones,
                   zone_table=region.zone_table, zone_scored=region.zone_scored, **paths)

    def obata_for(self, recipe: Recipe) -> Path | None:
        """The Obata raster ``recipe`` reads."""
        return getattr(self, OBATA_INPUT[recipe.obata])

    @property
    def vat(self) -> Path:
        """TreeMap's value attribute table: raster ``Value`` (== ``TM_ID``) -> ``FORTYPCD``, ..."""
        return self.treemap.with_name(self.treemap.name + ".vat.dbf")

    def evt(self, year: int) -> tuple[Path, Path]:
        base = self.landfire / f"LF{year}_EVT_CONUS" / f"LF{year}_EVT_CONUS"
        return base / "Tif" / f"LF{year}_EVT_CONUS.tif", base / "CSV_Data" / f"LF{year}_EVT.csv"


@dataclass(frozen=True)
class Grid:
    transform: Affine
    shape: tuple[int, int]


@dataclass(frozen=True)
class Lattice:
    """TreeMap 2022's 30 m EPSG:5070 lattice, anchored at its own top-left origin."""

    left: float
    top: float
    pixel: float = PIXEL

    def window(self, bounds: tuple[float, float, float, float]):
        """Smallest whole-pixel window covering ``bounds``, plus its transform."""
        window = from_bounds(*bounds, Affine(self.pixel, 0, self.left, 0, -self.pixel, self.top))
        col_off, row_off = int(np.floor(window.col_off)), int(np.floor(window.row_off))
        width = int(np.ceil(window.col_off + window.width)) - col_off
        height = int(np.ceil(window.row_off + window.height)) - row_off
        return Window(col_off, row_off, width, height), Affine(
            self.pixel, 0, self.left + col_off * self.pixel, 0, -self.pixel,
            self.top - row_off * self.pixel)


def county_grid(bounds, treemap_transform: Affine, pad: int = PAD_PX) -> Grid:
    """The county's bounding box snapped to the TreeMap grid, padded by ``pad`` pixels."""
    window, t = Lattice(treemap_transform.c, treemap_transform.f).window(bounds)
    transform = Affine(PIXEL, 0, t.c - pad * PIXEL, 0, -PIXEL, t.f + pad * PIXEL)
    return Grid(transform, (int(window.height) + 2 * pad, int(window.width) + 2 * pad))


def read_on_grid(path: Path, grid: Grid, *, fill, indexes: int | list[int] = 1) -> np.ndarray:
    """Read ``path`` onto ``grid`` exactly: no resampling, ``fill`` past its edge.

    Raises when the source is not on the same 30 m lattice. A half-pixel shift must
    fail here rather than silently move every pixel 15 m.
    """
    height, width = grid.shape
    with rasterio.open(path) as src:
        assert_project_crs(src, context=path.name)
        if (src.transform.a, src.transform.e) != (PIXEL, -PIXEL):
            raise ValueError(f"{path.name} is not a {PIXEL:g} m raster")
        col = (grid.transform.c - src.transform.c) / PIXEL
        row = (src.transform.f - grid.transform.f) / PIXEL
        if abs(col - round(col)) > 1e-6 or abs(row - round(row)) > 1e-6:
            raise ValueError(f"{path.name} is off the grid by ({col % 1:.3f}, {row % 1:.3f}) px")
        col, row = round(col), round(row)
        bands = [indexes] if isinstance(indexes, int) else list(indexes)
        out = np.full((len(bands), height, width), fill, dtype=src.dtypes[0])
        r0, c0 = max(row, 0), max(col, 0)
        r1, c1 = min(row + height, src.height), min(col + width, src.width)
        if r1 > r0 and c1 > c0:
            data = src.read(bands, window=Window(c0, r0, c1 - c0, r1 - r0))
            out[:, r0 - row:r1 - row, c0 - col:c1 - col] = data
    return out[0] if isinstance(indexes, int) else out


def obata_rule(last_disturbance_year: np.ndarray,
               window: DisturbanceWindow = DisturbanceWindow.Y2012_2022) -> np.ndarray:
    first, last = window.obata_years
    return (last_disturbance_year >= first) & (last_disturbance_year <= last)


def hansen_rule(lossyear: np.ndarray, treecover2000: np.ndarray,
                window: DisturbanceWindow = DisturbanceWindow.Y2012_2022) -> np.ndarray:
    first, last = window.hansen_lossyear
    return ((lossyear >= first) & (lossyear <= last)
            & (treecover2000 >= HANSEN_TREECOVER_MIN))


def stamp_donors(ids: np.ndarray, labels: np.ndarray, assignments: pd.DataFrame) -> np.ndarray:
    """Write each patch's donor ``TM_ID`` into ``ids`` in place; return the recovered mask.

    A patch with no reachable donor stays a hole: stamping it would write ``TM_ID`` 0
    (no plot) as if recovered, which FVS cannot initialize.
    """
    donor_per_patch = np.zeros(int(labels.max()) + 1, dtype=np.uint32)
    for patch_id, value in assignments.get("donor_tm_id", pd.Series(dtype=object)).items():
        if pd.notna(value):
            donor_per_patch[patch_id] = int(value)
    stamped = donor_per_patch[labels]
    recovered = stamped > 0
    ids[recovered] = stamped[recovered]
    return recovered


PATCH_COLUMNS = ["pixels", "acres", "stratum", "donor_tm_id", "est_year_low", "est_year_high",
                 "establishment_mode"]


def mode_provenance(labels: np.ndarray, assignments: pd.DataFrame) -> np.ndarray:
    """Per pixel, the added-back provenance code of its patch's establishment mode (0 off-patch)."""
    per_patch = np.zeros(int(labels.max()) + 1, dtype=np.uint8)
    for patch_id, mode in assignments.get("establishment_mode", pd.Series(dtype=object)).items():
        per_patch[patch_id] = PROVENANCE_BY_MODE[EstablishmentMode(mode)]
    return per_patch[labels]


@dataclass
class BlockResult:
    improved: np.ndarray               # uint32 TM_ID, 0 where no plot
    provenance: np.ndarray             # uint8 TreeMapProvenance
    method_bits: np.ndarray            # uint8 METHOD_BIT of every run method proposing the pixel
    method_bits_raw: np.ndarray        # uint8 the same, before the EVT gate
    added_back: np.ndarray             # bool: accepted and donor-filled
    ownership: np.ndarray              # uint8 Harris 0-8 after repair
    ownership_provenance: np.ndarray   # uint8 OwnershipProvenance
    assignments: pd.DataFrame          # patch -> donor
    labels: np.ndarray                 # accepted-patch labels, indexing ``assignments``
    masks: MethodMasks = field(repr=False)
    patch_rejected: np.ndarray | None = field(default=None, repr=False)  # bool: patches vetoed whole

    @property
    def gate_rejected(self) -> np.ndarray:
        """Pixels some method proposed and the EVT gate rejected.

        The gate strips a pixel from every method at once, so a raw proposal with no
        gated bit left is exactly a rejected one.
        """
        return (self.method_bits_raw > 0) & (self.method_bits == 0)


def improve_block(tm_ids: np.ndarray, land: np.ndarray, masks: MethodMasks, strata: np.ndarray,
                  nwos: np.ndarray, *, rule: ConsensusRule, min_acres: float,
                  stratum_modes: Mapping[int, EstablishmentMode],
                  scope: OwnershipRepairScope = OwnershipRepairScope.ALL_FOREST,
                  reach: float = MAX_DISTANCE_PX,
                  eligible: np.ndarray | None = None,
                  patch_veto: np.ndarray | None = None) -> BlockResult:
    """Decide, fill and re-own the holes of one block. ``tm_ids`` is 0 where TreeMap has no plot.

    ``stratum_modes`` maps a patch's bookend stratum to its establishment mode; a stratum
    it does not list is ``scaled_young`` (:func:`impute_establishment.mode_for_stratum`).
    ``eligible`` is the EVT gate (:func:`evt_gate.eligibility`): every method's proposals
    are limited to it before the rule and the minimum patch area. ``None`` gates nothing.
    ``patch_veto`` (:meth:`evt_gate.EvtGatePolicy.patch_veto`) rejects whole every patch
    left after the minimum patch area that contains or 8-touches one of its pixels.
    """
    hole = (tm_ids == 0) & land
    raw_bits = method_bits(masks) * hole
    if eligible is not None:
        masks = masks.restricted_to(eligible)
    accepted = apply_mmu(masks.combine(rule) & hole, min_acres) & hole
    patch_rejected = vetoed_patches(accepted, patch_veto)
    accepted &= ~patch_rejected
    labels, n_patches = label_patches(accepted)
    improved = tm_ids.copy()
    if n_patches:
        assignments, _ = donor_assignments(improved, labels, strata=strata)
        assignments["establishment_mode"] = [
            str(mode_for_stratum(s, stratum_modes)) for s in assignments["stratum"]]
    else:  # donor_assignments cannot index an empty frame
        assignments = pd.DataFrame(columns=PATCH_COLUMNS).rename_axis("patch_id")
    added_back = stamp_donors(improved, labels, assignments)

    provenance = np.full(tm_ids.shape, TreeMapProvenance.WATER, dtype=np.uint8)
    provenance[hole] = TreeMapProvenance.UNMAPPED_LAND
    provenance[tm_ids > 0] = TreeMapProvenance.PUBLISHED
    provenance[added_back] = mode_provenance(labels, assignments)[added_back]

    ownership, ownership_provenance = repair_ownership(
        nwos, improved > 0, added_back, scope=scope, max_distance_px=reach)
    return BlockResult(improved, provenance, method_bits(masks) * hole, raw_bits, added_back,
                       ownership, ownership_provenance, assignments, labels, masks, patch_rejected)


def vetoed_patches(accepted: np.ndarray, veto: np.ndarray | None) -> np.ndarray:
    """The 8-connected patches of ``accepted`` that contain or 8-touch a ``veto`` pixel."""
    if veto is None or not veto.any():
        return np.zeros(accepted.shape, dtype=bool)
    labels, _ = label_patches(accepted)
    near = ndimage.binary_dilation(veto, structure=np.ones((3, 3), dtype=bool))
    hit = np.unique(labels[near & accepted])
    return np.isin(labels, hit[hit > 0])


# ── one county ──────────────────────────────────────────────────────────────────────────


def load_county(counties: Path, fips: str):
    import geopandas as gpd

    rows = gpd.read_file(counties, where=f"ADMIN_FIPS = '{fips}'")
    if rows.empty:
        raise ValueError(f"county {fips} not found in {counties}")
    return to_project_crs(rows).geometry.union_all()


def county_dir(out_root: Path, fips: str) -> Path:
    return out_root / "counties" / f"{fips}_{AOI_COUNTIES.get(fips, fips).lower()}"


def _method_masks(inputs: Inputs, grid: Grid, strata, hole, scored, gate,
                  window: DisturbanceWindow, obata: Path | None) -> MethodMasks:
    masks: dict[AddBackMethod, np.ndarray | None] = {
        AddBackMethod.BOOKENDS: scored_add_back(strata, hole, scored, gate, min_acres=0.0),
    }
    if obata is not None:
        masks[AddBackMethod.OBATA_DISTURBANCE] = obata_rule(
            read_on_grid(obata, grid, fill=0), window) & hole
    if inputs.hansen is not None:
        loss, cover = read_on_grid(inputs.hansen, grid, fill=0, indexes=[1, 2])
        masks[AddBackMethod.HANSEN_LOSS] = hansen_rule(loss, cover, window) & hole
    return MethodMasks(masks)


def _acres(mask: np.ndarray) -> float:
    return round(float(mask.sum()) * ACRES_PER_PIXEL, 1)


def _write(path: Path, values: np.ndarray, transform: Affine, nodata, description: str = "") -> None:
    """Write a single-band Cloud Optimized GeoTIFF; overviews are nearest (the values are classes)."""
    from rasterio.io import MemoryFile
    from rasterio.shutil import copy as rio_copy

    profile = dict(driver="GTiff", height=values.shape[0], width=values.shape[1], count=1,
                   dtype=values.dtype, crs=project_crs(), transform=transform, nodata=nodata)
    with MemoryFile() as mem:
        with mem.open(**profile) as tmp:
            tmp.write(values, 1)
            if description:
                tmp.update_tags(description=description)
        with mem.open() as tmp:
            rio_copy(tmp, path, driver="COG", compress="DEFLATE", blocksize=256,
                     overview_resampling="NEAREST", resampling="NEAREST")


def required_pad(patches: np.ndarray, inside: np.ndarray, pad: int, margin: int = PAD_PX) -> int:
    """The padding at which every patch reaching the county lies ``margin`` px inside the grid.

    ``pad`` when none comes closer to the edge; otherwise grown by the shortfall and one
    more margin, since a patch cut off at the edge may run on past it.
    """
    labels, _ = label_patches(patches)
    ids = np.unique(labels[inside & patches])
    rows, cols = labels.shape
    objects = ndimage.find_objects(labels)
    closest = margin
    for patch_id in ids:
        r, c = objects[patch_id - 1]
        closest = min(closest, r.start, rows - r.stop, c.start, cols - c.stop)
    return pad if closest >= margin else pad + (margin - closest) + margin


@dataclass
class GridDecision:
    result: BlockResult
    tm_ids: np.ndarray
    land: np.ndarray
    strata: np.ndarray
    nwos: np.ndarray
    evt2022: np.ndarray
    legend2022: pd.DataFrame
    eligible: np.ndarray


def hole_strata(tm_ids: np.ndarray, evt: Mapping[int, np.ndarray],
                codes: Mapping[int, LegendCodes]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Land, holes and their bookend strata. ``tm_ids`` is 0 where TreeMap has no plot.

    Land is LANDFIRE EVT 2022 that is neither water nor nodata. A hole is land TreeMap does
    not map; its stratum (S1-S5) comes from the 2016 and 2024 vintages, 0 off the holes.
    """
    land = (evt[2022] != codes[2022].water) & (evt[2022] >= 0) & (evt[2022] != 32767)
    hole = (tm_ids == 0) & land
    strata = stratify_block(evt[2016], evt[2024], codes[2016], codes[2024])
    strata[~hole] = 0
    return land, hole, strata


def decide_on_grid(inputs: Inputs, grid: Grid, tm_nodata, *, recipe: Recipe,
                   stratum_modes: Mapping[int, EstablishmentMode], scope: OwnershipRepairScope,
                   reach: float) -> GridDecision:
    """Read every input onto ``grid`` and decide its holes."""
    tm = read_on_grid(inputs.treemap, grid, fill=tm_nodata)
    tm_ids = np.where(tm == tm_nodata, 0, tm).astype(np.uint32)
    legends = {y: pd.read_csv(inputs.evt(y)[1]) for y in (2016, 2022, 2024)}
    codes = {y: legend_code_sets(legend) for y, legend in legends.items()}
    evt = {}
    for year in codes:
        with rasterio.open(inputs.evt(year)[0]) as src:
            evt[year] = read_on_grid(inputs.evt(year)[0], grid, fill=src.nodata)
    land, hole, strata = hole_strata(tm_ids, evt, codes)
    if recipe.hole_model is HoleModel.ZONES:
        scored = read_on_grid(inputs.zone_scored, grid, fill=0, indexes=[1, 2])
        gate = GatedScores.per_zone(read_on_grid(inputs.zones, grid, fill=0),
                                    zone_gates(inputs.zone_table, inputs.model))
    else:
        scored = read_on_grid(inputs.scored, grid, fill=0, indexes=[1, 2])
        gate = GatedScores.from_model_json(inputs.model)
    masks = _method_masks(inputs, grid, strata, hole, scored, gate, recipe.window,
                          inputs.obata_for(recipe))
    nwos = read_on_grid(inputs.ownership, grid, fill=NWOS_NODATA)
    eligible = eligibility(evt[2022], legends[2022], recipe.evt_gate)
    r = improve_block(tm_ids, land, masks, strata, nwos, rule=recipe.rule, min_acres=recipe.min_acres,
                      stratum_modes=stratum_modes, scope=scope, reach=reach, eligible=eligible,
                      patch_veto=recipe.evt_gate.patch_veto(evt[2022]))
    return GridDecision(r, tm_ids, land, strata, nwos, evt[2022], legends[2022], eligible)


def zone_gates(zone_table: Path, region_model: Path) -> dict[int, GatedScores]:
    """Each zone's thresholds, from the model ``zones.csv`` assigns it: its own or its Level III
    parent's under ``models/``, or the region's ``region_model``."""
    region = Region(zone_table.parent)
    table = pd.read_csv(zone_table, dtype={"model": str})
    return {int(z): GatedScores.from_model_json(
                region_model if m == REGION_MODEL else region.model_dir(m) / "hole_model.json")
            for z, m in zip(table["zone_id"], table["model"])}


def improve_county(fips: str, inputs: Inputs, out_root: Path = OUT_ROOT, *,
                   recipe: Recipe = Recipe.V4,
                   scope: OwnershipRepairScope = OwnershipRepairScope.ALL_FOREST,
                   reach: float = MAX_DISTANCE_PX,
                   stratum_modes: Mapping[int, EstablishmentMode] | None = None) -> dict:
    recipe.require(inputs)
    if stratum_modes is None:
        stratum_modes = load_establishment_policy().stratum_modes
    geom = load_county(inputs.counties, fips)
    with rasterio.open(inputs.treemap) as src:
        tm_transform, tm_nodata = src.transform, src.nodata
    pad = PAD_PX
    while True:
        grid = county_grid(geom.bounds, tm_transform, pad)
        d = decide_on_grid(inputs, grid, tm_nodata, recipe=recipe,
                           stratum_modes=stratum_modes, scope=scope, reach=reach)
        inside = features.rasterize([(geom, 1)], out_shape=grid.shape, transform=grid.transform,
                                    fill=0, dtype="uint8").astype(bool)
        grown = required_pad((d.result.labels > 0) | d.result.patch_rejected, inside, pad)
        if grown == pad:
            break
        pad = grown
    r, tm_ids, land, strata, nwos = d.result, d.tm_ids, d.land, d.strata, d.nwos
    eligible = d.eligible

    # Crop the padding away and mask to the county.
    crop = (slice(pad, -pad), slice(pad, -pad))
    out_transform = grid.transform * Affine.translation(pad, pad)
    outside = ~inside[crop]

    def county(values: np.ndarray, nodata):
        out = values[crop].copy()
        out[outside] = nodata
        return out

    out_dir = county_dir(out_root, fips)
    out_dir.mkdir(parents=True, exist_ok=True)
    tm_published = np.where(tm_ids > 0, tm_ids, np.uint32(tm_nodata)).astype(np.uint32)
    tm_improved = np.where(r.improved > 0, r.improved, np.uint32(tm_nodata)).astype(np.uint32)
    rejected = r.gate_rejected
    evt_gate = recipe.evt_gate
    rasters = {
        "treemap2022_published.tif": (county(tm_published, tm_nodata), tm_nodata,
                                      "TreeMap 2022 TM_ID as published"),
        "treemap2022_improved.tif": (county(tm_improved, tm_nodata), tm_nodata,
                                     "TreeMap 2022 TM_ID with accepted holes neighbour-filled; on "
                                     "provenance 2 and 4 the neighbour plot's, for type and mix only"),
        "treemap2022_provenance.tif": (county(r.provenance, OUTSIDE), OUTSIDE, PROVENANCE_DESCRIPTION),
        "add_back_method_bits.tif": (county(r.method_bits, OUTSIDE), OUTSIDE,
                                     "bit 1 bookends, 2 obata, 4 hansen "
                                     "(proposals after the EVT gate, before the rule)"),
        "add_back_method_bits_raw.tif": (county(r.method_bits_raw, OUTSIDE), OUTSIDE,
                                         "bit 1 bookends, 2 obata, 4 hansen (proposals before the EVT gate)"),
        "evt2022_add_back_eligible.tif": (county(eligible.astype(np.uint8), OUTSIDE), OUTSIDE,
                                          f"1 EVT 2022 class eligible under {evt_gate}"),
        "evt2022_gate_rejected.tif": (county(rejected.astype(np.uint8), OUTSIDE), OUTSIDE,
                                      f"1 a method proposed the pixel and {evt_gate} rejected it"),
        "evt2022_patch_rejected.tif": (county(r.patch_rejected.astype(np.uint8), OUTSIDE), OUTSIDE,
                                       f"1 an accepted patch {evt_gate}'s patch veto rejected whole"),
        "bookend_strata.tif": (county(strata, OUTSIDE), OUTSIDE,
                               "LANDFIRE 2016/2024 strata S1-S5 over holes; 0 not a hole"),
        "nwos2022_published.tif": (county(nwos, NWOS_NODATA), NWOS_NODATA,
                                   "Harris/NWOS 2022 on the TreeMap grid, as published"),
        "nwos2022_improved.tif": (county(r.ownership, NWOS_NODATA), NWOS_NODATA,
                                  "Harris/NWOS 2022 with improved-forest pixels re-owned"),
        "nwos2022_provenance.tif": (county(r.ownership_provenance, OUTSIDE), OUTSIDE,
                                    "0 not forest, 1 NWOS kept, 2 nearest-owner imputed, 3 unresolved"),
    }
    for name, (values, nodata, description) in rasters.items():
        _write(out_dir / name, values, out_transform, nodata, description)

    # Patches: a patch crossing the county line is listed by each county it touches,
    # with the pixels it has inside this one.
    in_county_labels = r.labels[crop][~outside]
    counts = np.bincount(in_county_labels, minlength=len(r.assignments) + 1)
    patches = r.assignments.copy()
    patches["county_pixels"] = counts[patches.index.to_numpy()]
    patches = patches[patches["county_pixels"] > 0]
    patches.insert(0, "county_fips", fips)
    patches.reset_index().to_csv(out_dir / "establishment_patches.csv", index=False)
    gate_rejections(county(d.evt2022, 0), county(rejected, False), d.legend2022).to_csv(
        out_dir / GATE_REJECTIONS_CSV, index=False)

    summary = county_summary(fips, r, strata, land, crop, outside, recipe, recipe.min_acres, scope,
                             reach, patches)
    summary["pad_px"] = pad
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    return summary


def county_summary(fips, r: BlockResult, strata, land, crop, outside, recipe: Recipe, min_acres,
                   scope, reach, patches: pd.DataFrame) -> dict:
    inside = ~outside
    rule = recipe.rule

    def c(a):  # crop to the county
        return a[crop] & inside

    prov = r.provenance
    hole = c((prov == TreeMapProvenance.UNMAPPED_LAND) | TreeMapProvenance.added_back(prov))
    added = c(r.added_back)
    proposals = MethodMasks({m: (None if r.masks.masks[m] is None else c(r.masks.masks[m]))
                             for m in METHOD_PRIORITY})
    accepted_only = MethodMasks({m: (None if mk is None else mk & added)
                                 for m, mk in proposals.masks.items()})
    credited = priority_attribution(accepted_only, ConsensusRule.UNION)
    combined = c(r.masks.combine(rule))
    patch_rejected = c(r.patch_rejected)
    oprov = r.ownership_provenance
    improved_forest = c(r.improved > 0)
    return {
        "county_fips": fips,
        "county": AOI_COUNTIES.get(fips, fips),
        "recipe": str(recipe),
        "rule": str(rule),
        "disturbance_window": str(recipe.window),
        "min_acres": min_acres,
        "county_acres": _acres(inside),
        "land_acres": _acres(c(land)),
        "published_forest_acres": _acres(c(prov == TreeMapProvenance.PUBLISHED)),
        "hole_acres": _acres(hole),
        "strata_acres": {f"S{s}": _acres(c(strata == s)) for s in range(1, 6)},
        "methods": {
            str(m): {"status": "pending" if proposals.masks[m] is None else "run",
                     "proposed_acres": None if proposals.masks[m] is None
                     else _acres(proposals.masks[m])}
            for m in METHOD_PRIORITY
        },
        "rule_accepted_before_mmu_acres": _acres(combined),
        "added_back_acres": _acres(added),
        "added_back_acres_by_mode": {str(m): _acres(c(prov == code))
                                     for m, code in PROVENANCE_BY_MODE.items()},
        "added_back_credit_acres": {str(m): None if v is None else round(v * ACRES_PER_PIXEL, 1)
                                    for m, v in credited.items()},
        "dropped_by_mmu_or_no_donor_acres": round(
            _acres(combined) - _acres(added) - _acres(patch_rejected), 1),
        "improved_forest_acres": _acres(improved_forest),
        "patches": int(len(patches)),
        "unique_donors": int(patches["donor_tm_id"].dropna().nunique()),
        "ownership": {
            "scope": str(scope),
            "reach_px": reach,
            "imputed_acres": _acres(c(r.ownership_provenance == OwnershipProvenance.IMPUTED)),
            "imputed_on_added_back_acres": _acres(
                c(r.ownership_provenance == OwnershipProvenance.IMPUTED) & added),
            "unresolved_acres": _acres(c(oprov == OwnershipProvenance.UNRESOLVED)),
        },
        "evt_gate": {
            "policy": str(recipe.evt_gate),
            "raw_proposal_acres": _acres(c(r.method_bits_raw > 0)),
            "rejected_acres": _acres(c(r.gate_rejected)),
            "patch_rejected_acres": _acres(patch_rejected),
        },
    }


GATE_REJECTIONS_CSV = "evt2022_gate_rejections.csv"
REJECTION_COLUMNS = ["evt_value", "rejected_pixels", "rejected_acres", "EVT_NAME"]


def gate_rejections(evt: np.ndarray, rejected: np.ndarray, legend: pd.DataFrame) -> pd.DataFrame:
    """Pixels the EVT gate rejected, by EVT 2022 class, largest first."""
    values, pixels = np.unique(evt[rejected], return_counts=True)
    return _rejection_table(pd.Series(pixels, index=values), legend.set_index("VALUE")["EVT_NAME"])


def sum_gate_rejections(tables: list[pd.DataFrame]) -> pd.DataFrame:
    """County rejection tables summed into one, by EVT 2022 class."""
    rows = pd.concat(tables, ignore_index=True)
    names = rows.drop_duplicates("evt_value").set_index("evt_value")["EVT_NAME"]
    return _rejection_table(rows.groupby("evt_value")["rejected_pixels"].sum(), names)


def _rejection_table(pixels: pd.Series, names: pd.Series) -> pd.DataFrame:
    """Rejected pixels (indexed by EVT value) as a table, named from ``names`` (also by value)."""
    table = pd.DataFrame({"evt_value": pixels.index.astype(np.int64),
                          "rejected_pixels": pixels.to_numpy(dtype=np.int64)})
    table["rejected_acres"] = (table["rejected_pixels"] * ACRES_PER_PIXEL).round(4)
    table["EVT_NAME"] = names.reindex(table["evt_value"]).to_numpy()
    return (table.sort_values(["rejected_pixels", "evt_value"], ascending=[False, True])
            .reset_index(drop=True)[REJECTION_COLUMNS])


# ── the stitch ──────────────────────────────────────────────────────────────────────────


def stitch_rasters(paths: list[Path], out: Path) -> int:
    """Mosaic same-grid county rasters: each pixel from the first county with data there.

    Returns how many pixels a later county also claimed (county polygons share borders,
    so this should be ~0). Each county is pasted into its own window of the mosaic, so
    memory is the mosaic plus one county, whatever the number of counties.
    """
    with rasterio.open(paths[0]) as first:
        nodata, dtype = first.nodata, first.dtypes[0]
        tags = first.tags()
    boxes = []
    for p in paths:
        with rasterio.open(p) as s:
            boxes.append((s.transform.c, s.transform.f, s.transform.c + s.width * PIXEL,
                          s.transform.f - s.height * PIXEL))
    west, north = min(b[0] for b in boxes), max(b[1] for b in boxes)
    east, south = max(b[2] for b in boxes), min(b[3] for b in boxes)
    grid = Grid(Affine(PIXEL, 0, west, 0, -PIXEL, north),
                (round((north - south) / PIXEL), round((east - west) / PIXEL)))
    mosaic = np.full(grid.shape, nodata, dtype=dtype)
    overlap = 0
    for p, (w, n, _, _) in zip(paths, boxes):
        col, row = (w - west) / PIXEL, (north - n) / PIXEL
        if abs(col - round(col)) > 1e-6 or abs(row - round(row)) > 1e-6:
            raise ValueError(f"{p.name} is off the grid by ({col % 1:.3f}, {row % 1:.3f}) px")
        with rasterio.open(p) as s:
            values = s.read(1)
        window = mosaic[round(row):round(row) + values.shape[0], round(col):round(col) + values.shape[1]]
        has = values != nodata
        free = window == nodata
        overlap += int((has & ~free).sum())
        window[has & free] = values[has & free]
    _write(out, mosaic, grid.transform, nodata, tags.get("description", ""))
    return overlap


TREE_COLUMNS = ["TM_ID", "PLT_CN", "STATUSCD", "TPA_UNADJ", "SPCD", "DIA", "HT", "CR"]


def donor_forest_types(vat: Path, tm_ids) -> pd.Series:
    """``FORTYPCD`` by donor ``TM_ID`` (string index), from TreeMap's VAT.

    The VAT carries ``Value`` as a float; :func:`as_id_series` turns it into the exact
    ``TM_ID`` string (TreeMap 2022's ``Value`` equals its ``TM_ID``). Its float ``PLT_CN``
    is never read.
    """
    import pyogrio

    vat_table = pyogrio.read_dataframe(vat, columns=["Value", "FORTYPCD"], read_geometry=False)
    codes = pd.Series(vat_table["FORTYPCD"].to_numpy(),
                      index=as_id_series(vat_table["Value"], column="TM_ID").to_numpy())
    return codes[codes.index.isin(set(tm_ids))]


def stitch_establishment(patches: pd.DataFrame, inputs: Inputs, out_dir: Path) -> dict:
    """Write ``establishment_tree_lists.csv`` and return the policy and its effect.

    The lists are keyed by ``(TM_ID, establishment_mode)``. The effect compares the live
    basal area and TPA of the added-back acres under their mature donors with what is
    established, AOI-wide and by mode; a patch crossing a county line counts its pixels
    in each county once. ``unestablished_donors`` lists each donor and mode with no rows, and
    the acres left with nothing to initialize from.
    """
    resolved = patches.dropna(subset=["donor_tm_id"]).rename(columns={"donor_tm_id": "TM_ID"})
    donor_modes = resolved[["TM_ID", "establishment_mode"]].drop_duplicates()
    donor_rows = read_id_csv_rows(inputs.tree_table, "TM_ID", set(donor_modes["TM_ID"]),
                                  usecols=TREE_COLUMNS)
    policy = load_establishment_policy()
    lists = scaled_establishment_lists(donor_modes, donor_rows,
                                       donor_forest_types(inputs.vat, donor_modes["TM_ID"]), policy)
    lists.to_csv(out_dir / "establishment_tree_lists.csv", index=False)
    acres = resolved.assign(acres=resolved["county_pixels"] * ACRES_PER_PIXEL)
    keys = ["TM_ID", "establishment_mode"]
    unestablished = unestablished_donors(donor_modes, lists).merge(
        acres.astype({k: object for k in keys}).groupby(keys, as_index=False)["acres"].sum(), on=keys)
    return {
        "target_age": policy.target_age,
        "density": str(policy.density),
        "stratum_modes": {f"S{k}": str(v) for k, v in sorted(policy.stratum_modes.items())},
        "donors": int(donor_modes["TM_ID"].nunique()),
        "tree_list_rows": {str(m): int(n) for m, n in lists.groupby("establishment_mode").size().items()},
        "live_effect": establishment_effect(acres, donor_rows, lists),
        "unestablished_donors": unestablished.round({"acres": 1}).to_dict("records"),
    }


SUM_KEYS = ("county_acres", "land_acres", "published_forest_acres", "hole_acres",
            "rule_accepted_before_mmu_acres", "added_back_acres",
            "dropped_by_mmu_or_no_donor_acres", "improved_forest_acres")


def aoi_patch_count(provenance: np.ndarray) -> int:
    """Added-back patches in a stitched provenance raster, each once wherever a county line cuts it.

    Summing the counties' ``patches`` would count a crossing patch once per county it touches.
    """
    return label_patches(TreeMapProvenance.added_back(provenance))[1]


def sum_county_summaries(summaries: list[dict]) -> dict:
    """The AOI totals: acres summed over counties; method status and rule from the first.

    Not ``patches``: :func:`stitch` counts them on the stitched raster (:func:`aoi_patch_count`).
    """
    first = summaries[0]
    total = {k: round(sum(s[k] for s in summaries), 1) for k in SUM_KEYS}
    total["counties"] = [f"{s['county_fips']} {s['county']}" for s in summaries]
    total["added_back_credit_acres"] = {
        m: None if first["added_back_credit_acres"][m] is None
        else round(sum(s["added_back_credit_acres"][m] for s in summaries), 1)
        for m in first["added_back_credit_acres"]}
    total["added_back_acres_by_mode"] = {
        m: round(sum(s["added_back_acres_by_mode"][m] for s in summaries), 1)
        for m in first["added_back_acres_by_mode"]}
    total["methods"] = {m: first["methods"][m]["status"] for m in first["methods"]}
    total["rule"] = first["rule"]
    if "recipe" in first:
        total["recipe"] = first["recipe"]
    if "disturbance_window" in first:
        total["disturbance_window"] = first["disturbance_window"]
    total["evt_gate"] = {"policy": first["evt_gate"]["policy"], **{
        k: round(sum(s["evt_gate"][k] for s in summaries), 1)
        for k in first["evt_gate"] if k != "policy"}}
    return total


def stitch(fips_list: list[str], out_root: Path, inputs: Inputs, name: str = AOI_NAME) -> dict:
    """Mosaic every county's rasters and sum their tables; every county must be done, under
    one recipe."""
    dirs = [county_dir(out_root, f) for f in fips_list]
    missing = [f for f, d in zip(fips_list, dirs) if not (d / "summary.json").exists()]
    if missing:
        raise ValueError(f"{len(missing)} counties have no outputs yet: {missing}")
    recipes = {json.loads((d / "summary.json").read_text()).get("recipe") for d in dirs}
    if len(recipes) > 1:
        raise ValueError(f"counties decided under different recipes: {sorted(map(str, recipes))}")
    out_dir = out_root / name
    out_dir.mkdir(parents=True, exist_ok=True)
    overlaps = {}
    for tif in sorted(p.name for p in dirs[0].glob("*.tif")):
        overlaps[tif] = stitch_rasters([d / tif for d in dirs], out_dir / tif)

    summaries = [json.loads((d / "summary.json").read_text()) for d in dirs]
    pd.json_normalize(summaries).to_csv(out_dir / "county_summaries.csv", index=False)
    patches = pd.concat([pd.read_csv(d / "establishment_patches.csv",
                                     dtype={"donor_tm_id": "string", "establishment_mode": "string"})
                         for d in dirs], ignore_index=True)
    patches.to_csv(out_dir / "establishment_patches.csv", index=False)
    sum_gate_rejections([pd.read_csv(d / GATE_REJECTIONS_CSV) for d in dirs]).to_csv(
        out_dir / GATE_REJECTIONS_CSV, index=False)
    establishment = stitch_establishment(patches, inputs, out_dir)

    total = sum_county_summaries(summaries)
    with rasterio.open(out_dir / "treemap2022_provenance.tif") as src:
        total["patches"] = aoi_patch_count(src.read(1))
    total["stitch_overlap_pixels"] = overlaps
    total["establishment"] = establishment
    (out_dir / "summary.json").write_text(json.dumps(total, indent=2))
    (out_dir / "manifest.json").write_text(json.dumps(run_manifest(total, inputs), indent=2))
    return total


def run_manifest(total: dict, inputs: Inputs) -> dict:
    """What produced the AOI outputs: the decision settings and the input paths.

    ``inputs.obata`` is the Obata raster the recipe read (add_back_ids reads it from here),
    whichever flag or region file supplied it.
    """
    read = {k: v for k, v in vars(inputs).items() if k not in OBATA_INPUT.values()}
    read["obata"] = inputs.obata_for(Recipe(total["recipe"]))
    return {"counties": total["counties"], "recipe": total.get("recipe"), "rule": total["rule"],
            "disturbance_window": total.get("disturbance_window"),
            "evt_gate": total["evt_gate"]["policy"], "methods": total["methods"],
            "inputs": {k: _logged(v) for k, v in read.items()}}


# ── holes before and after ──────────────────────────────────────────────────────────────

PROVENANCE_TIF = "treemap2022_provenance.tif"
STRATA_TIF = "bookend_strata.tif"
HOLES_TABLE = "holes_by_county_zone_stratum.csv"
HOLE_KEYS = ["county", "zone", "stratum", "recipe"]
HOLE_COUNTS = ["before_px", "added_px", "remaining_px"]
NO_ZONE = "none"
BAND_ROWS = 2048


def recipe_root(out_root: Path, recipe: Recipe) -> Path:
    """The folder a recipe's counties and mosaic go in: recipes never share one."""
    return out_root / str(recipe)


def hole_masks(provenance: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The holes TreeMap left (provenance 2, 3 or 4) and those still left (3)."""
    before = np.isin(provenance, (TreeMapProvenance.ADDED_BACK, TreeMapProvenance.UNMAPPED_LAND,
                                  TreeMapProvenance.ADDED_BACK_YOUNG))
    return before, provenance == TreeMapProvenance.UNMAPPED_LAND


def hole_pixels(provenance: Mapping[Recipe, np.ndarray], strata: np.ndarray, county: np.ndarray,
                zone: np.ndarray) -> pd.DataFrame:
    """Hole pixels before, added back and remaining, by county, zone, stratum and recipe.

    ``county`` and ``zone`` are integer ids per pixel (uint16). Every recipe must see the same
    holes before: TreeMap and LANDFIRE 2022 decide them, not the recipe.
    """
    holes, frames = None, []
    for recipe, prov in provenance.items():
        before, after = hole_masks(prov)
        if holes is None:
            holes = before
        elif not np.array_equal(before, holes):
            raise ValueError(f"the recipes disagree on the holes before: {recipe} differs from "
                             f"{next(iter(provenance))}")
        key = ((county[before].astype(np.int64) << 24) | (zone[before].astype(np.int64) << 8)
               | strata[before].astype(np.int64))
        keys, inverse, before_px = np.unique(key, return_inverse=True, return_counts=True)
        remaining_px = np.bincount(inverse, weights=after[before], minlength=len(keys)).astype(np.int64)
        frames.append(pd.DataFrame({
            "county": keys >> 24, "zone": (keys >> 8) & 0xFFFF, "stratum": keys & 0xFF,
            "recipe": str(recipe), "before_px": before_px, "added_px": before_px - remaining_px,
            "remaining_px": remaining_px}))
    return pd.concat(frames, ignore_index=True)


def hole_table(bands: list[pd.DataFrame], fips_list: list[str],
               zone_labels: Mapping[int, str]) -> pd.DataFrame:
    """Band counts summed into acres; county id ``i`` is ``fips_list[i - 1]``, zone 0 none."""
    total = pd.concat(bands).groupby(HOLE_KEYS, sort=True)[HOLE_COUNTS].sum().reset_index()
    names = np.array(["outside", *fips_list], dtype=object)
    table = pd.DataFrame({
        "county_fips": names[total["county"].to_numpy()],
        "zone": [NO_ZONE if z == 0 else zone_labels.get(z, str(z)) for z in total["zone"]],
        "stratum": "S" + total["stratum"].astype(str),
        "recipe": total["recipe"]})
    for count in HOLE_COUNTS:
        table[count.replace("_px", "_acres")] = (total[count] * ACRES_PER_PIXEL).round(4)
    return table


def _county_ids(counties: Path, fips_list: list[str]):
    """``(geometry, id)`` per county, id ``i + 1`` for ``fips_list[i]``, the first county last so
    it wins a shared border pixel, as in the stitch."""
    import geopandas as gpd

    wanted = ", ".join(f"'{f}'" for f in fips_list)
    rows = gpd.read_file(counties, where=f"ADMIN_FIPS IN ({wanted})").to_crs(5070)
    geoms = rows.dissolve("ADMIN_FIPS").geometry
    return [(geoms[f], i) for i, f in reversed(list(enumerate(fips_list, 1))) if f in geoms.index]


def compare_runs(runs: Mapping[Recipe, Path], counties: Path, fips_list: list[str], out_dir: Path,
                 *, zones: Path | None, zone_labels: Mapping[int, str] | None = None,
                 band_rows: int = BAND_ROWS) -> dict:
    """Holes before and after each recipe's stitched run, as rasters and a table (module doc).

    The runs must share one grid: the same counties stitched. Returns the acres per recipe.
    """
    grids = {}
    for recipe, run in runs.items():
        with rasterio.open(run / PROVENANCE_TIF) as src:
            grids[str(recipe)] = (tuple(src.transform)[:6], src.shape)
    if len(set(grids.values())) > 1:
        raise ValueError(f"the runs are not on one grid: {grids}")
    (transform, (height, width)), = set(grids.values())
    transform = Affine(*transform)
    county_shapes = _county_ids(counties, fips_list)
    first = next(iter(runs))
    before = np.full((height, width), OUTSIDE, dtype=np.uint8)
    after = {r: np.full((height, width), OUTSIDE, dtype=np.uint8) for r in runs}
    bands = []
    for row0 in range(0, height, band_rows):
        rows = min(band_rows, height - row0)
        window = Window(0, row0, width, rows)
        band = Grid(transform * Affine.translation(0, row0), (rows, width))
        prov = {}
        for recipe, run in runs.items():
            with rasterio.open(run / PROVENANCE_TIF) as src:
                prov[recipe] = src.read(1, window=window)
        with rasterio.open(runs[first] / STRATA_TIF) as src:
            strata = src.read(1, window=window)
        county = features.rasterize(county_shapes, out_shape=band.shape, transform=band.transform,
                                    fill=0, dtype="uint16")
        zone = (np.zeros(band.shape, dtype=np.uint16) if zones is None
                else read_on_grid(zones, band, fill=0).astype(np.uint16))
        bands.append(hole_pixels(prov, strata, county, zone))
        for recipe, p in prov.items():
            b, a = hole_masks(p)
            inside = p != OUTSIDE
            if recipe == first:
                before[row0:row0 + rows][inside] = b[inside]
            after[recipe][row0:row0 + rows][inside] = a[inside]

    out_dir.mkdir(parents=True, exist_ok=True)
    _write(out_dir / "holes_before.tif", before, transform, OUTSIDE,
           "1 a TreeMap 2022 hole (provenance 2, 3 or 4), 0 not a hole")
    for recipe, mask in after.items():
        _write(out_dir / f"holes_after_{recipe}.tif", mask, transform, OUTSIDE,
               f"1 a hole {recipe} leaves unmapped (provenance 3), 0 not a hole")
    hole_table(bands, fips_list, zone_labels or {}).to_csv(out_dir / HOLES_TABLE, index=False)
    sums = pd.concat(bands).groupby("recipe")[HOLE_COUNTS].sum()
    total = {str(r): {c.replace("_px", "_acres"): round(float(sums.loc[str(r), c]) * ACRES_PER_PIXEL, 1)
                      for c in HOLE_COUNTS} for r in runs}
    (out_dir / "holes_summary.json").write_text(json.dumps(
        {"recipes": total, "runs": {str(r): str(p) for r, p in runs.items()},
         "zones": None if zones is None else str(zones), "counties": len(fips_list)}, indent=2))
    return total


# ── a set of counties or a state ────────────────────────────────────────────────────────

RUN_LOG = "run_log.jsonl"
BIG_COUNTY_PX = 20_000_000   # run alone: Monroe FL's grid (the Keys) is 47M px, the next 10.5M


def state_counties(counties: Path, state: str) -> list[str]:
    """Every county FIPS of ``state`` (postal code or state FIPS), sorted."""
    import pyogrio

    if not re.fullmatch(r"[A-Za-z]{2}|\d{2}", state):
        raise ValueError(f"state {state!r} is neither a postal code nor a state FIPS")
    column = "STATE_FIPS" if state.isdigit() else "STATE"
    # OGR ignores fields left out of ``columns``, the filter's own included.
    table = pyogrio.read_dataframe(counties, columns=["ADMIN_FIPS", column], read_geometry=False,
                                   where=f"{column} = '{state.upper()}'")
    if table.empty:
        raise ValueError(f"no counties for state {state!r} in {counties}")
    return sorted(table["ADMIN_FIPS"].astype(str).unique())


def county_grid_pixels(counties: Path, fips_list: list[str]) -> dict[str, int]:
    """Each county's padded grid size in pixels, at most one pixel more each way than
    :func:`county_grid` snaps to; it orders the runs and finds the counties to run alone."""
    import geopandas as gpd

    wanted = ", ".join(f"'{f}'" for f in fips_list)
    rows = gpd.read_file(counties, where=f"ADMIN_FIPS IN ({wanted})").to_crs(5070)
    bounds = rows.dissolve("ADMIN_FIPS").bounds
    width = np.ceil((bounds["maxx"] - bounds["minx"]) / PIXEL) + 1 + 2 * PAD_PX
    height = np.ceil((bounds["maxy"] - bounds["miny"]) / PIXEL) + 1 + 2 * PAD_PX
    return {str(f): int(w * h) for f, w, h in zip(bounds.index, width, height)}


def run_batches(sizes: Mapping[str, int], big_px: int = BIG_COUNTY_PX) -> tuple[list[str], list[str]]:
    """The counties to run one at a time and the rest, each largest grid first."""
    order = sorted(sizes, key=lambda f: -sizes[f])
    return [f for f in order if sizes[f] >= big_px], [f for f in order if sizes[f] < big_px]


def log_run(out_root: Path, record: dict) -> None:
    out_root.mkdir(parents=True, exist_ok=True)
    with (out_root / RUN_LOG).open("a") as fh:
        fh.write(json.dumps(record) + "\n")


def done_counties(out_root: Path, recipe: Recipe, obata: Path | None) -> set[str]:
    """Counties a run under ``recipe`` logged ok from the ``obata`` raster, whose outputs are
    still there; one decided from another Obata raster (or before runs logged it) reruns."""
    log = out_root / RUN_LOG
    if not log.exists():
        return set()
    rows = [json.loads(line) for line in log.read_text().splitlines() if line.strip()]
    return {r["fips"] for r in rows if r["status"] == "ok" and r.get("recipe") == str(recipe)
            and r.get("obata", UNLOGGED) == _logged(obata)
            and (county_dir(out_root, r["fips"]) / "summary.json").exists()}


UNLOGGED = object()   # a run log record from before runs logged their Obata raster


def _logged(path: Path | None) -> str | None:
    """A path as the run log and the manifest record it."""
    return None if path is None else str(path)


def peak_rss_gb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024 ** 2


def run_county(fips: str, recipe: Recipe, inputs: Inputs, out_root: Path, **options) -> dict:
    """One county, its wall time and peak memory, or its traceback; never raises."""
    t = time.perf_counter()
    record: dict = {"fips": fips, "recipe": str(recipe), "obata": _logged(inputs.obata_for(recipe))}
    try:
        s = improve_county(fips, inputs, out_root, recipe=recipe, **options)
        record.update(status="ok", added_back_acres=s["added_back_acres"], patches=s["patches"],
                      pad_px=s["pad_px"])
    except Exception:
        record.update(status="error", error=traceback.format_exc())
    record.update(seconds=round(time.perf_counter() - t, 1), peak_rss_gb=round(peak_rss_gb(), 3))
    return record


def run_counties(fips_list: list[str], recipe: Recipe, inputs: Inputs, out_root: Path, *,
                 workers: int, sizes: Mapping[str, int], **options) -> list[dict]:
    """The counties not yet done, each in a fresh process, logged to ``run_log.jsonl``."""
    done = done_counties(out_root, recipe, inputs.obata_for(recipe))
    big, rest = run_batches({f: sizes[f] for f in fips_list if f not in done})
    records = []
    for batch, n in ((big, 1), (rest, workers)):
        if not batch:
            continue
        with ProcessPoolExecutor(max_workers=n, max_tasks_per_child=1) as pool:
            futures = {pool.submit(run_county, f, recipe, inputs, out_root, **options): f
                       for f in batch}
            for future in as_completed(futures):
                record = future.result() | {"grid_px": sizes[futures[future]]}
                log_run(out_root, record)
                print(f"{record['fips']} {record['status']:<5} {record['seconds']:>7.1f} s "
                      f"{record['peak_rss_gb']:>6.2f} GB {record['grid_px'] / 1e6:6.1f}M px",
                      flush=True)
                records.append(record)
    return records


def stitch_name(state: str | None, counties: list[str]) -> str:
    return f"{state.lower()}_statewide" if state else f"aoi_{len(counties)}county"


def check_stitched(out_dir: Path, inputs: Inputs) -> dict:
    """The mosaic against its sources: published pixels == TreeMap, raster acres == summary."""
    with rasterio.open(out_dir / "treemap2022_published.tif") as src:
        published = src.read(1)
        grid, nodata = Grid(src.transform, (src.height, src.width)), src.nodata
    treemap = read_on_grid(inputs.treemap, grid, fill=nodata)
    has = published != nodata
    record: dict = {"published_px": int(has.sum()),
                    "published_differs_from_treemap_px": int((published[has] != treemap[has]).sum())}
    del published, treemap, has
    with rasterio.open(out_dir / "treemap2022_provenance.tif") as src:
        counts = np.bincount(src.read(1).ravel(), minlength=256)
    acres = {code.name.lower(): round(float(counts[code]) * ACRES_PER_PIXEL, 1)
             for code in TreeMapProvenance}
    summary = json.loads((out_dir / "summary.json").read_text())
    record.update(provenance_acres=acres, summary_added_back_acres=summary["added_back_acres"],
                  raster_added_back_acres=round(acres["added_back"] + acres["added_back_young"], 1))
    (out_dir / "check.json").write_text(json.dumps(record, indent=2))
    return record


def missing_inputs(recipes: Sequence[Recipe], inputs: Inputs) -> list[str]:
    """What ``recipes`` read that is not there: a flag never given, or a file not on disk."""
    scene = [str(r) for r in recipes if r.obata is ObataCoverage.SCENE]
    flags = [f"--obata-tif (recipes {', '.join(scene)})"] if scene and inputs.obata is None else []
    zoned = any(r.hole_model is HoleModel.ZONES for r in recipes)
    paths = [inputs.scored, inputs.model, inputs.ownership, inputs.hansen,
             *dict.fromkeys(inputs.obata_for(r) for r in recipes),
             *((inputs.zones, inputs.zone_table, inputs.zone_scored) if zoned else ())]
    return flags + [str(p) for p in paths if p is not None and not p.exists()]


def ignored_flags(recipes: Sequence[Recipe], inputs: Inputs) -> list[str]:
    """Flags given that no selected recipe reads."""
    if inputs.obata is None or any(r.obata is ObataCoverage.SCENE for r in recipes):
        return []
    return [f"--obata-tif (recipe {', '.join(map(str, recipes))} reads the region's obata.tif)"]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--recipe", dest="recipes", type=Recipe, nargs="+", default=[Recipe.V4],
                        choices=list(Recipe), metavar="RECIPE",
                        help="the add-back decision: rule, EVT gate, window and minimum patch "
                             f"area; one or more of {', '.join(Recipe)} (default: v4)")
    where = parser.add_mutually_exclusive_group()
    where.add_argument("--counties", nargs="+", help="county FIPS codes")
    where.add_argument("--state", help="every county of a state, by postal code or FIPS (FL, 12)")
    parser.add_argument("--region-dir", type=Path, required=True,
                        help="the state's prepared inputs (region_inputs writes them)")
    parser.add_argument("--obata-tif", type=Path, default=None,
                        help="geepipe lastDist on the TreeMap grid, for v1-v4 (it reads 0 off its "
                             "scene); v5 reads the region's obata.tif")
    parser.add_argument("--hansen-tif", type=Path, default=None,
                        help="override the region's hansen.tif")
    parser.add_argument("--data-root", type=Path, default=DATA_ROOT,
                        help="TreeMap, LANDFIRE and the counties under it (default: /mnt/d)")
    parser.add_argument("--out-root", type=Path, default=OUT_ROOT,
                        help="each recipe runs in <out-root>/<recipe>/")
    parser.add_argument("--ownership-scope", type=OwnershipRepairScope,
                        default=OwnershipRepairScope.ALL_FOREST, choices=list(OwnershipRepairScope))
    parser.add_argument("--stitch-name", default=None,
                        help="folder under --out-root for the mosaic "
                             "(default: <state>_statewide or aoi_<n>county)")
    parser.add_argument("--stage", type=Stage, default=Stage.ALL, choices=list(Stage))
    parser.add_argument("--workers", type=int, default=4, help="counties run at once")
    return parser.parse_args(argv)


def main() -> None:
    args = parse_args()
    if not (args.state or args.counties):
        raise SystemExit("name the area to repair: --counties FIPS [FIPS ...] or --state FL "
                         "(there is no default area)")
    shared = Inputs.at(args.data_root)
    inputs = Inputs.for_region(args.region_dir, obata=args.obata_tif, hansen=args.hansen_tif,
                               **{name: getattr(shared, name) for name in SHARED_SOURCES})
    absent = missing_inputs(args.recipes, inputs)
    if absent:
        raise SystemExit(f"missing inputs (run region_inputs first): {absent}")
    for flag in ignored_flags(args.recipes, inputs):
        print(f"ignored: {flag}", file=sys.stderr)
    fips = state_counties(inputs.counties, args.state) if args.state else (
        args.counties)
    name = args.stitch_name or stitch_name(args.state, fips)
    for recipe in args.recipes:
        root = recipe_root(args.out_root, recipe)
        if args.stage in (Stage.ALL, Stage.COUNTIES):
            runs = run_counties(fips, recipe, inputs, root, workers=args.workers,
                                sizes=county_grid_pixels(inputs.counties, fips),
                                scope=args.ownership_scope)
            failed = [r["fips"] for r in runs if r["status"] != "ok"]
            if failed:
                raise SystemExit(f"{len(failed)} counties failed, see {root / RUN_LOG}: {failed}")
        if args.stage in (Stage.ALL, Stage.STITCH):
            total = stitch(fips, root, inputs, name)
            print(json.dumps({k: total[k] for k in ("recipe", "added_back_acres",
                                                    "improved_forest_acres",
                                                    "published_forest_acres", "patches")}, indent=2))
        if args.stage in (Stage.ALL, Stage.CHECK):
            print(json.dumps(check_stitched(root / name, inputs), indent=2))
    if args.stage in (Stage.ALL, Stage.COMPARE):
        region = Region(args.region_dir)
        total = compare_runs({r: recipe_root(args.out_root, r) / name for r in args.recipes},
                             inputs.counties, fips, args.out_root / "compare" / name,
                             zones=region.zones if region.zones.exists() else None,
                             zone_labels=region.zone_labels())
        print(json.dumps(total, indent=2))


if __name__ == "__main__":
    main()
