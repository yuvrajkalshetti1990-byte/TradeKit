"""ZerodhaSendCapableAdapter real send/read behavior — MOCKED transport only.
No real broker call. Gate (live_send_allowed) blocks send unless capability+env
are patched on. ACKNOWLEDGED is never FILLED; no LTP-as-fill.
"""
from __future__ import annotations

import pytest

from app.adapters import zerodha_live_adapter as zla


def _open_gates(monkeypatch):
    """Patch the capability backstop + env so live_send_allowed() is True (TEST
    ONLY). The real constant stays False on disk."""
    monkeypatch.setattr(zla, "is_live_execution_available", lambda: True)
    monkeypatch.setattr("app.services.live_execution_arm.is_execution_armed", lambda: True)


_ORDER = {"broker_symbol": "NIFTY2660923300CE", "side": "BUY", "qty": 65,
          "product": "MIS", "order_type": "LIMIT", "limit_price": 70.0,
          "correlation_id": "SR-S3-abc", "exchange": "NFO", "validity": "DAY"}

# 2026-07-21 P0: the real _build_live_legs() MARKET-entry leg shape — limit_price
# is None, market_protection is -1 (Zerodha's automatic protection band; see
# execution_service._MARKET_PROTECTION_AUTO).
_MARKET_ORDER = {"broker_symbol": "NIFTY2660923300CE", "side": "SELL", "qty": 65,
                 "product": "MIS", "order_type": "MARKET", "limit_price": None,
                 "market_protection": -1,
                 "correlation_id": "SR-S3-abc", "exchange": "NFO", "validity": "DAY"}


def _adapter(monkeypatch, *, poster=None, deleter=None, getter=None):
    return zla.ZerodhaSendCapableAdapter(
        account_id="z1", http_post=poster, http_delete=deleter, http_get=getter,
        creds_provider=lambda: ("k", "t"))


# ── place_order ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_place_gate_blocks_before_http_when_capability_false():
    calls = []
    a = zla.ZerodhaSendCapableAdapter(account_id="z1",
                                      http_post=lambda u, h, d: calls.append(1) or (200, {}),
                                      creds_provider=lambda: ("k", "t"))
    r = await a.place_order(_ORDER)  # capability False by default
    assert r["status"] == "LIVE_EXECUTION_DISABLED" and calls == []


@pytest.mark.asyncio
async def test_place_payload_exact_and_ack_only(monkeypatch):
    _open_gates(monkeypatch)
    captured = {}

    def _post(url, headers, form):
        captured["url"], captured["form"] = url, form
        return 200, {"status": "success", "data": {"order_id": "Z123"}}

    a = _adapter(monkeypatch, poster=_post)
    r = await a.place_order(_ORDER)
    f = captured["form"]
    assert f["tradingsymbol"] == "NIFTY2660923300CE" and f["transaction_type"] == "BUY"
    assert f["order_type"] == "LIMIT" and f["quantity"] == "65" and f["price"] == "70.0"
    assert f["product"] == "MIS" and f["validity"] == "DAY" and f["tag"]
    # ACK only — never FILLED
    assert r["accepted"] is True and r["status"] == "ACKNOWLEDGED"
    assert r["brokerOrderId"] == "Z123" and r["filled"] is False
    # no credential keys leaked into the returned result
    assert not any(k in r for k in ("access_token", "api_key", "Authorization"))


@pytest.mark.asyncio
async def test_place_market_payload_has_protection_not_price(monkeypatch):
    """2026-07-21 P0: Kite rejected every LIVE MARKET entry today with 'Market
    orders without market protection are not allowed via API.' — proves the
    fixed adapter sends market_protection and omits price for a MARKET order."""
    _open_gates(monkeypatch)
    captured = {}

    def _post(url, headers, form):
        captured["form"] = form
        return 200, {"status": "success", "data": {"order_id": "Z124"}}

    a = _adapter(monkeypatch, poster=_post)
    r = await a.place_order(_MARKET_ORDER)
    f = captured["form"]
    assert f["order_type"] == "MARKET"
    assert f["market_protection"] == "-1"
    assert "price" not in f                       # MARKET must never send price
    assert r["accepted"] is True and r["status"] == "ACKNOWLEDGED"


@pytest.mark.asyncio
async def test_place_market_protection_defaults_when_leg_omits_it(monkeypatch):
    """Defense in depth: even if a caller builds a MARKET leg without setting
    market_protection explicitly, the adapter still applies Zerodha's automatic
    band rather than reproducing the original gap."""
    _open_gates(monkeypatch)
    order = {k: v for k, v in _MARKET_ORDER.items() if k != "market_protection"}
    captured = {}

    def _post(url, headers, form):
        captured["form"] = form
        return 200, {"status": "success", "data": {"order_id": "Z125"}}

    a = _adapter(monkeypatch, poster=_post)
    await a.place_order(order)
    assert captured["form"]["market_protection"] == "-1"


