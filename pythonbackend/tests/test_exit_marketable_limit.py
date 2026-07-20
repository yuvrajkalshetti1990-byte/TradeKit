"""RC1 (2026-07-17 S3 incident) — EXIT legs must cross the spread so a
risk-reducing close actually fills, instead of resting as a passive LIMIT @ LTP
that leaves a naked leg and a stale order that can fill late and re-open the
opposite position.

Covers the pure pricing helper and the _build_live_legs wiring:
  * EXIT BUY-to-close  → limit ABOVE LTP (marketable), tick-aligned up
  * EXIT SELL-to-close → limit BELOW LTP (marketable), tick-aligned down, floored
  * ENTRY legs         → limit UNCHANGED at LTP
  * pct vs min-tick floor selection; non-positive LTP passthrough
"""
from types import SimpleNamespace

import app.services.execution_service as es
from app.services.execution_service import (
    ExecutionService,
    _DEFAULT_TICK,
    _EXIT_MARKETABLE_MIN_TICKS,
    _EXIT_MARKETABLE_PCT,
    _marketable_exit_price,
)


# ── pure helper ──────────────────────────────────────────────────────────────
def test_buy_exit_is_above_ltp_and_tick_aligned():
    ltp = 100.0
    p = _marketable_exit_price(ltp, "BUY", _DEFAULT_TICK)
    assert p > ltp                                   # crosses the spread upward
    assert p >= ltp + _EXIT_MARKETABLE_PCT * ltp     # at least the % buffer
    assert abs(round(p / _DEFAULT_TICK) - p / _DEFAULT_TICK) < 1e-6  # on the tick grid


def test_sell_exit_is_below_ltp_and_tick_aligned():
    ltp = 100.0
    p = _marketable_exit_price(ltp, "SELL", _DEFAULT_TICK)
    assert p < ltp
    assert p <= ltp - _EXIT_MARKETABLE_PCT * ltp
    assert abs(round(p / _DEFAULT_TICK) - p / _DEFAULT_TICK) < 1e-6


def test_min_tick_floor_dominates_at_low_ltp():
    # At a tiny LTP the % buffer is smaller than the min-tick floor → floor wins.
    ltp = 2.0
    p = _marketable_exit_price(ltp, "BUY", _DEFAULT_TICK)
    floor = _EXIT_MARKETABLE_MIN_TICKS * _DEFAULT_TICK
    assert p >= ltp + floor - 1e-9


def test_pct_dominates_at_high_ltp():
    ltp = 500.0
    p = _marketable_exit_price(ltp, "BUY", _DEFAULT_TICK)
    assert p >= ltp + _EXIT_MARKETABLE_PCT * ltp - 1e-9
    assert p > ltp + _EXIT_MARKETABLE_MIN_TICKS * _DEFAULT_TICK  # % > tick-floor here


def test_sell_exit_floored_at_one_tick_for_tiny_ltp():
    p = _marketable_exit_price(_DEFAULT_TICK, "SELL", _DEFAULT_TICK)
    assert p >= _DEFAULT_TICK           # never zero/negative


def test_non_positive_ltp_passthrough():
    assert _marketable_exit_price(0.0, "BUY") == 0.0
    assert _marketable_exit_price(None, "SELL") is None


# ── _build_live_legs wiring ──────────────────────────────────────────────────
class _Strike:
    strike_price = 24150.0
    ce_close = 168.0
    pe_close = 97.0
    is_long = False


class _Lots:
    lots = 1


class _Config:
    short = _Lots()
    long = _Lots()


class _Runner:
    def __init__(self):
        self.config = _Config()
        self.strikes = {"S3": _Strike()}


def _svc(monkeypatch):
    svc = ExecutionService(_Runner())
    # Stub instrument resolution + lot sizing so the test needs no broker master.
    monkeypatch.setattr(
        svc, "_resolve_instrument",
        lambda leg, sp: SimpleNamespace(
            tradingsymbol=f"NIFTY2672124150{leg}", lot_size=65, tick_size=_DEFAULT_TICK),
    )
    monkeypatch.setattr(svc, "_effective_lot_size", lambda ref: 65)
    return svc


def test_entry_legs_are_market(monkeypatch):
    # ENTRY legs are MARKET orders (no limit price) so both straddle legs fill together;
    # a passive LIMIT@LTP entry leg would rest and leave a naked leg. EXIT stays LIMIT.
    svc = _svc(monkeypatch)
    legs = svc._build_live_legs(label="S3", is_long=False,
                                intent="ENTRY", time_tag="t")
    by = {l["leg"]: l for l in legs}
    assert by["CE"]["side"] == "SELL" and by["CE"]["order_type"] == "MARKET"
    assert by["CE"]["limit_price"] is None
    assert by["PE"]["side"] == "SELL" and by["PE"]["order_type"] == "MARKET"
    assert by["PE"]["limit_price"] is None


def test_exit_legs_are_marketable(monkeypatch):
    svc = _svc(monkeypatch)
    legs = svc._build_live_legs(label="S3", is_long=False,
                                intent="EXIT", time_tag="t",
                                exit_qty_by_leg={"CE": 65, "PE": 65})
    by = {l["leg"]: l for l in legs}
    # Short exit = BUY-to-close → limit ABOVE the leg LTP so it actually fills.
    assert by["CE"]["side"] == "BUY" and by["CE"]["limit_price"] > 168.0
    assert by["PE"]["side"] == "BUY" and by["PE"]["limit_price"] > 97.0
    assert by["CE"]["order_type"] == "LIMIT"          # still a (marketable) LIMIT


def test_long_exit_sells_below_ltp(monkeypatch):
    svc = _svc(monkeypatch)
    svc._runner.strikes["S3"].is_long = True
    legs = svc._build_live_legs(label="S3", is_long=True,
                                intent="EXIT", time_tag="t",
                                exit_qty_by_leg={"CE": 65, "PE": 65})
    by = {l["leg"]: l for l in legs}
    assert by["CE"]["side"] == "SELL" and by["CE"]["limit_price"] < 168.0
    assert by["PE"]["side"] == "SELL" and by["PE"]["limit_price"] < 97.0
