"""`schedule` by survey unit and its merge (Amendment A, ADR 0010), on a two-unit toy."""

import json

import pandas as pd
import pytest

from pipeline import native
from pipeline import run
from pipeline import run_area
from pipeline import schedule_partition as sp
from pipeline.s3_management import annealer
from pipeline.s3_management import tpo_nrum as tn

CUT = "pine_plantation_short_rotation"
# Unit 1 holds counties 12003 and 12023; unit 2 holds 12005. Federal unit f sits in 12005.
STANDS = [("12003-1", "11", "Baker", "12003", "corporate", 4, "managed"),
          ("12023-1", "12", "Columbia", "12023", "corporate", 4, "managed"),
          ("12023-2", "12", "Columbia", "12023", "family", 3, "riparian"),
          ("12005-1", "13", "Bay", "12005", "corporate", 4, "managed"),
          ("12005-2", "14", "Bay", "12005", "federal", 6, "managed")]


@pytest.fixture(autouse=True)
def _fresh_stand_lookups():
    """The annealer's cache outlives a test's frames, and a new frame can reuse an old one's id (#126)."""
    annealer._LOOKUPS.clear()


BUILT = ("12003", "12023", "12005", "12007")       # leto built 12007 too: it has no stands


def _record(d, counties=BUILT, report=None):
    (d / "leto.json").write_text(json.dumps({
        **({} if report is None else {"report_counties": report}),
        "counties": {f: {"status": "done"} for f in counties}}))


def _run_dir(d, cut_cycle=None):
    _record(d)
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


def _targets(d):
    """The toy state's target table, the same volumes in both periods."""
    production = pd.DataFrame(
        [(2013, 3, 4, 1, 1, 0.01), (2013, 23, 4, 1, 1, 0.01), (2013, 5, 4, 1, 1, 0.01),
         (2013, 5, 2, 1, 1, 0.01)],
        columns=["YEAR", "COUNTYCD", "OWNCD", "REMCLASSCD", "SOURCECD", "MCFVOL"]
    ).assign(STATECD=12)
    units = {"12003": "1", "12023": "1", "12005": "2", "12007": "2"}
    t = tn.target_table(production, units, tn.Period.Y2013_2024, tn.SourceSet.ALL_SOURCES, [2013])
    path = d / "targets.csv"
    pd.concat([t, t.assign(period="2022")]).to_csv(path, index=False)
    return path


def _schedule(d, targets, *extra):
    run.main(["schedule", str(d), "--targets", str(targets), "--target-period", "2013_2024",
              "--restarts", "2", "--workers", "1", "--cost-form", "chi_squared", *extra])


def test_unit_seeds_depend_only_on_the_base_seed_and_the_unit():
    assert sp.unit_seed(42, "12", "1") == sp.unit_seed(42, "12", "1")
    assert sp.unit_seed(42, "12", "1") != sp.unit_seed(42, "12", "2")
    assert sp.unit_seed(42, "12", "1") != sp.unit_seed(43, "12", "1")


def test_each_unit_writes_its_own_plan_and_the_merge_writes_the_state(tmp_path):
    _run_dir(tmp_path)
    targets = _targets(tmp_path)
    _schedule(tmp_path, targets)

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
    assert summary["units_without_stands"] == [] and summary["stands"] == len(STANDS)
    assert summary["per_unit"]["1"]["peak_pss_bytes"] >= 0


# ── the area: whole units run, the counties asked for are reported (ADR 0010) ──────────


def _committed(monkeypatch, d, table):
    """``table`` as config/'s one committed target table."""
    config = d / "config"
    config.mkdir()
    pd.read_csv(table, dtype=str).to_csv(config / "tpo_targets_fl.csv", index=False)
    monkeypatch.setattr(run_area, "CONFIG", config)
    return config / "tpo_targets_fl.csv"


def _summary(d):
    return json.loads((d / "summary.json").read_text())


def test_schedule_finds_its_counties_targets_and_defaults_to_2022(tmp_path, monkeypatch):
    _run_dir(tmp_path)
    committed = _committed(monkeypatch, tmp_path, _targets(tmp_path))

    run.main(["schedule", str(tmp_path), "--restarts", "1", "--workers", "1"])

    assert _summary(tmp_path)["target_period"] == "2022"
    assert _summary(tmp_path)["per_unit"]["1"]["targets"] == str(committed)
    assert (tmp_path / "plan.csv.gz").exists()


