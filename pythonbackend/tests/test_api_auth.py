"""Phase 1B — API-key auth middleware tests (audit P0-2).

No broker calls. Uses a minimal FastAPI app with dummy routes mirroring the
real protected surface, plus a source-level registration check on main.py.
"""

import os
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.middleware.api_auth import (  # noqa: E402
    API_KEY_ENV,
    API_KEY_HEADER,
    AUTH_DISABLED_ENV,
    ApiAuthMiddleware,
    request_requires_auth,
)

TEST_KEY = "test-key-not-a-real-secret"


def _build_app() -> TestClient:
    app = FastAPI()
    app.add_middleware(ApiAuthMiddleware)

    @app.get("/api/v1/strategy/table-snapshot")
    async def snapshot():
        return {"ok": True}

    @app.post("/api/v1/strategy/start")
    async def start():
        return {"ok": True}

    @app.put("/api/v1/strategy/config")
    async def put_config():
        return {"ok": True}

    @app.post("/api/v1/mtm/reset")
    async def mtm_reset():
        return {"ok": True}

    @app.get("/api/v1/broker/accounts")
    async def broker_accounts():
        return {"ok": True}

    @app.put("/api/v1/broker/routing")
    async def broker_routing():
        return {"ok": True}

    @app.post("/api/v1/manual-trades/entry")
    async def manual_entry():
        return {"ok": True}

    @app.get("/auth/status")
    async def auth_status():
        return {"ok": True}

    @app.get("/auth/fyers/callback")
    async def oauth_callback():
        return {"ok": True}

    return TestClient(app)


@pytest.fixture
def clean_env(monkeypatch):
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    monkeypatch.delenv(AUTH_DISABLED_ENV, raising=False)
    return monkeypatch


# ── policy function ──────────────────────────────────────────────


def test_policy_mutations_require_auth():
    assert request_requires_auth("POST", "/api/v1/strategy/start")
    assert request_requires_auth("PUT", "/api/v1/strategy/config")
    assert request_requires_auth("DELETE", "/api/v1/strategy/trades/1/risk-controls")
    assert request_requires_auth("PATCH", "/anything")
    assert request_requires_auth("POST", "/auth/fyers/set-token")


def test_policy_broker_prefix_requires_auth_even_get():
    assert request_requires_auth("GET", "/api/v1/broker/accounts")
    assert request_requires_auth("GET", "/api/v1/broker/routing")
    assert request_requires_auth("GET", "/api/v1/broker/readiness")


def test_policy_public_readonly_paths():
    assert not request_requires_auth("GET", "/api/v1/strategy/table-snapshot")
    assert not request_requires_auth("GET", "/api/v1/strategy/status")
    assert not request_requires_auth("GET", "/api/v1/manual-trades")
    assert not request_requires_auth("GET", "/auth/status")
    assert not request_requires_auth("GET", "/auth/fyers/callback")
    assert not request_requires_auth("GET", "/")


def test_policy_options_always_allowed():
    assert not request_requires_auth("OPTIONS", "/api/v1/strategy/config")
    assert not request_requires_auth("OPTIONS", "/api/v1/broker/accounts")


# ── fail-closed: no key configured ───────────────────────────────


def test_no_key_configured_blocks_mutation(clean_env):
    client = _build_app()
    r = client.post("/api/v1/strategy/start")
    assert r.status_code == 401
    assert r.json()["code"] == "UNAUTHORIZED"


def test_no_key_configured_blocks_broker_get(clean_env):
    client = _build_app()
    assert client.get("/api/v1/broker/accounts").status_code == 401


def test_no_key_configured_allows_public_get(clean_env):
    client = _build_app()
    assert client.get("/api/v1/strategy/table-snapshot").status_code == 200
    assert client.get("/auth/status").status_code == 200


# ── key configured ───────────────────────────────────────────────


def test_missing_header_rejected(clean_env):
    clean_env.setenv(API_KEY_ENV, TEST_KEY)
    client = _build_app()
    assert client.put("/api/v1/strategy/config").status_code == 401
    assert client.post("/api/v1/mtm/reset").status_code == 401
    assert client.post("/api/v1/manual-trades/entry").status_code == 401


def test_wrong_key_rejected(clean_env):
    clean_env.setenv(API_KEY_ENV, TEST_KEY)
    client = _build_app()
    r = client.post(
        "/api/v1/strategy/start", headers={API_KEY_HEADER: "wrong-key"}
    )
    assert r.status_code == 401
    # the provided value must never be echoed
    assert "wrong-key" not in r.text


def test_correct_key_accepted(clean_env):
    clean_env.setenv(API_KEY_ENV, TEST_KEY)
    client = _build_app()
    headers = {API_KEY_HEADER: TEST_KEY}
    assert client.post("/api/v1/strategy/start", headers=headers).status_code == 200
    assert client.put("/api/v1/strategy/config", headers=headers).status_code == 200
    assert client.get("/api/v1/broker/accounts", headers=headers).status_code == 200
    assert client.put("/api/v1/broker/routing", headers=headers).status_code == 200


def test_public_get_works_without_key_when_key_configured(clean_env):
    clean_env.setenv(API_KEY_ENV, TEST_KEY)
    client = _build_app()
    assert client.get("/api/v1/strategy/table-snapshot").status_code == 200


def test_401_does_not_reveal_configured_key(clean_env):
    clean_env.setenv(API_KEY_ENV, TEST_KEY)
    client = _build_app()
    r = client.post("/api/v1/strategy/start")
    assert TEST_KEY not in r.text


# ── explicit dev bypass ──────────────────────────────────────────


def test_dev_bypass_allows_everything(clean_env):
    clean_env.setenv(AUTH_DISABLED_ENV, "true")
    client = _build_app()
    assert client.post("/api/v1/strategy/start").status_code == 200
    assert client.get("/api/v1/broker/accounts").status_code == 200


def test_dev_bypass_requires_exact_truthy(clean_env):
    clean_env.setenv(AUTH_DISABLED_ENV, "false")
    client = _build_app()
    assert client.post("/api/v1/strategy/start").status_code == 401


# ── main.py registration (source-level, no app import side effects) ──


def test_main_registers_auth_before_cors():
    main_src = (Path(__file__).resolve().parents[1] / "main.py").read_text()
    auth_pos = main_src.find("app.add_middleware(ApiAuthMiddleware)")
    cors_pos = main_src.find("app.add_middleware(\n    CORSMiddleware")
    assert auth_pos != -1, "ApiAuthMiddleware not registered in main.py"
    assert cors_pos != -1, "CORSMiddleware registration not found in main.py"
    # auth must be added BEFORE CORS so CORS is the outermost layer
    assert auth_pos < cors_pos
