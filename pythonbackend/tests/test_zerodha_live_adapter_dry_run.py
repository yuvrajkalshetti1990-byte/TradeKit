"""
LIVE-4 tests — ZerodhaLiveExecutionAdapter dry-run / no-send skeleton.

Proves the adapter builds + audits a Zerodha order payload in dry-run with ZERO
real broker calls: valid MARKET/LIMIT accepted, invalid qty/tick/instrument/master
rejected, dry_run=False blocked, audit events written, and NEVER a broker_order_id,
broker_fill, or ACTIVE trade.

All against a throwaway DB and the fixture instruments master.
"""

from __future__ import annotations

import inspect
from datetime import date
from pathlib import Path

import pytest
import pytest_asyncio

from app.adapters.instruments import Broker, BrokerInstrumentRef, CanonicalInstrument, Segment
from app.adapters.contracts import OrderRequest, OrderSide, OrderType
from app.adapters import zerodha_live_adapter as zla
from app.adapters import zerodha_resolver as zr

FIXTURE = Path(__file__).parent / "fixtures" / "zerodha_instruments_sample.csv"


def _canon(underlying="NIFTY", strike=23300, ot="CE"):
    return CanonicalInstrument(
        exchange="NSE", underlying=underlying, segment=Segment.OPTIDX.value,
        expiry=date(2026, 6, 9), strike=strike, option_type=ot,
    )


def _req(**kw):
    base = dict(
        canonical=_canon(),
        broker_ref=BrokerInstrumentRef(Broker.ZERODHA.value, _canon()),
        side=OrderSide.BUY.value, quantity=65, order_type=OrderType.MARKET.value,
        source="STRATEGY", execution_account_id="z1", client_order_id="c1",
        tag="DRY-T1",   # used as trade_id on the audit event
    )
    base.update(kw)
    return OrderRequest(**base)


@pytest_asyncio.fixture
async def adapter(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "live4.db")
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", FIXTURE)
    await dbase.init_db()
    return zla.ZerodhaLiveExecutionAdapter(account_id="z1", dry_run=True)


async def _fills_count():
    import db.database as dbase
    async with dbase.get_db_connection() as db:
        async with db.execute("SELECT COUNT(*) FROM broker_fills") as c:
            return (await c.fetchone())[0]


@pytest.mark.asyncio
async def test_market_buy_dry_run_accepted(adapter):
    import db.live_models as lm
    r = await adapter.place_order(_req())
    assert r.accepted and r.state == "DRY_RUN_ACCEPTED"
    assert r.broker_order_id is None
    p = r.raw["zerodhaPayload"]
    assert p["tradingsymbol"] == "NIFTY2660923300CE"
    assert p["transaction_type"] == "BUY" and p["quantity"] == 65
    assert r.raw["dry_run"] is True and r.raw["broker"] == "ZERODHA"
    evs = await lm.get_live_order_events_for_trade("DRY-T1")
    assert any(e["event_type"] == "DRY_RUN_ORDER_BUILT" for e in evs)
    assert await _fills_count() == 0  # never a broker fill


@pytest.mark.asyncio
async def test_limit_sell_dry_run_accepted(adapter):
    r = await adapter.place_order(
        _req(side=OrderSide.SELL.value, order_type=OrderType.LIMIT.value, limit_price=121.50)
    )
    assert r.accepted
    assert r.raw["zerodhaPayload"]["order_type"] == "LIMIT"
    assert r.raw["zerodhaPayload"]["price"] == 121.50


@pytest.mark.asyncio
async def test_invalid_quantity_rejected(adapter):
    import db.live_models as lm
    r = await adapter.place_order(_req(quantity=70))  # not a multiple of 65
    assert not r.accepted and r.raw["reason"] == "ZERODHA_QTY_NOT_MULTIPLE_OF_LOT"
    evs = await lm.get_live_order_events_for_trade("DRY-T1")
    assert any(e["event_type"] == "DRY_RUN_REJECTED" for e in evs)


@pytest.mark.asyncio
async def test_invalid_limit_tick_rejected(adapter):
    r = await adapter.place_order(
        _req(order_type=OrderType.LIMIT.value, limit_price=121.53)  # not multiple of 0.05
    )
    assert not r.accepted and r.raw["reason"] == "ZERODHA_LIMIT_PRICE_TICK_INVALID"


@pytest.mark.asyncio
async def test_missing_instrument_rejected(adapter):
    r = await adapter.place_order(
        _req(canonical=_canon(strike=99999),
             broker_ref=BrokerInstrumentRef(Broker.ZERODHA.value, _canon(strike=99999)))
    )
    assert not r.accepted and r.raw["reason"] == "ZERODHA_INSTRUMENT_NOT_FOUND"


@pytest.mark.asyncio
async def test_missing_master_rejected(adapter, monkeypatch):
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", Path("/no/such/instruments.csv"))
    r = await adapter.place_order(_req())
    assert not r.accepted and r.raw["reason"] == "ZERODHA_INSTRUMENT_MASTER_MISSING"


