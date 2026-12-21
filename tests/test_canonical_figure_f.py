"""Figure F, inventory and harvest over time with FIA growing stock, and the stage's EVALID gate.

Tested through the ``outputs`` stage on the outputs-stage run folder (`test_outputs_stage`),
with EVALID tables written to a stand-in config folder, never the committed ones.
"""

import pandas as pd
import pytest

from pipeline import fia_evalid
from pipeline import outputs_stage as os_
from pipeline import run
from tests import test_outputs_stage
from tests.test_outputs_stage import _canonical

outputs_run_dir = test_outputs_stage.run_dir      # its fixture, wrapped by ``run_dir`` below

INVENTORY = "f_inventory_and_harvest"
ACRES = 6.5                               # the fixture's four planned units
STATE_GROWING_STOCK = 5_000_000.0         # FIA's state row, ft³
STATE_SE_PCT = 4.0


def _evalid(state: str, counties: dict[str, float], growing_stock: float,
            se_pct: float = STATE_SE_PCT, eval_grp: str = "122025") -> pd.DataFrame:
    """An EVALID table (`fia_evalid.COLUMNS`) whose county rows do not sum to the state row."""
    rows = [{"geography": "county", "state_fips": state, "county_fips": fips,
             "county_name": f"County {fips}", "attribute": "growing_stock_cuft", "snum": 15,
             "estimate": value, "se_pct": 20.0, "plots": 10}
            for fips, value in counties.items()]
    rows.append({"geography": "state", "state_fips": state, "county_fips": None,
                 "county_name": None, "attribute": "growing_stock_cuft", "snum": 15,
                 "estimate": growing_stock, "se_pct": se_pct, "plots": 900})
    rows += [{"geography": "state", "state_fips": state, "county_fips": None,     # the rest
              "county_name": None, "attribute": a.value, "snum": a.snum, "estimate": 123.0,
              "se_pct": 1.0, "plots": 900}
             for a in fia_evalid.Attribute if a is not fia_evalid.Attribute.GROWING_STOCK]
    table = pd.DataFrame(rows).assign(eval_grp=eval_grp, query="{}", fetched_on="2026-12-15",
                                      source="fixture")
    return table[list(fia_evalid.COLUMNS)]


def _figure_csv(d) -> pd.DataFrame:
    return pd.read_csv(d / os_.FIGURES_DIR / f"{INVENTORY}.csv", dtype={"fia_eval_grp": str})


@pytest.fixture
def config(tmp_path, monkeypatch):
    """A stand-in for ``config/``: the stage reads EVALID tables from here."""
    folder = tmp_path / "config"
    folder.mkdir()
    monkeypatch.setattr(fia_evalid, "CONFIG", folder)
    return folder


@pytest.fixture
def run_dir(outputs_run_dir, config):
    """The outputs-stage run folder (one Florida county) with Florida's EVALID table."""
    _evalid("12", {"12003": 1000.0, "12001": 2000.0}, STATE_GROWING_STOCK).to_csv(
        fia_evalid.table_path("12"), index=False)
    return outputs_run_dir


def test_figure_f_gives_standing_inventory_and_harvest_per_year_per_cycle(run_dir):
    _canonical(run_dir)

    f = _figure_csv(run_dir).set_index("cycle")
    # Every fixture run stands at 1000 + 10 c ft³/ac; 6.5 planned acres.
    assert f.loc[0, "inventory_mcuft"] == pytest.approx(1000 * ACRES / 1e6)
    assert f.loc[7, "inventory_mcuft"] == pytest.approx(1070 * ACRES / 1e6)
    assert f.loc[7, "calendar_year"] == 2057
    # Cycle 1: 3 ac clearcut at 300 ft³/ac; cycle 4: 3 ac at 400; a 5-year cycle.
    assert f.loc[1, "harvest_mcuft_per_yr"] == pytest.approx(900 / 5 / 1e6)
    assert f.loc[4, "harvest_mcuft_per_yr"] == pytest.approx(1200 / 5 / 1e6)
    assert f.loc[3, "harvest_mcuft_per_yr"] == 0.0
    assert pd.isna(f.loc[0, "harvest_mcuft_per_yr"])          # the initial state, no harvest
    assert list(f.index) == list(range(11))


