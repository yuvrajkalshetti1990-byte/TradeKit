"""
Fyers refresh-token flow (2026-07-13 P0 follow-up).

Guarantees locked here:
  1. handle_callback stores the refresh_token; save_token never destroys it.
  2. refresh_access_token mints + persists a new access token via
     POST /validate-refresh-token (appIdHash = sha256("client_id:secret")),
     is cooldown-guarded, and fails safe on every error path.
  3. ensure_fresh_token: fresh → True with no network; expired → refresh.
  4. Runner self-heal restarts the WS only after a real successful refresh.
  5. Health tokenStatus exposes refresh capability without secret values.

No network is touched — requests.post is always mocked.
"""

import asyncio
import base64
import json
import time as _time
from types import SimpleNamespace

import pytest

from app.models import fyers_model as fm


def _fake_jwt(exp_epoch: int) -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps({"exp": exp_epoch}).encode()).decode().rstrip("=")
    return f"header.{payload}.sig"


@pytest.fixture()
def sandbox(monkeypatch, tmp_path):
    """Isolate module globals + token file; never touch the real data dir."""
    token_file = tmp_path / "fyers-token.json"
    monkeypatch.setattr(fm, "TOKEN_FILE", token_file)
    monkeypatch.setattr(fm, "DATA_DIR", tmp_path)
    monkeypatch.setattr(fm, "_access_token", None)
    monkeypatch.setattr(fm, "_refresh_token", None)
    monkeypatch.setattr(fm, "_fyers_instance", None)
    monkeypatch.setattr(fm, "_refresh_last_attempt_mono", 0.0)
    monkeypatch.setattr(fm, "_refresh_last_error", None)
    monkeypatch.setattr(fm, "_refresh_last_success_at", None)
    monkeypatch.setattr("app.config.FYERS_PIN", "1234")
    return token_file


def test_save_token_persists_and_preserves_refresh_token(sandbox):
    fm.save_token("access-1", refresh_token="refresh-1")
    data = json.loads(sandbox.read_text())
    assert data == {"access_token": "access-1", "refresh_token": "refresh-1"}

    # Manual-paste path (set-token route) passes no refresh_token —
    # the stored one must survive.
    fm.save_token("access-2")
    data = json.loads(sandbox.read_text())
    assert data == {"access_token": "access-2", "refresh_token": "refresh-1"}
    assert fm._refresh_token == "refresh-1"


def test_load_token_restores_both(sandbox, monkeypatch):
    sandbox.write_text(json.dumps(
        {"access_token": "acc", "refresh_token": "ref"}))
    fm.load_token()
    assert fm._access_token == "acc"
    assert fm._refresh_token == "ref"


def test_handle_callback_captures_refresh_token(sandbox, monkeypatch):
    class _FakeSession:
        def __init__(self, **kwargs): ...
        def set_token(self, code): ...
        def generate_token(self):
            return {"s": "ok", "access_token": "new-acc",
                    "refresh_token": "new-ref"}

    monkeypatch.setattr(fm.fyersModel, "SessionModel", _FakeSession)
    res = fm.handle_callback("authcode")
    assert res["status"] == "success"
    assert fm._access_token == "new-acc"
    assert fm._refresh_token == "new-ref"
    assert json.loads(sandbox.read_text())["refresh_token"] == "new-ref"


def _mock_post(monkeypatch, response_body, capture: dict):
    class _Resp:
        status_code = 200
        def json(self):
            return response_body

    def _post(url, json=None, timeout=None):
        capture["url"] = url
        capture["payload"] = json
        return _Resp()

    import requests
    monkeypatch.setattr(requests, "post", _post)


def test_refresh_access_token_success(sandbox, monkeypatch):
    fm.save_token(_fake_jwt(int(_time.time()) - 3600), refresh_token="ref-old")
    capture: dict = {}
    new_jwt = _fake_jwt(int(_time.time()) + 12 * 3600)
    _mock_post(monkeypatch, {"s": "ok", "access_token": new_jwt}, capture)

    assert fm.refresh_access_token() is True
    assert fm._access_token == new_jwt
    assert fm._refresh_last_error is None
    assert fm._refresh_last_success_at is not None
    # Refresh token preserved when the response does not rotate it.
    assert json.loads(sandbox.read_text())["refresh_token"] == "ref-old"
    # Exact wire contract:
    assert capture["url"] == fm._REFRESH_URL
    assert capture["payload"]["grant_type"] == "refresh_token"
    assert capture["payload"]["refresh_token"] == "ref-old"
    assert capture["payload"]["pin"] == "1234"
    assert len(capture["payload"]["appIdHash"]) == 64  # sha256 hexdigest