@pytest.mark.asyncio
async def test_place_market_still_fails_closed_on_broker_reject(monkeypatch):
    """A MARKET order now carries market_protection (this fix) but Kite can still
    reject it for other reasons (e.g. a restricted/deep-ITM contract, per PR #97's
    own documented Zerodha policy) — proves place_order still fails closed with
    the real detail (PR #103's _format_broker_error), unweakened by this change.
    The exact literal message here is the one captured from the 2026-07-21
    incident, reproduced as the hypothetical "still rejected for some other
    reason" case, not the market_protection gap itself (which is now closed)."""
    _open_gates(monkeypatch)
    msg = ("Market orders without market protection are not allowed via API. "
           "Please set market protection or use a Limit order.")
    a = _adapter(monkeypatch, poster=lambda u, h, d: (
        400, {"status": "error", "error_type": "InputException", "message": msg}))
    r = await a.place_order(_MARKET_ORDER)
    assert r["status"] == "REJECTED"
    assert r["reason"] == f"BROKER_REJECT:InputException: {msg}"


@pytest.mark.asyncio
async def test_place_missing_order_id_unknown(monkeypatch):
    _open_gates(monkeypatch)
    a = _adapter(monkeypatch, poster=lambda u, h, d: (200, {"status": "success", "data": {}}))
    r = await a.place_order(_ORDER)
    assert r["status"] == "UNKNOWN" and r["reconciliationRequired"] is True


@pytest.mark.asyncio
async def test_place_timeout_unknown(monkeypatch):
    _open_gates(monkeypatch)

    def _boom(u, h, d):
        raise TimeoutError("t")

    a = _adapter(monkeypatch, poster=_boom)
    r = await a.place_order(_ORDER)
    assert r["status"] == "UNKNOWN" and "NETWORK_ERROR" in r["reason"]


@pytest.mark.asyncio
async def test_place_broker_reject(monkeypatch):
    _open_gates(monkeypatch)
    a = _adapter(monkeypatch, poster=lambda u, h, d: (400, {"status": "error", "message": "bad"}))
    r = await a.place_order(_ORDER)
    assert r["status"] == "REJECTED" and "BROKER_REJECT" in r["reason"]


@pytest.mark.asyncio
async def test_place_broker_reject_combines_error_type_and_message(monkeypatch, caplog):
    """2026-07-21 P0: error_type alone ('InputException') was all TradeKit ever
    persisted for 58 real rejections that day, because `error_type or message`
    discarded the detail whenever a category was present. Both fields, when Kite
    sends both, must now appear in the persisted reason — and the rejection must
    be logged at the point it happens (nothing logged it before this fix)."""
    _open_gates(monkeypatch)
    a = _adapter(monkeypatch, poster=lambda u, h, d: (
        400, {"status": "error", "error_type": "InputException",
              "message": "Not enough margin for order"}))
    with caplog.at_level("WARNING"):
        r = await a.place_order(_ORDER)
    assert r["status"] == "REJECTED"
    assert r["reason"] == "BROKER_REJECT:InputException: Not enough margin for order"
    assert any("ZERODHA_PLACE_ORDER_REJECTED" in m for m in caplog.messages)


@pytest.mark.asyncio
async def test_place_broker_reject_error_type_only_unchanged(monkeypatch):
    """The exact 2026-07-21 production shape (category only, no detail from Kite) —
    must still resolve to just the category, matching what was actually persisted
    that day (BROKER_REJECT:InputException), not silently swallowed or altered."""
    _open_gates(monkeypatch)
    a = _adapter(monkeypatch, poster=lambda u, h, d: (
        400, {"status": "error", "error_type": "InputException"}))
    r = await a.place_order(_ORDER)
    assert r["status"] == "REJECTED"
    assert r["reason"] == "BROKER_REJECT:InputException"


@pytest.mark.asyncio
async def test_place_bad_shape_no_http(monkeypatch):
    _open_gates(monkeypatch)
    calls = []
    a = _adapter(monkeypatch, poster=lambda u, h, d: calls.append(1) or (200, {}))
    r = await a.place_order(dict(_ORDER, qty=0))
    assert r["status"] == "REJECTED" and calls == []


@pytest.mark.asyncio
async def test_place_missing_correlation_no_http(monkeypatch):
    _open_gates(monkeypatch)
    calls = []
    o = dict(_ORDER); o.pop("correlation_id")
    a = _adapter(monkeypatch, poster=lambda u, h, d: calls.append(1) or (200, {}))
    r = await a.place_order(o)
    assert r["reason"] == "MISSING_CORRELATION_ID" and calls == []


