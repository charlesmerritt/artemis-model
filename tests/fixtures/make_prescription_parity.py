"""Golden keyfiles for `tests/test_prescription_parity.py` (`prescription_parity.json`).

Provenance: the committed fixture was first written by the template-based renderer that
PER-87 deleted (`REGIMES` / `REGEN_BUILDERS` and the `template:` schema), so the
entry-list rewrite was checked against output it did not produce. Two deliberate
departures from that renderer, decided in the PER-87 grilling, were applied when it was
written:

* the keyfile label (title and `StdIdent`) is the prescription id, not the template name;
* a plantation rotation reduced to its final harvest keeps planting. The old code
  relabelled it `clearcut` and so regenerated naturally.

Re-pin from the current code only when a story changes keyfiles on purpose (PER-90
regeneration, PER-91 cycles), and review the diff of the JSON in that commit:

    uv run python -m tests.fixtures.make_prescription_parity
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

from pipeline.s3_management.regime_assignment import assign_prescription, load_regimes_config
from pipeline.s4_fvs.regime_templates import render_keyfile

FIXTURE = Path(__file__).with_name("prescription_parity.json")
STAND_SDI = {"LP": 50.0, "SA": 35.0, "WO": 15.0}
AGES = range(0, 65, 5)
STAND_CN = "1234567890123456789"


def case_key(name: str, age: int, with_sdi: bool) -> str:
    return f"{name}|age={age}|sdi={'yes' if with_sdi else 'no'}"


def render_case(name: str, age: float, with_sdi: bool) -> str:
    """One prescription on one stand, end to end from unit mapping to keyfile."""
    config = copy.deepcopy(load_regimes_config())
    for spec in config["owner_classes"].values():
        spec["default"] = {branch: name for branch in spec["default"]}
    unit = {"OWN_CODE": 4, "FORTYPCD": 161, "stand_age": age, "SMZ_Pct": 0.0}
    if with_sdi:
        unit["stand_sdi"] = STAND_SDI
    prescription = assign_prescription(unit, config=config)
    return render_keyfile(stand_id=f"S{STAND_CN}", stand_cn=STAND_CN, regime=name,
                          operations=prescription.operations)


def main() -> None:
    cases = {
        case_key(name, age, with_sdi): render_case(name, age, with_sdi)
        for name in load_regimes_config()["prescriptions"]
        for age in AGES
        for with_sdi in (True, False)
    }
    FIXTURE.write_text(json.dumps(cases, indent=1, sort_keys=True) + "\n")
    print(f"wrote {len(cases)} keyfiles to {FIXTURE}")


if __name__ == "__main__":
    main()
