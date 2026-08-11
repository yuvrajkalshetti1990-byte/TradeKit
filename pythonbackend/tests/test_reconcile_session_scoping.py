"""Durable fix for the weekend/holiday reconciliation false-positive (2026-07-18): Kite's
orderbook/tradebook retain the PRIOR trading day's orders, so comparing them against the
current-session DB produced false BROKER_ORDER_DB_MISSING / FILL_MISMATCH blocks. The fix
session-scopes the broker ORDER/FILL input in run_position_reconciliation (positions are NOT
scoped — real exposure must still block). These tests prove the filter + its consequences.
"""
from __future__ import annotations

import types
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import app.services.live_lifecycle_runtime as llr
from app.services.live_lifecycle_runtime import _broker_ts_is_today_ist

_TODAY = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
_SYM = "NIFTY2672124150CE"


# ── the pure helper ──────────────────────────────────────────────────────────
def test_ts_today_included():
    assert _broker_ts_is_today_ist(f"{_TODAY} 09:20:03") is True


def test_ts_prior_day_excluded():
    assert _broker_ts_is_today_ist("2026-07-17 09:15:00") is False  # a prior Friday


def test_ts_empty_or_unparseable_fails_open():
    assert _broker_ts_is_today_ist(None) is True
    assert _broker_ts_is_today_ist("") is True
    assert _broker_ts_is_today_ist("garbage") is True   # never drop a real current order


# ── run_position_reconciliation filtering ────────────────────────────────────
def _order(oid, ts):
    return {"order_id": oid, "tradingsymbol": _SYM, "transaction_type": "SELL",
            "status": "COMPLETE", "quantity": 65, "filled_quantity": 65,
            "pending_quantity": 0, "average_price": 100.0, "order_timestamp": ts}


def _fill(oid, ts):
    return {"order_id": oid, "trade_id": f"F-{oid}", "tradingsymbol": _SYM,
            "transaction_type": "SELL", "quantity": 65, "average_price": 100.0,
            "fill_timestamp": ts}


def _position(qty):
    return {"tradingsymbol": _SYM, "quantity": qty, "average_price": 100.0, "product": "MIS"}


def _wire(monkeypatch, *, orders, fills, positions):
    """Drive run_position_reconciliation offline; capture what reconcile_live_state receives."""
    cap: dict = {}
    monkeypatch.setattr("app.adapters.zerodha_readonly.get_readonly_zerodha_creds", lambda: ("k", "t"))

    def _eval(**kw):
        return {"tradingOk": True, "payloads": {"orders": orders, "fills": fills,
                                                "positions": {"net": positions}, "errors": {}}}
    monkeypatch.setattr("app.services.broker_capability_authority.evaluate_trading_capabilities", _eval)

    # **kw absorbs additive keyword arguments (C6 Phase 2 added expected_positions).
    # This stub exists to capture the ORDER/FILL/POSITION scoping, so it must not be a
    # signature pin — a new kwarg on the real reconciler is not a scoping regression.
    async def _recon(o, f, p, positions_checked=True, **kw):
        cap["orders"] = [getattr(x, "broker_order_id", None) for x in o]
        cap["fills"] = [getattr(x, "broker_order_id", None) for x in f]
        cap["positions"] = [getattr(x, "broker_symbol", None) for x in p]
        cap["expected_positions"] = kw.get("expected_positions")
        return types.SimpleNamespace(overallStatus="OK", blockingReasons=[],
                                     to_dict=lambda: {"mismatches": []})
    monkeypatch.setattr("app.adapters.live_reconciliation.reconcile_live_state", _recon)

    async def _persist(*a, **k):
        return {}
    monkeypatch.setattr("app.adapters.live_reconciliation.persist_reconciliation_state", _persist)

    async def _recover(*a, **k):
        return {"enabled": False}
    monkeypatch.setattr("app.services.execution_truth_recovery.recover_from_reconciliation", _recover)
    return cap


@pytest.mark.asyncio
async def test_prior_day_broker_orders_filtered_out(monkeypatch):
    """Mixed today + Friday broker orders/fills → only today's reach the reconciler."""
    cap = _wire(monkeypatch,
                orders=[_order("T1", f"{_TODAY} 09:20:00"), _order("P1", "2026-07-17 09:15:00")],
                fills=[_fill("T1", f"{_TODAY} 09:20:00"), _fill("P1", "2026-07-17 09:15:00")],
                positions=[])
    out = await llr.run_position_reconciliation(persist=True)
    assert out["ok"] is True
    assert cap["orders"] == ["T1"]        # Friday P1 dropped
    assert cap["fills"] == ["T1"]


@pytest.mark.asyncio
async def test_07_17_weekend_scenario_resolves_clean(monkeypatch):
    """Prior-day-only broker orders (the 2026-07-17 orders Kite still lists on 07-18) →
    filtered to EMPTY → nothing to mismatch against the empty current-session DB → not blocked."""
    cap = _wire(monkeypatch,
                orders=[_order("260717220970059", "2026-07-17 14:24:00"),
                        _order("260717220042447", "2026-07-17 09:15:00")],
                fills=[_fill("260717220970059", "2026-07-17 14:24:00")],
                positions=[])
    out = await llr.run_position_reconciliation(persist=True)
    assert cap["orders"] == [] and cap["fills"] == []      # all prior-day → dropped
    assert out["ok"] is True and out["blocked"] is False


@pytest.mark.asyncio
async def test_today_unknown_order_still_reaches_reconciler(monkeypatch):
    """A TODAY broker order not in the DB must still be reconciled (genuine unknown-order
    detection is NOT weakened) — the filter only drops prior-day orders."""
    cap = _wire(monkeypatch,
                orders=[_order("TODAY_UNKNOWN", f"{_TODAY} 10:00:00")],
                fills=[], positions=[])
    await llr.run_position_reconciliation(persist=True)
    assert cap["orders"] == ["TODAY_UNKNOWN"]              # still passed through → still checked


@pytest.mark.asyncio
async def test_positions_never_filtered_exposure_safety(monkeypatch):
    """A real open net position is passed to the reconciler UNFILTERED even when its orders
    are prior-day — a genuinely open position from Friday must still block today."""
    cap = _wire(monkeypatch,
                orders=[_order("P1", "2026-07-17 09:15:00")],   # prior-day → filtered out
                fills=[],
                positions=[_position(-65)])                      # real open short position
    await llr.run_position_reconciliation(persist=True)
    assert cap["orders"] == []                                  # order dropped
    assert cap["positions"] == [_SYM]                           # BUT position kept (exposure)
