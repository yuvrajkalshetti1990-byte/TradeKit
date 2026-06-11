"""
LIVE-5E tests — StrategyRunner shadow harness (NO-SEND, disabled by default).

Proves: disabled→no rows; enabled SHORT/LONG ENTRY/EXIT produce per-leg (CE+PE)
dry-run live_orders (CREATED, broker_order_id null, correct transaction_type);
shadow failure is isolated (FAILED result, no raise, no row); never writes
broker_fills or SUBMITTED/FILLED events. Throwaway DB + fixture master.
"""

from __future__ import annotations

import json
import types
from pathlib import Path

import pytest
import pytest_asyncio

from app.strategy import live_shadow as sh
from app.adapters import zerodha_resolver as zr

FIXTURE = Path(__file__).parent / "fixtures" / "zerodha_instruments_sample.csv"


def _runner():
    cfg = types.SimpleNamespace(
        index=types.SimpleNamespace(value="NIFTY"),
        expiry_yy=26, expiry_mm=6, expiry_dd=9,
        short=types.SimpleNamespace(lots=1), long=types.SimpleNamespace(lots=1),
    )
    return types.SimpleNamespace(config=cfg)


def _strike(trade_id, is_long):
    return types.SimpleNamespace(strike_price=23300, current_trade_id=trade_id, is_long=is_long)


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "shadow.db")
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", FIXTURE)
    import app.services.broker_registry as reg
    monkeypatch.setattr(reg, "_REGISTRY_FILE", tmp_path / "r.json")
    await dbase.init_db()
    return dbase


async def _count(dbase, table):
    async with dbase.get_db_connection() as db:
        async with db.execute(f"SELECT COUNT(*) FROM {table}") as c:
            return (await c.fetchone())[0]


async def _rows(dbase):
    async with dbase.get_db_connection() as db:
        async with db.execute("SELECT * FROM live_orders ORDER BY created_at") as c:
            return [dict(r) for r in await c.fetchall()]


@pytest.mark.asyncio
async def test_disabled_by_default(db_ready, monkeypatch):
    monkeypatch.delenv("ENABLE_ZERODHA_SHADOW_DRY_RUN", raising=False)
    res = await sh.shadow_strategy_entry(_runner(), "S3", _strike("T1", False), False, None)
    assert res[0]["status"] == "SKIPPED" and res[0]["reason"] == "SKIPPED_DISABLED"
    assert await _count(db_ready, "live_orders") == 0


@pytest.mark.asyncio
async def test_short_entry_straddle_sell(db_ready, monkeypatch):
    monkeypatch.setenv("ENABLE_ZERODHA_SHADOW_DRY_RUN", "true")
    res = await sh.shadow_strategy_entry(_runner(), "S3", _strike("T1", False), False, None)
    assert len(res) == 2 and all(x["status"] == "SUCCESS" for x in res)
    rows = await _rows(db_ready)
    assert len(rows) == 2
    sides = {("CE" if "CE" in r["broker_symbol"] else "PE"): r["transaction_type"] for r in rows}
    assert sides == {"CE": "SELL", "PE": "SELL"}
    for r in rows:
        assert r["status"] == "CREATED" and r["broker_order_id"] is None
        assert json.loads(r["raw_request_json"])["_strategyMeta"]["sourcePath"] == "STRATEGY_RUNNER_SHADOW"


@pytest.mark.asyncio
async def test_short_exit_straddle_buy(db_ready, monkeypatch):
    monkeypatch.setenv("ENABLE_ZERODHA_SHADOW_DRY_RUN", "true")
    res = await sh.shadow_strategy_exit(_runner(), "S3", _strike("T1", False), False, "T1", None)
    sides = {("CE" if "CE" in r["broker_symbol"] else "PE"): r["transaction_type"] for r in await _rows(db_ready)}
    assert all(x["status"] == "SUCCESS" for x in res) and sides == {"CE": "BUY", "PE": "BUY"}


@pytest.mark.asyncio
async def test_long_entry_buy_and_exit_sell(db_ready, monkeypatch):
    monkeypatch.setenv("ENABLE_ZERODHA_SHADOW_DRY_RUN", "true")
    await sh.shadow_strategy_entry(_runner(), "S1", _strike("T2", True), True, None)
    entry_sides = {r["transaction_type"] for r in await _rows(db_ready)}
    assert entry_sides == {"BUY"}
    await sh.shadow_strategy_exit(_runner(), "S1", _strike("T2", True), True, "T2", None)
    exit_rows = (await _rows(db_ready))[2:]
    assert {r["transaction_type"] for r in exit_rows} == {"SELL"}


@pytest.mark.asyncio
async def test_shadow_failure_isolated(db_ready, monkeypatch):
    monkeypatch.setenv("ENABLE_ZERODHA_SHADOW_DRY_RUN", "true")
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", Path("/no/such.csv"))
    res = await sh.shadow_strategy_entry(_runner(), "S3", _strike("T3", False), False, None)
    assert all(x["status"] == "FAILED" for x in res)         # never raises
    assert await _count(db_ready, "live_orders") == 0         # no row on failure


@pytest.mark.asyncio
async def test_no_send_invariants(db_ready, monkeypatch):
    monkeypatch.setenv("ENABLE_ZERODHA_SHADOW_DRY_RUN", "true")
    await sh.shadow_strategy_entry(_runner(), "S3", _strike("T1", False), False, None)
    assert await _count(db_ready, "broker_fills") == 0
    async with db_ready.get_db_connection() as db:
        async with db.execute("SELECT DISTINCT event_type FROM live_order_events") as c:
            types_ = {r[0] for r in await c.fetchall()}
    assert types_ <= {"STRATEGY_INTENT_DRY_RUN_REQUESTED", "DRY_RUN_PAYLOAD_BUILT"}
    assert not (types_ & {"ORDER_SUBMITTED", "ORDER_FILLED", "ORDER_ACKNOWLEDGED"})


@pytest.mark.asyncio
async def test_incomplete_and_unsupported_skipped(db_ready, monkeypatch):
    monkeypatch.setenv("ENABLE_ZERODHA_SHADOW_DRY_RUN", "true")
    r1 = await sh.maybe_shadow_zerodha_strategy_order(
        {"strategyAction": "ENTRY", "strategySide": "SHORT", "index": "NIFTY"})
    assert r1[0]["reason"] == "SKIPPED_INCOMPLETE_INTENT"
    r2 = await sh.maybe_shadow_zerodha_strategy_order(
        {"strategyAction": "ENTRY", "strategySide": "SHORT", "index": "BANKNIFTY",
         "expiry": "2026-06-09", "strike": 50000, "lots": 1})
    assert r2[0]["reason"] == "SKIPPED_UNSUPPORTED_INDEX"
    assert await _count(db_ready, "live_orders") == 0


def test_no_order_api_or_strategy_logic_in_shadow_source():
    import inspect
    src = inspect.getsource(sh)
    for bad in ("kite.place_order", "place_order(", "cancel_order(", "modify_order(",
                "square_off(", ".orderbook", ".tradebook", ".positions(",
                "incremental_engine", "can_enter"):
        assert bad not in src, f"shadow references {bad}"
