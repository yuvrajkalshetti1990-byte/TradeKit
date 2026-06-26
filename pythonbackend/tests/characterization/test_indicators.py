"""Task 10 — indicator output characterization.

Pins the end-of-session indicator vector per strike (RSI/ROC/EMA/ADX/CHOP/...
via IndicatorSnapshot.to_dict()). Complements parity_diff/tv_parity_diff with a
scenario-bound golden.
"""
from __future__ import annotations
import pytest
from tests.characterization._harness import assert_or_capture

SCENARIOS = ["gap_up_day", "high_vol_day", "sideways_day", "trending_day"]


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_indicator_characterization(runner_for_scenario, scenario):
    sr = runner_for_scenario(scenario)
    sr.replay_session()
    snap = {lbl.value: s.indicators.to_dict() for lbl, s in sr.strikes.items()}
    assert_or_capture(f"indicators_{scenario}", snap)