def test_refresh_access_token_rejects_and_cooldown(sandbox, monkeypatch):
    fm.save_token(_fake_jwt(int(_time.time()) - 3600), refresh_token="ref")
    capture: dict = {}
    _mock_post(monkeypatch, {"s": "error", "code": -8,
                             "message": "invalid pin"}, capture)

    assert fm.refresh_access_token() is False
    assert "invalid pin" in fm._refresh_last_error
    # Cooldown: an immediate retry must not hit the network again.
    capture.clear()
    assert fm.refresh_access_token() is False
    assert capture == {}, "cooldown must prevent a second POST"


def test_refresh_unavailable_without_refresh_token_or_pin(sandbox, monkeypatch):
    fm.save_token(_fake_jwt(int(_time.time()) - 3600))  # no refresh token
    assert fm.refresh_access_token() is False
    assert "no refresh_token" in fm._refresh_last_error

    fm.save_token("x", refresh_token="ref")
    monkeypatch.setattr("app.config.FYERS_PIN", "")
    assert fm.refresh_access_token() is False
    assert "FYERS_PIN" in fm._refresh_last_error


def test_ensure_fresh_token_paths(sandbox, monkeypatch):
    # Fresh token → True, no refresh call.
    fm.save_token(_fake_jwt(int(_time.time()) + 3600), refresh_token="ref")
    called = {"n": 0}
    monkeypatch.setattr(fm, "refresh_access_token",
                        lambda: called.__setitem__("n", called["n"] + 1) or True)
    assert asyncio.run(fm.ensure_fresh_token()) is True
    assert called["n"] == 0

    # Expired → delegates to refresh_access_token.
    fm.save_token(_fake_jwt(int(_time.time()) - 3600), refresh_token="ref")
    assert asyncio.run(fm.ensure_fresh_token()) is True
    assert called["n"] == 1

    # Unknown expiry (no token) → False, fail-safe, no refresh attempt.
    monkeypatch.setattr(fm, "_access_token", None)
    assert asyncio.run(fm.ensure_fresh_token()) is False
    assert called["n"] == 1


def test_runner_self_heal_restarts_ws_only_on_success(monkeypatch):
    from app.strategy.config import StrategyConfig
    from app.strategy.strategy_runner import StrategyRunner
    from app.strategy.types import IndexType

    runner = StrategyRunner(StrategyConfig(index=IndexType.NIFTY))
    calls: list[str] = []
    monkeypatch.setattr(runner, "_stop_ws", lambda: calls.append("stop"))
    monkeypatch.setattr(runner, "_start_ws", lambda: calls.append("start"))

    async def _ok():
        return True

    async def _fail():
        return False

    # Refresh succeeded and the token is genuinely fresh → restart.
    monkeypatch.setattr(fm, "ensure_fresh_token", _ok)
    monkeypatch.setattr(fm, "is_token_expired", lambda: False)
    asyncio.run(runner._auto_refresh_token_and_restart_ws())
    assert calls == ["stop", "start"]

    # Refresh unavailable → no restart, no loop.
    calls.clear()
    monkeypatch.setattr(fm, "ensure_fresh_token", _fail)
    asyncio.run(runner._auto_refresh_token_and_restart_ws())
    assert calls == []

    # Refresh "succeeded" but token still reads expired → refuse to loop.
    monkeypatch.setattr(fm, "ensure_fresh_token", _ok)
    monkeypatch.setattr(fm, "is_token_expired", lambda: True)
    asyncio.run(runner._auto_refresh_token_and_restart_ws())
    assert calls == []


@pytest.mark.asyncio
async def test_health_token_status_exposes_refresh_capability(monkeypatch):
    monkeypatch.setattr("app.strategy.strategy_runner.get_runner",
                        lambda idx: None)
    monkeypatch.setattr(fm, "_access_token",
                        _fake_jwt(int(_time.time()) - 3600))
    monkeypatch.setattr(fm, "_refresh_token", "ref")
    monkeypatch.setattr("app.config.FYERS_PIN", "1234")
    from app.routes.market_data_health_routes import market_data_health

    resp = await market_data_health("NIFTY")
    tok = resp["data"]["tokenStatus"]
    assert tok["refreshTokenPresent"] is True
    assert tok["pinConfigured"] is True
    assert "lastAutoRefreshError" in tok
    # Secrets must never leak into the health payload.
    assert "ref" not in json.dumps(tok).replace("refreshTokenPresent", "")
