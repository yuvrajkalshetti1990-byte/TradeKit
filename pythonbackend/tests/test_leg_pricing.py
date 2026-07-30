"""Opening Trade Mode — leg_pricing resolvers (Phase 2.1).

Pure-function tests: resolve_trade_price / resolve_exit_price / select_leg_ltp.
Feature: docs/IMPL_PLAN_OPENING_TRADE_MODE.md; design: audit v2.1 R5.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.strategy.leg_pricing import (  # noqa: E402
    resolve_exit_price,
    resolve_trade_price,
    select_leg_ltp,
)
from app.strategy.types import OptionType  # noqa: E402


def _strike(close=380.0, ce=200.0, pe=180.0):
    return SimpleNamespace(close=close, ce_close=ce, pe_close=pe)


# ── resolve_trade_price ────────────────────────────────────────────────────


def test_resolve_trade_price_matrix():
    s = _strike()
    assert resolve_trade_price(s, OptionType.STR) == 380.0
    assert resolve_trade_price(s, OptionType.CE) == 200.0
    assert resolve_trade_price(s, OptionType.PE) == 180.0


def test_resolve_trade_price_fail_closed():
    assert resolve_trade_price(_strike(ce=None), OptionType.CE) is None
    assert resolve_trade_price(_strike(ce=0.0), OptionType.CE) is None
    assert resolve_trade_price(_strike(pe=-1.0), OptionType.PE) is None
    assert resolve_trade_price(_strike(close=0.0), OptionType.STR) is None
    assert resolve_trade_price(None, OptionType.CE) is None
    # A CE trade NEVER falls back to the combined close.
    assert resolve_trade_price(_strike(close=380.0, ce=None), OptionType.CE) is None


# ── resolve_exit_price (settlement at every exit site) ─────────────────────


def test_exit_price_str_keeps_default():
    """STR / legacy / missing trade → the caller's strike.close, byte-identical."""
    s = _strike()
    t = SimpleNamespace(option_type=OptionType.STR, current_price=999.0)
    assert resolve_exit_price(s, t, s.close) == 380.0
    assert resolve_exit_price(s, None, s.close) == 380.0
    # Even a zero default passes through untouched for STR (today's behavior).
    assert resolve_exit_price(_strike(close=0.0), t, 0.0) == 0.0


def test_exit_price_leg_trades():
    s = _strike()
    ce_t = SimpleNamespace(option_type=OptionType.CE, current_price=195.0)
    pe_t = SimpleNamespace(option_type=OptionType.PE, current_price=175.0)
    assert resolve_exit_price(s, ce_t, s.close) == 200.0
    assert resolve_exit_price(s, pe_t, s.close) == 180.0


def test_exit_price_fallback_chain():
    """Leg price missing → trade.current_price (leg-fresh via MTM sync) → default."""
    s = _strike(ce=None)
    ce_t = SimpleNamespace(option_type=OptionType.CE, current_price=195.5)
    assert resolve_exit_price(s, ce_t, s.close) == 195.5
    ce_t_no_cp = SimpleNamespace(option_type=OptionType.CE, current_price=None)
    assert resolve_exit_price(s, ce_t_no_cp, s.close) == 380.0


# ── select_leg_ltp (tick-path forced entry) ────────────────────────────────


def test_select_leg_ltp_matrix():
    assert select_leg_ltp(OptionType.STR, 200.0, 180.0) == 380.0
    assert select_leg_ltp(OptionType.CE, 200.0, 180.0) == 200.0
    assert select_leg_ltp(OptionType.PE, 200.0, 180.0) == 180.0


def test_select_leg_ltp_fail_closed():
    assert select_leg_ltp(OptionType.STR, 200.0, None) is None
    assert select_leg_ltp(OptionType.STR, None, 180.0) is None
    assert select_leg_ltp(OptionType.CE, None, 180.0) is None
    assert select_leg_ltp(OptionType.CE, 0.0, 180.0) is None
    assert select_leg_ltp(OptionType.PE, 200.0, -5) is None
