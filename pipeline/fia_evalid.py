"""FIA EVALID estimates for a state, by county and for the state, from the EVALIDator API.

    uv run python main.py fia-evalid --state 12 [--eval-grp 122025] [--out <csv>]

The ``outputs`` stage compares the plan with FIA without touching the network, so the
estimates are fetched once by this step into a committed table, ``config/fia_evalid_<SS>.csv``
(:func:`table_path`; Florida is ``config/fia_evalid_12.csv``). Without ``--eval-grp`` the
step takes the state's latest evaluation group with growth accounting (current volume,
growth and removals: :func:`latest_eval_grp`). The latest may be newer than a run's start
year: label comparisons with the table's ``eval_grp``, and pin ``--eval-grp`` to match a vintage.

``config/fia_evalid_12.csv`` is Florida's group 122025 (inventory years 2016-2025), fetched
2026-12-15 with ``main.py fia-evalid --state 12``; each row carries its own provenance.

Each :class:`Attribute` (forest land, growing stock) is queried twice: once by county, once
for the whole state. The state row is FIA's own state estimate. Never sum county rows into a
state total: county estimates share strata, so their sampling errors do not add.

The table has one row per (geography, attribute), with columns :data:`COLUMNS`:

* ``geography`` -- :class:`Geography`: ``county`` or ``state``
* ``state_fips`` -- two digits, e.g. ``12``; ``county_fips`` -- five digits, empty on the
  state row. FIA keys renamed counties by their old code; the table carries the current one
  (Miami-Dade is ``12086``, not FIA's ``12025``: `tpo_nrum.current_fips`). Read both FIPS
  columns as strings.
* ``county_name`` -- FIA's name for the county (Miami-Dade is ``Dade``); empty on state rows
* ``attribute`` -- :class:`Attribute` value, its unit in its name; ``snum`` -- its EVALIDator
  attribute number
* ``estimate``, ``se_pct`` (sampling error, % of the estimate), ``plots`` (plots contributing).
  A county where no plot shows the attribute reads 0, 0, 0. A county with no forest plot at
  all has no rows: no FIA estimate, not missing data (Florida's Broward, 12011). Net growth
  can be negative (five panhandle counties after Hurricane Michael in Florida's 122025).
* ``eval_grp`` -- the evaluation group queried; ``query`` -- the request's parameters, JSON;
  ``fetched_on`` -- the server's date on the response's citation; ``source`` -- the endpoint

Growing stock, growth and removals are FIA's merchantable bole volume of growing-stock trees
(at least 5 in d.b.h.), not FVS's merchantable ft³: compare with that gap in mind.

The transport is a parameter (:data:`Transport`): `fetch_evalid` defaults to :func:`live`,
the public API; the tests feed recorded responses instead.
"""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

import pandas as pd

from pipeline.s3_management.tpo_nrum import current_fips

API = "https://apps.fs.usda.gov/fiadb-api"
CONFIG = Path(__file__).resolve().parents[1] / "config"

Transport = Callable[[str, dict], Any]
"""``(endpoint, params) -> parsed JSON``, the endpoint relative to :data:`API`."""

COLUMNS = ("geography", "state_fips", "county_fips", "county_name", "attribute", "snum",
           "estimate", "se_pct", "plots", "eval_grp", "query", "fetched_on", "source")

BY_COUNTY = "County code and name"
WHOLE = "All live stocking"


class Geography(Enum):
    COUNTY = "county"
    STATE = "state"


class Attribute(Enum):
    """EVALIDator attributes on forest land, growing stock where a volume."""
    FOREST_AREA = "forest_area_acres"
    GROWING_STOCK = "growing_stock_cuft"
    NET_GROWTH = "net_growth_cuft_per_year"
    REMOVALS = "removals_cuft_per_year"
    HARVEST_REMOVALS = "harvest_removals_cuft_per_year"

    @property
    def snum(self) -> int:
        return _SNUM[self]


_SNUM = {Attribute.FOREST_AREA: 2, Attribute.GROWING_STOCK: 15, Attribute.NET_GROWTH: 202,
         Attribute.REMOVALS: 226, Attribute.HARVEST_REMOVALS: 238}


def live(endpoint: str, params: dict) -> Any:
    """The public FIADB-API."""
    url = f"{API}/{endpoint}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=300) as response:
        payload = response.read().decode()
    if "Error Page" in payload[:2000]:
        raise RuntimeError(f"EVALIDator returned an error page for {endpoint} {params}")
    return json.loads(payload)


