"""Phase 1 — hard tick-freshness TRADING gate (fail-closed freeze).

Locks in the freshness AUTHORITY that drives every Phase 1 trade gate:
  * per-symbol freshness (arrival age vs TICK_TRADE_BLOCK_SEC)
  * strike freshness requires BOTH CE and PE legs fresh
  * global block when ALL subscribed symbols are stale
  * the gate is INACTIVE when market data is not armed (replay/backfill/tests) —
    this is the property that keeps deterministic replay + restart parity intact,
    and is exactly why backfill entries are never blocked
  * snapshot exposes tickStale (per strike) + mtmTrusted (global)

These are unit tests against the runner's pure predicate methods (bound to a light
stub) — no full engine, no network, no I/O.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.strategy.strategy_runner import StrategyRunner, TICK_TRADE_BLOCK_SEC  # noqa: E402
from app.strategy.data_engine import build_fyers_symbol  # noqa: E402
from app.strategy.strike_state import StrikeState  # noqa: E402
from app.strategy.types import StrikeLabel  # noqa: E402

_IST = ZoneInfo("Asia/Kolkata")
_NOW = datetime(2026, 6, 18, 11, 0, 0, tzinfo=_IST)

# A config build_fyers_symbol + the predicates can read.
_CFG = SimpleNamespace(
    index=SimpleNamespace(value="NIFTY"),
    expiry_yy=26, expiry_mm=6, expiry_dd=26,
)


def _syms(strike_price: float) -> tuple[str, str]:
    ce = build_fyers_symbol("NIFTY", strike_price, "CE", 26, 6, 26)
    pe = build_fyers_symbol("NIFTY", strike_price, "PE", 26, 6, 26)
    return ce, pe


def _stub(*, armed=True, subscribed=None, cache=None, ws_error=None, strikes=None):
    """Bind the real predicate methods to a minimal object so inter-method self.*
    calls resolve, without constructing the heavy StrategyRunner.__init__."""
    s = SimpleNamespace()
    s._market_data_armed = armed
    s._ws = None
    s._ws_last_error = ws_error
    s._ws_subscribed_symbols = subscribed or []
    s._tick_received_at_cache = cache or {}
    s.config = _CFG
    s.strikes = strikes or {}
    for name in ("_tick_age", "_sym_tick_fresh", "_strike_tick_fresh",
                 "tick_feed_status", "_global_trading_blocked", "_trading_frozen_for"):
        setattr(s, name, getattr(StrategyRunner, name).__get__(s))
    return s


def _strike(price=24000.0):
    st = StrikeState(StrikeLabel.S3)
    st.strike_price = price
    return st


# ── per-symbol freshness ─────────────────────────────────────────────────────
def test_sym_fresh_when_recent():
    ce, _ = _syms(24000.0)
    s = _stub(cache={ce: _NOW - timedelta(seconds=5)})
    assert s._sym_tick_fresh(ce, _NOW) is True


def test_sym_stale_when_old():
    ce, _ = _syms(24000.0)
    s = _stub(cache={ce: _NOW - timedelta(seconds=TICK_TRADE_BLOCK_SEC + 1)})
    assert s._sym_tick_fresh(ce, _NOW) is False


def test_sym_never_ticked_is_not_fresh():
    ce, _ = _syms(24000.0)
    s = _stub(cache={})
    assert s._sym_tick_fresh(ce, _NOW) is False  # fail-closed


# ── strike freshness needs BOTH legs ─────────────────────────────────────────
def test_strike_fresh_requires_both_legs():
    ce, pe = _syms(24000.0)
    strikes = {StrikeLabel.S3: _strike()}
    fresh = {ce: _NOW - timedelta(seconds=5), pe: _NOW - timedelta(seconds=5)}
    s = _stub(cache=fresh, strikes=strikes)
    assert s._strike_tick_fresh(StrikeLabel.S3, _NOW) is True

    one_stale = {ce: _NOW - timedelta(seconds=5), pe: _NOW - timedelta(seconds=120)}
    s2 = _stub(cache=one_stale, strikes=strikes)
    assert s2._strike_tick_fresh(StrikeLabel.S3, _NOW) is False


# ── global all-stale block ───────────────────────────────────────────────────
def test_global_block_when_all_subscribed_stale():
    ce, pe = _syms(24000.0)
    old = _NOW - timedelta(seconds=300)
    s = _stub(subscribed=[ce, pe], cache={ce: old, pe: old})
    assert s._global_trading_blocked(_NOW) is True


def test_no_global_block_when_some_fresh():
    ce, pe = _syms(24000.0)
    s = _stub(subscribed=[ce, pe],
              cache={ce: _NOW - timedelta(seconds=5), pe: _NOW - timedelta(seconds=300)})
    # one fresh → not ALL stale → no global block (per-strike gate still applies)
    assert s._global_trading_blocked(_NOW) is False


# ── the one predicate every trade gate calls ─────────────────────────────────
def test_trading_frozen_when_armed_and_strike_stale():
    ce, pe = _syms(24000.0)
    strikes = {StrikeLabel.S3: _strike()}
    s = _stub(armed=True, subscribed=[ce, pe],
              cache={ce: _NOW - timedelta(seconds=5), pe: _NOW - timedelta(seconds=120)},
              strikes=strikes)
    assert s._trading_frozen_for(StrikeLabel.S3, _NOW) is True


def test_trading_not_frozen_when_fresh():
    ce, pe = _syms(24000.0)
    strikes = {StrikeLabel.S3: _strike()}
    s = _stub(armed=True, subscribed=[ce, pe],
              cache={ce: _NOW - timedelta(seconds=5), pe: _NOW - timedelta(seconds=5)},
              strikes=strikes)
    assert s._trading_frozen_for(StrikeLabel.S3, _NOW) is False


def test_gate_inactive_when_not_armed_preserves_replay_and_backfill():
    """CRITICAL parity guard: with _market_data_armed False (replay/backfill/tests),
    the gate NEVER freezes — even with totally stale ticks. This is precisely why
    backfill/replay entries are not blocked and restart parity is preserved."""
    ce, pe = _syms(24000.0)
    strikes = {StrikeLabel.S3: _strike()}
    s = _stub(armed=False, subscribed=[ce, pe], cache={}, strikes=strikes)  # nothing ticked
    assert s._trading_frozen_for(StrikeLabel.S3, _NOW) is False


# ── snapshot exposure ────────────────────────────────────────────────────────
def _snapshot_runner(strike, *, mtm_trusted):
    state = SimpleNamespace(
        engine_running=True, is_warming_up=False, is_ready_for_market=True,
        bar_index=42, current_time=_NOW, last_data_received_at=_NOW,
        shutdown_reason=None,
    )
    config = SimpleNamespace(logic=SimpleNamespace(chop_threshold=61.8))
    return SimpleNamespace(state=state, strikes={StrikeLabel.S3: strike},
                           config=config, mtm_trusted=mtm_trusted,
                           _market_data_armed=True)


@pytest.mark.asyncio
async def test_snapshot_exposes_tickstale_and_mtmtrusted(monkeypatch):
    import app.routes.strategy_routes as sr
    st = _strike()
    st.close = 230.0
    st.ce_close = 120.0
    st.pe_close = 110.0
    st.day_open = 225.0
    st.ce_day_open = 112.0
    st.pe_day_open = 113.0
    st.day_open_confirmed = True
    st.tick_stale = True
    runner = _snapshot_runner(st, mtm_trusted=False)
    monkeypatch.setattr(sr, "get_runner", lambda idx: runner)
    import app.services.snapshot_service as _snap_mod
    monkeypatch.setattr(_snap_mod, "get_runner", lambda idx: runner)  # Phase 8: snapshot assembly consumes it here
    monkeypatch.setattr(sr, "is_market_open", lambda: False)
    import app.services.snapshot_service as _snap_mod2
    monkeypatch.setattr(_snap_mod2, "is_market_open", lambda: False)
    resp = await sr.get_table_snapshot(index="NIFTY")
    assert resp["data"]["mtmTrusted"] is False
    assert resp["data"]["strikes"][0]["tickStale"] is True
