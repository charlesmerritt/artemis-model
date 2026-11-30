"""
TPO harvest targets from the NRUM data download, at the levels Amendment A scores.

`docs/architecture/statewide-scheduling.md` §0 (Amendment A, adopted 2026-11-30): in the East,
NRUM's county owner split is the county's FIA survey unit's, prorated from FIA removals, so a
county's owner groups are not a measurement. What is measured is a **county total** (all
owners) and an **owner-group total per survey unit**. This module builds exactly those rows,
plus state rows so the gap between the levels is a known quantity:

    uv run python -m pipeline.s3_management.tpo_nrum --state 12 --out config/tpo_targets_fl.csv

The source is `County Production` in `TPO_NRUM_Data_Download/<State>/<State>_<year>.xlsx`
(R2, `SOURCE.md`). ``MCFVOL`` is thousand cubic feet. Roundwood is ``REMCLASSCD`` 1; DOE
residential fuelwood (``REMCLASSCD`` 4) is statewide only and excluded. A county with no row
in a survey year harvested nothing that year: it counts as zero in the period mean.
"""

from __future__ import annotations

import argparse
import sqlite3
from collections.abc import Iterable, Mapping
from enum import Enum
from pathlib import Path

import pandas as pd

ROUNDWOOD = 1
OWNER_GROUP = {1: "Federal (NF)", 2: "Other public", 3: "Private", 4: "Private"}
GROUPS = ("Federal (NF)", "Other public", "Private")
ALL_OWNERS = "All owners"
COLUMNS = ("level", "state_fips", "unitcd", "county_fips", "owner_group", "period",
           "cuft_per_year", "source", "source_table", "derivation")


# FIA and NRUM still key counties renamed since by their old FIPS; the stands carry Census's
# current code. Dade County became Miami-Dade (12025 -> 12086) in 1997.
FIPS_RENAMED = {"12025": "12086"}


def current_fips(fips: str) -> str:
    return FIPS_RENAMED.get(fips, fips)


class Level(Enum):
    COUNTY = "county"              # one county, all owners: what mills report by origin
    SURVEY_UNIT = "survey_unit"    # one FIA survey unit, one owner group
    STATE = "state"                # the state, one owner group: reconciliation only


class SourceSet(Enum):
    """Which ``SOURCECD`` the target counts (design §3.3 q4)."""
    ALL_SOURCES = "all_sources"        # growing stock and non-growing stock: the workbook's
    GROWING_STOCK = "growing_stock"    # sawtimber and poletimber growing stock (1, 2)

    @property
    def codes(self) -> tuple[int, ...] | None:
        return None if self is SourceSet.ALL_SOURCES else (1, 2)


class Period(Enum):
    Y2013_2024 = "2013_2024"
    Y2022 = "2022"

    @property
    def years(self) -> tuple[int, int]:
        first, _, last = self.value.partition("_")
        return int(first), int(last or first)


def roundwood(production: pd.DataFrame, sources: SourceSet) -> pd.DataFrame:
    """County roundwood rows, in cubic feet, keyed by 5-digit county FIPS."""
    d = production[(production["REMCLASSCD"] == ROUNDWOOD) & (production["COUNTYCD"] > 0)]
    if sources.codes is not None:
        d = d[d["SOURCECD"].isin(sources.codes)]
    unknown = set(d["OWNCD"]) - set(OWNER_GROUP)
    if unknown:
        raise ValueError(f"County Production carries owner codes {sorted(unknown)} with no group")
    return pd.DataFrame({
        "year": d["YEAR"].astype(int),
        "county_fips": [current_fips(f"{s:02d}{c:03d}")
                        for s, c in zip(d["STATECD"], d["COUNTYCD"])],
        "owner_group": d["OWNCD"].map(OWNER_GROUP),
        "cuft": d["MCFVOL"].astype(float) * 1000.0,
    })


