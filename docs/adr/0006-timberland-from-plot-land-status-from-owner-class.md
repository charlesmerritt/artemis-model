# Timberland is judged by the plot; land status is left to the owner class

**Status:** accepted, 2026-11-19. Comes from a review of South Florida, where TreeMap 2022 counts
mangrove swamp in Everglades National Park and Big Cypress as forest.

## Context

FIA defines timberland as forest land (`COND_STATUS_CD = 1`) that is not reserved
(`RESERVCD = 0`) and that can grow at least 20 ft³/ac/yr (`SITECLCD` 1–6). ARTEMIS has no such
test, and the LANDFIRE EVT gate marks every South Florida wetland woodland eligible, mangrove
included. In Collier, Miami-Dade and Monroe, TreeMap counts 315k acres of Mangrove (FORTYPCD 982).
Every one of its donor plots is site class 7, and none is timberland.

A TreeMap pixel carries the plot imputed onto it, not a plot measured on it. Run on donor plots,
FIA's reserved test marks 821k acres of family and corporate land in Florida as reserved, because
reserved plots from parks were imputed onto private land. Reserved status describes the land,
not the stand.

## Decision

A pixel is timberland when its plot's dominant condition (LETO's: the largest forest
condition by `CONDPROP_UNADJ`, with `CONDID` breaking ties) has site class 1–6, and its forest type is not on the
non-timber forest type list (982 Mangrove, 992 Melaleuca, 983 Palms). For an add-back, the plot
is its neighbour plot, so the result follows the spatial pattern the add-back was given. A
pixel's plot with no COND row, no forest condition or no site class stops the run, naming its
CNs. Under `all_forest` such a plot is only listed, as before.

`RESERVCD` is not used. The land's status comes from the owner class (the NWOS / Harris
raster), through each owner class's regime library. Federal land is not treated as reserved,
because the Harris raster has one federal class for national parks and national forests alike,
and the Federal (NF) TPO owner group budgets national-forest harvest.

Forest that is not timberland stays forest. LETO segments as it always has; then each parent
stand's non-timberland cells become a parent stand of their own, before the riparian split. A
split on geometry alone would let a non-timberland piece run on its parent's timberland plot,
or a timberland piece on a mangrove plot; on cells, each kind gets its own donor plots. A
non-timberland piece is unit class
`non_timberland`: it grows, it takes only `no_management`, and it never counts toward harvest.
Where a piece is both riparian and non-timberland, riparian wins. A speckle follows the riparian
rule: a non-timberland speckle never joins a managed unit, and a managed speckle may join a
non-timberland one as a last resort. Since both only grow, a riparian or non-timberland speckle
may join the other grow-only class, and a non-timberland speckle that still cannot merge is
kept, not deleted (#187): it is real forest, and no merge makes it harvestable.

The rule is a config policy, `forest_eligibility: all_forest | timberland`, set to `timberland`
for new runs. `all_forest` reproduces runs made before this ADR.

## Considered options

- **FIA's rule literally, everything from the donor plot.** Rejected because it treats reserved
  status as a property of the imputed plot (the 821k private acres).
- **Reserved status from a protected-areas layer (PAD-US GAP 1–2).** Rejected: the owner class
  is the one authority on land status, and this would add a second ownership source.
- **Removing non-timberland from the forest raster.** Rejected: FIA counts it as forest land,
  and removing it would erase about 2M acres from the vegetation and carbon maps.

## Consequences

About 225k acres of federal cypress (609) in South Florida is still timberland, so whether it is
harvested is up to the federal regime library. That is a separate question. The statewide
Florida LETO and FVS run is redone into a new run folder, with `fl_v4_statewide_leto` kept as
the `all_forest` baseline.