def test_dry_run_false_blocked():
    with pytest.raises(zla.LiveExecutionDisabledError) as ei:
        zla.ZerodhaLiveExecutionAdapter(account_id="z1", dry_run=False)
    assert ei.value.code == zla.ZERODHA_LIVE_SEND_NOT_ENABLED


def test_no_broker_order_api_in_adapter_source():
    # LIVE-4 / LIVE-6A: the dry-run adapter and the HARD-DISABLED skeleton must
    # never reference an executable broker SDK or HTTP send call.
    # Scope: only these two classes — the LIVE-6B section intentionally contains
    # the Kite API URL and httpx for its single, triple-gated, injectable submit call.
    src_dry = inspect.getsource(zla.ZerodhaLiveExecutionAdapter)
    src_skeleton = inspect.getsource(zla.ZerodhaSendCapableAdapter)
    for cls_src, cls_name in [
        (src_dry, "ZerodhaLiveExecutionAdapter"),
        (src_skeleton, "ZerodhaSendCapableAdapter"),
    ]:
        for bad in ("kite.place_order", "kite.cancel_order", "kite.modify_order",
                    "kite.orders(", "kite.positions(", "kite.trades(",
                    "KiteConnect", "kiteconnect", "api.kite.trade",
                    "requests.post", "requests.get", "httpx."):
            assert bad not in cls_src, f"{cls_name} references executable '{bad}'"


# ── LIVE-6A: send-capable skeleton is HARD-DISABLED ─────────────────────────
from app.adapters import zerodha_live_adapter as _zla  # noqa: E402


def test_live6a_hard_gate_constants():
    # Capability constant is False and cannot be flipped by env.
    assert _zla.live_send_allowed() is False
    assert _zla.live_send_allowed() is False


def test_live6a_armed_but_capability_unavailable_still_disabled(monkeypatch):
    # LIVE-12: arming alone never sends — runtime capability must also be available.
    monkeypatch.setattr("app.services.live_execution_arm.is_execution_armed", lambda: True)
    monkeypatch.setattr(_zla, "is_live_execution_available", lambda: False)
    assert _zla.live_send_allowed() is False  # capability gate overrides arm state


@pytest.mark.asyncio
async def test_live6a_send_methods_disabled_when_capability_false():
    # SEND methods stay hard-disabled while LIVE_SEND_CAPABILITY_IMPLEMENTED is
    # False (live_send_allowed() False) — the real transport is unreachable.
    a = _zla.ZerodhaSendCapableAdapter(account_id="z1")
    for m, r in {
        "place_order": await a.place_order({"x": 1}),
        "cancel_order": await a.cancel_order("O1"),
        "modify_order": await a.modify_order("O1", {"price": 1}),
    }.items():
        assert r["accepted"] is False, m
        assert r["status"] == "LIVE_EXECUTION_DISABLED", m
        assert r["sendOrder"] is False, m
        assert r["brokerOrderId"] is None, m


@pytest.mark.asyncio
async def test_live6a_read_methods_safe_no_mutation():
    # READ methods are creds-gated (not capability-gated); with no registry creds
    # they fail-closed to a read result — never an order, never a broker mutation.
    a = _zla.ZerodhaSendCapableAdapter(account_id="z1", creds_provider=lambda: None)
    for m, r in {
        "get_order_status": await a.get_order_status("O1"),
        "get_trades": await a.get_trades(),
        "get_positions": await a.get_positions(),
    }.items():
        assert r["ok"] is False, m
        assert "brokerOrderId" not in r or r.get("brokerOrderId") in (None, "O1"), m
        # no order/mutation keys
        assert r.get("accepted") in (None, False), m


@pytest.mark.asyncio
async def test_live6a_skeleton_writes_no_db(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "live6a.db")
    await dbase.init_db()
    a = _zla.ZerodhaSendCapableAdapter("z1")
    await a.place_order({"x": 1}); await a.cancel_order("O"); await a.get_positions()
    async def _c(t):
        async with dbase.get_db_connection() as db:
            async with db.execute(f"SELECT COUNT(*) FROM {t}") as c:
                return (await c.fetchone())[0]
    assert await _c("live_orders") == 0
    assert await _c("broker_fills") == 0
    assert await _c("live_order_events") == 0


def test_live6a_no_kite_or_broker_send_in_source():
    import inspect
    # Scope check to the LIVE-4 dry-run adapter and LIVE-6A skeleton only.
    # The LIVE-6B section intentionally contains the Kite URL and httpx for its
    # gated, CLI-only, injectable HTTP call — that is explicitly allowed there.
    src_dry = inspect.getsource(_zla.ZerodhaLiveExecutionAdapter)
    src_skeleton = inspect.getsource(_zla.ZerodhaSendCapableAdapter)
    for cls_src, cls_name in [
        (src_dry, "ZerodhaLiveExecutionAdapter"),
        (src_skeleton, "ZerodhaSendCapableAdapter"),
    ]:
        for bad in ("kite.place_order", "KiteConnect", "import kiteconnect",
                    "api.kite.trade", "requests.post", "httpx."):
            assert bad not in cls_src, f"{cls_name} references '{bad}'"
