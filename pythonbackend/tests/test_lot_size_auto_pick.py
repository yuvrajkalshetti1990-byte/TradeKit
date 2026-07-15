"""Order quantity must auto-size from the resolved Zerodha instrument's lot_size, so an
exchange lot-size change (NIFTY / BANKNIFTY / SENSEX) is picked up automatically without
a code edit — with a fail-safe to the strategy constant.

Covers _effective_lot_size (the sizing authority) directly. LIVE P&L is fill-based, so
order qty is the only place lot size touches real money; PAPER/replay keep the constant
(cert stays byte-identical).
"""
from __future__ import annotations

import types

import pytest

from app.services.execution_service import ExecutionService


def _svc(constant: int = 65) -> ExecutionService:
    runner = types.SimpleNamespace(
        config=types.SimpleNamespace(
            index_config=types.SimpleNamespace(lot_size=constant)))
    return ExecutionService(runner, live_send_adapter=None)


def _ref(lot_size, symbol="NSE:NIFTY24100CE"):
    return types.SimpleNamespace(tradingsymbol=symbol, lot_size=lot_size)


def test_uses_instrument_lot_size_when_present():
    """The resolved instrument value wins — this is the auto-pick from NSE/BSE."""
    assert _svc(constant=65)._effective_lot_size(_ref(65)) == 65


def test_auto_adapts_when_exchange_changes_lot_size():
    """Exchange raised NIFTY to 75: the order sizes from the instrument (75), NOT the
    stale constant (65). This is the whole point — it won't break if lot size changes."""
    assert _svc(constant=65)._effective_lot_size(_ref(75)) == 75


def test_falls_back_to_constant_when_instrument_missing():
    """No usable instrument lot_size → fail-safe to the constant (never size from 0)."""
    svc = _svc(constant=65)
    assert svc._effective_lot_size(_ref(None)) == 65
    assert svc._effective_lot_size(_ref(0)) == 65
    assert svc._effective_lot_size(_ref("garbage")) == 65
    assert svc._effective_lot_size(types.SimpleNamespace(tradingsymbol="X")) == 65


def test_works_for_banknifty_and_sensex_constants():
    """No per-index code: whatever the instrument reports is used, fail-safe to that
    index's own constant."""
    assert _svc(constant=15)._effective_lot_size(_ref(15, "NSE:BANKNIFTY")) == 15
    assert _svc(constant=15)._effective_lot_size(_ref(35, "NSE:BANKNIFTY")) == 35  # adapted
    assert _svc(constant=10)._effective_lot_size(_ref(20, "BSE:SENSEX")) == 20     # adapted
    assert _svc(constant=10)._effective_lot_size(_ref(None, "BSE:SENSEX")) == 10   # fallback


def test_never_returns_zero_or_negative():
    """A real order must never be sized from a non-positive lot size."""
    svc = _svc(constant=65)
    for bad in (0, -5, None, "", "x"):
        assert svc._effective_lot_size(_ref(bad)) > 0
