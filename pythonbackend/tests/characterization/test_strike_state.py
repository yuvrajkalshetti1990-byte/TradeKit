"""Task 4 — strike_state serialization characterization.

Pins the stable per-strike state fields at end-of-session so a refactor that
silently drops/renames a state field is caught.
"""
from __future__ import annotations
import pytest
from tests.characterization._harness import assert_or_capture

SCENARIOS = ["gap_up_day", "high_vol_day", "sideways_day", "trending_day"]
# Stable fields only (exclude volatile/runtime-timestamp fields).
_FIELDS = [
    "strike_price", "banked", "ce_close", "pe_close",
    "day_open", "ce_day_open", "pe_day_open",
    "day_open_source", "day_open_confirmed", "day_open_mismatch", "ema",
]


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_strike_state_characterization(runner_for_scenario, scenario):
    sr = runner_for_scenario(scenario)
    sr.replay_session()
    snap = {
        lbl.value: {f: getattr(s, f, None) for f in _FIELDS}
        for lbl, s in sr.strikes.items()
    }
    assert_or_capture(f"strike_state_{scenario}", snap)
