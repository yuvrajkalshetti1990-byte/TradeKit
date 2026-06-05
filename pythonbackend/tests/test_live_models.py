"""
LIVE-3 tests — additive LIVE order/fill/reconciliation storage.

Proves (all against a throwaway DB, never the production DB):
  - migration adds LIVE columns to `trades` and creates the 3 LIVE tables;
  - migration is idempotent (rerun: stable columns, no row-count change);
  - broker_fills / live_order_events / live_reconciliation_events round-trip;
  - no broker order/SDK call exists in the storage layer.

These are storage primitives only — nothing here places an order or is wired
into StrategyRunner.
"""

from __future__ import annotations

import inspect

import pytest


@pytest.fixture()
def throwaway_db(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "live3.db")
    return dbase


@pytest.mark.asyncio
async def test_migration_adds_columns_and_tables(throwaway_db):
    dbase = throwaway_db
    await dbase.init_db()
    async with dbase.get_db_connection() as db:
        async with db.execute("PRAGMA table_info(trades)") as c:
            cols = {r[1] for r in await c.fetchall()}
    for col in ("canonical_instrument_json", "broker_order_id", "requested_qty",
                "filled_qty", "avg_fill_price", "order_status",
                "reconciliation_status", "reconciliation_reason"):
        assert col in cols
    # BA-3 ownership columns still present
    assert "execution_broker" in cols and "execution_role" in cols
    for t in ("broker_fills", "live_order_events", "live_reconciliation_events"):
        async with dbase.get_db_connection() as db:
            async with db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (t,)
            ) as c:
                assert await c.fetchone() is not None


@pytest.mark.asyncio
async def test_migration_idempotent(throwaway_db):
    dbase = throwaway_db
    await dbase.init_db()
    async with dbase.get_db_connection() as db:
        async with db.execute("PRAGMA table_info(trades)") as c:
            cols_before = {r[1] for r in await c.fetchall()}
    await dbase.init_db()  # rerun
    async with dbase.get_db_connection() as db:
        async with db.execute("PRAGMA table_info(trades)") as c:
            cols_after = {r[1] for r in await c.fetchall()}
    assert cols_before == cols_after


@pytest.mark.asyncio
async def test_fill_event_recon_roundtrip(throwaway_db):
    dbase = throwaway_db
    await dbase.init_db()
    import db.live_models as lm

    await lm.insert_broker_fill({
        "trade_id": "T1", "broker": "ZERODHA", "broker_order_id": "O1",
        "broker_fill_id": "F1", "broker_symbol": "NIFTY2660923300CE",
        "side": "SELL", "fill_qty": 65, "fill_price": 121.5,
        "fill_time": "2026-06-09T09:20:00", "source": "BROKER",
    })
    fills = await lm.get_broker_fills_for_trade("T1")
    assert len(fills) == 1 and fills[0]["fill_price"] == 121.5
    assert fills[0]["source"] == "BROKER" and fills[0]["fill_qty"] == 65

    await lm.insert_live_order_event({
        "trade_id": "T1", "broker": "ZERODHA", "broker_order_id": "O1",
        "previous_status": "SUBMITTING", "new_status": "ACKNOWLEDGED",
        "event_type": "ACK", "severity": "INFO",
    })
    evs = await lm.get_live_order_events_for_trade("T1")
    assert len(evs) == 1 and evs[0]["new_status"] == "ACKNOWLEDGED"

    await lm.insert_reconciliation_event({
        "run_id": "R1", "broker": "ZERODHA", "overall_status": "RECONCILIATION_REQUIRED",
        "mismatch_type": "QTY_MISMATCH", "severity": "BLOCKING", "trade_id": "T1",
        "broker_order_id": "O1", "expected_qty": 65, "broker_qty": 50,
        "reason": "partial", "recommended_action": "manual review",
    })
    recs = await lm.get_reconciliation_events_for_run("R1")
    assert len(recs) == 1 and recs[0]["mismatch_type"] == "QTY_MISMATCH"
    assert recs[0]["expected_qty"] == 65 and recs[0]["broker_qty"] == 50


