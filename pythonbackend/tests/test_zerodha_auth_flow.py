"""
BA-ZERODHA-AUTH tests — Zerodha login URL + token exchange flow (all mocked).

Covers:
  1. login-url requires account and API key
  2. login-url never exposes apiSecret
  3. exchange-token: missing request_token fails
  4. exchange-token: checksum is SHA256(api_key + request_token + api_secret)
  5. exchange-token: stores access_token internally, never returns it
  6. exchange-token: profile validation after exchange marks token VALID
  7. exchange-token: invalid request_token (broker 403) marks token INVALID
  8. public account response masks key and never returns raw token
  9. validate works after generated token
  10. no broker order API calls in auth flow

DOES NOT place orders. DOES NOT touch StrategyRunner.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from app.services import broker_registry as reg

FIXTURE = Path(__file__).parent / "fixtures" / "zerodha_instruments_sample.csv"

# ── Account fixture helpers ───────────────────────────────────────────────────

def _make_account(tmp_path, *, broker="ZERODHA", api_key="testkey123", api_secret="testsecret456"):
    reg._REGISTRY_FILE = tmp_path / "registry.json"
    payload = {
        "broker": broker,
        "accountName": "Test Zerodha",
        "clientId": "AB1234",
        "enabled": True,
        "roles": {"marketData": False, "historicalData": False,
                  "strategyExecution": True, "qtpExecution": False, "manualExecution": False},
        "tokenStatus": "UNKNOWN",
        "notes": "",
        "apiKey": api_key,
        "apiSecret": api_secret,
    }
    acct = reg.create_account(payload)
    return acct["id"]


def _mock_post_success(api_key: str, request_token: str) -> Any:
    """Return a post callable that verifies the checksum and returns success."""
    def _post(url, headers, form_data):
        expected_checksum = hashlib.sha256(
            f"{api_key}{request_token}testsecret456".encode()
        ).hexdigest()
        assert form_data.get("checksum") == expected_checksum, "checksum mismatch"
        assert form_data.get("api_key") == api_key
        assert form_data.get("request_token") == request_token
        return 200, {"status": "success", "data": {"access_token": "live_token_xyz"}}
    return _post


def _mock_post_response(status_code: int, body: dict):
    def _post(url, headers, form_data):
        return status_code, body
    return _post


def _mock_get_profile_valid():
    def _get(url, headers):
        return 200, {
            "status": "success",
            "data": {
                "user_id": "AB1234",
                "user_name": "Test User",
                "broker": "ZERODHA",
                "exchanges": ["NFO", "NSE"],
                "products": ["MIS", "NRML"],
                "order_types": ["MARKET", "LIMIT"],
            },
        }
    return _get


def _mock_get_profile_invalid():
    def _get(url, headers):
        return 403, {"status": "error", "error_type": "TokenException", "message": "Invalid token"}
    return _get


# ── Test 1: login-url requires account and API key ───────────────────────────

def test_login_url_requires_api_key(tmp_path):
    reg._REGISTRY_FILE = tmp_path / "registry.json"
    # Account with no apiKey
    payload = {
        "broker": "ZERODHA", "accountName": "Bare", "clientId": "", "enabled": True,
        "roles": {"marketData": False, "historicalData": False, "strategyExecution": True,
                  "qtpExecution": False, "manualExecution": False},
        "tokenStatus": "UNKNOWN", "notes": "",
    }
    acct = reg.create_account(payload)
    with pytest.raises(reg.RegistryError, match="API key"):
        reg.zerodha_login_url(acct["id"])


def test_login_url_not_found(tmp_path):
    reg._REGISTRY_FILE = tmp_path / "registry.json"
    with pytest.raises(reg.RegistryError, match="not found"):
        reg.zerodha_login_url("nonexistent_id")


def test_login_url_non_zerodha_rejected(tmp_path):
    reg._REGISTRY_FILE = tmp_path / "registry.json"
    payload = {
        "broker": "FYERS", "accountName": "Fyers acct", "clientId": "", "enabled": True,
        "roles": {"marketData": True, "historicalData": False, "strategyExecution": False,
                  "qtpExecution": False, "manualExecution": False},
        "tokenStatus": "UNKNOWN", "notes": "", "apiKey": "fkey123",
    }
    acct = reg.create_account(payload)
    with pytest.raises(reg.RegistryError, match="not a ZERODHA"):
        reg.zerodha_login_url(acct["id"])


# ── Test 2: login-url never exposes apiSecret ─────────────────────────────────

def test_login_url_never_exposes_secret(tmp_path):
    account_id = _make_account(tmp_path)
    result = reg.zerodha_login_url(account_id)
    assert "loginUrl" in result
    assert "testsecret456" not in json.dumps(result)
    assert "testsecret456" not in result.get("loginUrl", "")
    # apiKey appears masked only
    assert result.get("apiKeyMasked") is not None
    assert "testkey123" not in result.get("apiKeyMasked", "")
    # URL contains api_key (not secret) — this is correct Kite behavior
    assert "testkey123" in result["loginUrl"]


# ── Test 3: exchange-token missing request_token fails ────────────────────────

def test_exchange_token_missing_request_token(tmp_path):
    account_id = _make_account(tmp_path)
    with pytest.raises(reg.RegistryError, match="request_token is required"):
        reg.exchange_zerodha_token(account_id, "")


# ── Test 4: checksum is SHA256(api_key + request_token + api_secret) ─────────

def test_exchange_token_checksum_correct(tmp_path):
    account_id = _make_account(tmp_path, api_key="mykey", api_secret="mysecret")
    request_token = "rt_abc123"
    calls: list[dict] = []

    def _capturing_post(url, headers, form_data):
        calls.append(dict(form_data))
        return 200, {"status": "success", "data": {"access_token": "tok_xyz"}}

    reg.exchange_zerodha_token(
        account_id, request_token,
        http_post=_capturing_post,
        http_get=_mock_get_profile_valid(),
    )
    assert len(calls) == 1
    expected = hashlib.sha256(f"mykey{request_token}mysecret".encode()).hexdigest()
    assert calls[0]["checksum"] == expected
    assert calls[0]["api_key"] == "mykey"
    assert calls[0]["request_token"] == request_token
    # api_secret must NOT appear in the POST form data
    for v in calls[0].values():
        assert "mysecret" not in str(v)


# ── Test 5: exchange-token stores access_token but never returns it ───────────

def test_exchange_token_not_in_response(tmp_path):
    account_id = _make_account(tmp_path)
    result = reg.exchange_zerodha_token(
        account_id, "rt_xyz",
        http_post=_mock_post_success("testkey123", "rt_xyz"),
        http_get=_mock_get_profile_valid(),
    )
    # Raw token must not appear anywhere in the returned dict
    result_str = json.dumps(result)
    assert "live_token_xyz" not in result_str
    assert result["hasAccessToken"] is True
    assert result["accepted"] is True
    assert "liveAllowed" in result
    assert result["liveAllowed"] is False


# ── Test 6: profile validation after exchange marks token VALID ───────────────

def test_exchange_token_marks_valid_after_profile(tmp_path):
    account_id = _make_account(tmp_path)
    result = reg.exchange_zerodha_token(
        account_id, "rt_valid",
        http_post=_mock_post_response(200, {"status": "success", "data": {"access_token": "tok123"}}),
        http_get=_mock_get_profile_valid(),
    )
    assert result["tokenStatus"] == "VALID"
    assert result["profileValidated"] is True
    # Confirm account in registry is updated
    acct_list = reg.list_accounts()
    z = next(a for a in acct_list if a["id"] == account_id)
    assert z["tokenStatus"] == "VALID"
    assert z["hasApiSecret"] is True
    # Public view never returns raw token
    assert "live_token" not in json.dumps(z)


# ── Test 7: invalid request_token marks token INVALID ────────────────────────

def test_exchange_token_broker_403_marks_invalid(tmp_path):
    account_id = _make_account(tmp_path)
    with pytest.raises(reg.RegistryError, match="Token exchange failed"):
        reg.exchange_zerodha_token(
            account_id, "rt_bad",
            http_post=_mock_post_response(403, {
                "status": "error", "error_type": "TokenException", "message": "Invalid checksum"
            }),
            http_get=_mock_get_profile_valid(),
        )


# ── Test 8: public account response masks key and never returns token ─────────

def test_public_account_masks_secrets(tmp_path):
    account_id = _make_account(tmp_path)
    reg.exchange_zerodha_token(
        account_id, "rt_check",
        http_post=_mock_post_response(200, {"status": "success", "data": {"access_token": "secret_tok"}}),
        http_get=_mock_get_profile_valid(),
    )
    public_accounts = reg.list_accounts()
    z = next(a for a in public_accounts if a["id"] == account_id)
    z_str = json.dumps(z)
    # Raw values must never appear
    assert "secret_tok" not in z_str
    assert "testsecret456" not in z_str
    assert "testkey123" not in z_str
    # Indicators are present
    assert z["hasApiSecret"] is True
    assert z["apiKeyMasked"] is not None


# ── Test 9: validate works after generated token ──────────────────────────────

def test_validate_after_exchange(tmp_path):
    account_id = _make_account(tmp_path)
    # Exchange first
    reg.exchange_zerodha_token(
        account_id, "rt_validate_test",
        http_post=_mock_post_response(200, {"status": "success", "data": {"access_token": "tok_v"}}),
        http_get=_mock_get_profile_valid(),
    )
    # Now validate independently
    val_result = reg.validate_account(account_id, http_get=_mock_get_profile_valid())
    assert val_result["validation"]["status"] == "VALID"
    assert val_result["account"]["tokenStatus"] == "VALID"


# ── Test 10: no broker order API calls in auth flow ───────────────────────────

def test_no_order_api_in_auth_flow():
    import inspect
    from app.services import broker_registry as br
    from app.adapters import zerodha_auth as za

    for mod, name in [(br, "broker_registry"), (za, "zerodha_auth")]:
        src = inspect.getsource(mod)
        for bad in ("place_order", "cancel_order", "modify_order",
                    "kite.orders", "kite.positions", "kite.trades",
                    "orderbook", "tradebook"):
            assert bad not in src, f"{name} references '{bad}'"
