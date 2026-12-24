"""The trajectory library: every stand's eligible options, rendered to FVS keyfiles and run."""

import sqlite3
import stat
from pathlib import Path

import pandas as pd
import pytest

from pipeline.s3_management.regime_assignment import load_regimes_config
from pipeline.s4_fvs import regime_templates as rt
from pipeline.s4_fvs import trajectory_library as tl

CONFIG = load_regimes_config()


def _stands():
    return pd.DataFrame({
        "unit_id": ["u1", "u2", "rip"],
        "PLT_CN": ["1234567890123456789", "1234567890123456789", "1234567890123456789"],
        "stand_age": [22, 22, 22],
        "unit_class": ["upland", "upland", "riparian"],
        "owner_class": ["corporate", "family", "corporate"],
        "forest_branch": ["pine", "pine", "pine"],
    })


def test_the_open_library_never_offers_planted_pine_to_hardwood():
    regimes = tl.regimes_for(tl.OPEN_LIBRARY, CONFIG, "corporate", "hardwood")

    assert "pine_plantation_short_rotation" not in regimes
    assert {"natural_short_rotation", "hardwood_clearcut_regen", "no_management"} <= set(regimes)


def test_a_repeating_rotation_clearcuts_again_inside_the_horizon_with_its_own_regeneration():
    entries = tl.build_entries(CONFIG, "pine_plantation_short_rotation", 0.0,
                               tl.RotationMode.REPEAT, stand_sdi=None)
    clearcuts = [e for e in entries if e.thin.proportion >= 1.0]

    assert len(clearcuts) >= 2
    assert all(e.regen for e in clearcuts)
    assert all(e.thin.year <= tl.LAST_ENTRY_YEAR for e in entries)


def test_a_single_rotation_clearcuts_once():
    entries = tl.build_entries(CONFIG, "pine_plantation_short_rotation", 0.0,
                               tl.RotationMode.SINGLE, stand_sdi=None)

    assert sum(e.thin.proportion >= 1.0 for e in entries) == 1


def test_an_offset_moves_regeneration_with_its_harvest_and_drops_what_leaves_the_horizon():
    entries = tl.build_entries(CONFIG, "pine_plantation_short_rotation", 22.0,
                               tl.RotationMode.SINGLE, stand_sdi=None)

    shifted = tl.shift_entries(entries, 25)

    assert all(e.thin.year <= tl.LAST_ENTRY_YEAR for e in shifted)
    for before, after in zip(entries, shifted):
        assert after.thin.year == before.thin.year + 25
        assert [r.year for r in after.regen] == [r.year + 25 for r in before.regen]
    assert tl.shift_entries(entries, 100) == []


def test_a_single_rotation_renders_byte_identical_to_regime_templates():
    template, params = tl.resolve_first_rotation(CONFIG, "pine_plantation_short_rotation", 22.0)
    entries = tl.build_entries(CONFIG, "pine_plantation_short_rotation", 22.0,
                               tl.RotationMode.SINGLE, stand_sdi=None)

    ours = tl.render("1234567890123456789", template, entries)
    theirs = rt.render_keyfile("S1234567890123456789", "1234567890123456789", template, params,
                               num_cycle=tl.NUM_CYCLE)

    assert ours == theirs


def test_a_leto_inventory_keyfile_reads_leto_table_names():
    text = tl.render("MU7", "no_management", [], tables=tl.LETO_TABLES)

    assert "SELECT * FROM FVS_StandInit WHERE" in text
    assert "SELECT * FROM FVS_TreeInit WHERE" in text


def test_enumerate_shares_runs_by_plot_and_gives_riparian_only_no_management():
    keyfiles: dict[str, str] = {}

    lib = tl.enumerate_library(tl.OPEN_LIBRARY, _stands(), sdi={}, keyfiles=keyfiles, config=CONFIG)

    assert lib.loc[lib["unit_id"] == "rip", "prescription"].tolist() == ["no_management"]
    assert not lib.duplicated(["unit_id", "prescription"]).any()
    assert set(lib["run_hash"]) == set(keyfiles)
    # u1 and u2 share a plot, so an option both may take is one run, not two.
    both = lib[lib["unit_id"].isin(["u1", "u2"])].groupby("prescription")["run_hash"].nunique()
    assert (both == 1).all()
    assert lib["PLT_CN"].eq("1234567890123456789").all()
    offsets = {tl.split_label(p)[1] for p in lib["prescription"]}
    assert offsets <= set(tl.OFFSETS_0_25)


def test_a_non_timberland_unit_is_offered_only_no_management():
    stands = _stands().assign(unit_class=["upland", "upland", "non_timberland"])

    lib = tl.enumerate_library(tl.OPEN_LIBRARY, stands, sdi={}, keyfiles={}, config=CONFIG)

    assert lib.loc[lib["unit_id"] == "rip", "prescription"].tolist() == ["no_management"]


