"""End-to-end proof of the 2026-07-17 root-cause fix's CONSEQUENCE (not just the decision):

During SOFT technical degradation (market-data/day-open not fresh) WITH an open LIVE
position, the orchestrator keeps capability/arm ARMED (see _standdown_decision →
DEFER_OPEN_POSITION). This test proves what that buys at the readiness gates that
ExecutionService actually consults:

  * ARMED  → EXIT is transmittable (evaluate_exit_readiness / _exit_readiness_ok = ready)
             AND a new ENTRY is still BLOCKED (evaluate_live_readiness, soft not-ready).
  * DISARMED (what an unconditional stand-down would do) → EXIT is TRAPPED (the bug).
  * HARD failure (kill switch) → EXIT blocked too — genuine safety, unchanged.

Drives the real readiness code with the arm/capability/kill-switch/session reads patched.
"""
from __future__ import annotations

import types

import pytest

from app.services.live_readiness import evaluate_exit_readiness, evaluate_live_readiness
from app.services.execution_service import ExecutionService


def _patch(monkeypatch, *, armed, capability, mutation, engaged):
    monkeypatch.setattr("app.services.live_execution_arm.is_execution_armed", lambda: armed)
    monkeypatch.setattr("app.services.live_capability.is_capability_enabled", lambda: capability)
    monkeypatch.setattr("app.adapters.live_kill_switch.is_broker_mutation_allowed",
                        lambda: (mutation, None if mutation else "KILL_SWITCH"))
    monkeypatch.setattr("app.adapters.live_kill_switch.is_engaged", lambda: engaged)
    monkeypatch.setattr("app.adapters.zerodha_live_adapter.is_live_execution_available", lambda: True)
    # Hermetic: readiness scans in-flight live_orders from the DB — stub it so these gate
    # tests need no DB (they assert transmit-gate logic, not order counts).
    async def _empty_scan():
        return {"active_count": 0, "unknown_count": 0, "recon_count": 0}
    monkeypatch.setattr("app.services.live_lifecycle_runtime.scan_in_flight_live_orders", _empty_scan)


_SESSION = dict(token_valid=True, broker_session_ready=True, broker_validation_recent=True)


# ── ARMED (DEFER_OPEN_POSITION): exit transmittable, entry blocked ───────────
@pytest.mark.asyncio
async def test_soft_degradation_armed_exit_ready(monkeypatch):
    _patch(monkeypatch, armed=True, capability=True, mutation=True, engaged=False)
    v = await evaluate_exit_readiness(**_SESSION)
    assert v["exitReady"] is True and v["blockers"] == []


@pytest.mark.asyncio
async def test_soft_degradation_entry_still_blocked(monkeypatch):
    _patch(monkeypatch, armed=True, capability=True, mutation=True, engaged=False)
    # Soft not-ready: market data / day-open are False → a NEW entry must stay blocked
    # even though capability/arm are armed (so exits can transmit).
    v = await evaluate_live_readiness(static_ipv4_ok=True, market_data_fresh=False,
                                      day_open_ok=False, **_SESSION)
    assert v["strategyRunnerLiveAllowed"] is False


@pytest.mark.asyncio
async def test_execution_service_exit_gate_delegates_to_evaluate(monkeypatch):
    # ExecutionService.execute_exit / resolve_stuck_exit_leg consult _exit_readiness_ok,
    # which forwards evaluate_exit_readiness's verdict verbatim (the gate above proves the
    # verdict; this proves ExecutionService is wired to it and does not re-implement it).
    async def _ready(**k):
        return {"exitReady": True, "blockers": []}
    monkeypatch.setattr("app.services.live_readiness.evaluate_exit_readiness", _ready)
    svc = ExecutionService(types.SimpleNamespace())
    assert await svc._exit_readiness_ok() == (True, [])

    async def _blocked(**k):
        return {"exitReady": False, "blockers": ["EXIT_NOT_ARMED"]}
    monkeypatch.setattr("app.services.live_readiness.evaluate_exit_readiness", _blocked)
    ok, b = await svc._exit_readiness_ok()
    assert ok is False and "EXIT_NOT_ARMED" in b


# ── DISARMED (unconditional stand-down = the bug): exit trapped ──────────────
@pytest.mark.asyncio
async def test_disarmed_traps_exit(monkeypatch):
    _patch(monkeypatch, armed=False, capability=False, mutation=False, engaged=False)
    v = await evaluate_exit_readiness(**_SESSION)
    assert v["exitReady"] is False
    assert "EXIT_NOT_ARMED" in v["blockers"] or "EXIT_SEND_GATE_BLOCKED" in v["blockers"]


# ── HARD failure (kill switch): exit blocked too — genuine safety, UNCHANGED ─
@pytest.mark.asyncio
async def test_hard_failure_kill_switch_blocks_exit(monkeypatch):
    _patch(monkeypatch, armed=True, capability=True, mutation=False, engaged=True)
    v = await evaluate_exit_readiness(**_SESSION)
    assert v["exitReady"] is False
    assert "EXIT_SEND_GATE_BLOCKED" in v["blockers"]
