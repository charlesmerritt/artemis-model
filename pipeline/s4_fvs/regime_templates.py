"""
FVS keyfile rendering for resolved prescriptions (Phase 3.1).

The trajectory libraries are built from one keyfile per ``(stand, prescription)`` pair.
A prescription is an ordered list of entries in ``config/management_regimes.yaml``;
`pipeline.s3_management.regime_assignment` resolves those entries for one stand into
dated :class:`Operation` objects, and this module writes them out. Which prescriptions a
stand may draw on is set by its ownership class; see
`docs/architecture/presentation.html#ownership`.
Library runs are **continuous — one uninterrupted FVS run per keyfile, no restart barrier**,
which is what keeps them independent, parallelizable, and free of the FFE carbon artifact
measured in `research/restart_fidelity/outputs/arm_c_vs_a.txt`.

Every harvest — commercial thin, selection entry or regeneration harvest — is expressed
with the **`ThinDBH` keyword**, the one management keyword already verified against real
FVS runs in this project (`research/restart_fidelity/make_cut_keyfiles.py`):

    ThinDBH   <year>   <min_dbh>   <max_dbh>   <proportion>   <species>

read in fixed 10-column fields, where ``proportion`` is the fraction of TPA removed across
the DBH window (min→max), species 0 = all. A regeneration harvest is proportion 1.0 across
DBH 0–999. Building every entry from this one verified keyword keeps the generated
keyfiles trustworthy.

Each regeneration harvest is followed by **regeneration records** inside its own `Estab`
packet — `Plant` for an artificial replant, `Natural` for natural regeneration. Without
one, a clearcut stand stays bare for the remainder of the horizon, which understates
volume and carbon and (under the trajectory-library architecture) biases the scheduler
against clearcut trajectories for a reason that is a modelling artifact rather than
silviculture.

Which species regenerate follows **Diaz et al. (2015)** (`docs/references/`): natural
regeneration is limited to the species already present in the stand, apportioned by each
species' share of stand SDI (``apportion_by_sdi``, from the caller's ``stand_sdi``).
Planting is treated separately in that same work — planted species is a management choice,
so `RegenMode.PLANT` uses the configured commercial species regardless of what stood
there before.

**Every keyword layout and every number lives in `config/fvs_keywords.yaml`**, which is the
assumptions register: the parameter fields of each keyword we emit, where that layout was
verified, the silvicultural defaults, and an `open_questions` list naming the values that
are still placeholders. This module reads that file rather than keeping its own copies.

`ThinBBA`/shelterwood and the FFE/carbon block are still **not** emitted here; they need
their field layouts verified the same way first. The schedule/DataBase scaffolding mirrors
the verified keyfiles exactly.

Usage:
    from pipeline.s4_fvs.regime_templates import Operation, ThinDBH, render_keyfile
    key = render_keyfile(stand_id="MU_123", stand_cn="MU_123", regime="family_light_thin",
                         operations=[Operation(ThinDBH(2032, 0.4, max_dbh=8.0))])
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

# Default projection schedule (matches config/projection.yaml: 50 yr, 5-yr cycles from 2022).
DEFAULT_INV_YEAR = 2022
DEFAULT_CYCLE_YEARS = 5
DEFAULT_NUM_CYCLE = 10

KEYWORD_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "fvs_keywords.yaml"


def load_keyword_config(path: Path | None = None) -> dict:
    """Load the FVS keyword register (`config/fvs_keywords.yaml`).

    That file is the single record of both halves of a keyfile's correctness: the parameter
    field layout of every keyword we emit, and the silvicultural numbers those keywords are
    filled with. Nothing in this module keeps a second copy — see the register's own header
    for why, and its `open_questions` list for which values are still placeholders.
    """
    with open(path or KEYWORD_CONFIG_PATH) as f:
        return yaml.safe_load(f)


KEYWORD_CONFIG = load_keyword_config()
KEYWORD_FIELDS: dict[str, list[str]] = KEYWORD_CONFIG["keyword_fields"]
REGEN_DEFAULTS: dict = KEYWORD_CONFIG["defaults"]["regeneration"]

# FVS reads keyword records in fixed 10-column fields: columns 1-10 hold the keyword,
# 11-20 field 1, 21-30 field 2, and so on. Getting a value into the wrong field is silent —
# FVS accepts the record and applies a different parameter — so every keyword rendered here
# goes through ``_keyword_line`` and every field position is pinned by a test.
FIELD_WIDTH = 10


def _keyword_line(keyword: str, *fields: str | int | None) -> str:
    """Render one fixed-format FVS keyword record.

    ``None`` leaves a field blank, which is how FVS is told to use its own default for that
    parameter — distinct from passing 0. Numeric values are pre-formatted by the caller so
    each field keeps the decimal precision FVS expects for it.
    """
    if len(keyword) > FIELD_WIDTH:
        raise ValueError(f"keyword {keyword!r} exceeds the {FIELD_WIDTH}-column keyword field")
    out = [f"{keyword:<{FIELD_WIDTH}}"]
    for value in fields:
        if value is None:
            out.append(" " * FIELD_WIDTH)
        elif isinstance(value, str):
            # Alpha fields (e.g. a species code) may sit anywhere in the field: SPDECD skips
            # leading blanks and reads up to three non-blank characters (base/spdecd.f).
            out.append(f"{value:>{FIELD_WIDTH}}")
        else:
            out.append(f"{value:>{FIELD_WIDTH}d}")
    return "".join(out)


def _f(value: float, decimals: int) -> str:
    """Format a numeric keyword field to a fixed number of decimals."""
    return f"{value:.{decimals}f}"


@dataclass(frozen=True)
class ThinDBH:
    """One proportional thin across a DBH window (FVS ThinDBH keyword)."""
    year: int
    proportion: float
    min_dbh: float = 0.0
    max_dbh: float = 999.0
    species: int = 0

    def render(self) -> str:
        if not (0.0 <= self.proportion <= 1.0):
            raise ValueError(f"proportion must be in [0, 1], got {self.proportion}")
        return _keyword_line(
            "ThinDBH",
            self.year,
            _f(self.min_dbh, 0),
            _f(self.max_dbh, 0),
            _f(self.proportion, 2),
            _f(self.species, 0),
        )


# Field layout of the `Plant` and `Natural` keywords, verified against the Open-FVS
# establishment-model keyword processor `estb/esin.f`:
#
#   option 2 -- PLANT    (IACTK=430)
#   option 3 -- NATURAL  (IACTK=431)  jumps to statement 1205, *inside* the PLANT handler
#                                     and before the date is read, so the two keywords take
#                                     an identical field layout.
#
#   field 1  date/cycle       ARRAY(1) -> IDT (defaults to 1 when blank)
#   field 2  species          SPDECD(2, ...) -- alpha code (<= 3 chars) or numeric index
#   field 3  trees per acre   ARRAY(3); must be > 0 or the record is rejected, ERRGRO(4)
#   field 4  percent survival ARRAY(4); FVS SILENTLY resets to 100.0 outside [0.001, 100]
#   field 5  age              ARRAY(5)
#   field 6  average height   ARRAY(6)
#   field 7  shade code       ARRAY(7) -- left blank here, FVS default
#
# Echoed back by esin.f FORMAT 1220 as DATE/CYCLE, SPECIES, TREES/ACRE, % SURVIVAL, AGE,
# AVE. HEIGHT, SHADE CODE, which is the confirmation that the order above is right.
_ESTAB_FIELDS = "date, species, trees_per_acre, survival_pct, age, height_ft, shade"

# Species codes are the SN (Southern) variant alpha codes from `sn/blkdat.f` DATA JSP:
# LP = loblolly pine (13), SA = slash pine (6), LL = longleaf (8), SP = shortleaf (5).
# Every value below comes from `config/fvs_keywords.yaml`; see that file for the basis of
# each number and for the ones still flagged as placeholders.


@dataclass(frozen=True)
class Regeneration:
    """One `Plant` or `Natural` record for an FVS `Estab` packet.

    ``natural=True`` renders `Natural` instead of `Plant`. Note the side effect, stated by
    esin.f itself (FORMAT 1230): **NATURAL implies STOCKADJ = 0.0, NOAUTALY and NOINGROW**,
    so choosing it also turns off automatic tallying and ingrowth for the stand.
    """
    year: int
    species: str = REGEN_DEFAULTS["fallback_species"]
    trees_per_acre: float = REGEN_DEFAULTS["plant_tpa"]
    natural: bool = False
    survival_pct: float = REGEN_DEFAULTS["survival_pct"]
    age: float = REGEN_DEFAULTS["age"]
    height_ft: float = REGEN_DEFAULTS["height_ft"]

    def render(self) -> str:
        code = self.species.strip()
        if not 1 <= len(code) <= 3:
            # SPDECD reads at most three non-blank characters, so a longer code would be
            # silently truncated to a different species.
            raise ValueError(f"species code must be 1-3 characters, got {self.species!r}")
        if self.trees_per_acre <= 0:
            raise ValueError(f"trees_per_acre must be > 0, got {self.trees_per_acre}")
        if not (0.001 <= self.survival_pct <= 100.0):
            # FVS would silently substitute 100.0 here; fail loudly instead.
            raise ValueError(f"survival_pct must be in [0.001, 100], got {self.survival_pct}")
        return _keyword_line(
            "Natural" if self.natural else "Plant",
            self.year,
            code,
            _f(self.trees_per_acre, 0),
            _f(self.survival_pct, 2),
            _f(self.age, 1),
            _f(self.height_ft, 1),
        )


class RegenMode(StrEnum):
    """How a stand restarts after a regeneration harvest."""
    PLANT = "plant"        # the configured commercial species: a management decision
    NATURAL = "natural"    # the stand's own species, apportioned by SDI share


@dataclass(frozen=True)
class Operation:
    """One harvest in a resolved prescription, and the regeneration it causes.

    Only a regeneration harvest regenerates. A commercial thin or a selection entry keeps
    the overstory, so the residual stand is the seed source and FVS's own ingrowth handling
    applies — adding a Plant record to a thin would double-count.
    """
    cut: ThinDBH
    regeneration: tuple[Regeneration, ...] = ()

    @property
    def year(self) -> int:
        return self.cut.year


def apportion_by_sdi(
    stand_sdi: Mapping[str, float],
    total_tpa: float,
    min_share: float | None = None,
) -> list[tuple[str, float]]:
    """Split ``total_tpa`` across a stand's species in proportion to their SDI share.

    This is the Diaz et al. (2015) natural-regeneration rule: regeneration is limited to
    the species **already present in the stand**, with density set by "the proportion of
    SDI occupied by each species in the stand" (report p. 27, `docs/references/`). It
    replaces picking one species for the whole landscape, which regenerated every clearcut
    as loblolly regardless of what stood there.

    ``stand_sdi`` maps an FVS species code to that species' stand density index — or to any
    non-negative quantity proportional to it, since only the shares matter. Species below
    ``min_share`` of the total are dropped and the remainder renormalised, so a trace
    species does not produce a record FVS would reject for near-zero TPA. Returns
    ``(species, trees_per_acre)`` pairs ordered by descending share.
    """
    if min_share is None:
        min_share = float(REGEN_DEFAULTS["min_species_share"])
    if total_tpa <= 0:
        raise ValueError(f"total_tpa must be > 0, got {total_tpa}")

    positive = {str(sp): float(v) for sp, v in stand_sdi.items() if float(v) > 0}
    total = sum(positive.values())
    if not positive:
        raise ValueError("stand_sdi has no species with positive SDI")

    kept = {sp: v for sp, v in positive.items() if v / total >= min_share}
    if not kept:
        # Every species is below the floor, which means the stand is very mixed rather
        # than empty. Keep the single largest instead of returning nothing.
        kept = {max(positive, key=positive.get): max(positive.values())}

    kept_total = sum(kept.values())
    pairs = [(sp, total_tpa * v / kept_total) for sp, v in kept.items()]
    return sorted(pairs, key=lambda pair: (-pair[1], pair[0]))


def regeneration_after(
    harvest_year: int, mode: RegenMode, stand_sdi: Mapping[str, float] | None = None,
) -> tuple[Regeneration, ...]:
    """Build the regeneration records following a regeneration harvest.

    Natural regeneration follows the stand's own composition (see ``apportion_by_sdi``) when
    the caller supplies ``stand_sdi``; planting uses the configured commercial species,
    because what gets planted is a management decision rather than a property of the stand
    that was cut — the same split Diaz et al. drew.
    """
    natural = mode is RegenMode.NATURAL
    year = harvest_year + int(REGEN_DEFAULTS["delay_years"])
    total_tpa = float(REGEN_DEFAULTS["natural_tpa"] if natural else REGEN_DEFAULTS["plant_tpa"])
    shared = {
        "natural": natural,
        "survival_pct": float(REGEN_DEFAULTS["survival_pct"]),
        "age": float(REGEN_DEFAULTS["age"]),
        "height_ft": float(REGEN_DEFAULTS["height_ft"]),
    }

    if natural and REGEN_DEFAULTS["natural_follows_stand_composition"] and stand_sdi:
        return tuple(
            Regeneration(year=year, species=sp, trees_per_acre=tpa, **shared)
            for sp, tpa in apportion_by_sdi(stand_sdi, total_tpa)
        )

    if natural and not stand_sdi:
        # Not silent: falling back means the Diaz composition rule was skipped for this
        # stand, and every such stand regenerates as one hard-coded species.
        logger.warning(
            "natural regeneration for year %d has no stand_sdi; falling back to a single "
            "%s record. Supply stand_sdi to follow the stand's own composition.",
            year, REGEN_DEFAULTS["fallback_species"],
        )

    species_default = (
        REGEN_DEFAULTS["fallback_species"] if natural else REGEN_DEFAULTS["plant_species"]
    )
    return (Regeneration(year=year, species=str(species_default),
                         trees_per_acre=total_tpa, **shared),)


def render_estab_block(regen: Sequence[Regeneration]) -> str:
    """Render the `Estab` … `End` packet holding the regeneration records.

    `Estab` field 1 is the *date of disturbance* (esin.f: ``IDSDAT=IFIX(ARRAY(1))``). We use
    the earliest regeneration year, which falls in the same FVS cycle as the harvest that
    triggered it at any sane planting delay. Returns "" when there is nothing to
    regenerate, so no empty packet is emitted.
    """
    if not regen:
        return ""
    lines = [_keyword_line("Estab", min(r.year for r in regen))]
    if any(not r.natural for r in regen) and REGEN_DEFAULTS["suppress_automatic_regeneration"]:
        # `Natural` already forces NOINGROW and NOAUTALY (esin.f FORMAT 1230). Stating them
        # for planted stands too keeps clearcut and plantation_rotation trajectories
        # comparable instead of differing by a side effect nobody chose, and is the
        # plain-FVS analogue of Diaz et al. turning the default regeneration process off.
        lines.append(_keyword_line("NoInGrow"))
        lines.append(_keyword_line("NoAutAly"))
    lines.extend(r.render() for r in regen)
    lines.append("End")
    return "\n".join(lines)


def render_schedule_block(inv_year: int, cycle_years: int, num_cycle: int) -> str:
    """Render the InvYear / TimeInt / NumCycle records.

    **`TimeInt` puts the cycle length in field 2, not field 1.** Field 1 is the *cycle
    number* the interval applies to, and leaving it blank applies the interval to every
    cycle. Writing the length into field 1 instead sets a cycle index and leaves the
    interval at the FVS default, so a 10-cycle run silently projects 100 years rather than
    50 — accepted without a warning, because both are valid records.

    Evidence for the field layout:

    * `research/restart_fidelity/make_keyfiles.py` writes the interval in field 2, and its
      real FVS output (`.../outputs/arm_c_vs_a.txt`) reports cycle years
      1999/2004/2009/2014/2019 — four 5-year cycles.
    * the smoke rerun plan (``git show e207953:notes/fvs-smoke-rerun-plan.md``) spells the same record out as ``TimeInt 0 5``:
      cycle 0 (= all cycles) in field 1, interval 5 in field 2. Blank and 0 are
      equivalent in field 1; the verified fixture leaves it blank, as we do.
    """
    return "\n".join([
        _keyword_line("InvYear", inv_year),
        _keyword_line("TimeInt", None, cycle_years),
        _keyword_line("NumCycle", num_cycle),
    ])


_KEYFILE = """\
!!title: {stand_id}_{regime}
StdIdent
{stand_id}               {regime}
StandCN
{stand_cn}
MgmtId
{mgmt_id}
{schedule_block}
{activity_block}
DataBase
DSNOut
{out_db}
Summary        2
End

