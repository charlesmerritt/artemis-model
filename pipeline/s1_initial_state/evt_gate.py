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
- ``AGRICULTURE_DEVELOPED_PASTURE_QUARRY_V4``: v3's pixels, and a patch veto: an accepted
  patch (8-connected, after the minimum patch area) that contains or 8-touches Quarries-Strip
  Mines-Gravel Pits (7295) is rejected whole. Reconstructed from the published v4 rasters,
  whose code was lost: the rule separates all 15 rejected FL5 patches from all accepted ones.
  The adopted gate (``DEFAULT_EVT_GATE``).
- ``AGRICULTURE_ALL_DEVELOPED_PASTURE_QUARRY_V5``: v4, and every class whose ``EVT_PHYS`` is
  Developed blocked too: the developed and urban forest, shrubland and herbaceous classes
  (79xx) that v4 lets through. With no minimum patch area, v4's gate added 168,091 ac of
  them statewide in Florida, 88% in patches under 5 ac.

Codes the legend does not list, and nodata, fail closed under every gate but ``NONE``.
"""

from __future__ import annotations

from enum import StrEnum

import numpy as np
import pandas as pd

DEVELOPED_BLOCKED = (7296, 7297, 7298, 7299)   # Developed-Low/Medium/High Intensity, Roads
NEVER_ELIGIBLE_LIFEFORMS = ("Water", "Snow-Ice", "Fill-NoData")
PASTURE_BLOCKED = (7997,)                       # Eastern Warm Temperate Pasture and Hayland
PASTURE_AND_HAY = "Pasture and Hay"            # matches "Pasture and Hay" and "... Pasture and Hayland"
QUARRY = (7295,)                                # Quarries-Strip Mines-Gravel Pits
DEVELOPED_PHYSIOGNOMY = "Developed"             # EVT_PHYS of developed/urban forest, shrub, herb


class EvtGatePolicy(StrEnum):
    NONE = "none"
    AGRICULTURE_V1 = "evt2022_agriculture_v1"
    AGRICULTURE_DEVELOPED_V2 = "evt2022_agriculture_developed_v2"
    AGRICULTURE_DEVELOPED_PASTURE_V3 = "evt2022_agriculture_developed_pasture_v3"
    AGRICULTURE_DEVELOPED_PASTURE_QUARRY_V4 = "evt2022_agriculture_developed_pasture_quarry_v4"
    AGRICULTURE_ALL_DEVELOPED_PASTURE_QUARRY_V5 = "evt2022_agriculture_all_developed_pasture_quarry_v5"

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
        if self in (EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_V3, *_QUARRY_GATES):
            blocked |= legend["VALUE"].isin(PASTURE_BLOCKED)
        if self is EvtGatePolicy.AGRICULTURE_ALL_DEVELOPED_PASTURE_QUARRY_V5:
            blocked |= legend["EVT_PHYS"] == DEVELOPED_PHYSIOGNOMY
        return values[~blocked.to_numpy()]

    def patch_veto(self, evt: np.ndarray) -> np.ndarray | None:
        """Pixels whose touch rejects a whole accepted patch; ``None`` when the gate has none."""
        if self in _QUARRY_GATES:
            return np.isin(evt, QUARRY)
        return None


_QUARRY_GATES = (EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_QUARRY_V4,
                 EvtGatePolicy.AGRICULTURE_ALL_DEVELOPED_PASTURE_QUARRY_V5)


def eligibility(evt: np.ndarray, legend: pd.DataFrame, policy: EvtGatePolicy) -> np.ndarray:
    """Per pixel, whether ``policy`` lets an add-back proposal through on its EVT 2022 class."""
    if policy is EvtGatePolicy.NONE:
        return np.ones(evt.shape, dtype=bool)
    return np.isin(evt, policy.eligible_codes(legend))


DEFAULT_EVT_GATE = EvtGatePolicy.AGRICULTURE_DEVELOPED_PASTURE_QUARRY_V4