def target_table(production: pd.DataFrame, units: Mapping[str, str], period: Period,
                 sources: SourceSet, survey_years: Iterable[int]) -> pd.DataFrame:
    """Rows at every :class:`Level`: annual cuft averaged over the period's survey years.

    ``units`` maps every county FIPS in the state to its FIA survey unit (FIADB ``COUNTY``).
    """
    first, last = period.years
    years = sorted(y for y in survey_years if first <= y <= last)
    if not years:
        raise ValueError(f"no survey year falls in {period.value}")
    rw = roundwood(production, sources)
    rw = rw[rw["year"].isin(years)]
    stray = sorted(set(rw["county_fips"]) - set(units))
    if stray:
        raise ValueError(f"TPO counties {stray} are not in the survey-unit map")
    rw = rw.assign(unitcd=rw["county_fips"].map(units))
    n = len(years)
    state = next(iter(units))[:2]

    def mean(keys: list[str], index: pd.Index) -> pd.Series:
        return rw.groupby(keys)["cuft"].sum().div(n).reindex(index, fill_value=0.0)

    county_ix = pd.Index(sorted(units), name="county_fips")
    unit_ix = pd.MultiIndex.from_product([sorted(set(units.values())), GROUPS],
                                         names=["unitcd", "owner_group"])
    group_ix = pd.Index(GROUPS, name="owner_group")
    county = mean(["county_fips"], county_ix).reset_index(name="cuft_per_year")
    county = county.assign(level=Level.COUNTY.value, owner_group=ALL_OWNERS,
                           unitcd=county["county_fips"].map(units))
    unit = mean(["unitcd", "owner_group"], unit_ix).reset_index(name="cuft_per_year")
    unit = unit.assign(level=Level.SURVEY_UNIT.value, county_fips=None)
    st = mean(["owner_group"], group_ix).reset_index(name="cuft_per_year")
    st = st.assign(level=Level.STATE.value, county_fips=None, unitcd=None)
    out = pd.concat([county, unit, st], ignore_index=True).assign(
        state_fips=state, period=period.value,
        source=f"NRUM TPO data download, survey years {','.join(map(str, years))}",
        source_table=f"County Production, REMCLASSCD 1, {sources.value}",
        derivation="source")
    return out[list(COLUMNS)]


def load_targets(path: Path) -> pd.DataFrame:
    """The target table, FIPS and unit codes kept as strings."""
    return pd.read_csv(path, dtype={"state_fips": str, "unitcd": str, "county_fips": str})


def unit_caps(targets: pd.DataFrame, unitcd: str, period: Period,
              cycle_years: int) -> dict[str, dict[str, float]]:
    """One survey unit's per-cycle targets in the annealer's dimensions.

    ``county``: the unit's county totals; ``owner_group``: the unit's owner totals;
    ``total``: their sum. Scoring both inside one unit is Amendment A's objective, and
    no term reaches another unit.
    """
    t = targets[(targets["period"] == period.value) & (targets["unitcd"] == unitcd)]
    county = t[t["level"] == Level.COUNTY.value]
    owner = t[t["level"] == Level.SURVEY_UNIT.value]
    if county.empty or owner.empty:
        raise ValueError(f"no {period.value} targets for survey unit {unitcd}")
    per_cycle = lambda s: {k: float(v) * cycle_years for k, v in s.items()}  # noqa: E731
    return {
        "county": per_cycle(dict(zip(county["county_fips"], county["cuft_per_year"]))),
        "owner_group": per_cycle(dict(zip(owner["owner_group"], owner["cuft_per_year"]))),
        "total": {"": float(county["cuft_per_year"].sum()) * cycle_years},
    }


def survey_units(fiadb: Path, statecd: int) -> dict[str, str]:
    """County FIPS -> FIA survey unit, from FIADB's ``COUNTY`` table."""
    with sqlite3.connect(f"file:{fiadb}?mode=ro", uri=True) as con:
        rows = con.execute("SELECT COUNTYCD, UNITCD FROM COUNTY WHERE STATECD = ?",
                           (statecd,)).fetchall()
    if not rows:
        raise ValueError(f"FIADB COUNTY has no rows for state {statecd}")
    return {current_fips(f"{statecd:02d}{c:03d}"): str(u) for c, u in rows}


def read_production(state_dir: Path) -> tuple[pd.DataFrame, list[int]]:
    """Every survey year's County Production in ``state_dir``, and the years present."""
    frames, years = [], []
    for path in sorted(state_dir.glob("*_[12][0-9][0-9][0-9].xlsx")):
        years.append(int(path.stem.rsplit("_", 1)[1]))
        frames.append(pd.read_excel(path, sheet_name="County Production",
                                    usecols=["STATECD", "COUNTYCD", "YEAR", "OWNCD",
                                             "REMCLASSCD", "SOURCECD", "MCFVOL"]))
    if not frames:
        raise FileNotFoundError(f"no <State>_<year>.xlsx under {state_dir}")
    return pd.concat(frames, ignore_index=True), years


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[1])
    p.add_argument("--state", type=int, required=True, help="state FIPS, e.g. 12")
    p.add_argument("--nrum-dir", type=Path, required=True,
                   help="TPO_NRUM_Data_Download/<State>/ (the per-year workbooks)")
    p.add_argument("--fiadb", type=Path, required=True)
    p.add_argument("--sources", type=SourceSet, default=SourceSet.ALL_SOURCES)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args(argv)
    production, years = read_production(a.nrum_dir)
    units = survey_units(a.fiadb, a.state)
    table = pd.concat([target_table(production, units, period, a.sources, years)
                       for period in Period], ignore_index=True)
    table.to_csv(a.out, index=False)
    print(f"{a.out}: {len(table)} rows, survey years {years}")


if __name__ == "__main__":
    main()
