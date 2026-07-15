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


# ── End-to-end LEG quantity invariant (no hidden multiplier downstream) ──────

def _leg_svc(*, constant: int, lots: int, resolved_lot: int):
    """ExecutionService whose _resolve_instrument returns a ref with resolved_lot, over a
    runner with the given constant + lots. Lets us assert the FINAL leg qty."""
    strike = types.SimpleNamespace(strike_price=24050.0, ce_close=150.0,
                                   pe_close=180.0, is_long=False)
    runner = types.SimpleNamespace(
        strikes={"S3": strike},
        config=types.SimpleNamespace(
            long=types.SimpleNamespace(lots=lots),
            short=types.SimpleNamespace(lots=lots),
            index_config=types.SimpleNamespace(lot_size=constant)))
    svc = ExecutionService(runner, live_send_adapter=None)
    svc._resolve_instrument = lambda opt, strike_price: _ref(
        resolved_lot, symbol=f"NSE:X{opt}")
    return svc


@pytest.mark.parametrize("constant,resolved,lots", [
    (65, 65, 1),    # NIFTY, unchanged
    (65, 75, 2),    # NIFTY, exchange raised the lot → order MUST follow (75), not 65
    (15, 35, 1),    # BANKNIFTY changed
    (10, 20, 3),    # SENSEX changed
])
def test_entry_leg_qty_equals_lots_times_resolved_lot_size(constant, resolved, lots):
    """order_quantity == configured_lots × resolved_contract_lot_size on BOTH legs —
    proving no hidden 65/75/index multiplier survives anywhere in _build_live_legs."""
    svc = _leg_svc(constant=constant, lots=lots, resolved_lot=resolved)
    legs = svc._build_live_legs(label="S3", is_long=False, intent="ENTRY", time_tag="t")
    assert len(legs) == 2
    for leg in legs:
        assert leg["qty"] == lots * resolved, (
            f"leg {leg['leg']} qty={leg['qty']} != {lots}×{resolved}")


def test_exit_closes_opened_qty_even_if_master_changed():
    """EXIT must close the ACTUAL opened quantity per leg, NOT recompute — even if the
    resolved lot_size changed since entry (mid-session master refresh)."""
    # Resolver now reports a wildly different lot (9999); the exit must ignore it.
    svc = _leg_svc(constant=65, lots=2, resolved_lot=9999)
    legs = svc._build_live_legs(
        label="S3", is_long=False, intent="EXIT", time_tag="t",
        exit_qty_by_leg={"CE": 65, "PE": 65})
    for leg in legs:
        assert leg["qty"] == 65, (
            f"exit leg {leg['leg']} recomputed to {leg['qty']} instead of closing 65")


def test_exit_falls_back_to_recompute_when_opened_qty_unknown():
    """If the opened qty cannot be determined, exit falls back to a resolved-lot_size
    recompute (never traps the position) — logged EXIT_QTY_FALLBACK_RECOMPUTE."""
    svc = _leg_svc(constant=65, lots=1, resolved_lot=65)
    legs = svc._build_live_legs(label="S3", is_long=False, intent="EXIT",
                                time_tag="t", exit_qty_by_leg={})
    for leg in legs:
        assert leg["qty"] == 65  # 1 × 65 fallback


# ── _opened_qty_by_leg: opening-side broker-fill truth ───────────────────────

@pytest.mark.asyncio
async def test_opened_qty_by_leg_counts_only_entry_side(monkeypatch):
    """Reads opened qty per leg from the ENTRY (opening-side) fills only; opposite-side
    (exit) legs already linked to the trade must NOT inflate the count."""
    svc = ExecutionService(types.SimpleNamespace(), live_send_adapter=None)

    async def _rows(_tid):
        return [
            # ENTRY short legs (SELL) — what opened the position.
            {"transaction_type": "SELL", "broker_symbol": "NSE:NIFTY24100CE",
             "filled_qty": 75, "requested_qty": 75},
            {"transaction_type": "SELL", "broker_symbol": "NSE:NIFTY24100PE",
             "filled_qty": 75, "requested_qty": 75},
            # A retried exit leg (BUY) already linked — must be ignored.
            {"transaction_type": "BUY", "broker_symbol": "NSE:NIFTY24100CE",
             "filled_qty": 75, "requested_qty": 75},
        ]
    monkeypatch.setattr("db.live_models.get_live_orders_for_trade", _rows)

    qty = await svc._opened_qty_by_leg("T1", opening_side="SELL")
    assert qty == {"CE": 75, "PE": 75}, f"opening-side truth wrong: {qty}"


@pytest.mark.asyncio
async def test_opened_qty_by_leg_empty_when_unreadable(monkeypatch):
    svc = ExecutionService(types.SimpleNamespace(), live_send_adapter=None)

    async def _boom(_tid):
        raise RuntimeError("db down")
    monkeypatch.setattr("db.live_models.get_live_orders_for_trade", _boom)
    assert await svc._opened_qty_by_leg("T1", opening_side="SELL") == {}
    assert await svc._opened_qty_by_leg(None, opening_side="SELL") == {}
