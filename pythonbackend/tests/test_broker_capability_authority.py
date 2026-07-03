"""LIVE-17 — tests for the single Broker Capability Authority.

Proves the production divergence can never recur: a valid login (/user/profile 200)
combined with 403 on the protected trading endpoints must yield liveReady=False with
the failing capabilities and HTTP codes reported. All calls are offline via the
injectable profile seam and injected read-only fetchers (the same DI contract runtime
reconciliation uses).
"""

from __future__ import annotations

import pytest

from app.services import broker_capability_authority as auth


_FAKE_ACCOUNT = {
    "accountId": "acc1", "clientId": "OE4290",
    "apiKey": "key", "accessToken": "tok", "tokenStatus": "VALID",
}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(
        "app.services.broker_registry.get_strategy_execution_zerodha_account",
        lambda: dict(_FAKE_ACCOUNT),
    )
    auth.reset_cache()
    yield
    auth.reset_cache()


def _profile(ok=True):
    def _g(url, headers):
        if ok:
            return 200, {"status": "success", "data": {
                "user_id": "OE4290", "broker": "ZERODHA",
                "exchanges": ["NFO", "NSE"], "products": ["NRML", "MIS"],
                "order_types": ["MARKET", "LIMIT"]}}
        return 403, {"status": "error", "error_type": "TokenException",
                     "message": "Invalid token"}
    return _g


def _fetch(status_code):
    """Injected read-only fetcher matching the reconciliation DI contract."""
    def _fn(*, api_key, access_token):
        if status_code == 200:
            return {"ok": True, "data": [], "error": None}
        return {"ok": False, "data": None, "error": f"HTTP_{status_code}:TokenException"}
    return _fn


def _all(status_code):
    return dict(fetch_orderbook=_fetch(status_code), fetch_tradebook=_fetch(status_code),
               fetch_positions=_fetch(status_code))


def test_login_ok_but_trading_403_is_not_live_ready():
    """The exact production case: profile 200, orders/trades/positions 403."""
    r = auth.evaluate_broker_capabilities(
        force_refresh=True, profile_http_get=_profile(ok=True), **_all(403))
    caps = r["capabilities"]
    assert caps["loginSession"]["status"] == "OK"
    assert caps["loginSession"]["httpCode"] == 200
    for k in ("orderBook", "tradeBook", "positions"):
        assert caps[k]["status"] == "FAILED"
        assert caps[k]["httpCode"] == 403
        assert "TokenException" in (caps[k]["error"] or "")
    assert r["loginOk"] is True
    assert r["tradingOk"] is False
    assert r["liveReady"] is False   # login alone can never be live-ready


def test_all_capabilities_ok_is_live_ready():
    r = auth.evaluate_broker_capabilities(
        force_refresh=True, profile_http_get=_profile(ok=True), **_all(200))
    assert all(r["capabilities"][k]["status"] == "OK" for k in auth.CAPABILITY_KEYS)
    assert r["liveReady"] is True


def test_missing_creds_fails_closed():
    import app.services.broker_registry as reg
    reg_get = reg.get_strategy_execution_zerodha_account
    try:
        reg.get_strategy_execution_zerodha_account = lambda: None
        r = auth.evaluate_broker_capabilities(force_refresh=True)
    finally:
        reg.get_strategy_execution_zerodha_account = reg_get
    assert r["liveReady"] is False
    assert all(r["capabilities"][k]["status"] == "FAILED" for k in auth.CAPABILITY_KEYS)
    assert r["capabilities"]["positions"]["error"] == "CREDENTIALS_MISSING"


def test_trading_capabilities_is_single_owner_shared_with_recon():
    """evaluate_trading_capabilities is the ONE implementation of protected-endpoint
    evaluation — reconciliation and the full authority both consume it."""
    tc = auth.evaluate_trading_capabilities(
        api_key="k", access_token="t", **_all(403))
    assert tc["tradingOk"] is False
    assert tc["capabilities"]["orderBook"]["httpCode"] == 403
    assert "TokenException" in (tc["payloads"]["errors"]["orders"] or "")
    # a raising fetcher is fail-closed, never propagates
    def _boom(*, api_key, access_token):
        raise RuntimeError("net down")
    tc2 = auth.evaluate_trading_capabilities(
        api_key="k", access_token="t", fetch_orderbook=_boom,
        fetch_tradebook=_fetch(200), fetch_positions=_fetch(200))
    assert tc2["tradingOk"] is False
    assert tc2["capabilities"]["orderBook"]["status"] == "FAILED"


def test_public_report_hides_payloads(monkeypatch):
    full = auth.evaluate_broker_capabilities(
        force_refresh=True, profile_http_get=_profile(ok=True), **_all(200))
    monkeypatch.setattr(auth, "evaluate_broker_capabilities", lambda *a, **k: full)
    pub = auth.public_capability_report()
    assert "payloads" not in pub
    assert set(pub.keys()) == {"broker", "capabilities", "loginOk", "tradingOk",
                               "liveReady", "checkedAt"}
