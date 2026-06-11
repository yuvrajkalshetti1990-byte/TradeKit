"""
LIVE-7 tests — simulated broker order_id + order-state DB transition ownership.

Proves CREATED → SUBMITTING → SUBMITTED → ACKNOWLEDGED via a SIMULATED broker
acknowledgement: correct events, broker_order_id owned, no fills, duplicate-id
protection, ambiguous-submit → UNKNOWN/RECONCILIATION_REQUIRED, invalid transitions
blocked, and a DB-write-failure mid-transition never fabricates an ACK. Throwaway
DB only; no broker call.
"""

from __future__ import annotations

import inspect

import pytest
import pytest_asyncio

from app.adapters import live_order_ownership as own


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "live7.db")
    await dbase.init_db()
    return dbase


async def _mk(order_id="LO1", qty=65, status="CREATED"):
    import db.live_models as lm
    return await lm.insert_live_order({
        "id": order_id, "trade_id": "T1", "execution_broker": "ZERODHA",
        "broker_symbol": "NIFTY2660923300CE", "client_order_id": "c1",
        "order_side": "SELL", "transaction_type": "SELL", "order_type": "MARKET",
        "requested_qty": qty, "pending_qty": qty, "status": status,
    })


async def _events(lid):
    import db.live_models as lm
    return [e["event_type"] for e in await lm.get_live_order_events(trade_id="T1")
            if e["live_order_id"] == lid]


async def _fills(dbase):
    async with dbase.get_db_connection() as db:
        async with db.execute("SELECT COUNT(*) FROM broker_fills") as c:
            return (await c.fetchone())[0]


@pytest.mark.asyncio
async def test_happy_path_created_to_acknowledged(db_ready):
    await _mk("LO1")
    r = await own.record_simulated_broker_submit("LO1", "Z123", "EX123", {"req": 1}, {"resp": 1})
    assert r["accepted"] and r["status"] == "ACKNOWLEDGED"
    assert r["brokerOrderId"] == "Z123" and r["brokerExchangeOrderId"] == "EX123"
    assert r["filledQty"] == 0 and r["pendingQty"] == 65
    assert r["avgFillPrice"] is None and r["lastFillPrice"] is None and r["sendOrder"] is False
    ev = [e for e in await _events("LO1") if e.startswith("ORDER_")]
    assert ev == ["ORDER_SUBMITTING", "ORDER_SUBMITTED", "ORDER_ACKNOWLEDGED"]
    assert await _fills(db_ready) == 0


@pytest.mark.asyncio
async def test_duplicate_broker_order_id_rejected(db_ready):
    await _mk("LO1"); await _mk("LO2")
    await own.record_simulated_broker_submit("LO1", "Z123", None, {}, {})
    r = await own.record_simulated_broker_submit("LO2", "Z123", None, {}, {})
    assert not r["accepted"] and r["reason"] == "BROKER_ORDER_ID_DUPLICATE"
    import db.live_models as lm
    rows = await lm.get_live_orders_for_trade("T1")
    lo2 = next(o for o in rows if o["id"] == "LO2")
    assert lo2["status"] == "CREATED" and lo2["broker_order_id"] is None
    assert "BROKER_ORDER_ID_DUPLICATE" in await _events("LO2")


@pytest.mark.asyncio
async def test_invalid_transition_blocked(db_ready):
    import db.live_models as lm
    await _mk("LO3")
    res = await lm.update_live_order_status("LO3", "ACKNOWLEDGED")  # CREATED→ACK direct
    assert not res["accepted"] and res["reason"] == "INVALID_TRANSITION"
    rows = await lm.get_live_orders_for_trade("T1")
    assert next(o for o in rows if o["id"] == "LO3")["status"] == "CREATED"
    assert "INVALID_TRANSITION_BLOCKED" in await _events("LO3")


