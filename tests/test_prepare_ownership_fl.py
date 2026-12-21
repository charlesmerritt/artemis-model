"""Prepared Florida ownership raster on the TreeMap grid."""

from pathlib import Path

import numpy as np
import rasterio
from rasterio.transform import Affine


def _write_src(path, values, transform, crs="EPSG:4326", nodata=15):
    h, w = values.shape
    with rasterio.open(
        path, "w", driver="GTiff", height=h, width=w, count=1, dtype="uint8",
        crs=crs, transform=transform, nodata=nodata,
    ) as dst:
        dst.write(values, 1)


def test_reproject_tile_moves_values_onto_the_target_grid(tmp_path):
    from pipeline.s1_initial_state.prepare_ownership_fl import reproject_tile

    # A 20 m source grid in geographic degrees, one class blob in the middle.
    src_transform = Affine(9e-5, 0, -83.0, 0, -9e-5, 29.0)
    src = np.full((400, 400), 15, dtype=np.uint8)
    src[150:250, 150:250] = 4  # corporate
    src_path = tmp_path / "src.tif"
    _write_src(src_path, src, src_transform)

    # Target: the 30 m 5070 grid tile that contains the blob's footprint.
    import rasterio.windows
    with rasterio.open(src_path) as s:
        bounds = rasterio.warp.transform_bounds(s.crs, "EPSG:5070", *s.bounds)
    tile = rasterio.windows.Window(0, 0, 100, 100)
    # place the blob's 5070 footprint inside the tile: pick tile origin near it
    from rasterio.transform import Affine as A
    tile_transform = A(30, 0, round(bounds[0] // 30) * 30, 0, -30, round(bounds[3] // 30) * 30)
    dst = np.full((100, 100), 15, dtype=np.uint8)
    reproject_tile(src_path, tile, tile_transform, dst)
    assert (dst == 4).sum() > 100          # the blob arrived
    assert (dst == 15).sum() > 0           # outside stayed nodata
    assert set(np.unique(dst)) <= {4, 15}  # nearest neighbour, no new classes


def test_reproject_tile_outside_source_is_all_nodata(tmp_path):
    from pipeline.s1_initial_state.prepare_ownership_fl import reproject_tile

    src_transform = Affine(9e-5, 0, -83.0, 0, -9e-5, 29.0)
    src_path = tmp_path / "src.tif"
    _write_src(src_path, np.full((10, 10), 3, dtype=np.uint8), src_transform)
    dst = np.zeros((50, 50), dtype=np.uint8)
    tile_transform = Affine(30, 0, 1500000, 0, -30, 900000)  # far away in 5070
    reproject_tile(src_path, rasterio.windows.Window(0, 0, 50, 50), tile_transform, dst)
    assert (dst == 15).all()


# ── the command line: the whole grid, tile by tile ──────────────────────────────────────

import json  # noqa: E402
import sys  # noqa: E402

import pytest  # noqa: E402


@pytest.fixture
def warped(tmp_path, monkeypatch):
    """``main`` run on a geographic source warped onto a padded 30 m EPSG:5070 grid."""
    from rasterio.warp import transform_bounds

    from pipeline.s1_initial_state import prepare_ownership_fl as pof

    src = np.full((400, 400), 4, dtype=np.uint8)     # corporate
    src[:, 200:] = 3                                   # family
    src[:100, :] = 1                                   # non-forest, masked by the policy
    src_path = tmp_path / "own.tif"
    _write_src(src_path, src, Affine(9e-5, 0, -83.0, 0, -9e-5, 29.0))
    (tmp_path / "own.tif.vat.dbf").write_bytes(b"vat")
    west, south, east, north = transform_bounds("EPSG:4326", "EPSG:5070", -83.0, 28.964, -82.964, 29.0)
    left, top = (west // 30) * 30 - 300, (north // 30) * 30 + 330
    width, height = int((east - left) // 30) + 11, int((top - south) // 30) + 11
    grid_path = tmp_path / "grid.tif"
    with rasterio.open(grid_path, "w", driver="GTiff", height=height, width=width, count=1,
                       dtype="uint8", crs="EPSG:5070", transform=Affine(30, 0, left, 0, -30, top),
                       nodata=0) as dst:
        dst.write(np.zeros((height, width), dtype=np.uint8), 1)
    out = tmp_path / "out" / "ownership.tif"
    out.parent.mkdir()

    def run(*extra):
        monkeypatch.setattr(sys, "argv", ["prepare_ownership_fl", "--ownership-tif", str(src_path),
                                          "--ownership-vat", str(tmp_path / "own.tif.vat.dbf"),
                                          "--grid-tif", str(grid_path), "--out", str(out), *extra])
        pof.main()

    run.out, run.grid, run.vat = out, (height, width, Affine(30, 0, left, 0, -30, top)), \
        tmp_path / "own.tif.vat.dbf"
    return run


def test_main_warps_the_source_onto_the_grid_with_its_classes_and_vat(warped):
    warped("--tile", "64")
    height, width, transform = warped.grid
    with rasterio.open(warped.out) as dst:
        assert (dst.height, dst.width, dst.transform) == (height, width, transform)
        assert dst.crs.to_epsg() == 5070 and dst.nodata == 15 and dst.dtypes[0] == "uint8"
        values = dst.read(1)
    assert set(np.unique(values)) == {1, 3, 4, 15}     # the published classes and nodata, no others
    assert (values[:5, :] == 15).all() and (values[:, :5] == 15).all()   # off the product
    assert open(str(warped.out) + ".vat.dbf", "rb").read() == b"vat"

    summary = json.loads((warped.out.parent / "ownership_summary.json").read_text())
    from pipeline.s1_initial_state.bookends import ACRES_PER_PIXEL
    counts = {int(k): int((values == k).sum()) for k in (1, 3, 4, 15)}
    assert summary["owner_class_acres"] == {"3": round(counts[3] * ACRES_PER_PIXEL, 1),
                                            "4": round(counts[4] * ACRES_PER_PIXEL, 1)}
    assert summary["masked_acres"] == {"1": round(counts[1] * ACRES_PER_PIXEL, 1)}
    assert summary["outside_product_acres"] == round(counts[15] * ACRES_PER_PIXEL, 1)
    assert summary["acres_per_pixel"] == ACRES_PER_PIXEL


@pytest.mark.xfail(strict=True, reason=(
    "pre-existing: reproject_tile's output depends on the tile extent. On this fixture 1 of "
    "26,040 px (row 22, col 37, not on a tile edge) is 15 tiled at 64 px and 1 untiled"))
def test_the_tile_size_does_not_change_the_result(warped):
    warped("--tile", "64")
    with rasterio.open(warped.out) as dst:
        tiled = dst.read(1)
    warped("--tile", "4096")
    with rasterio.open(warped.out) as dst:
        assert (dst.read(1) == tiled).all()


def test_main_without_a_vat_writes_the_raster_alone(warped):
    warped.vat.unlink()
    warped()
    assert warped.out.exists() and not Path(str(warped.out) + ".vat.dbf").exists()


def test_a_grid_inside_the_source_is_filled_in_every_tile_from_row_and_column_0(tmp_path, monkeypatch):
    from rasterio.warp import transform_bounds

    from pipeline.s1_initial_state import prepare_ownership_fl as pof

    src = np.full((400, 400), 4, dtype=np.uint8)
    src[:, 200:] = 3
    src_path = tmp_path / "own.tif"
    _write_src(src_path, src, Affine(9e-5, 0, -83.0, 0, -9e-5, 29.0))
    west, south, east, north = transform_bounds("EPSG:4326", "EPSG:5070", -83.0, 28.964, -82.964, 29.0)
    left, top = (west // 30 + 20) * 30, (north // 30 - 20) * 30     # 600 m inside every edge
    width, height = int((east - 600 - left) // 30), int((top - south - 600) // 30)
    grid_path = tmp_path / "grid.tif"
    with rasterio.open(grid_path, "w", driver="GTiff", height=height, width=width, count=1,
                       dtype="uint8", crs="EPSG:5070", transform=Affine(30, 0, left, 0, -30, top)) as dst:
        dst.write(np.zeros((height, width), dtype=np.uint8), 1)
    out = tmp_path / "out.tif"
    monkeypatch.setattr(sys, "argv", ["prepare_ownership_fl", "--ownership-tif", str(src_path),
                                      "--ownership-vat", str(tmp_path / "none.dbf"),
                                      "--grid-tif", str(grid_path), "--out", str(out), "--tile", "16"])
    pof.main()
    with rasterio.open(out) as dst:
        values = dst.read(1)
        assert dst.compression.value == "LZW" and dst.profile["tiled"]
        assert dst.block_shapes == [(512, 512)]
    assert height > 32 and width > 32                     # several tiles each way
    assert set(np.unique(values)) == {3, 4}               # no pixel left unwritten as nodata


def test_main_needs_an_output_path(monkeypatch, tmp_path):
    from pipeline.s1_initial_state import prepare_ownership_fl as pof

    monkeypatch.setattr(sys, "argv", ["prepare_ownership_fl", "--grid-tif", str(tmp_path / "g.tif")])
    with pytest.raises(SystemExit) as exit_:
        pof.main()
    assert exit_.value.code == 2
