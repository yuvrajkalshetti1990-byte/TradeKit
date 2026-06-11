"""
LIVE-10 tests — simulated kill-switch / square-off ownership (NO-SEND).

Square-off intents are generated from SIMULATED broker positions, persisted as
no-send CREATED live_orders, and reach FILLED only via the LIVE-7 simulated submit
+ LIVE-8 simulated fill helpers. Ambiguous square-off → UNKNOWN/RECONCILIATION_REQUIRED.
Throwaway DB; no broker call.
"""

from __future__ import annotations

import inspect
import json

import pytest
import pytest_asyncio

from app.adapters import live_squareoff as sq
from app.adapters.live_reconciliation import SimulatedBrokerPosition as SP
from app.adapters import live_order_ownership as own

SYM = "NIFTY2660923300CE"


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "sq.db")
    await dbase.init_db()
    return dbase


# ── Pure planning ────────────────────────────────────────────────────────────
def test_plan_short_position_buys():
    p = sq.build_simulated_squareoff_plan([SP(SYM, -65, 100.0, "MIS")], "KILL")
    assert p.overallStatus == "READY" and len(p.orders) == 1
    o = p.orders[0]
    assert o["transaction_type"] == "BUY" and o["quantity"] == 65
    assert o["order_type"] == "MARKET" and o["sendOrder"] is False


def test_plan_long_position_sells():
    p = sq.build_simulated_squareoff_plan([SP(SYM, 65, 100.0, "MIS")], "KILL")
    assert p.orders[0]["transaction_type"] == "SELL" and p.orders[0]["quantity"] == 65


def test_plan_zero_position_ignored():
    p = sq.build_simulated_squareoff_plan([SP(SYM, 0, 0.0, "MIS")], "KILL")
    assert p.overallStatus == "NO_POSITIONS" and p.orders == []


def test_plan_multiple_positions():
    p = sq.build_simulated_squareoff_plan(
        [SP("CE", -65, 100.0, "MIS"), SP("PE", -65, 90.0, "MIS")], "KILL")
    assert len(p.orders) == 2 and all(o["transaction_type"] == "BUY" for o in p.orders)


def test_plan_malformed_blocked():
    p = sq.build_simulated_squareoff_plan([SP(None, -65, 100.0, "MIS")], "KILL")
    assert p.overallStatus == "BLOCKED" and p.orders == []


# ── Persisted intents ────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_persisted_dry_run_intents(db_ready):
    import db.live_models as lm
    plan = sq.build_simulated_squareoff_plan([SP(SYM, -65, 100.0, "MIS")], "PANIC")
    res = await sq.create_simulated_squareoff_intents(plan, execution_account_id="z1")
    assert res["accepted"] and res["count"] == 1 and res["sendOrder"] is False
    lid = res["liveOrderIds"][0]
    async with db_ready.get_db_connection() as db:
        row = dict(await (await db.execute("SELECT * FROM live_orders WHERE id=?", (lid,))).fetchone())
    assert row["status"] == "CREATED" and row["broker_order_id"] is None
    assert row["filled_qty"] == 0 and row["pending_qty"] == 65 and row["transaction_type"] == "BUY"
    rr = json.loads(row["raw_request_json"])
    assert rr["squareOff"] is True and rr["sendOrder"] is False and rr["source"] == "KILL_SWITCH"
    evs = [e["event_type"] for e in await lm.get_live_order_events() if e["live_order_id"] == lid]
    assert "SQUARE_OFF_DRY_RUN_CREATED" in evs


@pytest.mark.asyncio
async def test_squareoff_confirmed_only_by_fill(db_ready):
    plan = sq.build_simulated_squareoff_plan([SP(SYM, -65, 100.0, "MIS")], "PANIC")
    res = await sq.create_simulated_squareoff_intents(plan)
    lid = res["liveOrderIds"][0]
    s = await own.record_simulated_broker_submit(lid, "SQ-BRK", "EX", {}, {})
    assert s["status"] == "ACKNOWLEDGED"
    f = await own.record_simulated_broker_fill(lid, "SQ-F1", 65, 99.5, "t")
    assert f["status"] == "FILLED" and f["filledQty"] == 65
    assert f["avgFillPrice"] == 99.5 and f["fillSource"] == "BROKER"
    async with db_ready.get_db_connection() as db:
        n = (await (await db.execute("SELECT COUNT(*) FROM broker_fills WHERE live_order_id=?", (lid,))).fetchone())[0]
    assert n == 1


@pytest.mark.asyncio
async def test_ambiguous_squareoff_unknown(db_ready):
    plan = sq.build_simulated_squareoff_plan([SP(SYM, -65, 100.0, "MIS")], "PANIC")
    res = await sq.create_simulated_squareoff_intents(plan)
    lid = res["liveOrderIds"][0]
    u = await own.mark_live_order_unknown_after_submit_attempt(lid, "SQUAREOFF_TIMEOUT", {}, None)
    assert u["status"] == "UNKNOWN" and u["reconciliationStatus"] == "RECONCILIATION_REQUIRED"
    async with db_ready.get_db_connection() as db:
        n = (await (await db.execute("SELECT COUNT(*) FROM broker_fills")).fetchone())[0]
    assert n == 0


def test_no_broker_call_in_squareoff_source():
    src = inspect.getsource(sq)
    for bad in ("kite.place_order", "place_order(", "cancel_order(", "modify_order(",
                "square_off(", ".orderbook", ".tradebook", ".positions(",
                "api.kite.trade", "requests.get", "requests.post", "httpx.",
                "KiteConnect", "kiteconnect"):
        assert bad not in src, f"squareoff module references {bad}"