@pytest.mark.asyncio
async def test_unknown_after_submit_attempt(db_ready):
    await _mk("LO4")
    r = await own.mark_live_order_unknown_after_submit_attempt("LO4", "BROKER_TIMEOUT", {"req": 1}, None)
    assert r["accepted"] and r["status"] == "UNKNOWN"
    assert r["reconciliationStatus"] == "RECONCILIATION_REQUIRED"
    assert r["reconciliationReason"] == "BROKER_TIMEOUT" and r["brokerOrderId"] is None
    assert "ORDER_UNKNOWN" in await _events("LO4")
    assert await _fills(db_ready) == 0


@pytest.mark.asyncio
async def test_unknown_from_submitting(db_ready):
    import db.live_models as lm
    await _mk("LO5")
    await lm.update_live_order_status("LO5", "SUBMITTING")
    r = await own.mark_live_order_unknown_after_submit_attempt("LO5", "AMBIGUOUS", {}, {})
    assert r["accepted"] and r["status"] == "UNKNOWN"


@pytest.mark.asyncio
async def test_db_failure_midway_never_acknowledges(db_ready, monkeypatch):
    import db.live_models as lm
    await _mk("LOX")
    orig = lm.update_live_order_status
    calls = {"n": 0}

    async def boom(*a, **k):
        calls["n"] += 1
        if calls["n"] == 2:   # fail on the SUBMITTED step
            raise RuntimeError("DB write failed")
        return await orig(*a, **k)

    monkeypatch.setattr(lm, "update_live_order_status", boom)
    with pytest.raises(RuntimeError):
        await own.record_simulated_broker_submit("LOX", "ZDB", "EX", {}, {})
    monkeypatch.setattr(lm, "update_live_order_status", orig)
    rows = await lm.get_live_orders_for_trade("T1")
    assert next(o for o in rows if o["id"] == "LOX")["status"] != "ACKNOWLEDGED"


def test_no_broker_call_in_ownership_source():
    src = inspect.getsource(own)
    for bad in ("kite.place_order", "place_order(", "cancel_order(", "modify_order(",
                "square_off", ".orderbook", ".tradebook", ".positions(",
                "KiteConnect", "kiteconnect", "requests.", "httpx."):
        assert bad not in src, f"ownership module references {bad}"


# ── LIVE-8: simulated broker fill ownership ─────────────────────────────────
async def _ack(order_id="A1", qty=65):
    """Insert + drive an order to ACKNOWLEDGED via the LIVE-7 simulated submit."""
    await _mk(order_id, qty=qty)
    await own.record_simulated_broker_submit(order_id, f"BRK-{order_id}", f"EX-{order_id}", {}, {})


@pytest.mark.asyncio
async def test_full_fill_from_acknowledged(db_ready):
    await _ack("A1")
    r = await own.record_simulated_broker_fill("A1", "F1", 65, 101.0, "2026-06-09T09:20")
    assert r["accepted"] and r["status"] == "FILLED"
    assert r["filledQty"] == 65 and r["pendingQty"] == 0
    assert r["avgFillPrice"] == 101.0 and r["lastFillPrice"] == 101.0
    assert r["fillSource"] == "BROKER" and r["sendOrder"] is False
    assert "ORDER_FILLED" in await _events("A1")
    async with db_ready.get_db_connection() as db:
        n = (await (await db.execute("SELECT COUNT(*) FROM broker_fills WHERE live_order_id='A1'")).fetchone())[0]
    assert n == 1


@pytest.mark.asyncio
async def test_partial_then_full_weighted_avg(db_ready):
    await _ack("A2")
    r1 = await own.record_simulated_broker_fill("A2", "F2a", 30, 100.0, "t")
    assert r1["status"] == "PARTIALLY_FILLED" and r1["filledQty"] == 30 and r1["pendingQty"] == 35
    r2 = await own.record_simulated_broker_fill("A2", "F2b", 35, 102.0, "t")
    assert r2["status"] == "FILLED" and r2["filledQty"] == 65 and r2["pendingQty"] == 0
    assert r2["avgFillPrice"] == round((30 * 100 + 35 * 102) / 65, 4)
    assert r2["lastFillPrice"] == 102.0
    ev = [e for e in await _events("A2") if e in ("ORDER_PARTIALLY_FILLED", "ORDER_FILLED")]
    assert ev == ["ORDER_PARTIALLY_FILLED", "ORDER_FILLED"]
    async with db_ready.get_db_connection() as db:
        n = (await (await db.execute("SELECT COUNT(*) FROM broker_fills WHERE live_order_id='A2'")).fetchone())[0]
    assert n == 2