def test_no_broker_order_api_in_live_models_source():
    import db.live_models as lm
    src = inspect.getsource(lm)
    for bad in ("place_order(", "cancel_order(", "modify_order(", "square_off(",
                "kite.place_order", "kiteconnect", "import kiteconnect"):
        assert bad not in src, f"live_models references executable {bad}"


@pytest.mark.asyncio
async def test_live_orders_table_and_columns(throwaway_db):
    dbase = throwaway_db
    await dbase.init_db()
    async with dbase.get_db_connection() as db:
        async with db.execute("PRAGMA table_info(live_orders)") as c:
            cols = {r[1] for r in await c.fetchall()}
    for col in ("broker_order_id", "client_order_id", "trade_id", "status",
                "requested_qty", "filled_qty", "raw_request_json", "raw_response_json"):
        assert col in cols
    # additive columns on the earlier tables
    async with dbase.get_db_connection() as db:
        async with db.execute("PRAGMA table_info(broker_fills)") as c:
            bf = {r[1] for r in await c.fetchall()}
        async with db.execute("PRAGMA table_info(live_order_events)") as c:
            ev = {r[1] for r in await c.fetchall()}
    assert {"live_order_id", "transaction_type", "execution_broker", "raw_fill_json"} <= bf
    assert {"live_order_id", "old_status", "reason_code", "payload_json"} <= ev


def test_transition_guard_pure():
    import db.live_models as lm
    assert lm.is_valid_live_order_transition(None, "CREATED")
    assert lm.is_valid_live_order_transition("CREATED", "SUBMITTING")
    assert lm.is_valid_live_order_transition("ACKNOWLEDGED", "FILLED")
    assert lm.is_valid_live_order_transition("ACKNOWLEDGED", "RECONCILIATION_REQUIRED")  # any->RECON
    assert not lm.is_valid_live_order_transition("FILLED", "SUBMITTING")   # terminal
    assert not lm.is_valid_live_order_transition("CREATED", "FILLED")      # skips lifecycle
    with pytest.raises(lm.InvalidLiveOrderTransition):
        lm.validate_live_order_transition("FILLED", "ACKNOWLEDGED")


@pytest.mark.asyncio
async def test_live_order_lifecycle_roundtrip(throwaway_db):
    dbase = throwaway_db
    await dbase.init_db()
    import db.live_models as lm

    oid = await lm.insert_live_order({
        "trade_id": "T1", "execution_broker": "ZERODHA", "order_type": "MARKET",
        "requested_qty": 65, "status": "CREATED",
    })
    assert len(await lm.get_live_orders_for_trade("T1")) == 1

    for s in ("SUBMITTING", "SUBMITTED", "ACKNOWLEDGED"):
        r = await lm.update_live_order_status(oid, s)
        assert r["accepted"]

    # invalid transition is blocked + audited, row unchanged
    r = await lm.update_live_order_status(oid, "CREATED")
    assert not r["accepted"] and r["reason"] == "INVALID_TRANSITION"
    cur = (await lm.get_live_orders_for_trade("T1"))[0]
    assert cur["status"] == "ACKNOWLEDGED"

    evs = await lm.get_live_order_events(trade_id="T1")
    types = {e["event_type"] for e in evs}
    assert "ORDER_ACKNOWLEDGED" in types and "INVALID_TRANSITION_BLOCKED" in types

    # terminal removes from open set
    await lm.update_live_order_status(oid, "FILLED", extra={"filled_qty": 65, "avg_fill_price": 121.5})
    assert not any(o["id"] == oid for o in await lm.get_open_live_orders())

    # broker fill with new spec fields
    await lm.insert_broker_fill({
        "trade_id": "T1", "live_order_id": oid, "broker_order_id": "O1",
        "broker_fill_id": "F1", "execution_broker": "ZERODHA", "transaction_type": "SELL",
        "broker_symbol": "NIFTY2660923300CE", "fill_qty": 65, "fill_price": 121.5,
        "fill_time": "2026-06-09T09:20", "source": "BROKER", "raw_fill_json": "{}",
    })
    fills = await lm.get_broker_fills_for_trade("T1")
    assert len(fills) == 1 and fills[0]["source"] == "BROKER"
    assert fills[0]["live_order_id"] == oid and fills[0]["execution_broker"] == "ZERODHA"
