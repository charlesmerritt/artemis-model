"""Figure A (#242): standing volume maps at the stage years, and ``--figure-years``.

Tested through the ``outputs`` stage seam on ``test_outputs_stage``'s run folder, whose
vegetation COGs hold 2x2 cells per planned unit and a masked unit (nodata). The fixture here
gives each FVS run its own volume, so the statistics tell cells apart, and a clearcut leaves
one unit at zero volume in 2047: still mapped, unlike the masked land.
"""

import json

import pandas as pd
import pytest

from pipeline import outputs_stage as os_
from pipeline import run
from pipeline.leto_riparian import SQUARE_METERS_PER_ACRE
from tests import test_outputs_stage as fixture

STANDING_VOLUME = "a_standing_volume"
CELL_ACRES = fixture.CELL ** 2 / SQUARE_METERS_PER_ACRE
MAPPED_CELLS = 16                         # 4 planned units x 2x2 cells; the masked unit is nodata
BASE_VOLUME = {"h-thin": 1000.0, "h-cut": 2000.0, "h-none": 1000.0, "h-none2": 3000.0}
ZERO_IN_2047 = "h-cut"                    # cut to nothing: zero volume, not masked land


@pytest.fixture
def run_dir(tmp_path, monkeypatch):
    """``test_outputs_stage``'s run folder, each FVS run with its own ``MCuFt`` (+10 a cycle)."""
    d = fixture.run_dir.__wrapped__(tmp_path, monkeypatch)
    cycles = pd.read_csv(d / run.CYCLES, dtype={"PLT_CN": str})
    cycles["MCuFt"] = cycles["run_hash"].map(BASE_VOLUME) + 10 * cycles["cycle"]
    cycles.loc[(cycles["run_hash"] == ZERO_IN_2047) & (cycles["calendar_year"] == 2047),
               "MCuFt"] = 0.0
    cycles.to_csv(d / run.CYCLES, index=False)
    return d


def _canonical(d, **kwargs):
    return os_.run_outputs(d, rasters=os_.RasterSet.VEGETATION, qa=os_.QaLevel.NONE,
                           figures=os_.FigureSet.CANONICAL, **kwargs)


def _figure_a(d) -> pd.DataFrame:
    return pd.read_csv(d / os_.FIGURES_DIR / f"{STANDING_VOLUME}.csv").set_index("calendar_year")


def test_figure_a_maps_the_first_middle_and_last_cycle_years_by_default(run_dir):
    _canonical(run_dir)

    a = _figure_a(run_dir)
    assert list(a.index) == [2022, 2047, 2072]
    assert (run_dir / os_.FIGURES_DIR / f"{STANDING_VOLUME}.png").exists()


def test_figure_a_summarises_each_years_cog_with_masked_cells_excluded(run_dir):
    _canonical(run_dir)

    a = _figure_a(run_dir)
    # 2022: 8 cells of h-thin at 1000, 4 of h-cut at 2000, 4 riparian cells at 3000.
    assert a.loc[2022, "mean_cuft_per_ac"] == pytest.approx(28000 / 16)
    assert a.loc[2022, "p50_cuft_per_ac"] == pytest.approx(1500.0)
    assert a.loc[2022, "max_cuft_per_ac"] == pytest.approx(3000.0)
    # 2047: h-cut's cells are at zero volume and still count; 1050 x 8 + 3050 x 4.
    assert a.loc[2047, "mean_cuft_per_ac"] == pytest.approx(20600 / 16)
    assert a.loc[2047, "min_cuft_per_ac"] == 0.0
    assert a.loc[2072, "mean_cuft_per_ac"] == pytest.approx(29600 / 16)
    assert a["forested_acres"].tolist() == pytest.approx([MAPPED_CELLS * CELL_ACRES] * 3)


def test_figure_a_statistics_count_every_cell_however_coarse_the_map(run_dir, monkeypatch):
    # A statewide COG is read for the map at overview resolution, where an averaged overview
    # cell is valid if any cell under it is: the statistics must come from the full grid.
    from pipeline.canonical_figures import a_standing_volume
    monkeypatch.setattr(a_standing_volume, "MAP_PIXELS", 2)
    _canonical(run_dir)

    a = _figure_a(run_dir)
    assert a["forested_acres"].tolist() == pytest.approx([MAPPED_CELLS * CELL_ACRES] * 3)
    assert a.loc[2022, "mean_cuft_per_ac"] == pytest.approx(28000 / 16)
    assert a.loc[2047, "min_cuft_per_ac"] == 0.0


def test_figure_a_panels_share_one_colour_scale_over_the_pooled_years(run_dir):
    _canonical(run_dir)

    a = _figure_a(run_dir)
    assert a["scale_min_cuft_per_ac"].tolist() == [0.0] * 3
    assert a["scale_max_cuft_per_ac"].tolist() == pytest.approx([3100.0] * 3)


def test_figure_years_choose_the_stage_years(run_dir):
    _canonical(run_dir, figure_years=[2032, 2072])

    a = _figure_a(run_dir)
    assert list(a.index) == [2032, 2072]
    # 1020 x 8, 2020 x 4, 3020 x 4
    assert a.loc[2032, "mean_cuft_per_ac"] == pytest.approx(28320 / 16)


def test_a_stage_year_that_is_not_a_cycle_year_is_refused_before_any_work(run_dir):
    os_.run_outputs(run_dir, rasters=os_.RasterSet.NONE, qa=os_.QaLevel.NONE)
    good = (run_dir / os_.TABLE).read_bytes()

    with pytest.raises(os_.UnknownStageYear, match=r"2030.*2022, 2027, 2032.*2072"):
        _canonical(run_dir, figure_years=[2022, 2030])

    assert (run_dir / os_.TABLE).read_bytes() == good          # untouched, not set aside
    assert not (run_dir / os_.PREVIOUS_OUT_DIR).exists()


def test_the_record_names_the_stage_years(run_dir):
    _canonical(run_dir)

    assert json.loads((run_dir / os_.RECORD).read_text())["figure_years"] == [2022, 2047, 2072]


def test_main_outputs_takes_figure_years(run_dir):
    run.main(["outputs", str(run_dir), "--rasters", "vegetation", "--qa", "none",
              "--figures", "canonical", "--figure-years", "2027", "2052"])

    assert list(_figure_a(run_dir).index) == [2027, 2052]
    assert json.loads((run_dir / os_.RECORD).read_text())["figure_years"] == [2027, 2052]


def test_main_outputs_refuses_an_unknown_figure_year_at_argument_time(run_dir, capsys):
    with pytest.raises(SystemExit):
        run.main(["outputs", str(run_dir), "--figures", "canonical", "--figure-years", "2030"])

    assert "2030" in (err := capsys.readouterr().err) and "2022, 2027" in err
    assert not (run_dir / os_.OUT_DIR).exists()
