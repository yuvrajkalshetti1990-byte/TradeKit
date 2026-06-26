"""Task 2 — P&L / banked characterization (on the real session-replay path).

Uses replay_session() (drives the candle-loop decision path so trades fire),
NOT replay_to_end() (indicator-only). high_vol_day fires >=1 trade with the
default config, so its banked/realized are non-zero; the other three scenarios
produce no trade with default config and capture zeros — all are current truth.
"""
from __future__ import annotations
import pytest
from tests.characterization._harness import assert_or_capture

SCENARIOS = ["gap_up_day", "high_vol_day", "sideways_day", "trending_day"]


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_pnl_banked_characterization(runner_for_scenario, scenario):
    sr = runner_for_scenario(scenario)
    sr.replay_session()
    snap = {
        "per_strike_banked": {lbl.value: s.banked for lbl, s in sr.strikes.items()},
        "per_strike_pnl_points": {
            lbl.value: s.current_pnl_points for lbl, s in sr.strikes.items()
        },
        "account_realized": sr.state.account.realized_pnl,
        "daily_realized": sr.state.daily.realized_pnl,
    }
    assert_or_capture(f"pnl_banked_{scenario}", snap)
