"""Owner class groups (family, corporate, public, other) in figures B and G.

TPO reports harvest only as Private / Federal (NF) / Other public, so figure C keeps those
owner groups. Figures without a target split the plan by the ownership layer's owner class
instead, grouped as family, corporate, public (federal, state, local) and other (tribal,
unknown). Tested through the outputs stage seam on ``test_outputs_stage``'s run folder.
"""

import pandas as pd
import pytest

from pipeline import outputs_stage as os_
from pipeline import run
from tests.test_outputs_stage import _canonical, _figure_csv
from tests.test_outputs_stage import run_dir  # noqa: F401  (the fixture, through `scheduled`)

HARVEST_BY_OWNER_CLASS = "b_harvest_by_owner_class"
MANAGEMENT_MIX = "g_management_mix"


@pytest.fixture
def scheduled(request):
    """The outputs-stage tests' run folder after ``schedule``."""
    return request.getfixturevalue("run_dir")


def _reclass(d, owner_classes: dict[str, str]) -> pd.DataFrame:
    """Give the plan's units ``owner_classes`` (unit -> class); the plan as written."""
    plan = pd.read_csv(d / run.PLAN, dtype={"PLT_CN": str})
    plan["owner_class"] = plan["stand_id"].map(owner_classes).fillna(plan["owner_class"])
    plan.to_csv(d / run.PLAN, index=False)
    return plan


def _harvest(d) -> pd.DataFrame:
    _canonical(d)
    return _figure_csv(d, HARVEST_BY_OWNER_CLASS)


def test_figure_b_gives_each_owner_class_groups_harvest_per_year_per_cycle(scheduled):
    plan = _reclass(scheduled, {"12003-1": "family"})

    b = _harvest(scheduled).set_index(["owner_class_group", "cycle"])["harvest_mcuft_per_yr"]

    cycle_years = 5
    for unit, group in (("12003-1", "Family"), ("12003-3", "Public")):
        row = plan.set_index("stand_id").loc[unit]
        for c in (1, 2, 4):
            assert b[(group, c)] * 1e6 * cycle_years == pytest.approx(
                plan[plan["owner_class"] == row["owner_class"]][f"cuft_cycle_{c}"].sum())


def test_figure_b_sums_to_the_plans_harvest_every_cycle(scheduled):
    plan = pd.read_csv(scheduled / run.PLAN, dtype={"PLT_CN": str})

    b = _harvest(scheduled).groupby("cycle")["harvest_mcuft_per_yr"].sum()

    for c, value in b.items():
        assert value * 1e6 * 5 == pytest.approx(plan[f"cuft_cycle_{c}"].sum())


@pytest.mark.parametrize(("owner_class", "group"), [
    ("family", "Family"), ("corporate", "Corporate"), ("federal", "Public"),
    ("state", "Public"), ("local", "Public"), ("tribal", "Other"), ("unknown", "Other")])
def test_each_owner_class_falls_in_its_group(scheduled, owner_class, group):
    _reclass(scheduled, {u: owner_class for u in ("12003-1", "12003-2", "12003-3", "12003-4")})

    _canonical(scheduled)

    assert set(_figure_csv(scheduled, HARVEST_BY_OWNER_CLASS)["owner_class_group"]) == {group}
    assert set(_figure_csv(scheduled, MANAGEMENT_MIX)["owner_class_group"]) == {group}


def test_an_owner_class_outside_the_groups_stops_the_figures_naming_it(scheduled):
    _reclass(scheduled, {"12003-1": "martian"})

    with pytest.raises(ValueError, match="martian"):
        _canonical(scheduled)

    assert not (scheduled / os_.FIGURES_DIR).exists()
