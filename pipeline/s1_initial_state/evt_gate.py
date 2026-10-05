"""The EVT 2022 add-back gate: which LANDFIRE 2022 classes may take an add-back proposal.

Every add-back method proposes hole pixels from disturbance or bookend evidence; none of
them looks at what the ground is in 2022. The gate does, from the LF 2022 EVT legend, and
:mod:`county_improvement` ANDs it into every method's proposals before the consensus rule
and the minimum patch area. Analysis and the v2 decision: ``docs/evt2022-add-back-gate/``.

- ``NONE``: no gate; every pixel is eligible.
- ``AGRICULTURE_V1``: crops, orchards and aquaculture blocked (``EVT_PHYS`` Agricultural
  or ``EVT_LF`` Agriculture) except pasture and hay; water, snow/ice and the fill class
  are never eligible. This reproduces the published run's ``evt2022_gate_legend.csv``.
- ``AGRICULTURE_DEVELOPED_V2``: v1, and developed low/medium/high intensity and roads
  blocked too.
- ``AGRICULTURE_DEVELOPED_PASTURE_V3``: v2, and Eastern Warm Temperate Pasture and Hayland
  (7997) blocked too: Hansen and Obata add back FL5 hay fields LANDFIRE files there. Some
  planted pine LANDFIRE mislabels as 7997 goes with them.
- ``AGRICULTURE_DEVELOPED_PASTURE_QUARRY_V4``: v3's pixels, and a patch rule: an accepted
  add-back patch (8-connected, as the minimum patch area labels it) with any pixel on or
  8-adjacent to Quarries-Strip Mines-Gravel Pits-Well and Wind Pads (7295) is dropped
  whole (:func:`patch_blocking`). The adopted gate.

Codes the legend does not list, and nodata, fail closed under every gate but ``NONE``.
"""

from __future__ import annotations

from enum import StrEnum

import numpy as np
import pandas as pd
from scipy import ndimage

DEVELOPED_BLOCKED = (7296, 7297, 7298, 7299)   # Developed-Low/Medium/High Intensity, Roads
NEVER_ELIGIBLE_LIFEFORMS = ("Water", "Snow-Ice", "Fill-NoData")
PASTURE_BLOCKED = (7997,)                       # Eastern Warm Temperate Pasture and Hayland
PASTURE_AND_HAY = "Pasture and Hay"            # matches "Pasture and Hay" and "... Pasture and Hayland"
QUARRY_PATCH_BLOCKED = (7295,)                  # Quarries-Strip Mines-Gravel Pits-Well and Wind Pads


class EvtGatePolicy(StrEnum):
    NONE = "none"
    AGRICULTURE_V1 = "evt2022_agriculture_v1"
    AGRICULTURE_DEVELOPED_V2 = "evt2022_agriculture_developed_v2"
    AGRICULTURE_DEVELOPED_PASTURE_V3 = "evt2022_agriculture_developed_pasture_v3"
    AGRICULTURE_DEVELOPED_PASTURE_QUARRY_V4 = "evt2022_agriculture_developed_pasture_quarry_v4"

    @property
    def patch_blocked_codes(self) -> tuple[int, ...]:
        """EVT codes an accepted patch may not touch; a patch that does is dropped whole."""
        if self is EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_QUARRY_V4:
            return QUARRY_PATCH_BLOCKED
        return ()

    def eligible_codes(self, legend: pd.DataFrame) -> np.ndarray:
        """The LF 2022 EVT ``VALUE`` codes this gate lets an add-back proposal through on."""
        values = legend["VALUE"].to_numpy(dtype=np.int64)
        if self is EvtGatePolicy.NONE:
            return values
        agricultural = ((legend["EVT_PHYS"] == "Agricultural") | (legend["EVT_LF"] == "Agriculture"))
        pasture = legend["EVT_NAME"].str.contains(PASTURE_AND_HAY, regex=False)
        blocked = (agricultural & ~pasture) | legend["EVT_LF"].isin(NEVER_ELIGIBLE_LIFEFORMS)
        if self is not EvtGatePolicy.AGRICULTURE_V1:
            blocked |= legend["VALUE"].isin(DEVELOPED_BLOCKED)
        if self in (EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_V3,
                    EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_QUARRY_V4):
            blocked |= legend["VALUE"].isin(PASTURE_BLOCKED)
        return values[~blocked.to_numpy()]


def eligibility(evt: np.ndarray, legend: pd.DataFrame, policy: EvtGatePolicy) -> np.ndarray:
    """Per pixel, whether ``policy`` lets an add-back proposal through on its EVT 2022 class."""
    if policy is EvtGatePolicy.NONE:
        return np.ones(evt.shape, dtype=bool)
    return np.isin(evt, policy.eligible_codes(legend))


def patch_blocking(evt: np.ndarray, policy: EvtGatePolicy) -> np.ndarray:
    """Per pixel, whether an add-back patch covering it is gated off whole under ``policy``.

    True on every ``patch_blocked_codes`` pixel and its 8 neighbours, so a patch touching
    one, even corner to corner, has a pixel here.
    """
    if not policy.patch_blocked_codes:
        return np.zeros(evt.shape, dtype=bool)
    return ndimage.binary_dilation(np.isin(evt, policy.patch_blocked_codes),
                                   structure=np.ones((3, 3), dtype=bool))


DEFAULT_EVT_GATE = EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_QUARRY_V4
