"""POST /api/v1/strategy/request-live — fail-closed LIVE request flow.
Offline; no broker call; no order; default blocked.
"""
from __future__ import annotations

import pathlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import app.routes.strategy_routes as sr
from app.routes.strategy_routes import request_live, RequestLiveBody, REQUEST_LIVE_CONFIRMATION_TEXT

_BACKEND = pathlib.Path(__file__).resolve().parents[1]
_GOOD = REQUEST_LIVE_CONFIRMATION_TEXT


def _body(**kw):
    base = dict(index="NIFTY", requestedMode="LIVE", confirmationText=_GOOD, uiLiveApproved=True)
    base.update(kw)
    return RequestLiveBody(**base)


@pytest.mark.asyncio
async def test_rejects_non_live_mode():
    r = await request_live(_body(requestedMode="PAPER"))
    assert r["status"] == "error" and r["code"] == "BAD_REQUESTED_MODE"


@pytest.mark.asyncio
async def test_rejects_wrong_phrase():
    r = await request_live(_body(confirmationText="i understand"))
    assert r["status"] == "error" and r["code"] == "BAD_CONFIRMATION"


@pytest.mark.asyncio
async def test_rejects_missing_phrase():
    r = await request_live(_body(confirmationText=""))
    assert r["status"] == "error" and r["code"] == "BAD_CONFIRMATION"


@pytest.mark.asyncio
async def test_rejects_no_ui_approval():
    r = await request_live(_body(uiLiveApproved=False))
    assert r["status"] == "error" and r["code"] == "UI_LIVE_NOT_APPROVED"


@pytest.mark.asyncio
async def test_blocked_when_readiness_no_go_default():
    # default readiness = NO-GO (capability False); must block with blockers/evidence
    r = await request_live(_body())
    assert r["status"] == "blocked" and r["code"] == "LIVE_NOT_READY"
    assert len(r["blockers"]) > 0
    assert "evidence" in r and "warnings" in r


@pytest.mark.asyncio
async def test_blocked_does_not_mutate_runner_config():
    fake = SimpleNamespace(config=SimpleNamespace(execution_mode="PAPER"))
    with patch.object(sr, "get_runner", lambda idx: fake):
        r = await request_live(_body())
    assert r["status"] == "blocked"
    assert fake.config.execution_mode == "PAPER", "blocked request must NOT mutate mode"


@pytest.mark.asyncio
async def test_blocked_attempt_is_audited(caplog):
    import logging
    with caplog.at_level(logging.WARNING):
        await request_live(_body())
    assert any("LIVE_REQUEST_ATTEMPT" in m and "BLOCKED" in m for m in caplog.messages)


@pytest.mark.asyncio
async def test_route_makes_no_broker_call_source():
    """The route source contains no broker mutation/order call."""
    src = (_BACKEND / "app/routes/strategy_routes.py").read_text()
    # the request_live function body (between its def and the next @router) has no broker send
    start = src.index("async def request_live(")
    end = src.index("@router.get(\"/trades\")", start)
    body = src[start:end]
    for banned in ("place_order", "cancel_order", "submit_live_order", "submit_manual_test_limit_order",
                   "_KITE_PLACE_ORDER_URL", ".post(", "fetch_quotes"):
        assert banned not in body, f"request_live must not reference {banned}"


@pytest.mark.asyncio
async def test_mocked_all_green_approves_mode_no_order():
    fake = SimpleNamespace(config=SimpleNamespace(execution_mode="PAPER"))

    async def _ready(*, ui_live_approved=False):
        return {"strategyRunnerLiveAllowed": True, "blockers": [], "warnings": [], "evidence": {}}

    sent = []
    with patch("app.services.live_readiness.evaluate_live_readiness", _ready), \
         patch.object(sr, "get_runner", lambda idx: fake), \
         patch("app.services.live_execution_service.submit_live_order",
               lambda *a, **k: sent.append(1)):
        r = await request_live(_body())
    assert r["status"] == "success" and r["mode"] == "LIVE"
    assert fake.config.execution_mode == "LIVE"   # backend-owned transition
    assert sent == [], "approving mode must NOT place any order"


def test_production_capability_false_blocks():
    from app.adapters import zerodha_live_adapter as zla
    assert zla.LIVE_SEND_CAPABILITY_IMPLEMENTED is False


def test_config_and_routing_still_block_live():
    s = (_BACKEND / "app/routes/strategy_routes.py").read_text()
    assert "LIVE_MODE_BLOCKED_BY_BROKER_REGISTRY" in s
    reg = (_BACKEND / "app/services/broker_registry.py").read_text()
    assert 'mode == "LIVE"' in reg and "LIVE_BLOCKED_REASON" in reg
