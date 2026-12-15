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

:func:`comparison` sets the plan's per-county figures beside FIA's (J, K). A county with no
EVALID row (no forest plot: Florida's Broward) has no FIA value, never 0 (:class:`FiaStatus`).
A state row is added only when the run covers every county of that state's table
(:class:`StateScope`): five counties against a whole state's estimate is meaningless.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from enum import StrEnum
from typing import NamedTuple

import pandas as pd

from pipeline import fia_evalid
from pipeline.canonical_figures import FigureInputs, MissingFigureInput, counties

COMMAND = "uv run python main.py fia-evalid --state {state}"
DEFINITION_GAP = ("The model's volumes are FVS merchantable ft³; FIA's are the bole volume of "
                  "growing-stock trees ≥ 5 in d.b.h. The two are not the same measure.")
DTYPES = {"state_fips": str, "county_fips": str, "eval_grp": str}


class MissingEvalidTable(MissingFigureInput):
    """A state in the run has no committed EVALID table."""


class StateScope(StrEnum):
    """Whether a state's FIA state row is compared with the run."""
    WHOLE_STATE = "whole_state"    # the run covers every county of the state's EVALID table
    PART_STATE = "part_state"      # it covers some: part of a state against FIA's whole state
                                   # is meaningless, so the state row is left out


class FiaStatus(StrEnum):
    """Whether FIA has an estimate for a county."""
    FIA_ESTIMATE = "fia_estimate"
    NO_FIA_ESTIMATE = "no_fia_estimate"   # no EVALID row (no forest plot): no value, never 0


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


def _county_estimates(evalid: pd.DataFrame,
                     attributes: Iterable[fia_evalid.Attribute]) -> pd.DataFrame:
    """FIA's county rows, one per county (current FIPS, Miami-Dade ``12086`` whatever the
    table keys it): ``county_name``, ``eval_grp`` and, per attribute, ``<value>`` (the
    estimate) and ``<value>_se_pct``. A county the table has no row for is absent, never 0."""
    rows = evalid[evalid["geography"] == fia_evalid.Geography.COUNTY.value].assign(
        county_fips=lambda f: counties.county_fips(f["county_fips"]))
    frame = rows.groupby("county_fips")[["county_name", "eval_grp"]].first()
    for attribute in attributes:
        values = rows[rows["attribute"] == attribute.value].set_index("county_fips")
        frame[attribute.value] = values["estimate"]
        frame[f"{attribute.value}_se_pct"] = values["se_pct"]
    return frame


def _state_scopes(evalid: pd.DataFrame, run_counties: Iterable[str]) -> dict[str, StateScope]:
    """Each state in ``evalid``: whole if ``run_counties`` (current FIPS) take in every county
    its table has a row for, else part. A county with no row (no forest plot) is not needed."""
    covered = set(run_counties)
    rows = evalid[evalid["geography"] == fia_evalid.Geography.COUNTY.value]
    tabled = counties.county_fips(rows["county_fips"]).groupby(rows["state_fips"]).agg(set)
    return {state: StateScope.WHOLE_STATE if tabled.get(state, set()) <= covered
            else StateScope.PART_STATE for state in sorted(set(evalid["state_fips"]))}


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


CUFT_PER_MCUFT = 1e6
COLUMN = {   # attribute -> its CSV columns' name, unit and the scale from FIA's unit to it
    fia_evalid.Attribute.FOREST_AREA: ("fia_forest_area", "acres", 1.0),
    fia_evalid.Attribute.GROWING_STOCK: ("fia_growing_stock", "mcuft", CUFT_PER_MCUFT),
    fia_evalid.Attribute.NET_GROWTH: ("fia_net_growth", "mcuft_per_yr", CUFT_PER_MCUFT),
    fia_evalid.Attribute.REMOVALS: ("fia_removals", "mcuft_per_yr", CUFT_PER_MCUFT),
    fia_evalid.Attribute.HARVEST_REMOVALS: ("fia_harvest_removals", "mcuft_per_yr",
                                            CUFT_PER_MCUFT)}


def comparison(model: pd.DataFrame, evalid: pd.DataFrame,
               attributes: Iterable[fia_evalid.Attribute]) -> pd.DataFrame:
    """``model`` (one row per run county, indexed by current ``county_fips``, additive
    columns) beside FIA's estimates of ``attributes``, then a row per state the run covers
    whole (:class:`StateScope`): its counties' model sums against FIA's own state row.

    Columns: ``geography``, ``state_fips``, ``county_fips``, ``county`` (FIA's name),
    ``state_scope``, ``fia_status``, ``model``'s, then per attribute ``<name>_<unit>``,
    ``<name>_se_<unit>`` and ``<name>_se_pct`` (:data:`COLUMN`), and ``fia_eval_grp``.
    """
    attributes = tuple(attributes)
    fia = _county_estimates(evalid, attributes).reindex(model.index)
    has_row = fia["eval_grp"].notna()
    frame = pd.DataFrame({
        "geography": fia_evalid.Geography.COUNTY.value, "state_fips": model.index.str[:2],
        "county_fips": model.index, "county": fia["county_name"],
        "fia_status": has_row.map({True: FiaStatus.FIA_ESTIMATE.value,
                                   False: FiaStatus.NO_FIA_ESTIMATE.value}),
        **model,
        **_fia_columns({a: (fia[a.value], fia[f"{a.value}_se_pct"]) for a in attributes}),
        "fia_eval_grp": fia["eval_grp"]}).reset_index(drop=True)
    scopes = _state_scopes(evalid, frame["county_fips"])
    frame.insert(4, "state_scope", frame["state_fips"].map(lambda s: scopes[s].value))
    states = [_state_row(frame[frame["state_fips"] == state], model.columns,
                         evalid[evalid["state_fips"] == state], attributes)
              for state, scope in scopes.items() if scope is StateScope.WHOLE_STATE]
    return pd.concat([frame, *states], ignore_index=True)


def _fia_columns(values: dict) -> dict[str, object]:
    """Per attribute: (estimate, SE %) in FIA's units -> the CSV's columns, in its units."""
    columns = {}
    for attribute, (estimate, se_pct) in values.items():
        name, unit, scale = COLUMN[attribute]
        columns[f"{name}_{unit}"] = estimate / scale
        columns[f"{name}_se_{unit}"] = estimate * se_pct / 100 / scale
        columns[f"{name}_se_pct"] = se_pct
    return columns


def _state_row(counties_: pd.DataFrame, model_columns, evalid: pd.DataFrame,
               attributes: tuple) -> pd.DataFrame:
    """One state's row: its counties' model sums against FIA's state row."""
    fia = {a: state_total(evalid, a) for a in attributes}
    state = counties_["state_fips"].iloc[0]
    return pd.DataFrame([{
        "geography": fia_evalid.Geography.STATE.value, "state_fips": state,
        "state_scope": StateScope.WHOLE_STATE.value, "fia_status": FiaStatus.FIA_ESTIMATE.value,
        **counties_[list(model_columns)].sum(),
        **_fia_columns({a: (e.estimate, e.se_pct) for a, e in fia.items()}),
        "fia_eval_grp": ";".join(sorted({e.eval_grp for e in fia.values()}))}])