@pytest.mark.asyncio
async def test_place_no_creds_rejected(monkeypatch):
    _open_gates(monkeypatch)
    a = zla.ZerodhaSendCapableAdapter(account_id="z1", creds_provider=lambda: None,
                                      http_post=lambda u, h, d: (200, {}))
    r = await a.place_order(_ORDER)
    assert r["reason"] == "NO_REGISTRY_CREDS"


# ── cancel_order ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_cancel_gate_blocks_before_http():
    calls = []
    a = zla.ZerodhaSendCapableAdapter(account_id="z1",
                                      http_delete=lambda u, h: calls.append(1) or (200, {}),
                                      creds_provider=lambda: ("k", "t"))
    r = await a.cancel_order("O1")  # capability False
    assert r["status"] == "LIVE_EXECUTION_DISABLED" and calls == []


@pytest.mark.asyncio
async def test_cancel_missing_id(monkeypatch):
    _open_gates(monkeypatch)
    a = _adapter(monkeypatch, deleter=lambda u, h: (200, {}))
    r = await a.cancel_order("")
    assert r["reason"] == "MISSING_BROKER_ORDER_ID"


@pytest.mark.asyncio
async def test_cancel_success_request(monkeypatch):
    _open_gates(monkeypatch)
    a = _adapter(monkeypatch, deleter=lambda u, h: (200, {"status": "success", "data": {"order_id": "O1"}}))
    r = await a.cancel_order("O1")
    assert r["accepted"] is True and r["status"] == "CANCEL_REQUESTED"


@pytest.mark.asyncio
async def test_cancel_ambiguous_unknown(monkeypatch):
    _open_gates(monkeypatch)
    a = _adapter(monkeypatch, deleter=lambda u, h: (503, {}))
    r = await a.cancel_order("O1")
    assert r["status"] == "UNKNOWN"


@pytest.mark.asyncio
async def test_cancel_broker_reject_combines_error_type_and_message(monkeypatch, caplog):
    """Same fix as place_order, applied to cancel_order's rejection path."""
    _open_gates(monkeypatch)
    a = _adapter(monkeypatch, deleter=lambda u, h: (
        400, {"status": "error", "error_type": "InputException",
              "message": "Order not cancellable"}))
    with caplog.at_level("WARNING"):
        r = await a.cancel_order("O1")
    assert r["status"] == "REJECTED"
    assert r["reason"] == "BROKER_REJECT:InputException: Order not cancellable"
    assert any("ZERODHA_CANCEL_ORDER_REJECTED" in m for m in caplog.messages)


# ── modify_order ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_modify_not_implemented(monkeypatch):
    _open_gates(monkeypatch)
    a = _adapter(monkeypatch)
    r = await a.modify_order("O1", {"price": 1})
    assert r["status"] == "NOT_IMPLEMENTED" and r["sendOrder"] is False


# ── read methods ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_get_order_status_maps(monkeypatch):
    # order-history read → last status mapped to internal
    def _get(url, headers):
        return 200, {"status": "success", "data": [{"status": "OPEN"}, {"status": "COMPLETE"}]}

    a = _adapter(monkeypatch, getter=_get)
    r = await a.get_order_status("O1")
    assert r["ok"] is True and r["brokerStatus"] == "COMPLETE" and r["status"] == "FILLED"


@pytest.mark.asyncio
async def test_get_trades_maps_fills(monkeypatch):
    def _get(url, headers):
        return 200, {"status": "success", "data": [
            {"order_id": "O1", "trade_id": "T1", "quantity": 65, "average_price": 70.0,
             "tradingsymbol": "NIFTY2660923300CE", "transaction_type": "BUY"}]}

    a = _adapter(monkeypatch, getter=_get)
    r = await a.get_trades()
    assert r["ok"] is True and r["count"] == 1


@pytest.mark.asyncio
async def test_read_failure_safe(monkeypatch):
    a = _adapter(monkeypatch, getter=lambda u, h: (500, {}))
    r = await a.get_order_status("O1")
    assert r["ok"] is False


def test_capability_constant_still_false_on_disk():
    import importlib
    importlib.reload(zla)
    assert zla.live_send_allowed() is False


def test_adapter_class_source_has_no_broker_literals():
    import inspect
    src = inspect.getsource(zla.ZerodhaSendCapableAdapter)
    for bad in ("api.kite.trade", "httpx.", "requests.post", "requests.get",
                "KiteConnect", "kiteconnect", "kite.place_order", "kite.cancel_order"):
        assert bad not in src, bad
