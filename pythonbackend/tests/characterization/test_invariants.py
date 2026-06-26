"""Task 8 — invariant assertions (complement to golden snapshots).

banked (points) must equal the sum of closed-trade realized P&L divided by
(lots * lot_size). Holds for closed trades; active trades are excluded.
"""
from __future__ import annotations
import pytest

SCENARIOS = ["gap_up_day", "high_vol_day", "sideways_day", "trending_day"]


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_banked_equals_sum_realized_over_lot(runner_for_scenario, scenario):
    sr = runner_for_scenario(scenario)
    sr.replay_session()
    lot = sr.lot_size
    for lbl, s in sr.strikes.items():
        closed = sr.closed_trades_for(lbl.value)
        expected = sum(
            (t.get("realized_pnl") or 0.0) / ((t.get("lots") or 1) * lot)
            for t in closed
        )
        assert abs(s.banked - expected) < 1e-6, (
            f"{scenario}/{lbl.value}: banked={s.banked} != sum_realized/lot={expected}"
        )
