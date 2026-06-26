"""Task 9 — Signal / entry / exit DECISION characterization.

Pins the trade-lifecycle DECISIONS (not just the P&L number) produced by
replay_session(): per closed trade, the direction, entry/exit prices and
times, exit reason, signal type, regime, lots, and realized P&L. This catches
drift in WHAT the engine decided that an equal final P&L could hide.

FIDELITY CAVEAT (documented): replay_session() drives the BACKFILL decision
path (strategy_runner.py ~line 2995), which shares the can_enter_* /
_execute_entry / banked PRIMITIVES with the live candle-loop path
(~1005-1151) but is a separate orchestration site. So these goldens validly
protect the shared execution/P&L math (the SPEC-1 target) and characterize the
backfill decision orchestration; they do NOT by themselves certify the live
candle-loop orchestration. (Two decision-orchestration sites is itself a
duplicate-logic finding for the audit.)
"""
from __future__ import annotations
import pytest
from tests.characterization._harness import assert_or_capture

SCENARIOS = ["gap_up_day", "high_vol_day", "sideways_day", "trending_day"]

# Deterministic, behaviorally meaningful fields (clock is mocked → times stable).
# Excludes volatile ids/session fields (trade_id, *_session_id, broker_*, snapshot blobs).
_FIELDS = [
    "strike_label", "direction", "entry_time", "entry_price",
    "exit_time", "exit_price", "exit_reason", "lots", "lot_size",
    "realized_pnl", "signal_type", "prev_regime", "origin_type",
    "option_type", "status", "resolution_type",
]


def _trade_decision(t: dict) -> dict:
    return {k: t.get(k) for k in _FIELDS}


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_decision_characterization(runner_for_scenario, scenario):
    sr = runner_for_scenario(scenario)
    sr.replay_session()
    decisions = {}
    for lbl in sr.strikes:
        closed = sr.closed_trades_for(lbl.value)
        # order by entry_time for stability
        rows = sorted(
            (_trade_decision(t) for t in closed),
            key=lambda d: (d.get("entry_time") or "", d.get("direction") or ""),
        )
        if rows:
            decisions[lbl.value] = rows
    assert_or_capture(f"decisions_{scenario}", decisions)