def test_split_label_round_trips():
    assert tl.split_label(tl.variant_label("public_thin_restore", 10)) == ("public_thin_restore", 10)
    assert tl.split_label("no_management") == ("no_management", 0)


def test_merge_harvest_year_rows_takes_removals_from_the_cut_and_state_from_after_it():
    raw = pd.DataFrame({
        "PLT_CN": ["1"] * 3, "prescription": ["p"] * 3, "Year": [2027, 2032, 2032],
        "RmvCode": [0, 1, 2], "RMCuFt": [0.0, 900.0, 0.0], "MCuFt": [1000.0, 1100.0, 200.0],
        "RTpa": [0.0, 300.0, 0.0], "RTCuFt": [0.0, 950.0, 0.0], "RBdFt": [0.0, 10.0, 0.0],
    })

    out = tl.merge_harvest_year_rows(raw).set_index("Year")

    assert len(out) == 2
    assert out.loc[2032, "RMCuFt"] == 900.0 and out.loc[2032, "MCuFt"] == 200.0


def test_stand_sdi_tables_key_on_exact_stand_ids():
    trees = pd.DataFrame({"STAND_CN": ["1234567890123456789"] * 2, "SPECIES": ["131", "611"],
                          "HISTORY": [1, 1], "TREE_COUNT": [10.0, 5.0], "DIAMETER": [10.0, 10.0]})

    sdi = tl.stand_sdi_tables(trees)

    assert set(sdi) == {"1234567890123456789"}
    assert set(sdi["1234567890123456789"]) == {"LP", "SU"}


