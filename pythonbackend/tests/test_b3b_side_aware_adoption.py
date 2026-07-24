"""Project B3B — side-aware operator adoption.

The adopted order belongs to exactly one existing trade, so that trade's direction is the
authoritative DB-linkage side stamped onto the adopted order + fills. If the trade's
direction is UNKNOWN, adoption REFUSES (ADOPT_SIDE_REQUIRED) unless the operator passes an
explicit strategy_side — never guessed. Does NOT switch the production gate or remove A6.
"""

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_ORDER = {"order_id": "Z9", "tradingsymbol": "NIFTY2672124150CE",
          "transaction_type": "BUY", "status": "COMPLETE", "filled_quantity": 65,
          "quantity": 65, "average_price": 236.20, "pending_quantity": 0}
_FILL = {"order_id": "Z9", "trade_id": "F-1", "tradingsymbol": "NIFTY2672124150CE",
         "transaction_type": "BUY", "quantity": 65, "average_price": 236.20,
         "fill_timestamp": "2026-07-17 14:16:20"}


def _adopt_env(monkeypatch, *, trade_dir):
    import app.services.live_lifecycle_runtime as llr
    monkeypatch.setattr(llr, "is_runtime_reconciliation_enabled", lambda: True)
    monkeypatch.setattr("app.adapters.zerodha_readonly.get_readonly_zerodha_creds",
                        lambda: ("k", "t"))

    async def _recon(**kw):
        return {"ok": True, "blocked": False, "overallStatus": "OK",
                "report": {"mismatches": []}}
    monkeypatch.setattr(llr, "run_position_reconciliation", _recon)

    stamped = {}

    async def _find(sym):
        return [{"broker_order_id": "ENTRY1", "trade_id": "TID"}]

    async def _for_trade(tid):
        return [{"correlation_id": "g_ENTRY_CE", "straddle_group_id": "SR_x_ENTRY_y"}]

    async def _insert_lo(order):
        stamped["order_side"] = order.get("strategy_side")
        return "LO1"

    async def _insert_fill(fill):
        stamped["fill_side"] = fill.get("strategy_side")
        return "F1"

    async def _set_tid(lo, tid):
        return True

    async def _get_eid(tid):
        return "EID"

    async def _get_dir(tid):
        return trade_dir

    monkeypatch.setattr("db.live_models.find_live_orders_by_symbol", _find)
    monkeypatch.setattr("db.live_models.get_live_orders_for_trade", _for_trade)
    monkeypatch.setattr("db.live_models.insert_live_order", _insert_lo)
    monkeypatch.setattr("db.live_models.insert_broker_fill", _insert_fill)
    monkeypatch.setattr("db.live_models.set_live_order_trade_id", _set_tid)
    monkeypatch.setattr("db.live_models.get_trade_execution_id", _get_eid)
    monkeypatch.setattr("db.live_models.get_trade_direction", _get_dir)
    return stamped


@pytest.mark.asyncio
async def test_adopt_stamps_trade_direction_side(monkeypatch):
    import app.services.live_lifecycle_runtime as llr
    stamped = _adopt_env(monkeypatch, trade_dir="LONG")
    out = await llr.operator_adopt_broker_order(
        broker_order_id="Z9", index="NIFTY",
        fetch_orderbook=lambda **k: {"ok": True, "data": [_ORDER]},
        fetch_tradebook=lambda **k: {"ok": True, "data": [_FILL]},
        get_runner_fn=lambda: types.SimpleNamespace(
            state=types.SimpleNamespace(active_trades=[])))
    assert out["adopted"] is True
    assert stamped["order_side"] == "LONG"
    assert stamped["fill_side"] == "LONG"


@pytest.mark.asyncio
async def test_adopt_refuses_when_direction_unknown_and_no_operator_side(monkeypatch):
    import app.services.live_lifecycle_runtime as llr
    _adopt_env(monkeypatch, trade_dir="UNKNOWN")
    out = await llr.operator_adopt_broker_order(
        broker_order_id="Z9", index="NIFTY",
        fetch_orderbook=lambda **k: {"ok": True, "data": [_ORDER]},
        fetch_tradebook=lambda **k: {"ok": True, "data": [_FILL]})
    assert out["adopted"] is False
    assert out["reason"] == "ADOPT_SIDE_REQUIRED"


@pytest.mark.asyncio
async def test_adopt_uses_operator_side_when_direction_unknown(monkeypatch):
    import app.services.live_lifecycle_runtime as llr
    stamped = _adopt_env(monkeypatch, trade_dir="UNKNOWN")
    out = await llr.operator_adopt_broker_order(
        broker_order_id="Z9", index="NIFTY", strategy_side="SHORT",
        fetch_orderbook=lambda **k: {"ok": True, "data": [_ORDER]},
        fetch_tradebook=lambda **k: {"ok": True, "data": [_FILL]},
        get_runner_fn=lambda: types.SimpleNamespace(
            state=types.SimpleNamespace(active_trades=[])))
    assert out["adopted"] is True
    assert stamped["order_side"] == "SHORT"
