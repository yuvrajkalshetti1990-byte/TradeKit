"""
LIVE-5B tests — Zerodha dry-run order builder (NO-SEND).

Proves a STRATEGY order intent resolves + validates + builds the Zerodha payload
and is stored as a dry-run live_orders row (CREATED, broker_order_id null) with
audit events, while sendOrder is always false and LIVE stays blocked. Also covers
LIMIT price/tick, stale-lot block, missing instrument (no row), and unsupported
source/underlying. Throwaway DB + fixture master; no network/broker call.
"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest
import pytest_asyncio

from app.adapters import zerodha_dry_run as dr
from app.adapters import zerodha_resolver as zr

FIXTURE = Path(__file__).parent / "fixtures" / "zerodha_instruments_sample.csv"


def _base(**kw):
    b = dict(source="STRATEGY", underlying="NIFTY", index="NIFTY", expiry="2026-06-09",
             strike=23300, optionType="CE", side="SELL", lots=1, orderType="MARKET",
             productType="MIS", validity="DAY")
    b.update(kw)
    return b


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "d.db")
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", FIXTURE)
    import app.services.broker_registry as reg
    monkeypatch.setattr(reg, "_REGISTRY_FILE", tmp_path / "r.json")
    await dbase.init_db()
    return dbase


@pytest.mark.asyncio
async def test_ce_sell_market(db_ready):
    import db.live_models as lm
    r = await dr.build_dry_run_order(_base())
    assert r["status"] == "success"
    d = r["data"]
    assert d["sendOrder"] is False and d["brokerOrderId"] is None
    assert d["zerodha"]["tradingsymbol"] == "NIFTY2660923300CE" and d["zerodha"]["lotSize"] == 65
    assert d["orderPayload"] == {
        "exchange": "NFO", "tradingsymbol": "NIFTY2660923300CE",
        "transaction_type": "SELL", "quantity": 65, "order_type": "MARKET",
        "product": "MIS", "validity": "DAY",
    }
    async with db_ready.get_db_connection() as db:
        row = dict(await (await db.execute(
            "SELECT * FROM live_orders WHERE id=?", (d["liveOrderId"],))).fetchone())
    assert row["status"] == "CREATED" and row["broker_order_id"] is None
    assert row["requested_qty"] == 65 and row["pending_qty"] == 65
    evs = await lm.get_live_order_events()
    types = {e["event_type"] for e in evs if e["live_order_id"] == d["liveOrderId"]}
    assert {"DRY_RUN_REQUESTED", "DRY_RUN_PAYLOAD_BUILT"} <= types


@pytest.mark.asyncio
async def test_pe_buy_limit_tick_aligned(db_ready):
    r = await dr.build_dry_run_order(_base(optionType="PE", side="BUY", orderType="LIMIT", price=121.50))
    assert r["status"] == "success"
    assert r["data"]["orderPayload"]["order_type"] == "LIMIT"
    assert r["data"]["orderPayload"]["price"] == 121.50


@pytest.mark.asyncio
async def test_limit_missing_price(db_ready):
    r = await dr.build_dry_run_order(_base(orderType="LIMIT"))
    assert r["status"] == "error" and r["errorCode"] == "LIMIT_PRICE_REQUIRED"
    assert r["sendOrder"] is False


@pytest.mark.asyncio
async def test_tick_mismatch(db_ready):
    r = await dr.build_dry_run_order(_base(orderType="LIMIT", price=121.53))
    assert r["errorCode"] == "PRICE_TICK_MISMATCH"


@pytest.mark.asyncio
async def test_stale_lot_blocked(db_ready, tmp_path, monkeypatch):
    stale = tmp_path / "stale.csv"
    stale.write_text(
        "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange\n"
        "10001,100,NIFTY2660923300CE,NIFTY,0,2026-06-09,23300,0.05,75,CE,NFO-OPT,NFO\n"
    )
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", stale)
    r = await dr.build_dry_run_order(_base())
    assert r["errorCode"] == "ZERODHA_LOT_SIZE_UNEXPECTED"


@pytest.mark.asyncio
async def test_missing_instrument_no_row(db_ready):
    async with db_ready.get_db_connection() as db:
        before = (await (await db.execute("SELECT COUNT(*) FROM live_orders")).fetchone())[0]
    r = await dr.build_dry_run_order(_base(strike=99999))
    assert r["errorCode"] == "ZERODHA_INSTRUMENT_NOT_FOUND"
    async with db_ready.get_db_connection() as db:
        after = (await (await db.execute("SELECT COUNT(*) FROM live_orders")).fetchone())[0]
    assert before == after  # no live_order row on resolution failure


@pytest.mark.asyncio
async def test_unsupported_source(db_ready):
    for src in ("QTP", "MANUAL", "BOGUS"):
        r = await dr.build_dry_run_order(_base(source=src))
        assert r["errorCode"] == "LIVE_DRY_RUN_SOURCE_NOT_SUPPORTED"


@pytest.mark.asyncio
async def test_unsupported_underlying(db_ready):
    r = await dr.build_dry_run_order(_base(underlying="BANKNIFTY", index="BANKNIFTY"))
    assert r["errorCode"] == "UNSUPPORTED_UNDERLYING"


def test_no_send_or_strategy_runner_in_source():
    src = inspect.getsource(dr)
    for bad in ("kite.place_order", "place_order(", "cancel_order(", "modify_order(",
                "square_off(", ".orderbook", ".tradebook", ".positions(", "strategy_runner"):
        assert bad not in src, f"dry-run builder references {bad}"


# ── LIVE-5C strategy-intent harness ─────────────────────────────────────────
def _intent(**kw):
    b = dict(index="NIFTY", label="S3", strike=23300, expiry="2026-06-09",
             optionType="CE", strategyAction="ENTRY", strategySide="SHORT",
             transactionType="SELL", lots=1, orderType="MARKET", productType="MIS",
             validity="DAY", strategyTradeId=None)
    b.update(kw)
    return b


@pytest.mark.parametrize("action,side,ot,txn", [
    ("ENTRY", "SHORT", "CE", "SELL"),
    ("EXIT", "SHORT", "CE", "BUY"),
    ("ENTRY", "LONG", "PE", "BUY"),
    ("EXIT", "LONG", "PE", "SELL"),
])
@pytest.mark.asyncio
async def test_strategy_intent_mappings(db_ready, action, side, ot, txn):
    r = await dr.build_strategy_intent_dry_run(
        _intent(strategyAction=action, strategySide=side, optionType=ot, transactionType=txn)
    )
    assert r["status"] == "success"
    assert r["data"]["orderPayload"]["transaction_type"] == txn
    assert r["data"]["sendOrder"] is False and r["data"]["brokerOrderId"] is None
    assert r["data"]["strategyAction"] == action and r["data"]["strategySide"] == side


@pytest.mark.asyncio
async def test_strategy_intent_transaction_mismatch(db_ready):
    async with db_ready.get_db_connection() as db:
        before = (await (await db.execute("SELECT COUNT(*) FROM live_orders")).fetchone())[0]
    r = await dr.build_strategy_intent_dry_run(_intent(transactionType="BUY"))  # SHORT ENTRY expects SELL
    assert r["errorCode"] == "STRATEGY_INTENT_TRANSACTION_MISMATCH" and r["sendOrder"] is False
    async with db_ready.get_db_connection() as db:
        after = (await (await db.execute("SELECT COUNT(*) FROM live_orders")).fetchone())[0]
    assert before == after  # no row on mismatch


@pytest.mark.asyncio
async def test_strategy_intent_unsupported_index(db_ready):
    r = await dr.build_strategy_intent_dry_run(_intent(index="BANKNIFTY"))
    assert r["errorCode"] == "UNSUPPORTED_UNDERLYING"


@pytest.mark.asyncio
async def test_strategy_intent_limit_and_missing_instrument(db_ready):
    ok = await dr.build_strategy_intent_dry_run(_intent(orderType="LIMIT", price=121.50))
    assert ok["status"] == "success" and ok["data"]["orderPayload"]["price"] == 121.50
    assert (await dr.build_strategy_intent_dry_run(_intent(orderType="LIMIT")))["errorCode"] == "LIMIT_PRICE_REQUIRED"
    assert (await dr.build_strategy_intent_dry_run(_intent(orderType="LIMIT", price=121.53)))["errorCode"] == "PRICE_TICK_MISMATCH"
    assert (await dr.build_strategy_intent_dry_run(_intent(strike=99999)))["errorCode"] == "ZERODHA_INSTRUMENT_NOT_FOUND"


@pytest.mark.asyncio
async def test_strategy_intent_stores_trade_id_and_events(db_ready):
    import db.live_models as lm
    r = await dr.build_strategy_intent_dry_run(_intent(strategyTradeId="ST-1"))
    rows = await lm.get_live_orders_for_trade("ST-1")
    assert len(rows) == 1 and rows[0]["status"] == "CREATED" and rows[0]["broker_order_id"] is None
    evs = await lm.get_live_order_events(trade_id="ST-1")
    types = {e["event_type"] for e in evs}
    assert {"STRATEGY_INTENT_DRY_RUN_REQUESTED", "DRY_RUN_PAYLOAD_BUILT"} <= types


@pytest.mark.asyncio
async def test_strategy_intent_invalid_action_side(db_ready):
    assert (await dr.build_strategy_intent_dry_run(_intent(strategyAction="FOO")))["errorCode"] == "INVALID_STRATEGY_ACTION"
    assert (await dr.build_strategy_intent_dry_run(_intent(strategySide="FOO")))["errorCode"] == "INVALID_STRATEGY_SIDE"
