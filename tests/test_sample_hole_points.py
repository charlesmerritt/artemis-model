"""The hole point sampler: roles and the LANDFIRE it reads."""


import numpy as np
import pandas as pd
import rasterio
from rasterio.transform import Affine

from pipeline.s1_initial_state import sample_hole_points as shp


def test_lifeforms_come_from_the_landfire_under_a_data_root(tmp_path):
    t = Affine(30, 0, -2361585.0 + 300, 0, -30, 3177435.0 - 300)
    base = tmp_path / "landfire/LF2022_EVT_CONUS/LF2022_EVT_CONUS"
    (base / "Tif").mkdir(parents=True)
    (base / "CSV_Data").mkdir()
    with rasterio.open(base / "Tif/LF2022_EVT_CONUS.tif", "w", driver="GTiff", height=1, width=3,
                       count=1, dtype="int16", crs="EPSG:5070", transform=t, nodata=-9999) as dst:
        dst.write(np.array([[[100, 9823, -9999]]], dtype=np.int16))
    pd.DataFrame({"VALUE": [100, 9823], "EVT_NAME": ["Pine", "Grass"],
                  "EVT_LF": ["Tree", "Herb"]}).to_csv(base / "CSV_Data/LF2022_EVT.csv", index=False)
    lifeform = shp.evt2022_lifeform((1, 2), None, t, landfire=tmp_path / "landfire")
    assert lifeform.tolist() == [["Tree", "Herb"]]


def test_role_masks_split_the_strata_into_anchors_and_the_holes_to_decide():
    roles = shp.role_masks(np.array([[1, 2, 3, 4, 5, 5]], dtype=np.uint8),
                           np.array([[1, 1, 1, 1, 1, 0]], dtype=bool))
    assert roles["anchor_clearcut"].tolist() == [[True, True, False, False, False, False]]
    assert roles["apply"].tolist() == [[False, False, True, True, False, False]]
    assert roles["anchor_nonforest"].tolist() == [[False, False, False, False, True, False]]
