"""Recommendation #2 — an operator stop must not churn a LIVE session.

RCA 2026-07-16: a POST /strategy/stop while a LIVE S3 position was open, fought by the
orchestrator's ensure_engine_running auto-restart, reset runner state repeatedly around
the open position → ORPHANED trades + RECONCILIATION_REQUIRED + a naked leg.

Fix (Option 1 — guard the stop): while LIVE is the selected mode AND unresolved LIVE
exposure exists, the stop endpoint REFUSES (steer to Emergency Stop, or force=true). No
change to the auto-start path.
"""
from __future__ import annotations

import pytest

from app.routes.strategy_routes import strategy_stop, StopRequest
import app.routes.strategy_routes as sr


class _Runner:  # truthy runner so the handler passes the "engine not running" early-out
    pass


@pytest.fixture
def _wire(monkeypatch):
    """Wire the handler's dependencies. Returns a dict recording whether stop_runner ran."""
    state = {"stopped": False}

    monkeypatch.setattr(sr, "get_runner", lambda idx: _Runner())

    async def _stop(idx, square_off=True, shutdown_reason="CLEAN_STOP"):
        state["stopped"] = True
    monkeypatch.setattr(sr, "stop_runner", _stop)

    def _mode(mode: str):
        monkeypatch.setattr(
            "app.services.execution_orchestrator.get_selected_mode", lambda: mode)

    def _exposure(blocked: bool, reasons=None):
        async def _fn(index):
            return {"blocked": blocked, "reasons": reasons or (["OPEN_LIVE_POSITIONS"] if blocked else []),
                    "evidence": {}}
        monkeypatch.setattr(
            "app.services.live_preparation.unresolved_live_exposure", _fn)

    return {"state": state, "mode": _mode, "exposure": _exposure}


@pytest.mark.asyncio
async def test_live_open_position_stop_rejected(_wire):
    """LIVE + open exposure + stop(no force) → REJECTED; engine NOT stopped."""
    _wire["mode"]("LIVE")
    _wire["exposure"](blocked=True)
    resp = await strategy_stop(StopRequest(index="NIFTY", squareOff=True))
    assert resp["status"] == "rejected"
    assert resp["data"]["engineRunning"] is True
    assert "OPEN_LIVE_POSITIONS" in resp["data"]["reasons"]
    assert _wire["state"]["stopped"] is False, "stop_runner must NOT run when refused"


@pytest.mark.asyncio
async def test_live_flat_stop_allowed(_wire):
    """LIVE + flat (no exposure) → stop proceeds."""
    _wire["mode"]("LIVE")
    _wire["exposure"](blocked=False)
    resp = await strategy_stop(StopRequest(index="NIFTY"))
    assert resp["status"] == "success"
    assert _wire["state"]["stopped"] is True


@pytest.mark.asyncio
async def test_paper_stop_always_allowed(_wire):
    """PAPER selected → guard is off (paper positions are not LIVE exposure)."""
    _wire["mode"]("PAPER")
    _wire["exposure"](blocked=True)  # even if this said blocked, PAPER skips the guard
    resp = await strategy_stop(StopRequest(index="NIFTY"))
    assert resp["status"] == "success"
    assert _wire["state"]["stopped"] is True


@pytest.mark.asyncio
async def test_live_open_position_force_allowed(_wire):
    """LIVE + open exposure + force=true → stop proceeds (audited override)."""
    _wire["mode"]("LIVE")
    _wire["exposure"](blocked=True)
    resp = await strategy_stop(StopRequest(index="NIFTY", force=True))
    assert resp["status"] == "success"
    assert _wire["state"]["stopped"] is True


@pytest.mark.asyncio
async def test_reconciliation_required_is_exposure_and_blocks(_wire):
    """A RECONCILIATION_REQUIRED orphan state is exposure too → stop refused."""
    _wire["mode"]("LIVE")
    _wire["exposure"](blocked=True, reasons=["RECONCILIATION_REQUIRED"])
    resp = await strategy_stop(StopRequest(index="NIFTY"))
    assert resp["status"] == "rejected"
    assert "RECONCILIATION_REQUIRED" in resp["data"]["reasons"]
    assert _wire["state"]["stopped"] is False


@pytest.mark.asyncio
async def test_mode_read_failure_fails_closed_to_guard(monkeypatch, _wire):
    """If Selected Mode is unreadable, fail closed: apply the guard (do not churn)."""
    def _boom():
        raise RuntimeError("mode store unreadable")
    monkeypatch.setattr(
        "app.services.execution_orchestrator.get_selected_mode", _boom)
    _wire["exposure"](blocked=True)
    resp = await strategy_stop(StopRequest(index="NIFTY"))
    assert resp["status"] == "rejected"
    assert _wire["state"]["stopped"] is False


@pytest.mark.asyncio
async def test_engine_not_running_unchanged(monkeypatch):
    """No runner → success early-out, guard never consulted (unchanged behaviour)."""
    monkeypatch.setattr(sr, "get_runner", lambda idx: None)
    resp = await strategy_stop(StopRequest(index="NIFTY"))
    assert resp["status"] == "success"
    assert "not running" in resp["data"]["message"].lower()
