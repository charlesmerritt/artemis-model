"""Owner class groups: the ownership layer's owner classes, grouped for the figures.

TPO reports harvest only as Private / Federal (NF) / Other public (the plan's
``owner_group``), so the figures that compare with a TPO target keep those. Figures with no
target split the plan by its ``owner_class`` instead, which tells family from corporate
private land, grouped here: family, corporate, public (federal, state, local) and other
(tribal, unknown). An owner class outside the groups stops the figures, naming it.
"""

from __future__ import annotations

from enum import StrEnum

import pandas as pd


class OwnerClassGroup(StrEnum):
    """An owner class group, in the figures' fixed order."""

    FAMILY = "Family"
    CORPORATE = "Corporate"
    PUBLIC = "Public"
    OTHER = "Other"


GROUP_OF = {"family": OwnerClassGroup.FAMILY, "corporate": OwnerClassGroup.CORPORATE,
            "federal": OwnerClassGroup.PUBLIC, "state": OwnerClassGroup.PUBLIC,
            "local": OwnerClassGroup.PUBLIC,
            "tribal": OwnerClassGroup.OTHER, "unknown": OwnerClassGroup.OTHER}
CAPTION = "family: non-corporate private; public: federal, state and local; other: tribal and unknown"


class UnknownOwnerClass(ValueError):
    """A planned unit's owner class is in no owner class group."""


def owner_class_groups(plan: pd.DataFrame) -> pd.Series:
    """Each planned unit's owner class group (its value), from its ``owner_class``.

    >>> owner_class_groups(pd.DataFrame({"owner_class": ["state", "family"]})).tolist()
    ['Public', 'Family']
    """
    unknown = sorted(set(plan["owner_class"]) - GROUP_OF.keys())
    if unknown:
        raise UnknownOwnerClass(f"the figures' owner class groups do not cover the planned "
                                f"owner classes {unknown}")
    return plan["owner_class"].map({c: g.value for c, g in GROUP_OF.items()})


def present_in_order(groups) -> list[str]:
    """``groups``' owner class groups, in the fixed order."""
    present = set(groups)
    return [g.value for g in OwnerClassGroup if g.value in present]
