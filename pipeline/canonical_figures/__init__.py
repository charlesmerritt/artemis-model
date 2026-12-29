"""The canonical figures: the ``outputs`` stage's presentation set (``--figures canonical``).

:func:`write` puts every figure in ``<run_dir>/outputs/figures/`` as ``<stem>.png`` beside
``<stem>.csv``, then ``index.html``, a contact sheet that links them and fetches nothing. The
diagnostic plots in ``qa/outputs/`` are a separate thing (`pipeline.outputs_figures`).

**The data frame is the contract.** A figure is two functions: ``data`` computes a frame
from the stage's :class:`FigureInputs`, which is written as the CSV, and ``draw`` makes the
PNG from that frame alone. Tests assert on the CSV, never on pixels. Columns name their units
(``harvest_mcuft_per_yr``). Titles are descriptive; computed numbers go in subtitles. Colours,
inks and the font come from :mod:`pipeline.canonical_figures.style`, applied around ``draw``.

**Adding a figure** is one new module in this package, ``<letter>_<name>.py``, that defines
``FIGURE = CanonicalFigure(stem, caption, data, draw)`` with ``stem`` equal to the module
name. :func:`figures` finds every such module, so no shared list is edited, and orders them
by stem (A, C, D, ...). A figure that lacks an input it needs raises
:class:`MissingFigureInput` naming it; the stage then restores the previous outputs.
"""

from __future__ import annotations

import html
import importlib
import pkgutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import matplotlib

matplotlib.use("Agg")
import pandas as pd
from matplotlib.figure import Figure

from pipeline.canonical_figures import style

if TYPE_CHECKING:
    from pipeline.outputs_stage import Grid

INDEX = "index.html"


@dataclass(frozen=True)
class FigureInputs:
    """What the stage hands every figure: its run folder and what it has already built."""

    run_dir: Path
    table: pd.DataFrame          # the trajectory table (`outputs_stage.trajectory_table`)
    plan: pd.DataFrame           # plan.csv.gz, ``stand_id`` read as ``unit_id``
    grid: Grid                   # the stage's raster grid
    cycle_years: int             # the projection's cycle length: per-cycle volume / this = per year
    stage_years: tuple[int, ...] = ()   # the calendar years the maps show (``--figure-years``)


class CanonicalFigure(NamedTuple):
    stem: str                                        # the PNG's and CSV's file name
    caption: str                                     # its line on the contact sheet
    data: Callable[[FigureInputs], pd.DataFrame]     # the CSV
    draw: Callable[[pd.DataFrame], Figure]           # the PNG, from the CSV's frame alone


class MissingFigureInput(FileNotFoundError):
    """A figure's input (a run file, a committed table) is not there."""


def figures() -> list[CanonicalFigure]:
    """Every figure module's ``FIGURE`` in this package, ordered by stem."""
    found = []
    for module in pkgutil.iter_modules(__path__):
        figure = getattr(importlib.import_module(f"{__name__}.{module.name}"), "FIGURE", None)
        if figure is not None:
            found.append(figure)
    return sorted(found, key=lambda f: f.stem)


def write(inputs: FigureInputs, out: Path) -> list[Path]:
    """Each figure's CSV and PNG into ``out``, then ``index.html``; the PNGs written."""
    out.mkdir(parents=True, exist_ok=True)
    written = figures()
    for figure in written:
        frame = figure.data(inputs)
        frame.to_csv(out / f"{figure.stem}.csv", index=False)
        with matplotlib.rc_context(style.RC):
            figure.draw(frame).savefig(out / f"{figure.stem}.png", bbox_inches="tight")
    write_index(out, inputs.run_dir.name, written)
    return [out / f"{f.stem}.png" for f in written]


def write_index(out: Path, run_name: str, written: list[CanonicalFigure]) -> Path:
    """``index.html``: each written figure's PNG, caption and CSV link, in order."""
    cards = "".join(
        f'<figure><a href="{f.stem}.png"><img src="{f.stem}.png" alt="{html.escape(f.caption)}" '
        f'loading="lazy"></a><figcaption>{html.escape(f.caption)} '
        f'<a href="{f.stem}.csv">data (CSV)</a></figcaption></figure>'
        for f in written)
    page = (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
            f"<title>Figures — {html.escape(run_name)}</title><style>{_STYLE}</style></head>"
            f"<body><h1>Canonical figures</h1><p>{html.escape(run_name)}</p>"
            f'<div class="figures">{cards}</div></body></html>\n')
    path = out / INDEX
    path.write_text(page)
    return path


_STYLE = (f"body {{ font: 14px/1.45 system-ui, sans-serif; color: {style.INK}; "
          f"background: #f9f9f9; margin: 0 auto; max-width: 1400px; padding: 16px; }} "
          f"p, figcaption {{ color: {style.INK_SECONDARY}; }} "
          ".figures { display: grid; grid-template-columns: repeat(auto-fill, minmax(560px, 1fr)); "
          "gap: 20px; } figure { margin: 0; } "
          f"img {{ width: 100%; height: auto; background: {style.SURFACE}; "
          f"border: 1px solid {style.GRID}; }} figcaption {{ font-size: 13px; }}")