Database
DSNIn
{in_db}
StandSQL
SELECT * FROM {stand_table} WHERE Stand_CN = '%Stand_CN%'
EndSQL
TreeSQL
SELECT * FROM {tree_table} WHERE Stand_CN = '%Stand_CN%'
EndSQL
END
SPLabel
  {sp_label}
Process
Stop
"""


def render_keyfile(
    stand_id: str,
    stand_cn: str,
    regime: str,
    operations: Sequence[Operation] = (),
    *,
    mgmt_id: str = "A001",
    inv_year: int = DEFAULT_INV_YEAR,
    cycle_years: int = DEFAULT_CYCLE_YEARS,
    num_cycle: int = DEFAULT_NUM_CYCLE,
    out_db: str = "FVS_Out.db",
    in_db: str = "FVS_Data.db",
    stand_table: str = "FVS_StandInit_Plot",
    tree_table: str = "FVS_TreeInit_Plot",
    sp_label: str = "ARTEMIS",
) -> str:
    """Render a complete single-stand FVS keyfile for already-resolved operations.

    ``regime`` is only the label written into the title and `StdIdent`. This is a
    low-level keyword renderer without stand-age context. Production callers resolve
    operations, and with them age eligibility, through `regime_assignment` first;
    explicit event lists and experimental policies do not acquire that guard merely by
    being rendered here. See docs/harvest-eligibility.html.

    Every cut renders as a `ThinDBH` record, in the order given, followed by one `Estab`
    packet for each operation that regenerates.
    """
    blocks = [op.cut.render() for op in operations]
    blocks += [render_estab_block(op.regeneration) for op in operations if op.regeneration]
    return _KEYFILE.format(
        stand_id=stand_id, stand_cn=stand_cn, regime=regime, mgmt_id=mgmt_id,
        schedule_block=render_schedule_block(inv_year, cycle_years, num_cycle),
        activity_block="\n".join(blocks), out_db=out_db, in_db=in_db,
        stand_table=stand_table, tree_table=tree_table, sp_label=sp_label,
    )
