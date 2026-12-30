# ARTEMIS

Landscape forest-management simulation for the Eastern US: FVS grows every stand under every
management option it is allowed, and a simulated annealer picks one option per stand so
harvest volume follows observed TPO levels per owner group.

## Language

### The landscape

**Management unit**:
The land that carries one management decision: one or more pieces LETO gives one ID.
_Avoid_: Stand (FVS's word for the same object; use it only when naming an FVS input)

**Owner class**:
One of the seven forest classes of the NWOS ownership raster (Harris et al. 2025, RDS-2025-0045):
family, corporate, tribal, federal, state, local, unknown. The authority on the land's status.
_Avoid_: Ownership type, owner group, LETO owner code

**Timberland**:
Forest whose plot's dominant condition is forest land of site class 1–6, and whose forest type is
not a non-timber forest type. An add-back is judged by its neighbour plot. Ownership never decides it.
_Avoid_: Productive forest, commercial forest, eligible forest

**Non-timberland**:
Forest that is not timberland. It stays in the vegetation and grows, but its management units take
only `no_management` and never count toward harvest. Riparian zones are grow-only too, and win
where the two overlap.
_Avoid_: Grow-only forest (riparian zones also only grow), reserved forest (FIA's reserved status is a land status; ARTEMIS reads land status from owner class), non-forest

**Non-timber forest type**:
A forest type that is never timberland whatever its site class: mangrove, melaleuca, palms.
_Avoid_: Non-commercial type

**Owner group**:
One of the three groups the TPO harvest reports budget in — Private, Federal (NF), Other
public. Several owner classes charge against one owner group.

**Riparian zone**:
Streamside area a management unit falls in, which may only grow. Structural, never a
weighted preference.
_Avoid_: SMZ, buffer (both name the same thing in source data)

### Raster repair

**Hole**:
A TreeMap 2022 land pixel with no plot, because LANDFIRE did not call it forest.
_Avoid_: Gap, missing pixel

**Hole method**:
One way of proposing holes as forest: bookends (LANDFIRE 2016/2024 with the hole model),
Obata or Hansen. Each is calibrated per region, normally a state.
_Avoid_: Add-back method, detector

**Hole model**:
The bookends' AlphaEarth classifier, fitted per region (or per zone within it).

**Add-back**:
Holes accepted as forest by agreement among the hole methods.
_Avoid_: Recovered forest

**Neighbour plot**:
The most common TreeMap plot around an add-back patch; it gives the patch its forest type.
_Avoid_: Donor (ambiguous with the young plot)

**Young plot**:
A real FIA plot of the neighbour plot's forest type and the pixel's stand age; its trees are the pixel's.
_Avoid_: Donor, profile stand

**Young-plot library**:
The young plots a pixel can match: TreeMap's own AL/FL/GA plots, by forest type and FIA-measured `STDAGE`.
_Avoid_: Library (unqualified; the trajectory library is FVS output)

**Stale stand**:
A published TreeMap pixel whose plot predates a harvest Landsat dates: trees on cut ground.

**Cut year**:
The year a detector (Obata, Hansen or LANDFIRE disturbance) dates a pixel's stand-replacing harvest.
_Avoid_: Disturbance year (detectors also date burns, thins and site prep)

**Stand age**:
Years since establishment, as of 2022. Establishment is the year after the cut year.
_Avoid_: Age (unqualified), years since cut

**Age source**:
What set a pixel's stand age: a detector's cut year, or its bookend stratum's median.

### Initial state

**Parent stand**:
One LETO segment: contiguous, similar pixels under one owner class, before the riparian and
county splits; a segment's non-timberland pixels are a parent stand of their own. Its pieces
are management units.
_Avoid_: Segment, SEG

**Donor plot**:
An FIA plot whose TreeMap pixels fall inside a parent stand, weighted by its share of them.
_Avoid_: Donor (unqualified; the neighbour plot and the young plot are not donor plots)

**Representative plot**:
A management unit's largest donor plot, once its parent stands' donor weights are combined by
acreage. Under the plot layout, the unit runs on it.

**Proximity group**:
Small parent stands near each other that LETO gives one ID without changing their geometry.
_Avoid_: BIO_MU, biological unit

**Speckle**:
A management unit under the minimum unit area once LETO has split parent stands; ARTEMIS
merges it into a neighbour.
_Avoid_: Sliver, salt and pepper

### Management

**Prescription**:
A named silvicultural pattern, meaning the ordered harvest entries and their intensities,
that a management unit may be assigned.
_Avoid_: Regime (except in *regime library*), treatment, scenario

**Rotation age**:
The stand age at which a prescription takes its regeneration harvest. Pine cuts at 25 or 40,
hardwood at 60 or 80. Separate from the offset, which delays when the prescription starts.

**Commercial thin**:
A harvest entry that removes merchantable stems inside a diameter window and leaves the stand
growing. The only kind of thin ARTEMIS models.
_Avoid_: Pre-commercial thin, retention harvest (neither is modelled)

**Regeneration harvest**:
A harvest entry that removes the stand and restarts it at age 0 from an imputed tree list.
_Avoid_: Clearcut (same thing; use it in prose, not as a config name)

**Prescription family**:
The kind of management a prescription is, by its harvest entries: no management (none), commercial
thin (commercial thins and no regeneration harvest, selection included), or regeneration harvest
(any regeneration harvest). A riparian unit counts as no management whatever its prescription.
_Avoid_: Regime type, treatment class, management type

**Regime library**:
The prescriptions an owner class may choose among. `no_management` is always in it.
_Avoid_: Menu, eligible set, library (unqualified; the trajectory library is FVS output)

**Offset**:
Whole years by which a prescription's first entry is delayed, carrying every later entry with
it. A separate axis from the prescription, never part of its name. Diaz et al. used 5, 10 and
15 years; ARTEMIS's grid is under review.
_Avoid_: Delay, timing shift

**Trajectory**:
What FVS produces for one prescription at one offset on one donor plot: the stand's state
every cycle over the horizon.

**Trajectory library**:
Every trajectory, precomputed, so scheduling is arithmetic rather than another FVS run.

### The pipeline

**Run**:
One landscape (a set of counties) taken through every stage, kept in one folder.
_Avoid_: Raster-repair run

**Stage**:
One step of a run that reads only what earlier stages left in the run, and the region inputs.
LETO's stages initialise the state (repair, veg, ca, inventory); ARTEMIS's project and
schedule it (library, schedule, outputs).
_Avoid_: Step, phase

**FVS run**:
One execution of FVS on one keyfile. Many management units can share one FVS run.
_Avoid_: Run (unqualified), simulation

**Region inputs**:
What every run in one region reads, built once per region (normally a state): its FIA extract,
hydrography, calibrated hole methods, ownership, and its county repairs. They are kept in the
region folder.
_Avoid_: Inputs (unqualified)
