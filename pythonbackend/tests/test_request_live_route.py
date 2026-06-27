"""POST /api/v1/strategy/request-live — LIVE-13 consolidated shim.

The former heavily-gated request-live flow (confirmation phrase + uiLiveApproved +
fresh readiness) was REPLACED by automatic orchestration. This route is now a thin,
backward-compatible shim that delegates to the single selected-mode authority
(``execution_orchestrator``). These tests verify the new contract: it records the
SELECTED mode via the orchestrator, places no order, and keeps the legacy
PUT /config + broker-registry LIVE blocks intact. Offline; no broker call.
"""
from __future__ import annotations

import pathlib
from unittest.mock import patch

import pytest

import app.routes.strategy_routes as sr
from app.routes.strategy_routes import request_live, RequestLiveBody
from app.services import execution_orchestrator as orch

_BACKEND = pathlib.Path(__file__).resolve().parents[1]


def _body(**kw):
    base = dict(index="NIFTY", requestedMode="LIVE")
    base.update(kw)
    return RequestLiveBody(**base)


@pytest.fixture(autouse=True)
def _isolate_orchestrator(tmp_path, monkeypatch):
    # No disk writes / no real evaluation side effects.
    monkeypatch.setattr(orch, "_store_path", lambda: tmp_path / "exec_orch.json")
    orch.reset_for_tests()

    async def _noop_eval(index=None):
        return orch.get_state()

    monkeypatch.setattr(orch, "evaluate", _noop_eval)
    yield
    orch.reset_for_tests()


@pytest.mark.asyncio
async def test_rejects_bad_mode():
    r = await request_live(_body(requestedMode="BOGUS"))
    assert r["status"] == "error" and r["code"] == "BAD_REQUESTED_MODE"


@pytest.mark.asyncio
async def test_live_delegates_to_orchestrator_selected_mode():
    r = await request_live(_body(requestedMode="LIVE"))
    assert r["status"] == "success" and r["mode"] == "LIVE"
    # Recorded as the operator's SELECTED mode (single source of truth).
    assert orch.get_selected_mode() == "LIVE"
    # Effective mode is NOT flipped to LIVE by the route — that is decided by the
    # orchestrator's health evaluation. The route only records intent.
    assert "data" in r and r["data"]["selectedMode"] == "LIVE"


@pytest.mark.asyncio
async def test_paper_delegates_to_orchestrator():
    r = await request_live(_body(requestedMode="PAPER"))
    assert r["status"] == "success" and r["mode"] == "PAPER"
    assert orch.get_selected_mode() == "PAPER"


@pytest.mark.asyncio
async def test_no_confirmation_phrase_required():
    # The shim ignores confirmationText/uiLiveApproved entirely (they are gone from
    # the operator flow). Omitting them must still succeed.
    r = await request_live(RequestLiveBody(index="NIFTY", requestedMode="LIVE"))
    assert r["status"] == "success" and r["mode"] == "LIVE"


@pytest.mark.asyncio
async def test_route_makes_no_broker_call_source():
    """The request_live function body contains no broker mutation/order call."""
    src = (_BACKEND / "app/routes/strategy_routes.py").read_text()
    start = src.index("async def request_live(")
    end = src.index('@router.get("/trades")', start)
    body = src[start:end]
    for banned in ("place_order", "cancel_order", "submit_live_order",
                   "submit_manual_test_limit_order", "_KITE_PLACE_ORDER_URL", "fetch_quotes"):
        assert banned not in body, f"request_live must not reference {banned}"


def test_production_capability_false_blocks_by_default():
    # The send backstop remains fail-closed by default (capability/arm default OFF):
    # the orchestrator is the ONLY thing that may arm them, and only when healthy.
    from app.adapters import zerodha_live_adapter as zla
    assert zla.live_send_allowed() is False


def test_config_and_routing_still_block_live_from_settings():
    # LIVE can still never be enabled from Strategy Settings (PUT /config) or the
    # generic broker-routing update — only via the orchestrator selected-mode path.
    s = (_BACKEND / "app/routes/strategy_routes.py").read_text()
    assert "LIVE_MODE_BLOCKED_BY_BROKER_REGISTRY" in s
    reg = (_BACKEND / "app/services/broker_registry.py").read_text()
    assert 'mode == "LIVE"' in reg and "LIVE_BLOCKED_REASON" in reg
