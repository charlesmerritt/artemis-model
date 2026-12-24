"""`schedule --partition survey_unit` and `schedule-merge` (Amendment A), on a two-unit toy."""

import json

import pandas as pd
import pytest

from pipeline import run
from pipeline import schedule_partition as sp
from pipeline.s3_management import tpo_nrum as tn

CUT = "pine_plantation_short_rotation"
# Unit 1 holds counties 12003 and 12023; unit 2 holds 12005. Federal unit f sits in 12005.
STANDS = [("12003-1", "11", "Baker", "12003", "corporate", 4, "managed"),
          ("12023-1", "12", "Columbia", "12023", "corporate", 4, "managed"),
          ("12023-2", "12", "Columbia", "12023", "family", 3, "riparian"),
          ("12005-1", "13", "Bay", "12005", "corporate", 4, "managed"),
          ("12005-2", "14", "Bay", "12005", "federal", 6, "managed")]


def _run_dir(d, cut_cycle=None):
    s = pd.DataFrame(STANDS, columns=["unit_id", "PLT_CN", "county", "county_fips",
                                      "owner_class", "OWN_CODE", "unit_class"])
    s = s.assign(FORTYPCD=161, forest_branch="pine", stand_age=30, acres=1.0)
    s.to_csv(d / run.STANDS, index=False)
    cut_cycle = cut_cycle or {"11": 1, "12": 2, "13": 1, "14": 2}
    lib, cycles = [], []
    for unit, plt, *_ , unit_class in STANDS:
        for presc in (["no_management"] if unit_class == "riparian" else ["no_management", CUT]):
            lib.append({"unit_id": unit, "PLT_CN": plt, "prescription": presc,
                        "run_hash": f"{plt}-{presc}"})
    for plt, cc in cut_cycle.items():
        for presc in ["no_management", CUT]:
            for cycle in range(0, 11):
                cycles.append({"run_hash": f"{plt}-{presc}", "PLT_CN": plt, "cycle": cycle,
                               "MCuFt": 1000.0, "removed_merch_cuft_per_ac":
                                   100.0 if presc == CUT and cycle == cc else 0.0})
    pd.DataFrame(lib).drop_duplicates().to_csv(d / run.LIBRARY, index=False)
    pd.DataFrame(cycles).to_csv(d / run.CYCLES, index=False)
    pd.DataFrame({"unit_id": ["12005-2"], "nf_share": [0.0],
                  "tpo_owner_group": ["Other public"]}).to_csv(d / "tpo_owner_groups.csv",
                                                               index=False)


def _targets(d, period="2013_2024"):
    production = pd.DataFrame(
        [(2013, 3, 4, 1, 1, 0.01), (2013, 23, 4, 1, 1, 0.01), (2013, 5, 4, 1, 1, 0.01),
         (2013, 5, 2, 1, 1, 0.01)],
        columns=["YEAR", "COUNTYCD", "OWNCD", "REMCLASSCD", "SOURCECD", "MCFVOL"]
    ).assign(STATECD=12)
    units = {"12003": "1", "12023": "1", "12005": "2", "12007": "2"}
    t = tn.target_table(production, units, tn.Period(period), tn.SourceSet.ALL_SOURCES, [2013])
    path = d / "targets.csv"
    t.to_csv(path, index=False)
    return path


def _schedule(d, targets, *extra):
    run.main(["schedule", str(d), "--partition", "survey_unit", "--targets", str(targets),
              "--restarts", "2", "--workers", "1", "--cost-form", "chi_squared", *extra])


def test_unit_seeds_depend_only_on_the_base_seed_and_the_unit():
    assert sp.unit_seed(42, "12", "1") == sp.unit_seed(42, "12", "1")
    assert sp.unit_seed(42, "12", "1") != sp.unit_seed(42, "12", "2")
    assert sp.unit_seed(42, "12", "1") != sp.unit_seed(43, "12", "1")


