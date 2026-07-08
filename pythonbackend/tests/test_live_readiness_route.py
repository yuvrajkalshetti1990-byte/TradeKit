"""Read-only LIVE readiness route (Option A). Offline; no broker call; no mutation."""
from __future__ import annotations

import pathlib

import pytest

_BACKEND = pathlib.Path(__file__).resolve().parents[1]


@pytest.mark.asyncio
async def test_readiness_route_default_no_go():
    from app.routes.live_readiness_routes import live_readiness
    r = await live_readiness()
    assert r["status"] == "success"
    d = r["data"]
    # default NO-GO
    assert d["liveReady"] is False
    assert d["strategyRunnerLiveAllowed"] is False
    # structured fields present
    for k in ("blockers", "warnings", "evidence", "killSwitchEngaged",
              "capabilityImplemented", "liveEnvEnabled", "manualCliAllowed", "executionMode"):
        assert k in d, f"missing field {k}"
    # LIVE-12: capability is runtime; default-safe NO-GO is the disarmed host + kill switch.
    assert d["executionArmed"] is False
    assert d["killSwitchEngaged"] is True
    assert d["executionMode"] == "PAPER"
    assert len(d["blockers"]) > 0


def test_readiness_route_is_read_only_source():
    """The route module performs no mutation / broker call."""
    src = (_BACKEND / "app/routes/live_readiness_routes.py").read_text()
    assert ".post(" not in src and ".put(" not in src and ".delete(" not in src.lower()
    assert "place_order" not in src and "cancel_order" not in src
    assert "execution_mode =" not in src  # never sets mode
    # only a GET route is defined
    assert "@router.get(" in src
    assert "@router.post(" not in src and "@router.put(" not in src


def test_no_public_live_submit_cancel_modify_route():
    """No route file exposes a live submit/cancel/modify endpoint."""
    routes_dir = _BACKEND / "app" / "routes"
    for p in routes_dir.glob("*.py"):
        src = p.read_text()
        # No route may place/cancel/modify a real broker order. (The fail-closed
        # request-live CONTROL-PLANE route is allowed — it places no order; it is
        # covered by test_request_live_route.py.)
        assert "submit_manual_test_limit_order" not in src, f"{p.name}"
        assert "_KITE_PLACE_ORDER_URL" not in src, f"{p.name}"


def test_strategy_config_still_blocks_live():
    src = (_BACKEND / "app/routes/strategy_routes.py").read_text()
    assert "LIVE_MODE_BLOCKED_BY_BROKER_REGISTRY" in src


def test_broker_routing_still_blocks_live():
    src = (_BACKEND / "app/services/broker_registry.py").read_text()
    assert 'mode == "LIVE"' in src and "LIVE_BLOCKED_REASON" in src


def test_status_execution_mode_is_backend_sourced_not_hardcoded_live():
    # Phase 8: snapshot assembly moved to services/snapshot_service (thin routes)
    src = (_BACKEND / "app/services/snapshot_service.py").read_text()
    # live runner path reads execution_mode from config (default PAPER), never hardcodes LIVE
    assert 'getattr(runner.config, "execution_mode", "PAPER")' in src
    assert '"executionMode":          "LIVE"' not in src
