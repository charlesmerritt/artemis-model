"""The run's FIA EVALID estimates: the committed table of each state in the run, joined.

The figures that compare the plan with FIA (F, J, K) read EVALID here and nowhere else. Each
state's table is the one `pipeline.fia_evalid` wrote (:func:`pipeline.fia_evalid.table_path`);
the stage never touches the network. A state in the run without a table fails closed
(:class:`MissingEvalidTable`), naming the ``fia-evalid`` command that writes it.

:func:`read_evalid` stacks the states' tables, so a county row is keyed by its five-digit
``county_fips`` (current codes: Miami-Dade is ``12086``) across states. A state figure takes
FIA's own state rows (:func:`state_total`), never a sum of county rows: county estimates share
strata, so their sampling errors do not add. States are sampled independently, so a run over
several states adds their state estimates and their sampling errors in quadrature.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import NamedTuple

import pandas as pd

from pipeline import fia_evalid
from pipeline.canonical_figures import FigureInputs, MissingFigureInput

COMMAND = "uv run python main.py fia-evalid --state {state}"
DTYPES = {"state_fips": str, "county_fips": str, "eval_grp": str}


class MissingEvalidTable(MissingFigureInput):
    """A state in the run has no committed EVALID table."""


class StateEstimate(NamedTuple):
    """FIA's estimate for the run's states: their state rows, summed."""
    estimate: float          # in the attribute's unit
    se: float                # sampling error, same unit
    se_pct: float            # sampling error, % of the estimate
    eval_grp: str            # the evaluation groups, ``;``-joined


def run_states(plan: pd.DataFrame) -> list[str]:
    """The two-digit state FIPS of the run's units: the plan's ``county_fips`` where it has
    one (a survey-unit-partitioned plan), else the ``<county_fips>-`` prefix of a LETO unit.

    >>> run_states(pd.DataFrame({"unit_id": ["12003-1", "13001-7", "12003-2"]}))
    ['12', '13']
    """
    if "county_fips" in plan:
        counties = plan["county_fips"].astype(str).str.zfill(5)
    else:
        counties = plan["unit_id"].astype(str).str.split("-").str[0]
    bad = sorted(set(counties[~counties.str.fullmatch(r"\d{5}")]))
    if bad:
        raise MissingFigureInput(f"the plan names no county FIPS for some units ({bad[:3]}): "
                                 "the FIA comparison cannot tell the run's states")
    return sorted(set(counties.str[:2]))


def read_evalid(states: Iterable[str]) -> pd.DataFrame:
    """Each state's EVALID table (`pipeline.fia_evalid.COLUMNS`), stacked."""
    tables = []
    for state in states:
        path = fia_evalid.table_path(state)
        if not path.exists():
            raise MissingEvalidTable(
                f"no FIA EVALID table for state {state} ({path}): run "
                f"`{COMMAND.format(state=state)}` and commit the table")
        tables.append(pd.read_csv(path, dtype=DTYPES))
    return pd.concat(tables, ignore_index=True)


def run_evalid(inputs: FigureInputs) -> pd.DataFrame:
    """The EVALID tables of every state in the run (:func:`read_evalid`)."""
    return read_evalid(run_states(inputs.plan))


def state_total(evalid: pd.DataFrame, attribute: fia_evalid.Attribute) -> StateEstimate:
    """FIA's estimate of ``attribute`` over the states in ``evalid``, from their state rows."""
    rows = evalid[(evalid["geography"] == fia_evalid.Geography.STATE.value)
                  & (evalid["attribute"] == attribute.value)]
    missing = sorted(set(evalid["state_fips"]) - set(rows["state_fips"]))
    if missing:
        raise ValueError(f"the EVALID table of state {missing} has no state row for "
                         f"{attribute.value}: refetch it with `fia-evalid`")
    estimate = float(rows["estimate"].sum())
    se = math.sqrt(float(((rows["estimate"] * rows["se_pct"] / 100) ** 2).sum()))
    return StateEstimate(estimate, se, 100 * se / estimate if estimate else math.nan,
                         ";".join(sorted(set(rows["eval_grp"]))))