@pytest.mark.asyncio
async def test_duplicate_fill_rejected(db_ready):
    await _ack("A3")
    await own.record_simulated_broker_fill("A3", "DUP", 30, 100.0, "t")
    r = await own.record_simulated_broker_fill("A3", "DUP", 30, 100.0, "t")
    assert not r["accepted"] and r["reason"] == "BROKER_FILL_DUPLICATE"
    async with db_ready.get_db_connection() as db:
        fq = (await (await db.execute("SELECT filled_qty FROM live_orders WHERE id='A3'")).fetchone())[0]
    assert fq == 30  # not double-counted


@pytest.mark.asyncio
async def test_overfill_rejected(db_ready):
    await _ack("A4")
    r = await own.record_simulated_broker_fill("A4", "OF", 100, 100.0, "t")
    assert not r["accepted"] and r["reason"] == "FILL_QTY_EXCEEDS_PENDING"
    async with db_ready.get_db_connection() as db:
        row = await (await db.execute("SELECT status, filled_qty FROM live_orders WHERE id='A4'")).fetchone()
    assert row[0] == "ACKNOWLEDGED" and row[1] == 0


@pytest.mark.asyncio
async def test_invalid_qty_and_price(db_ready):
    await _ack("A5")
    assert (await own.record_simulated_broker_fill("A5", "x", 0, 100.0, "t"))["reason"] == "INVALID_FILL_QTY"
    assert (await own.record_simulated_broker_fill("A5", "x", 10, 0.0, "t"))["reason"] == "INVALID_FILL_PRICE"


@pytest.mark.asyncio
async def test_wrong_state_and_missing_id(db_ready):
    # CREATED (not acknowledged) cannot receive a fill
    await _mk("A6")
    assert (await own.record_simulated_broker_fill("A6", "x", 10, 100.0, "t"))["reason"] == "LIVE_ORDER_NOT_ACKNOWLEDGED"
    # FILLED cannot receive more
    await _ack("A1b"); await own.record_simulated_broker_fill("A1b", "f", 65, 100.0, "t")
    assert (await own.record_simulated_broker_fill("A1b", "f2", 1, 100.0, "t"))["reason"] == "LIVE_ORDER_NOT_ACKNOWLEDGED"
    # missing broker_order_id
    await _ack("A7")
    async with db_ready.get_db_connection() as db:
        await db.execute("UPDATE live_orders SET broker_order_id=NULL WHERE id='A7'"); await db.commit()
    assert (await own.record_simulated_broker_fill("A7", "x", 10, 100.0, "t"))["reason"] == "BROKER_ORDER_ID_MISSING"
    # unknown order
    assert (await own.record_simulated_broker_fill("NOPE", "x", 10, 100.0, "t"))["reason"] == "LIVE_ORDER_NOT_FOUND"


def test_no_ltp_in_fill_source():
    """Fills must derive from broker fill price only — never LTP/close.

    Phase 1D (P0-5): AST-based — scans executable identifiers (names,
    attributes, args, function names) only, so it is immune to comments and
    docstrings (the module legitimately documents "NEVER LTP" in prose).
    """
    import ast

    tree = ast.parse(inspect.getsource(own))
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and "ltp" in node.id.lower():
            offenders.append(f"Name:{node.id}")
        elif isinstance(node, ast.Attribute) and (
            "ltp" in node.attr.lower() or node.attr == "close"
        ):
            offenders.append(f"Attribute:{node.attr}")
        elif isinstance(node, ast.arg) and "ltp" in node.arg.lower():
            offenders.append(f"arg:{node.arg}")
        elif isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef)
        ) and "ltp" in node.name.lower():
            offenders.append(f"def:{node.name}")
    assert offenders == [], f"LTP/close usage in fill source: {offenders}"
