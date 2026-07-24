"""Stage 3B (2026-07-17 RC3) — operator-gated adoption of ONE unknown broker order.

Explicit per-order action: record a FILLED, DB-missing broker order (a manual Zerodha
close TradeKit never recorded) as an OPERATOR_ADOPTED_MANUAL EXIT leg, book P&L from the
real fills via the existing bridge, re-reconcile. FAIL CLOSED everywhere; refuse a tangled
leg (existing EXIT for that option) and defer to manual repair. Fully offline via the
fetch_*/get_runner_fn/reconcile_trade_fn injection seams + patched DB helpers.
"""
from __future__ import annotations

import types

import pytest

import app.services.live_lifecycle_runtime as llr

_SYM = "NIFTY2672124150CE"
_ORDER = {"order_id": "Z9", "tradingsymbol": _SYM, "transaction_type": "BUY",
          "status": "COMPLETE", "filled_quantity": 65, "quantity": 65,
          "average_price": 236.20, "pending_quantity": 0}
_TRADE_FILL = {"order_id": "Z9", "trade_id": "F-1", "tradingsymbol": _SYM,
               "transaction_type": "BUY", "quantity": 65, "average_price": 236.20,
               "fill_timestamp": "2026-07-17 14:16:20"}


def _patch_common(monkeypatch, *, enabled=True):
    monkeypatch.setattr(llr, "is_runtime_reconciliation_enabled", lambda: enabled)
    monkeypatch.setattr("app.adapters.zerodha_readonly.get_readonly_zerodha_creds",
                        lambda: ("k", "t"))

    async def _recon(**kw):
        return {"ok": True, "blocked": False, "overallStatus": "OK",
                "report": {"mismatches": []}}
    monkeypatch.setattr(llr, "run_position_reconciliation", _recon)


def _patch_db(monkeypatch, *, existing_by_symbol, trade_orders):
    async def _find(sym):
        return list(existing_by_symbol)

    async def _for_trade(tid):
        return list(trade_orders)

    async def _insert_lo(order):
        return "LO1"

    async def _insert_fill(fill):
        return "F1"

    async def _set_tid(lo, tid):
        return True

    async def _get_eid(tid):
        return "EID"

    async def _get_dir(tid):
        # B3B: the mapped trade's strategy side (SHORT|LONG) — DB-linkage attribution.
        return "SHORT"

    monkeypatch.setattr("db.live_models.find_live_orders_by_symbol", _find)
    monkeypatch.setattr("db.live_models.get_live_orders_for_trade", _for_trade)
    monkeypatch.setattr("db.live_models.insert_live_order", _insert_lo)
    monkeypatch.setattr("db.live_models.insert_broker_fill", _insert_fill)
    monkeypatch.setattr("db.live_models.set_live_order_trade_id", _set_tid)
    monkeypatch.setattr("db.live_models.get_trade_execution_id", _get_eid)
    monkeypatch.setattr("db.live_models.get_trade_direction", _get_dir)


def _runner_with_trade(tid="TID"):
    return types.SimpleNamespace(
        state=types.SimpleNamespace(active_trades=[types.SimpleNamespace(trade_id=tid)]))


@pytest.mark.asyncio
async def test_adopt_happy_path_records_books_and_clean(monkeypatch):
    _patch_common(monkeypatch)
    _patch_db(monkeypatch,
              existing_by_symbol=[{"broker_order_id": "ENTRY1", "trade_id": "TID"}],
              # entry CE + entry PE + system EXIT PE — NO exit CE yet → no conflict.
              trade_orders=[
                  {"correlation_id": "g_ENTRY_CE", "straddle_group_id": "SR_x_ENTRY_y"},
                  {"correlation_id": "g_ENTRY_PE", "straddle_group_id": "SR_x_ENTRY_y"},
                  {"correlation_id": "g_EXIT_PE", "straddle_group_id": "SR_x_EXIT_y"}])
    booked = {}

    async def _rc(runner, trade):
        booked["did"] = ["exit_booked"]
        return {"action": "reconciled", "did": ["exit_booked"]}

    out = await llr.operator_adopt_broker_order(
        broker_order_id="Z9", index="NIFTY",
        fetch_orderbook=lambda **k: {"ok": True, "data": [_ORDER]},
        fetch_tradebook=lambda **k: {"ok": True, "data": [_TRADE_FILL]},
        get_runner_fn=lambda: _runner_with_trade("TID"), reconcile_trade_fn=_rc)
    assert out["adopted"] is True
    assert out["tradeId"] == "TID" and out["leg"] == "CE"
    assert out["clean"] is True
    assert out["booked"]["did"] == ["exit_booked"]
    assert booked["did"] == ["exit_booked"]


