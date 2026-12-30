"""The counties a run covers, the counties it reports, and the TPO targets that go with them.

A plan is only ever scored against the targets of the counties it holds (ADR 0010). TPO
measures owner-group volume per FIA survey unit, never per county, so a run holds **whole
survey units**. Asked for part of a unit, ``leto`` builds the whole unit, ``schedule`` plans
it, and the run's plan, maps and reports are cut to the counties asked for
(``leto.json``'s :data:`REPORT`). Nothing here has a default area.

The targets are the committed ``config/tpo_targets_<state>.csv``, found by the counties'
state (`pipeline.s3_management.tpo_nrum` builds one).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from pipeline.s3_management import tpo_nrum as tn

log = logging.getLogger("artemis")

CONFIG = Path(__file__).resolve().parents[1] / "config"
RECORD = "leto.json"
REPORT = "report_counties"             # leto.json: the counties asked for


class AreaError(ValueError):
    """The run's counties and the TPO targets cannot be paired: no area, no table, part of a unit."""


@dataclass(frozen=True)
class Area:
    run: list[str]                     # the counties to build and schedule: whole survey units
    report: list[str]                  # the counties asked for


def listed(fips: Iterable[str], most: int = 8) -> str:
    """The first few FIPS and how many more.

    >>> listed(["12003", "12001"]), listed([f"{12001 + i}" for i in range(4)], most=2)
    ('12001, 12003', '12001, 12002 and 2 more')
    """
    fips = sorted(fips)
    more = f" and {len(fips) - most} more" if len(fips) > most else ""
    return ", ".join(fips[:most]) + more


def target_table(fips: Collection[str]) -> Path:
    """The committed target table of the one state ``fips`` lie in."""
    states = sorted({f[:2] for f in fips})
    if len(states) != 1:
        raise AreaError(f"a run covers one state, not {len(states)}: state FIPS {', '.join(states)}")
    for path in sorted(CONFIG.glob("tpo_targets_*.csv")):
        if set(tn.load_targets(path)["state_fips"]) == set(states):
            return path
    raise AreaError(f"no TPO target table for state {states[0]} in config/\n"
                    "  build one with: python -m pipeline.s3_management.tpo_nrum "
                    f"--state {states[0]} --out config/tpo_targets_<state>.csv (--help lists its inputs)")


def survey_units(targets: pd.DataFrame) -> dict[str, str]:
    """County FIPS -> FIA survey unit, from a target table's county rows."""
    county = targets[targets["level"] == tn.Level.COUNTY.value]
    return dict(zip(county["county_fips"], county["unitcd"]))


def whole_units(asked: Collection[str], unit_of: dict[str, str]) -> list[str]:
    """Every county of every survey unit that ``asked`` touches.

    >>> whole_units(["12005"], {"12001": "1", "12005": "2", "12007": "2"})
    ['12005', '12007']
    """
    unknown = set(asked) - set(unit_of)
    if unknown:
        raise AreaError(f"no TPO target row for county {listed(unknown)}: check the FIPS codes")
    units = {unit_of[f] for f in asked}
    return sorted(f for f, u in unit_of.items() if u in units)


def leto_area(counties: Collection[str] | None, state: str | None,
              repaired: Collection[str]) -> Area:
    """What ``leto --county`` or ``--state`` should build from a repair holding ``repaired``.

    A state with no target table can still be built, exactly as asked, but not scheduled.
    """
    if not counties and not state:
        raise AreaError("name the area to run: --county FIPS [FIPS ...] or --state FIPS "
                        "(there is no default area)")
    try:
        unit_of = survey_units(tn.load_targets(target_table(counties or [state])))
    except AreaError as e:
        asked = sorted(set(counties or [f for f in repaired if f.startswith(state)]))
        if not asked or len({f[:2] for f in asked}) != 1:
            raise
        log.warning("%s\n  building only the counties asked for; schedule will need the table", e)
        return Area(asked, asked)
    asked = sorted(set(counties or unit_of))
    run = whole_units(asked, unit_of)
    missing = set(run) - set(repaired)
    if missing:
        units = ", ".join(sorted({unit_of[f] for f in missing}))
        raise AreaError(f"survey unit {units} has to run whole, and the raster repair lacks "
                        f"{len(missing)} of its counties: {listed(missing)}\n"
                        "  pass --repair a run that holds them, or repair them first")
    if len(run) > len(asked):
        log.info("leto: %d counties asked for; running the %d of their whole survey units and "
                 "reporting only those asked for", len(asked), len(run))
    return Area(run, asked)


def _record(run_dir: Path) -> dict:
    path = Path(run_dir) / RECORD
    return json.loads(path.read_text()) if path.exists() else {}


def run_counties(run_dir: Path, stands: pd.DataFrame) -> set[str]:
    """The counties the run holds: those with stands and those ``leto`` finished with none."""
    if "county_fips" not in stands or stands["county_fips"].isna().any():
        raise AreaError(f"{Path(run_dir) / 'stands.csv'} does not say which counties its stands "
                        "are in (county_fips): name the area with leto --county or --state")
    done = {f for f, entry in _record(run_dir).get("counties", {}).items()
            if entry.get("status") == "done"}
    return done | set(stands["county_fips"])


def reported_counties(run_dir: Path) -> set[str] | None:
    """The counties asked for, as ``leto`` recorded them; ``None`` when it recorded none (all)."""
    report = _record(run_dir).get(REPORT)
    return None if report is None else set(report)


def check_whole_units(run_dir: Path, held: Collection[str], unit_of: dict[str, str],
                      units: Collection[str]) -> None:
    """Stop when the run holds only part of a survey unit it is about to schedule."""
    for unit in units:
        whole = {f for f, u in unit_of.items() if u == unit}
        missing = whole - set(held)
        if missing:
            report = " ".join(sorted(reported_counties(run_dir) or whole & set(held)))
            raise AreaError(
                f"this run holds {len(whole) - len(missing)} of survey unit {unit}'s {len(whole)} "
                f"counties, and TPO's owner-group targets are for the whole unit\n"
                f"  missing: {listed(missing)}\n"
                f"  leto adds them and still reports only yours:\n"
                f"    python main.py leto {run_dir} --repair <raster run> --county {report}\n"
                f"  then rerun library and schedule")
