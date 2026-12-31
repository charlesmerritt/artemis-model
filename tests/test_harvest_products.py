"""Harvest by species and product (`pipeline.harvest_products`), against a fake FVS."""

import sqlite3
import stat
import sys

import pandas as pd
import pytest

from pipeline import harvest_products as hp
from pipeline.harvest_products import Product
from pipeline.s4_fvs import trajectory_library as tl
from pipeline.s4_fvs.regime_templates import ThinDBH

CN = "1234567890123456789"


def _keyfile() -> str:
    return tl.render(CN, "clearcut", [tl.Entry(ThinDBH(2027, 1.0))])


def _cuts(*rows) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=list(hp.CUT_COLUMNS))


# loblolly sawtimber (30 ft³ a tree, 24 of it sawlog), loblolly pulpwood, a red maple too small
CUTS = _cuts((2027, "131", 10.0, 14.0, 30.0, 24.0), (2027, "131", 50.0, 7.0, 4.0, 0.0),
             (2027, "316", 20.0, 5.0, 2.0, 0.0))


# ── the keyfile ─────────────────────────────────────────────────────────────────────────


def test_the_cut_list_keyfile_differs_from_the_original_by_its_two_output_records_only():
    original, changed = _keyfile().splitlines(), hp.with_cut_list(_keyfile()).splitlines()

    added = [line for line in changed if line.split()[:1] in (["CutList"], ["CutLiDB"])]
    assert [line for line in changed if line not in added] == original
    assert len(added) == 2


def test_the_database_record_is_inside_the_output_block_and_the_list_record_before_it():
    lines = [line.split()[0] for line in hp.with_cut_list(_keyfile()).splitlines() if line.strip()]

    assert lines.index("CutList") + 1 == lines.index("DataBase")
    assert lines[lines.index("Summary") + 1:lines.index("Summary") + 3] == ["CutLiDB", "End"]


def test_the_added_records_keep_fvs_ten_column_fields():
    records = {line.split()[0]: line for line in hp.with_cut_list(_keyfile()).splitlines()
               if line.startswith("CutLi")}

    assert records["CutList"][10:20].strip() == "0"          # every cycle
    assert records["CutLiDB"][10:20].strip() == "2"          # to the database only


def test_a_keyfile_without_a_summary_record_is_refused():
    with pytest.raises(hp.KeyfileShape):
        hp.with_cut_list(_keyfile().replace("Summary        2\n", ""))


# ── species and products ────────────────────────────────────────────────────────────────


def test_a_sawtimber_trees_top_is_pulpwood():
    got = hp.split_cut_list("h", CUTS).set_index(["spcd", "product"])["cuft_per_ac"]

    assert got[131, Product.SAWTIMBER] == 240.0
    assert got[131, Product.PULPWOOD] == 10 * 6 + 50 * 4
    assert got[316, Product.PULPWOOD] == 40.0


def test_products_add_up_to_merchantable_volume():
    got = hp.split_cut_list("h", CUTS)["cuft_per_ac"].sum()

    assert got == pytest.approx((CUTS["MCuFt"] * CUTS["TPA"]).sum())


def test_a_cut_falls_in_the_cycle_its_year_starts():
    cuts = _cuts((2027, "131", 1.0, 9.0, 5.0, 0.0), (2072, "131", 1.0, 9.0, 5.0, 0.0))

    assert sorted(hp.split_cut_list("h", cuts)["cycle"]) == [1, 10]


def test_more_sawlog_than_merchantable_volume_stops_the_run():
    with pytest.raises(ValueError, match="sawlog"):
        hp.split_cut_list("h", _cuts((2027, "131", 1.0, 14.0, 10.0, 12.0)))


def test_a_run_that_cuts_nothing_has_no_products():
    assert hp.split_cut_list("h", _cuts()).empty


@pytest.mark.parametrize("spcd,group", [(110, "softwood"), (221, "softwood"), (299, "softwood"),
                                        (300, "hardwood"), (827, "hardwood")])
def test_cypress_is_a_softwood_and_codes_from_300_are_hardwoods(spcd, group):
    assert hp.species_group(spcd).value == group


def test_sawtimber_starts_larger_than_pulpwood_for_both_species_groups():
    for group in hp.SpeciesGroup:
        pulp, saw = (hp.SIZE_LIMITS[group, p] for p in (Product.PULPWOOD, Product.SAWTIMBER))
        assert saw["min_dbh"] > pulp["min_dbh"] and saw["top"] > pulp["top"]


# ── agreement with the schedule ─────────────────────────────────────────────────────────


def _scheduled(**removed) -> pd.DataFrame:
    return pd.DataFrame([{"run_hash": h, "cycle": 1, "removed_merch_cuft_per_ac": v}
                         for h, v in removed.items()])


def test_a_cut_list_that_matches_the_schedule_passes():
    assert hp.check_removals(hp.split_cut_list("h", CUTS), _scheduled(h=540.4)).empty