def test_each_unit_writes_its_own_plan_and_the_merge_writes_the_state(tmp_path):
    _run_dir(tmp_path)
    targets = _targets(tmp_path)
    _schedule(tmp_path, targets)
    run.main(["schedule-merge", str(tmp_path), "--targets", str(targets)])

    for u in ("1", "2"):
        assert (tmp_path / "schedule" / u / "plan.csv.gz").exists()
    plan = pd.read_csv(tmp_path / "plan.csv.gz", dtype={"stand_id": str, "county_fips": str})
    assert sorted(plan["stand_id"]) == sorted(s[0] for s in STANDS)
    assert plan["stand_id"].is_unique
    assert plan.set_index("stand_id").loc["12005-2", "owner_group"] == "Other public"
    assert plan.set_index("stand_id").loc["12023-2", "prescription"] == "no_management"

    rec = pd.read_csv(tmp_path / sp.RECONCILIATION)
    plan_total = plan[[c for c in plan if c.startswith("cuft_cycle_")]].sum().sum()
    # target gap + plan gap = state TPO - plan, summed over owner groups and cycles
    assert (rec["target_gap_cuft"] + rec["plan_gap_cuft"]).sum() == pytest.approx(
        rec["state_tpo_cuft"].sum() - plan_total)
    dev = pd.read_csv(tmp_path / "deviation_by_cycle.csv", dtype={"county_fips": str})
    assert set(dev["level"]) == {"county", "survey_unit_owner_group", "state_owner_group"}
    # 12007 is in unit 2's TPO table but has no stands: reported, with zero volume.
    assert (dev.loc[dev["county_fips"] == "12007", "volume_cuft"] == 0).all()
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["units_missing"] == [] and summary["stands"] == len(STANDS)
    assert summary["per_unit"]["1"]["peak_pss_bytes"] >= 0


def test_rerunning_one_unit_alone_reproduces_its_plan_exactly(tmp_path):
    _run_dir(tmp_path)
    targets = _targets(tmp_path)
    _schedule(tmp_path, targets)
    first = (tmp_path / "schedule" / "1" / "plan.csv.gz").read_bytes()
    (tmp_path / "schedule" / "1" / "summary.json").unlink()     # force a rerun of unit 1
    _schedule(tmp_path, targets, "--unit", "1")
    assert (tmp_path / "schedule" / "1" / "plan.csv.gz").read_bytes() == first


def test_a_unit_done_under_the_same_config_is_skipped(tmp_path, caplog):
    _run_dir(tmp_path)
    targets = _targets(tmp_path)
    _schedule(tmp_path, targets, "--unit", "2")
    with caplog.at_level("INFO"):
        _schedule(tmp_path, targets, "--unit", "2")
    assert "already done" in caplog.text


def test_a_county_with_stands_but_no_target_row_stops_the_run(tmp_path):
    _run_dir(tmp_path)
    targets = _targets(tmp_path)
    t = tn.load_targets(targets)
    t[t["county_fips"] != "12023"].to_csv(targets, index=False)
    with pytest.raises(ValueError, match="12023"):
        _schedule(tmp_path, targets)


def test_a_federal_stand_without_the_split_stops_the_run(tmp_path):
    _run_dir(tmp_path)
    (tmp_path / "tpo_owner_groups.csv").unlink()
    with pytest.raises(ValueError, match="12005-2"):
        _schedule(tmp_path, _targets(tmp_path))


def test_units_scheduled_in_sequence_never_read_an_earlier_units_stand_lookup(tmp_path,
                                                                              monkeypatch):
    # The annealer caches stand attributes per frame. Units run one after another in one
    # process, and CPython may hand a freed unit's frame address to the next unit's frame.
    # Giving every frame the same id makes that reuse certain, so unit 2 must still read
    # its own stands rather than unit 1's (a KeyError on '12005-1' when it did not).
    from pipeline.s3_management import annealer
    _run_dir(tmp_path)
    targets = _targets(tmp_path)
    monkeypatch.setattr(annealer, "id", lambda obj: 0, raising=False)
    annealer._LOOKUPS.clear()
    _schedule(tmp_path, targets)
    for u in ("1", "2"):
        assert (tmp_path / "schedule" / u / "summary.json").exists()
