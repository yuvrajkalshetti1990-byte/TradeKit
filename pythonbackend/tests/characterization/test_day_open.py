"""Task 5 — Day-open acquisition + reliability characterization.

Pins the per-strike day-open anchor fields after a session replay: the value,
its CE/PE legs, the source (provisional vs confirmed), and the confirm/mismatch
flags. Guards the 09:15 provisional anchor → REST confirm/correct ownership.
"""
from __future__ import annotations
import pytest
from tests.characterization._harness import assert_or_capture

SCENARIOS = ["gap_up_day", "high_vol_day", "sideways_day", "trending_day"]
_FIELDS = [
    "day_open", "ce_day_open", "pe_day_open", "day_open_set",
    "day_open_source", "day_open_confirmed", "day_open_mismatch",
]


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_day_open_characterization(runner_for_scenario, scenario):
    sr = runner_for_scenario(scenario)
    sr.replay_session()
    snap = {
        lbl.value: {f: getattr(s, f, None) for f in _FIELDS}
        for lbl, s in sr.strikes.items()
    }
    assert_or_capture(f"day_open_{scenario}", snap)