def test_a_failed_fvs_run_is_recorded_and_writes_no_trajectory(tmp_path):
    fake = tmp_path / "FVSsn"
    fake.write_text("#!/bin/sh\nexit 2\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    data_db = tmp_path / "FVS_Data.db"
    data_db.write_bytes(b"")
    paths = tl.RunPaths(work=tmp_path / "work", data_db=data_db, fvs_bin=fake)

    with pytest.raises(tl.FvsCannotRun, match="FVS stop code 2"):
        tl.run_fvs({"h1": "keyfile text"}, {"h1": "1"}, paths, workers=1)

    failures = pd.read_csv(paths.failures)
    assert failures.to_dict("records") == [{"run_hash": "h1", "error": "FVS stop code 2"}]
    assert not paths.cycles.exists()


@pytest.mark.parametrize("policy", [tl.OPEN_LIBRARY])
def test_the_open_library_is_the_decks_repeat_offsets_25(policy):
    assert policy.rotations is tl.RotationMode.REPEAT
    assert policy.forest_types is tl.ForestTypeRule.FILTER
    assert policy.offsets == (0, 5, 10, 15, 20, 25)


def test_stand_sdi_tables_read_letos_alpha_species_and_a_tree_table_without_history():
    # leto_database.prepare_trees: SPECIES through the crosswalk (SN alpha), no HISTORY column
    trees = pd.DataFrame({"STAND_CN": ["12001-7"] * 3, "SPECIES": ["LP", "SU", "131"],
                          "TREE_COUNT": [10.0, 5.0, 2.0], "DIAMETER": [10.0, 10.0, 10.0]})

    sdi = tl.stand_sdi_tables(trees)

    assert set(sdi["12001-7"]) == {"LP", "SU"}
    assert sdi["12001-7"]["LP"] == pytest.approx(12.0 / 5.0 * sdi["12001-7"]["SU"])


def _inventory_db(path, trees):
    with sqlite3.connect(path) as con:
        pd.DataFrame({"STAND_CN": ["1234567890123456789", "2"], "AGE": [30, 30]}).to_sql(
            tl.PLOT_TABLES.stand, con, index=False)
        pd.DataFrame(trees).to_sql(tl.PLOT_TABLES.tree, con, index=False)


def test_inventory_fingerprints_change_only_for_the_stand_whose_trees_changed(tmp_path):
    rows = {"STAND_CN": ["1234567890123456789", "2", "2"], "SPECIES": ["LP", "LP", "SA"],
            "DIAMETER": [8.0, 6.0, 4.0]}
    _inventory_db(tmp_path / "a.db", rows)
    _inventory_db(tmp_path / "b.db", {**rows, "DIAMETER": [8.0, 6.0, 5.0]})
    _inventory_db(tmp_path / "c.db", {k: v[::-1] for k, v in rows.items()})   # rows reordered

    a, b, c = (tl.inventory_fingerprints(sqlite3.connect(tmp_path / f"{n}.db"), tl.PLOT_TABLES)
               for n in "abc")

    assert set(a) == {"1234567890123456789", "2"}
    assert a["1234567890123456789"] == b["1234567890123456789"]
    assert a["2"] != b["2"]
    assert a == c


def test_a_stand_whose_inventory_changed_gets_a_new_run_even_with_the_same_keyfile():
    def hashes(inventory):
        lib = tl.enumerate_library(tl.OPEN_LIBRARY, _stands(), sdi={}, keyfiles={},
                                   config=CONFIG, inventory=inventory)
        return set(lib["run_hash"])

    assert hashes({"1234567890123456789": "old"}) == hashes({"1234567890123456789": "old"})
    assert hashes({"1234567890123456789": "old"}).isdisjoint(hashes({"1234567890123456789": "new"}))


def _succeeding_fvs(tmp_path):
    """A stand-in FVSsn that writes a complete FVS_Summary2 and logs each call."""
    calls = tmp_path / "calls.log"
    fake = tmp_path / "FVSsn"
    fake.write_text(f"""#!/usr/bin/env python3
import sqlite3
open({str(calls)!r}, "a").write("run\\n")
con = sqlite3.connect("FVS_Out.db")
con.execute("CREATE TABLE FVS_Summary2 (Year INT, RmvCode INT, Age INT, BA REAL, MCuFt REAL,"
            " RTpa REAL, RTCuFt REAL, RMCuFt REAL, RBdFt REAL)")
for c in range({tl.NUM_CYCLE + 1}):
    con.execute("INSERT INTO FVS_Summary2 VALUES (?,0,?,?,?,0,0,?,0)",
                ({tl.INV_YEAR} + 5 * c, 10 + 5 * c, 50.5 + c, 1000.25 + c, 0.1 * c))
con.commit()
""")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    data_db = tmp_path / "FVS_Data.db"
    data_db.write_bytes(b"")
    return tl.RunPaths(work=tmp_path / "work", data_db=data_db, fvs_bin=fake), calls


def _fail_on(paths, text):
    """Make the stand-in FVSsn stop with code 2 on any keyfile that contains ``text``."""
    script = paths.fvs_bin.read_text()
    paths.fvs_bin.write_text(script.replace(
        "import sqlite3\n", f"import sqlite3, sys\n{text!r} in open('run.key').read() and sys.exit(2)\n", 1))


def test_a_few_failed_runs_are_a_warning_and_the_rest_are_kept(tmp_path, caplog):
    paths, _ = _succeeding_fvs(tmp_path)
    _fail_on(paths, "bad")
    keyfiles = {**{f"h{i}": "good" for i in range(9)}, "h9": "bad"}

    tl.run_fvs(keyfiles, {h: "1" for h in keyfiles}, paths, workers=2)

    assert pd.read_csv(paths.failures)["run_hash"].tolist() == ["h9"]
    assert pd.read_csv(paths.cycles)["run_hash"].nunique() == 9
    assert [r.levelname for r in caplog.records if "1 failed of 10" in r.message] == ["WARNING"]


def test_fvs_failing_every_run_stops_after_the_trial_runs(tmp_path):
    paths, calls = _succeeding_fvs(tmp_path)
    paths.fvs_bin.write_text(f"#!/bin/sh\necho run >> {calls}\nexit 20\n")
    keyfiles = {f"h{i:03d}": "keyfile" for i in range(200)}

    with pytest.raises(tl.FvsCannotRun, match=f"first {tl.TRIAL_RUNS} of 200 .*stop code 20"):
        tl.run_fvs(keyfiles, {h: "1" for h in keyfiles}, paths, workers=1)

    assert len(calls.read_text().splitlines()) < 50     # the rest were never started
    assert len(pd.read_csv(paths.failures)) == tl.TRIAL_RUNS


def test_a_finished_library_retrying_only_its_known_failures_still_succeeds(tmp_path):
    paths, _ = _succeeding_fvs(tmp_path)
    _fail_on(paths, "bad")
    keyfiles = {**{f"h{i}": "good" for i in range(3)}, **{f"x{i}": "bad" for i in range(4)}}
    plt_of = {h: "1" for h in keyfiles}
    tl.run_fvs(keyfiles, plt_of, paths, workers=1)
    before = paths.cycles.read_bytes()

    tl.run_fvs(keyfiles, plt_of, paths, workers=1)      # Florida's 4 failures, retried

    assert paths.cycles.read_bytes() == before


def test_a_resumed_library_stops_when_fvs_no_longer_works(tmp_path):
    paths, _ = _succeeding_fvs(tmp_path)
    tl.run_fvs({"h0": "good"}, {"h0": "1"}, paths, workers=1)
    paths.fvs_bin.write_text("#!/bin/sh\nexit 20\n")
    keyfiles = {f"h{i}": "good" for i in range(4)}

    with pytest.raises(tl.FvsCannotRun):
        tl.run_fvs(keyfiles, {h: "1" for h in keyfiles}, paths, workers=1)

    assert set(pd.read_csv(paths.cycles)["run_hash"]) == {"h0"}


@pytest.mark.parametrize("executable", [None, False])
def test_a_missing_or_unrunnable_fvs_program_stops_before_any_work(tmp_path, executable):
    paths, _ = _succeeding_fvs(tmp_path)
    if executable is None:
        paths.fvs_bin.unlink()
    else:
        paths.fvs_bin.chmod(0o644)

    with pytest.raises(tl.FvsCannotRun, match="FVSSN_BIN"):
        tl.run_fvs({"h1": "keyfile"}, {"h1": "1"}, paths, workers=1)

    assert not paths.keyfiles.exists()


def test_runs_finished_before_a_crash_are_kept_and_not_rerun(tmp_path, monkeypatch):
    paths, calls = _succeeding_fvs(tmp_path)
    keyfiles = {f"h{i}": f"keyfile {i}" for i in range(3)}
    plt_of = {h: "1234567890123456789" for h in keyfiles}
    write_part = tl._write_part
    written = []

    def crash_after_first_part(*args, **kwargs):
        if written:
            raise RuntimeError("killed")
        written.append(write_part(*args, **kwargs))

    monkeypatch.setattr(tl, "_write_part", crash_after_first_part)
    with pytest.raises(RuntimeError):
        tl.run_fvs(keyfiles, plt_of, paths, workers=1, checkpoint_runs=1)
    monkeypatch.setattr(tl, "_write_part", write_part)
    before = len(calls.read_text().splitlines())

    tl.run_fvs(keyfiles, plt_of, paths, workers=1, checkpoint_runs=1)

    assert len(calls.read_text().splitlines()) - before == 2
    cycles = pd.read_csv(paths.cycles, dtype={"PLT_CN": str})
    assert sorted(cycles["run_hash"].unique()) == ["h0", "h1", "h2"]
    assert not paths.parts.exists()


def test_checkpointed_cycles_equal_one_pass_and_keep_exact_ids(tmp_path):
    paths, _ = _succeeding_fvs(tmp_path)
    keyfiles = {f"h{i}": f"keyfile {i}" for i in range(5)}
    plt_of = {h: ("1234567890123456789" if i % 2 else "987654321098765432")
              for i, h in enumerate(keyfiles)}

    tl.run_fvs(keyfiles, plt_of, paths, workers=2, checkpoint_runs=2)

    cycles = pd.read_csv(paths.cycles, dtype={"PLT_CN": str})
    assert list(cycles.columns) == ["run_hash", "PLT_CN", "cycle", "calendar_year", "Age", "BA",
                                    "MCuFt", "removed_merch_cuft_per_ac"]
    key = ["PLT_CN", "run_hash", "calendar_year"]
    assert cycles[key].equals(cycles.sort_values(key)[key].reset_index(drop=True))
    assert set(cycles["PLT_CN"]) == {"1234567890123456789", "987654321098765432"}
    assert len(cycles) == 5 * (tl.NUM_CYCLE + 1)
    assert cycles["MCuFt"].iloc[1] == 1001.25


def test_a_relative_run_folder_still_gives_fvs_its_data(tmp_path, monkeypatch):
    paths, _ = _succeeding_fvs(tmp_path)
    fake = paths.fvs_bin
    fake.write_text(fake.read_text().replace(
        "import sqlite3\n", "import os, sqlite3, sys\nos.path.exists('FVS_Data.db') or sys.exit(20)\n", 1))
    monkeypatch.chdir(tmp_path)
    relative = tl.RunPaths(work=Path("work"), data_db=Path("FVS_Data.db"), fvs_bin=fake)

    tl.run_fvs({"h1": "keyfile"}, {"h1": "1"}, relative, workers=1)

    assert pd.read_csv(relative.failures).empty
    assert set(pd.read_csv(relative.cycles)["run_hash"]) == {"h1"}


def test_finished_runs_are_released_once_checkpointed(tmp_path, monkeypatch):
    import gc
    import weakref

    paths, _ = _succeeding_fvs(tmp_path)
    keyfiles = {f"h{i}": f"keyfile {i}" for i in range(6)}
    write_part = tl._write_part
    checkpointed, alive = [], []

    def track_checkpointed_rows(parts, frames):
        gc.collect()
        alive.append(sum(ref() is not None for ref in checkpointed))
        checkpointed.extend(weakref.ref(f) for f in frames)
        return write_part(parts, frames)

    monkeypatch.setattr(tl, "_write_part", track_checkpointed_rows)
    tl.run_fvs(keyfiles, {h: "1" for h in keyfiles}, paths, workers=1, checkpoint_runs=1)

    assert len(alive) == 6 and max(alive) == 0