def test_figure_f_marks_fias_state_growing_stock_at_the_inventory_year_never_a_county_sum(run_dir):
    _canonical(run_dir)

    f = _figure_csv(run_dir).set_index("cycle")
    # The state row (5,000,000 ft³), not the county rows' 3,000, and not 5,000,000 + 3,000.
    assert f.loc[0, "fia_growing_stock_mcuft"] == pytest.approx(STATE_GROWING_STOCK / 1e6)
    assert f.loc[0, "fia_se_mcuft"] == pytest.approx(STATE_GROWING_STOCK * 0.04 / 1e6)
    assert f.loc[0, "fia_se_pct"] == pytest.approx(STATE_SE_PCT)
    assert f.loc[0, "fia_eval_grp"] == "122025"
    assert f.loc[1:, "fia_growing_stock_mcuft"].isna().all()   # one point, at 2022


def test_a_run_whose_state_has_no_evalid_table_stops_the_figures_naming_the_fetch_command(run_dir):
    _canonical(run_dir)
    good = (run_dir / os_.FIGURES_DIR / f"{INVENTORY}.csv").read_bytes()
    fia_evalid.table_path("12").unlink()

    with pytest.raises(FileNotFoundError, match=r"main\.py fia-evalid --state 12"):
        _canonical(run_dir)

    assert not (run_dir / os_.OUT_DIR).exists()                # no partial figure set
    kept = run_dir / os_.PREVIOUS_OUT_DIR / os_.FIGURES_DIR.relative_to(os_.OUT_DIR)
    assert (kept / f"{INVENTORY}.csv").read_bytes() == good


def test_main_outputs_stops_without_the_runs_evalid_table(outputs_run_dir, config):
    with pytest.raises(FileNotFoundError, match=r"fia-evalid --state 12"):
        run.main(["outputs", str(outputs_run_dir), "--rasters", "vegetation", "--qa", "none",
                  "--figures", "canonical"])


def _two_states(d) -> None:
    """Key the plan by county FIPS, with the riparian unit in Georgia (13001)."""
    plan = pd.read_csv(d / run.PLAN, dtype={"stand_id": str, "PLT_CN": str})
    plan.insert(plan.columns.get_loc("county") + 1, "county_fips",
                ["13001" if u == "12003-4" else "12003" for u in plan["stand_id"]])
    plan.to_csv(d / run.PLAN, index=False)


def test_a_multi_state_run_reads_each_states_table_and_adds_their_state_rows(run_dir):
    _two_states(run_dir)
    _evalid("13", {"13001": 10.0}, 2_000_000.0, se_pct=5.0, eval_grp="132024").to_csv(
        fia_evalid.table_path("13"), index=False)

    _canonical(run_dir)

    f = _figure_csv(run_dir).set_index("cycle")
    assert f.loc[0, "fia_growing_stock_mcuft"] == pytest.approx(7.0)
    # States are sampled independently: 200,000 and 100,000 ft³ errors add in quadrature.
    assert f.loc[0, "fia_se_mcuft"] == pytest.approx(5e10 ** 0.5 / 1e6)
    assert f.loc[0, "fia_eval_grp"] == "122025;132024"


def test_a_multi_state_run_missing_one_states_table_names_that_state(run_dir):
    _two_states(run_dir)

    with pytest.raises(FileNotFoundError, match=r"fia-evalid --state 13"):
        _canonical(run_dir)


def test_figure_f_notes_the_gap_between_fvs_merchantable_volume_and_fia_growing_stock(run_dir):
    _canonical(run_dir)

    page = (run_dir / os_.FIGURES_DIR / "index.html").read_text()
    caption = page[page.index(f'src="{INVENTORY}.png"'):page.index(f'href="{INVENTORY}.csv"')]
    assert "FVS merchantable ft³" in caption and "FIA growing stock" in caption
