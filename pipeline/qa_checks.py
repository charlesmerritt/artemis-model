"""A QA check's verdict, and the ``checks.csv`` every ``qa/<stage>/`` folder keeps it in.

:mod:`pipeline.qa_report` lays out what a stage measured; this module says whether it is
acceptable. A :class:`Check` is one question with a measured value, the limits it was graded
against (:class:`Limits`, from ``config/qa_checks.yaml``) and a :class:`Status`. A check whose
inputs are missing is ``not_checked``, never a pass.

It is not tied to any stage: `pipeline.qa_suite` holds each stage's checks.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import asdict, dataclass, fields
from enum import StrEnum
from pathlib import Path

import pandas as pd
import yaml

CONFIG = Path(__file__).resolve().parents[1] / "config" / "qa_checks.yaml"
CHECKS = "checks.csv"


class Status(StrEnum):
    """A check's verdict, best first: :func:`worst` takes the last."""

    INFO = "info"                             # reported, not judged (``report_only``)
    PASS = "pass"
    NOT_CHECKED = "not_checked"               # an input is missing: no verdict, never a pass
    WARN = "warn"                             # a person should look
    FAIL = "fail"                             # do not use the result until it is explained


@dataclass(frozen=True)
class Limits:
    """What a value is graded against; ``None`` leaves that side open. A limit itself passes.
    ``report_only`` says that a value is worth showing and is nobody's error."""

    warn_below: float | None = None
    warn_above: float | None = None
    fail_below: float | None = None
    fail_above: float | None = None
    report_only: bool = False

    def __post_init__(self):
        if self.report_only == bool(self._set()):
            raise ValueError("a check needs limits or report_only, and not both: "
                             "otherwise it could never warn or fail and would not say so")

    def _set(self) -> dict[str, float]:
        return {name: value for name, value in asdict(self).items()
                if name != "report_only" and value is not None}

    def grade(self, value: float) -> Status:
        """
        >>> ratio = Limits(warn_below=0.8, warn_above=1.25, fail_above=1.5)
        >>> [ratio.grade(v).value for v in (1.0, 1.25, 1.3, 1.6, 0.5, float("nan"))]
        ['pass', 'pass', 'warn', 'fail', 'warn', 'not_checked']
        """
        if value is None or math.isnan(value):
            return Status.NOT_CHECKED
        if self.report_only:
            return Status.INFO
        if _outside(value, self.fail_below, self.fail_above):
            return Status.FAIL
        return Status.WARN if _outside(value, self.warn_below, self.warn_above) else Status.PASS

    def __str__(self) -> str:
        """
        >>> str(Limits(warn_above=2, fail_above=5))
        'warn above 2, fail above 5'
        """
        return ", ".join(f"{name.replace('_', ' ')} {value:g}"
                         for name, value in self._set().items()) or "reported only"


def _outside(value: float, low: float | None, high: float | None) -> bool:
    return (low is not None and value < low) or (high is not None and value > high)


@dataclass(frozen=True)
class Check:
    """One graded question; a row of ``checks.csv``."""

    stage: str
    check: str
    status: Status
    value: float = math.nan
    limits: str = ""
    note: str = ""


COLUMNS = [f.name for f in fields(Check)]


def load_limits(path: Path = CONFIG) -> dict[str, dict[str, Limits]]:
    """``{stage: {check: Limits}}`` from ``config/qa_checks.yaml``; an unknown key stops."""
    return {stage: {name: Limits(**spec) for name, spec in checks.items()}
            for stage, checks in yaml.safe_load(path.read_text()).items()}


def worst(statuses: Iterable[Status]) -> Status:
    """The least good verdict; nothing checked at all is ``not_checked``.

    >>> worst([Status.PASS, Status.WARN, Status.NOT_CHECKED]), worst([])
    (<Status.WARN: 'warn'>, <Status.NOT_CHECKED: 'not_checked'>)
    """
    order = list(Status)
    return max(statuses, key=order.index, default=Status.NOT_CHECKED)


def tally(checks: Iterable[Check]) -> str:
    """
    >>> tally([Check("a", "x", Status.PASS), Check("a", "y", Status.FAIL), Check("a", "z", Status.PASS)])
    '1 fail, 2 pass'
    """
    found = [c.status for c in checks]
    return ", ".join(f"{found.count(s)} {s.value.replace('_', ' ')}"
                     for s in reversed(Status) if s in found) or "no checks"


def write_checks(folder: Path, checks: Iterable[Check]) -> Path:
    """``<folder>/checks.csv``, one row per check."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / CHECKS
    pd.DataFrame([{**asdict(c), "status": c.status.value} for c in checks],
                 columns=COLUMNS).to_csv(path, index=False)
    return path


def read_checks(path: Path) -> list[Check]:
    """A ``checks.csv`` back. The young-plot step's (``check``, ``passed``) reads as pass or fail."""
    frame = pd.read_csv(path, dtype={"note": str, "limits": str})
    if "passed" in frame:
        return [Check(path.parent.name, r.check,
                      Status.PASS if str(r.passed) == "True" else Status.FAIL)
                for r in frame.itertuples()]
    frame = frame.fillna({"note": "", "limits": ""})
    return [Check(r.stage, r.check, Status(r.status), float(r.value), r.limits, r.note)
            for r in frame.itertuples()]
