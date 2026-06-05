"""
LIVE-5A tests — read-only Zerodha profile/token validation (fully mocked HTTP).

Proves: missing creds → MISSING (no HTTP call); valid profile → VALID with
sanitized capabilities and no secret leakage; invalid/expired token mapping;
non-Zerodha rejected; readiness reflects profile yet LIVE stays blocked; and no
order/trade/position API is referenced.
"""

from __future__ import annotations

import inspect
import json
import tempfile
from pathlib import Path

import pytest

import app.services.broker_registry as reg
from app.adapters import zerodha_auth as za


def _setup(accounts):
    f = Path(tempfile.mkdtemp()) / "r.json"
    reg._REGISTRY_FILE = f
    f.write_text(json.dumps({"accounts": accounts, "routing": reg._default_routing()}))


def _ok_get(url, headers):
    assert url == za.KITE_PROFILE_URL
    assert headers["X-Kite-Version"] == "3"
    assert headers["Authorization"].startswith("token ")
    return 200, {"status": "success", "data": {
        "user_id": "AB1234", "user_name": "Test", "broker": "ZERODHA",
        "exchanges": ["NSE", "NFO", "BFO"], "products": ["CNC", "NRML", "MIS"],
        "order_types": ["MARKET", "LIMIT", "SL", "SL-M"],
    }}


def _expired_get(url, headers):
    return 403, {"status": "error", "message": "Token has expired.", "error_type": "TokenException"}


def _invalid_get(url, headers):
    return 403, {"status": "error", "message": "Invalid access token.", "error_type": "TokenException"}


def test_missing_credentials_no_http_call():
    _setup([{"id": "z1", "broker": "ZERODHA", "accountName": "Z", "enabled": True,
             "roles": {"strategyExecution": True}}])
    calls = {"n": 0}

    def spy(u, h):
        calls["n"] += 1
        return 200, {}

    out = reg.validate_account("z1", http_get=spy)
    assert out["validation"]["status"] == "MISSING"
    assert calls["n"] == 0


def test_valid_profile_no_secret_leak():
    _setup([{"id": "z1", "broker": "ZERODHA", "accountName": "Z", "enabled": True,
             "apiKey": "KEY", "tokenRef": "TOK", "roles": {"strategyExecution": True}}])
    out = reg.validate_account("z1", http_get=_ok_get)
    v, acct = out["validation"], out["account"]
    assert v["status"] == "VALID" and v["user_id"] == "AB1234" and "NFO" in v["exchanges"]
    assert acct["tokenStatus"] == "VALID" and acct["profile"]["exchanges"] == ["NSE", "NFO", "BFO"]
    blob = json.dumps(out)
    assert "TOK" not in blob and "KEY" not in blob  # no secret leakage


def test_expired_and_invalid_mapping():
    _setup([{"id": "z1", "broker": "ZERODHA", "accountName": "Z", "enabled": True,
             "apiKey": "KEY", "tokenRef": "TOK", "roles": {"strategyExecution": True}}])
    assert reg.validate_account("z1", http_get=_expired_get)["validation"]["status"] == "EXPIRED"
    assert reg.validate_account("z1", http_get=_invalid_get)["validation"]["status"] == "INVALID"


def test_non_zerodha_rejected():
    _setup([{"id": "f1", "broker": "FYERS", "accountName": "F", "enabled": True,
             "apiKey": "K", "roles": {"marketData": True}}])
    with pytest.raises(reg.RegistryError):
        reg.validate_account("f1", http_get=_ok_get)


def test_readiness_reflects_profile_but_live_blocked():
    _setup([{"id": "z1", "broker": "ZERODHA", "accountName": "Z", "enabled": True,
             "apiKey": "KEY", "tokenRef": "TOK", "roles": {"strategyExecution": True}}])
    reg.validate_account("z1", http_get=_ok_get)
    rd = reg.get_readiness()
    zp = rd["roles"]["strategyExecution"]["zerodhaProfile"]
    assert zp["profileValidated"] is True
    assert zp["nfoAvailable"] and zp["productAvailable"] and zp["orderTypesAvailable"]
    assert zp["liveAllowed"] is False
    assert rd["roles"]["strategyExecution"]["liveAllowed"] is False
    assert rd["liveAllowed"] is False


def test_no_order_api_in_auth_source():
    src = inspect.getsource(za)
    for bad in ("place_order", "cancel_order", "modify_order", "square_off",
                "/orders", "/trades", "/positions", "kite.place_order"):
        assert bad not in src, f"auth references {bad}"
    # Only the read-only profile endpoint is used.
    assert "user/profile" in src
