"""LIVE-17 — /auth/status derives `zerodhaConnected` from the SINGLE Broker
Capability Authority (login AND protected orderbook/tradebook/positions), NOT the
profile-only registry flag. A valid login session alone can never report Connected.

(Supersedes the Phase-1 contract where a registry profile VALID implied Connected —
that profile-only assumption is exactly the production divergence LIVE-17 removes.)
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.routes.auth_routes as ar  # noqa: E402
from app.services import broker_registry as reg  # noqa: E402
from app.services import broker_capability_authority as cap_auth  # noqa: E402
from app.models import fyers_model, zerodha_model  # noqa: E402


def _report(login="OK", ob="OK", tb="OK", ps="OK"):
    def cap(s, code, err):
        return {"status": s, "httpCode": code, "error": err, "timestamp": "t"}
    caps = {
        "loginSession": cap(login, 200 if login == "OK" else None,
                            None if login == "OK" else "TokenException"),
        "orderBook": cap(ob, 200 if ob == "OK" else 403, None if ob == "OK" else "HTTP_403:TokenException"),
        "tradeBook": cap(tb, 200 if tb == "OK" else 403, None if tb == "OK" else "HTTP_403:TokenException"),
        "positions": cap(ps, 200 if ps == "OK" else 403, None if ps == "OK" else "HTTP_403:TokenException"),
    }
    login_ok = login == "OK"
    trading_ok = ob == "OK" and tb == "OK" and ps == "OK"
    return {"broker": "ZERODHA", "capabilities": caps, "loginOk": login_ok,
            "tradingOk": trading_ok, "liveReady": login_ok and trading_ok, "checkedAt": "t"}


def _patch_report(monkeypatch, report):
    monkeypatch.setattr(cap_auth, "public_capability_report", lambda *a, **k: report)


@pytest.mark.asyncio
async def test_all_capabilities_authorized_reports_connected(monkeypatch):
    _patch_report(monkeypatch, _report())  # all OK
    monkeypatch.setattr(reg, "zerodha_connected", lambda: True)
    monkeypatch.setattr(zerodha_model, "_access_token", None, raising=False)
    monkeypatch.setattr(fyers_model, "_access_token", None, raising=False)

    out = await ar.status_payload()
    assert out["zerodhaConnected"] is True
    assert out["connected"] is True
    assert out["broker"] == "Zerodha"
    assert out["brokerCapabilities"]["liveReady"] is True


@pytest.mark.asyncio
async def test_login_ok_but_trading_403_is_not_connected(monkeypatch):
    """THE LIVE-17 assertion at the /auth/status layer: /user/profile alone (200)
    with orders/trades/positions 403 must NEVER read as Connected."""
    _patch_report(monkeypatch, _report(login="OK", ob="FAILED", tb="FAILED", ps="FAILED"))
    monkeypatch.setattr(reg, "zerodha_connected", lambda: True)  # login/profile valid
    monkeypatch.setattr(zerodha_model, "_access_token", None, raising=False)
    monkeypatch.setattr(fyers_model, "_access_token", None, raising=False)

    out = await ar.status_payload()
    assert out["zerodhaConnected"] is False           # trading unauthorized -> NOT connected
    assert out["connected"] is False
    assert out["broker"] is None
    # login diagnostic still true, but it can never gate Connected
    assert out["zerodhaLoginSessionValid"] is True
    assert out["brokerCapabilities"]["capabilities"]["orderBook"]["httpCode"] == 403


@pytest.mark.asyncio
async def test_not_connected_when_no_capability(monkeypatch):
    _patch_report(monkeypatch, _report(login="FAILED", ob="FAILED", tb="FAILED", ps="FAILED"))
    monkeypatch.setattr(reg, "zerodha_connected", lambda: False)
    monkeypatch.setattr(zerodha_model, "_access_token", None, raising=False)
    monkeypatch.setattr(fyers_model, "_access_token", None, raising=False)

    out = await ar.status_payload()
    assert out["zerodhaConnected"] is False
    assert out["connected"] is False
    assert out["broker"] is None


@pytest.mark.asyncio
async def test_capability_eval_failure_fails_closed(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("authority unreachable")
    monkeypatch.setattr(cap_auth, "public_capability_report", _boom)
    monkeypatch.setattr(reg, "zerodha_connected", lambda: True)
    monkeypatch.setattr(fyers_model, "_access_token", None, raising=False)

    out = await ar.status_payload()
    assert out["zerodhaConnected"] is False           # fail-closed
    assert out["connected"] is False
    assert out["broker"] is None
    assert out["zerodhaLegacyTokenPresent"] is False