@pytest.mark.parametrize("scheduled", [500.0, 600.0])
def test_a_cut_list_that_misses_the_schedule_is_named(scheduled):
    off = hp.check_removals(hp.split_cut_list("h", CUTS), _scheduled(h=scheduled))

    assert off["run_hash"].tolist() == ["h"]


def test_a_scheduled_harvest_with_no_cut_trees_is_caught():
    off = hp.check_removals(hp.split_cut_list("h", CUTS), _scheduled(h=540.0, missing=80.0))

    assert off["run_hash"].tolist() == ["missing"]


def test_totals_weight_each_run_by_the_acres_that_chose_it():
    weights = pd.DataFrame({"run_hash": ["h", "h"], "owner_group": ["Private", "Other public"],
                            "acres": [2.0, 1.0]})

    got = hp.harvest_table(hp.split_cut_list("h", CUTS), weights, ["owner_group"])

    totals = got.groupby("owner_group")["removed_cuft"].sum()
    assert totals.to_dict() == {"Other public": pytest.approx(540.0), "Private": pytest.approx(1080.0)}


def test_a_cut_after_the_last_scored_cycle_is_left_out_of_the_totals():
    cuts = _cuts((2072, "131", 1.0, 9.0, 5.0, 0.0), (2077, "131", 1.0, 9.0, 5.0, 0.0))
    weights = pd.DataFrame({"run_hash": ["h"], "owner_group": ["Private"], "acres": [1.0]})

    got = hp.harvest_table(hp.split_cut_list("h", cuts), weights, ["owner_group"])

    assert got["removed_cuft"].sum() == 5.0


# ── running FVS ─────────────────────────────────────────────────────────────────────────


FAKE = """#!{python}
import sqlite3, sys
key = open("run.key").read()
con = sqlite3.connect("FVS_Out.db")
if "CutLiDB" in key and {cuts}:
    con.execute("CREATE TABLE FVS_CutList (Year int, SpeciesFIA text, TPA real, DBH real, MCuFt real, SCuFt real)")
    con.executemany("INSERT INTO FVS_CutList VALUES (?,?,?,?,?,?)", {cuts})
con.commit()
sys.exit({code})
"""


@pytest.fixture
def fvs(tmp_path):
    def make(cuts=CUTS, code=0):
        path = tmp_path / "FVSsn"
        path.write_text(FAKE.format(python=sys.executable, code=code,
                                    cuts=[tuple(r) for r in cuts.astype(object).to_numpy().tolist()]))
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
        return path
    return make


@pytest.fixture
def run_dir(tmp_path):
    d = tmp_path / "run"
    (d / "keyfiles").mkdir(parents=True)
    (d / "keyfiles" / "h.key").write_text(_keyfile())
    sqlite3.connect(d / "FVS_Data.db").close()
    _scheduled(h=540.0).to_csv(d / "fvs_cycles.csv.gz", index=False)
    pd.DataFrame({"run_hash": ["h", "quiet"], "PLT_CN": CN, "owner_group": "Private",
                  "survey_unit": "1", "acres": [2.0, 9.0], "removed_cuft": [1080.0, 0.0]}).to_csv(
        tmp_path / "selected_runs.csv.gz", index=False)
    return d


def _main(run_dir, tmp_path, binary):
    hp.main([str(run_dir), "--runs", str(tmp_path / "selected_runs.csv.gz"), "--out",
             str(tmp_path / "products"), "--workers", "1", "--fvs-bin", str(binary)])
    return pd.read_csv(tmp_path / "products" / "harvest_by_species_product_owner_group.csv")


def test_the_command_reruns_the_runs_that_remove_wood_and_totals_them(run_dir, tmp_path, fvs):
    before = {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in run_dir.rglob("*")}

    got = _main(run_dir, tmp_path, fvs())

    assert got["removed_cuft"].sum() == pytest.approx(1080.0)
    assert got.groupby("product")["removed_cuft"].sum()[Product.SAWTIMBER.value] == 480.0
    assert {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in run_dir.rglob("*")} == before


def test_a_rerun_that_disagrees_with_the_schedule_writes_no_totals(run_dir, tmp_path, fvs):
    with pytest.raises(hp.RemovalsMismatch):
        _main(run_dir, tmp_path, fvs(CUTS.assign(TPA=CUTS["TPA"] * 2)))

    assert not (tmp_path / "products" / "harvest_by_species_product_owner_group.csv").exists()


def test_a_failed_run_is_listed_not_averaged_in(run_dir, tmp_path, fvs):
    with pytest.raises(SystemExit, match="failed.csv"):
        _main(run_dir, tmp_path, fvs(code=2))

    assert pd.read_csv(tmp_path / "products" / "failed.csv")["error"].tolist() == ["FVS stop code 2"]


def test_the_command_refuses_to_write_inside_the_run(run_dir, tmp_path, fvs):
    with pytest.raises(SystemExit):
        hp.main([str(run_dir), "--runs", str(tmp_path / "selected_runs.csv.gz"), "--out",
                 str(run_dir / "products"), "--fvs-bin", str(fvs())])