@pytest.mark.asyncio
async def test_adopt_conflict_existing_exit_leg_fails_closed(monkeypatch):
    _patch_common(monkeypatch)
    _patch_db(monkeypatch,
              existing_by_symbol=[{"broker_order_id": "ENTRY1", "trade_id": "TID"}],
              # already has an EXIT CE leg → tangled/phantom → refuse, defer to repair.
              trade_orders=[{"correlation_id": "g_EXIT_CE", "straddle_group_id": "SR_x_EXIT_y"}])
    out = await llr.operator_adopt_broker_order(
        broker_order_id="Z9", fetch_orderbook=lambda **k: {"ok": True, "data": [_ORDER]},
        fetch_tradebook=lambda **k: {"ok": True, "data": [_TRADE_FILL]})
    assert out["adopted"] is False
    assert out["reason"] == "ADOPT_CONFLICT_EXISTING_EXIT"
    assert out["leg"] == "CE" and out["tradeId"] == "TID"


@pytest.mark.asyncio
async def test_adopt_order_not_found_at_broker(monkeypatch):
    _patch_common(monkeypatch)
    out = await llr.operator_adopt_broker_order(
        broker_order_id="Z9", fetch_orderbook=lambda **k: {"ok": True, "data": []},
        fetch_tradebook=lambda **k: {"ok": True, "data": []})
    assert out["adopted"] is False and out["reason"] == "ORDER_NOT_FOUND_AT_BROKER"


@pytest.mark.asyncio
async def test_adopt_order_not_filled(monkeypatch):
    _patch_common(monkeypatch)
    open_order = {**_ORDER, "status": "OPEN", "filled_quantity": 0}
    out = await llr.operator_adopt_broker_order(
        broker_order_id="Z9", fetch_orderbook=lambda **k: {"ok": True, "data": [open_order]},
        fetch_tradebook=lambda **k: {"ok": True, "data": []})
    assert out["adopted"] is False and out["reason"].startswith("ORDER_NOT_FILLED")


@pytest.mark.asyncio
async def test_adopt_no_trade_mapping(monkeypatch):
    _patch_common(monkeypatch)
    _patch_db(monkeypatch, existing_by_symbol=[], trade_orders=[])
    out = await llr.operator_adopt_broker_order(
        broker_order_id="Z9", fetch_orderbook=lambda **k: {"ok": True, "data": [_ORDER]},
        fetch_tradebook=lambda **k: {"ok": True, "data": [_TRADE_FILL]})
    assert out["adopted"] is False and out["reason"] == "NO_TRADE_MAPPING"


@pytest.mark.asyncio
async def test_adopt_already_recorded(monkeypatch):
    _patch_common(monkeypatch)
    _patch_db(monkeypatch,
              existing_by_symbol=[{"broker_order_id": "Z9", "trade_id": "TID"}],
              trade_orders=[])
    out = await llr.operator_adopt_broker_order(
        broker_order_id="Z9", fetch_orderbook=lambda **k: {"ok": True, "data": [_ORDER]},
        fetch_tradebook=lambda **k: {"ok": True, "data": [_TRADE_FILL]})
    assert out["adopted"] is False and out["reason"] == "ALREADY_RECORDED"


@pytest.mark.asyncio
async def test_adopt_disabled_fails_closed(monkeypatch):
    _patch_common(monkeypatch, enabled=False)
    out = await llr.operator_adopt_broker_order(broker_order_id="Z9")
    assert out["adopted"] is False and out["reason"].endswith("_NOT_TRUE")
