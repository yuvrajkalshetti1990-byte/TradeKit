"""The runtime risk anchor must follow the BROKER FILL, for SHORT and for LONG.

Production incident 2026-09-02 (LIVE, NIFTY S2):

    09:15:07  MARKET_OPEN_ENTRY_DECISION  entry_price=260.65   (CE 175.65 + PE 85.00)
    09:15:08  both legs SELL ACKNOWLEDGED
    09:15:12  LIVE_ENTRY_FILL_CONFIRMED   entryPrice=279.55    (CE 175.85 + PE 103.70)
    09:15:14  exit fires, FIXED_SL, 7 seconds after entry

``entry_coordinator`` seeds ``strike.ep`` from the decision-time LTP before the
adapter is awaited; ``live_fill_bridge`` then locked the fill into ``trades.entry_price``
but never touched the runtime anchor. So exit_engine kept measuring 260.65 while the
position was actually opened at 279.55 — arming a 10-point SL at 270.65 instead of
289.55, i.e. 19 points too tight, already breached the moment the order filled.

``recovery_service`` seeds ``ep``/``epLong`` from ``trades.entry_price`` on restart,
so the restart path was always right and the live path always wrong — the CLAUDE.md #3
path divergence that hid this.

Pinned here:
  * SHORT re-anchors ``ep``; LONG re-anchors ``epLong`` AND its ``hh`` seed
  * the trade-row high/low seeds move too (they feed ll/hh back on restart)
  * ...but ONLY while still the untouched seed — real price action is never overwritten
  * a confirmation arriving after the exit does not re-arm a flat strike
  * a confirmation for a superseded trade does not clobber the live trade's anchor
"""
from __future__ import annotations

from app.services.live_fill_bridge import _reanchor_risk_price
from app.strategy.strike_state import StrikeState
from app.strategy.types import StrikeLabel

DECIDED, FILLED = 260.65, 279.55       # the real 2026-09-02 S2 numbers


class _Trade:
    def __init__(self, direction="SHORT", *, ep=DECIDED, exit_time=None):
        self.trade_id = "NIFTY_%s_c0aafb98" % direction
        self.strike_label = "S2"
        self.direction = direction
        self.entry_price = ep
        self.highest_high = ep
        self.lowest_low = ep
        self.exit_time = exit_time


def _runner(strike):
    return type("R", (), {"strikes": {StrikeLabel.S2: strike}})()


def _strike(trade, **kw):
    s = StrikeState(StrikeLabel.S2)   # custom __init__ takes label only
    s.strike_price = 23800.0
    s.current_trade_id = trade.trade_id
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def test_short_anchor_follows_the_fill():
    t = _Trade("SHORT")
    s = _strike(t, lSig=-1, ep=DECIDED)
    line = _reanchor_risk_price(_runner(s), t, DECIDED, FILLED)

    assert s.ep == FILLED, "SHORT SL/target/TSL must measure the price actually paid"
    # A 10-point SL now arms at 289.55, not the 270.65 that stopped S2 out instantly.
    assert s.ep + 10.0 == 289.55
    assert "slipPoints=18.9" in line and "side=SHORT" in line


def test_long_anchor_and_hh_seed_follow_the_fill():
    t = _Trade("LONG")
    s = _strike(t, lSigLong=2, epLong=DECIDED, hh=DECIDED, is_long=True)
    line = _reanchor_risk_price(_runner(s), t, DECIDED, FILLED)

    assert s.epLong == FILLED
    # hh is seeded to the entry price at entry, so it is stale in exactly the same way.
    assert s.hh == FILLED, "LONG TSL trigger (hh - epLong) would start 18.9 pts wrong"
    assert "side=LONG" in line


def test_trade_row_high_low_seeds_follow_the_fill():
    # These feed strike.ll / strike.hh back through recovery_service on restart.
    t = _Trade("SHORT")
    s = _strike(t, lSig=-1, ep=DECIDED)
    _reanchor_risk_price(_runner(s), t, DECIDED, FILLED)

    assert t.highest_high == FILLED and t.lowest_low == FILLED


def test_real_price_action_is_never_overwritten():
    t = _Trade("SHORT")
    t.lowest_low = 240.0          # a real low was already printed
    t.highest_high = 265.0        # and a real high
    s = _strike(t, lSig=-1, ep=DECIDED, ll=240.0)
    _reanchor_risk_price(_runner(s), t, DECIDED, FILLED)

    assert s.ep == FILLED, "the anchor still moves"
    assert t.lowest_low == 240.0, "but observed price data must not be rewritten"
    assert t.highest_high == 265.0
    assert s.ll == 240.0, "SHORT ll is price data, never the stale anchor"


def test_confirmation_after_exit_does_not_rearm_a_flat_strike():
    t = _Trade("SHORT", exit_time="2026-09-02T09:15:14+05:30")
    s = _strike(t, lSig=0, ep=None)
    assert _reanchor_risk_price(_runner(s), t, DECIDED, FILLED) is None
    assert s.ep is None


def test_late_confirmation_does_not_clobber_a_newer_trade():
    old = _Trade("SHORT")                       # superseded
    s = _strike(old, lSig=-1, ep=310.0)
    s.current_trade_id = "NIFTY_SHORT_deadbeef"  # a later trade owns the strike now

    assert _reanchor_risk_price(_runner(s), old, DECIDED, FILLED) is None
    assert s.ep == 310.0


def test_noop_when_fill_equals_decision_or_is_missing():
    t = _Trade("SHORT")
    s = _strike(t, lSig=-1, ep=DECIDED)
    assert _reanchor_risk_price(_runner(s), t, DECIDED, DECIDED) is None
    assert _reanchor_risk_price(_runner(s), t, DECIDED, 0.0) is None
    assert _reanchor_risk_price(_runner(s), t, None, FILLED) is None
    assert s.ep == DECIDED