def fullreport(params: dict, transport: Transport = live) -> dict:
    """One EVALIDator report: the ``EVALIDatorOutput`` object."""
    return transport("fullreport", params)["EVALIDatorOutput"]


def _cell(row: dict) -> tuple[float, float, int]:
    cell = next(c for c in row["column"] if c["content"] == "Total")
    return cell["cellValueNumerator"], cell["cellSE"], int(cell["cellPlotNumerator"])


def total_cell(output: dict) -> tuple[float, float, int]:
    """(estimate, SE percent, contributing plots) from the Total/Total cell."""
    return _cell(output["row"][0])


def fetch_evalid(state_fips: str, eval_grp: str | None = None,
                 query: Transport = live) -> pd.DataFrame:
    """Every :class:`Attribute` for the state's counties and the state, as :data:`COLUMNS`."""
    state = f"{int(state_fips):02d}"
    eval_grp = eval_grp or latest_eval_grp(state, query)
    rows = []
    for attribute in Attribute:
        for geography in Geography:
            params = _params(attribute, eval_grp, geography)
            output = fullreport(params, query)
            rows += [{"geography": geography.value, "state_fips": state, **row,
                      "attribute": attribute.value, "snum": attribute.snum,
                      "eval_grp": eval_grp, "query": json.dumps(params),
                      "fetched_on": fetched_on(output), "source": f"{API}/fullreport"}
                     for row in _rows(output, geography)]
    return pd.DataFrame(rows, columns=COLUMNS)


def table_path(state_fips: str) -> Path:
    """The committed EVALID table for a state.

    >>> table_path("12").relative_to(CONFIG).as_posix()
    'fia_evalid_12.csv'
    """
    return CONFIG / f"fia_evalid_{int(state_fips):02d}.csv"


def write_table(state_fips: str, eval_grp: str | None = None, out: Path | None = None) -> Path:
    """Fetch the state's table from the live API and write it (default :func:`table_path`)."""
    out = out or table_path(state_fips)
    table = fetch_evalid(state_fips, eval_grp, query=live)
    out.parent.mkdir(parents=True, exist_ok=True)
    table.to_csv(out, index=False)
    return out


def latest_eval_grp(state_fips: str, query: Transport = live) -> str:
    """The state's newest evaluation group with growth accounting (volume, growth, removals)."""
    groups = query("fullreport/parameters/wc", {"outputFormat": "JSON"})
    growth = [g["EVAL_GRP"] for g in groups
              if g["STATECD"] == int(state_fips) and g["GROWTH_ACCT"] == "Y"]
    if not growth:
        raise ValueError(f"EVALIDator lists no growth evaluation group for state {state_fips}")
    return str(max(growth))


def fetched_on(output: dict) -> str:
    """The server's date on a report's citation, ISO.

    >>> fetched_on({"citation": "USDA Forest Service, ..., Tue, 15 Dec 2026 19:47:45 GMT. ..."})
    '2026-12-15'
    """
    stamp = re.search(r"(\d{1,2} [A-Z][a-z]{2} \d{4}) \d\d:\d\d:\d\d GMT", output["citation"])
    if stamp is None:
        raise ValueError(f"no date in the EVALIDator citation: {output['citation']!r}")
    return datetime.strptime(stamp.group(1), "%d %b %Y").date().isoformat()


def _params(attribute: Attribute, eval_grp: str, geography: Geography) -> dict:
    return {"snum": attribute.snum, "wc": eval_grp,
            "rselected": BY_COUNTY if geography is Geography.COUNTY else WHOLE,
            "cselected": WHOLE, "outputFormat": "JSON"}


def _rows(output: dict, geography: Geography) -> list[dict]:
    if geography is Geography.STATE:
        return [{"county_fips": None, "county_name": None, **_values(output["row"][0])}]
    out = []
    for row in output["row"]:
        if row["content"] == "Total":
            continue
        fips, _abbr, name = row["content"].split(" ", 2)
        out.append({"county_fips": current_fips(fips), "county_name": name, **_values(row)})
    return out


def _values(row: dict) -> dict:
    estimate, se_pct, plots = _cell(row)
    return {"estimate": estimate, "se_pct": se_pct, "plots": plots}