def test_a_state_without_a_target_table_names_the_tool_that_builds_one(tmp_path, monkeypatch):
    _run_dir(tmp_path)
    _committed(monkeypatch, tmp_path, _targets(tmp_path))
    stands = pd.read_csv(tmp_path / run.STANDS, dtype=run.ID_DTYPES)
    stands.assign(county_fips="13007").to_csv(tmp_path / run.STANDS, index=False)
    _record(tmp_path, ["13007"])

    with pytest.raises(SystemExit, match="(?s)no TPO target table for state 13.*tpo_nrum --state 13"):
        run.main(["schedule", str(tmp_path)])


def test_part_of_a_unit_is_refused_and_the_message_names_what_is_missing(tmp_path):
    _run_dir(tmp_path)
    _record(tmp_path, ["12003", "12023", "12005"])           # 12007 was never built

    with pytest.raises(SystemExit) as stop:
        _schedule(tmp_path, _targets(tmp_path))

    message = str(stop.value)
    assert "holds 1 of survey unit 2's 2 counties" in message and "missing: 12007" in message
    assert not (tmp_path / "schedule").exists()


def test_only_the_counties_asked_for_are_reported_and_the_whole_unit_is_kept(tmp_path):
    whole, part = tmp_path / "whole", tmp_path / "part"
    for d in (whole, part):
        d.mkdir()
        _run_dir(d)
    _record(part, report=["12023"])
    _schedule(whole, _targets(whole))
    _schedule(part, _targets(part))

    # The unit's plan does not depend on what is reported from it...
    for u in ("1", "2"):
        assert ((part / "schedule" / u / "plan.csv.gz").read_bytes()
                == (whole / "schedule" / u / "plan.csv.gz").read_bytes())
    # ...and the run's plan is that plan's rows for the county asked for.
    ids = {"stand_id": str, "PLT_CN": str, "county_fips": str}
    full, cut = (pd.read_csv(d / "plan.csv.gz", dtype=ids) for d in (whole, part))
    pd.testing.assert_frame_equal(
        cut, full[full["county_fips"] == "12023"].reset_index(drop=True))
    dev = pd.read_csv(part / "deviation_by_cycle.csv", dtype={"county_fips": str})
    assert set(dev["level"]) == {"county"} and set(dev["county_fips"]) == {"12023"}
    assert not (part / sp.RECONCILIATION).exists()
    summary = _summary(part)
    assert summary["counties_reported"] == ["12023"] and summary["counties_run"] == 3
    assert summary["stands"] == 2


def test_one_whole_unit_of_a_state_is_scored_without_state_totals(tmp_path):
    _run_dir(tmp_path)
    stands = pd.read_csv(tmp_path / run.STANDS, dtype=run.ID_DTYPES)
    stands[stands["county_fips"] != "12005"].to_csv(tmp_path / run.STANDS, index=False)
    _record(tmp_path, ["12003", "12023"], report=["12003", "12023"])

    _schedule(tmp_path, _targets(tmp_path))

    dev = pd.read_csv(tmp_path / "deviation_by_cycle.csv")
    assert set(dev["level"]) == {"county", "survey_unit_owner_group"}
    assert _summary(tmp_path)["units_without_stands"] == []


def test_units_scheduled_for_different_periods_do_not_merge(tmp_path):
    _run_dir(tmp_path)
    targets = _targets(tmp_path)
    for unit, period in (("1", "2022"), ("2", "2013_2024")):
        run.main(["schedule", str(tmp_path), "--targets", str(targets), "--unit", unit,
                  "--target-period", period, "--restarts", "1", "--workers", "1"])

    with pytest.raises(SystemExit, match="different target_period"):
        run.main(["schedule-merge", str(tmp_path)])


def test_a_merge_missing_a_survey_unit_is_refused(tmp_path):
    _run_dir(tmp_path)
    _schedule(tmp_path, _targets(tmp_path), "--unit", "1")

    with pytest.raises(SystemExit, match=r"survey unit 2 is not scheduled"):
        run.main(["schedule-merge", str(tmp_path)])
    assert not (tmp_path / "plan.csv.gz").exists()
    assert not (tmp_path / "deviation_by_cycle.csv").exists()


def test_a_survey_unit_without_stands_is_not_missing(tmp_path):
    _run_dir(tmp_path)
    stands = pd.read_csv(tmp_path / run.STANDS, dtype=str)
    stands[stands["county_fips"] != "12005"].to_csv(tmp_path / run.STANDS, index=False)

    _schedule(tmp_path, _targets(tmp_path))     # unit 2 is held, but has nothing to schedule

    summary = _summary(tmp_path)
    assert (summary["units_scheduled"], summary["units_without_stands"]) == (["1"], ["2"])


def test_units_scheduled_under_different_configs_do_not_merge(tmp_path):
    _run_dir(tmp_path)
    targets = _targets(tmp_path)
    _schedule(tmp_path, targets, "--unit", "1")
    _schedule(tmp_path, targets, "--unit", "2", "--restarts", "3")

    with pytest.raises(SystemExit, match=r"(?s)different config_hash.*unit 1.*unit 2"):
        run.main(["schedule-merge", str(tmp_path)])
    assert not (tmp_path / "plan.csv.gz").exists()

    _schedule(tmp_path, targets)                # the remedy the error names
    assert _summary(tmp_path)["units_scheduled"] == ["1", "2"]


def test_units_scheduled_from_different_inputs_do_not_merge(tmp_path):
    _run_dir(tmp_path)
    targets = _targets(tmp_path)
    _schedule(tmp_path, targets, "--unit", "1")
    library = pd.read_csv(tmp_path / run.LIBRARY, dtype=str)
    library.assign(note="rebuilt").to_csv(tmp_path / run.LIBRARY, index=False)
    _schedule(tmp_path, targets, "--unit", "2")

    with pytest.raises(SystemExit, match=r"(?s)different inputs_hash.*unit 1.*unit 2"):
        run.main(["schedule-merge", str(tmp_path)])
    assert not (tmp_path / "plan.csv.gz").exists()


@pytest.mark.skipif(not native.available(), reason="no Rust kernels and no cargo")
def test_a_unit_from_the_fast_search_does_not_merge_with_an_exact_one(tmp_path):
    _run_dir(tmp_path)
    targets = _targets(tmp_path)
    _schedule(tmp_path, targets, "--unit", "1", "--backend", "python")
    _schedule(tmp_path, targets, "--unit", "2", "--backend", "rust")
    run.main(["schedule-merge", str(tmp_path)])          # the same search, so one plan

    _schedule(tmp_path, targets, "--unit", "2", "--backend", "rust_fast")
    with pytest.raises(SystemExit, match=r"(?s)different config_hash.*unit 1.*unit 2"):
        run.main(["schedule-merge", str(tmp_path)])


@pytest.mark.parametrize("command", [
    ["schedule-merge"],                                  # the units' hashes still agree
    ["schedule", "--target-period", "2022"],             # unit 1 moves on, unit 2 cannot
])
def test_a_unit_left_from_an_earlier_run_is_named(tmp_path, command):
    _run_dir(tmp_path)
    targets = _targets(tmp_path)
    _schedule(tmp_path, targets, "--unit", "1", "2")
    stands = pd.read_csv(tmp_path / run.STANDS, dtype=str)
    stands[stands["county_fips"] != "12005"].to_csv(tmp_path / run.STANDS, index=False)

    stage, *options = command
    with pytest.raises(SystemExit, match="survey unit 2 has no stands in this run: move"):
        run.main([stage, str(tmp_path), "--targets", str(targets), *options,
                  *(["--restarts", "1", "--workers", "1"] if stage == "schedule" else [])])
    assert not (tmp_path / "plan.csv.gz").exists()


def test_merging_after_the_library_changed_warns(tmp_path, caplog):
    _run_dir(tmp_path)
    _schedule(tmp_path, _targets(tmp_path))
    assert "changed after the units" not in caplog.text

    library = pd.read_csv(tmp_path / run.LIBRARY, dtype=str)
    library.assign(note="rebuilt").to_csv(tmp_path / run.LIBRARY, index=False)
    run.main(["schedule-merge", str(tmp_path)])

    assert "changed after the units" in caplog.text


def test_merging_with_nothing_scheduled_says_so(tmp_path):
    _run_dir(tmp_path)
    with pytest.raises(SystemExit, match="no survey unit is scheduled"):
        run.main(["schedule-merge", str(tmp_path)])


# ── resume and refusals ───────────────────────────────────────────────────────────────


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


@pytest.mark.skipif(not native.available(), reason="no Rust kernels and no cargo")
def test_only_the_fast_backend_makes_a_finished_unit_run_again(tmp_path):
    _run_dir(tmp_path)
    targets = _targets(tmp_path)
    summary = tmp_path / sp.SCHEDULE_DIR / "1" / "summary.json"

    _schedule(tmp_path, targets, "--backend", "python")
    plan = (tmp_path / run.PLAN).read_bytes()
    first = summary.read_text()
    _schedule(tmp_path, targets, "--backend", "rust")
    assert summary.read_text() == first             # the same plan, so it was skipped

    summary.unlink()
    _schedule(tmp_path, targets, "--backend", "rust")
    assert json.loads(summary.read_text())["backend"] == "rust"
    assert (tmp_path / run.PLAN).read_bytes() == plan

    _schedule(tmp_path, targets, "--backend", "rust_fast")
    assert json.loads(summary.read_text())["backend"] == "rust_fast"
