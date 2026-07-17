"""Detection half of the bounded exit lifecycle — live_fill_bridge decides WHEN a leg is
stuck (non-terminal past the timeout) and delegates the corrective action to ExecutionService
(the single execution boundary). Never books on a stuck leg; guarded against the 4s poller
double-firing. Offline via patched fill-summary + a fake ExecutionService.
"""
from __future__ import annotations

import types
from datetime import datetime, timedelta, timezone

import pytest

import app.services.live_fill_bridge as bridge


def _afn(fn):
    async def _inner(*a, **k):
        return fn(*a, **k)
    return _inner


def _iso(sec_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=sec_ago)).isoformat()


@pytest.fixture(autouse=True)
def _wire(monkeypatch):
    bridge._stuck_leg_inflight.clear()
    calls = {"resolved": []}

    class _FakeSvc:
        async def resolve_stuck_exit_leg(self, trade, leg):
            calls["resolved"].append(leg["id"])
            return {"action": "repriced"}

    # the runner owns the single ExecutionService instance (the execution boundary)
    calls["runner"] = types.SimpleNamespace(execution_service=_FakeSvc())
    return calls


def _set_summary(monkeypatch, status):
    monkeypatch.setattr("app.services.live_fill_pnl.live_order_fill_summary",
                        _afn(lambda oid: {"status": status}))


# ── A1 fresh leg (age < timeout) → no action ─────────────────────────────────
@pytest.mark.asyncio
async def test_a1_fresh_leg_not_recovered(monkeypatch, _wire):
    _set_summary(monkeypatch, "ACKNOWLEDGED")
    exits = [{"id": "LO1", "created_at": _iso(3)}]        # 3s old
    acted = await bridge._recover_stuck_exit_legs(_wire['runner'], _trade(), exits)
    assert acted == [] and _wire["resolved"] == []


# ── A2 stuck leg (age > timeout, not filled) → resolve called once ───────────
@pytest.mark.asyncio
async def test_a2_stuck_leg_recovered_once(monkeypatch, _wire):
    _set_summary(monkeypatch, "ACKNOWLEDGED")
    exits = [{"id": "LO1", "created_at": _iso(60)}]       # 60s old
    acted = await bridge._recover_stuck_exit_legs(_wire['runner'], _trade(), exits)
    assert _wire["resolved"] == ["LO1"]
    assert acted == ["stuck_exit:repriced"]


# ── A3 filled leg → never recovered ──────────────────────────────────────────
@pytest.mark.asyncio
async def test_a3_filled_leg_skipped(monkeypatch, _wire):
    _set_summary(monkeypatch, "FILLED")
    exits = [{"id": "LO1", "created_at": _iso(60)}]
    acted = await bridge._recover_stuck_exit_legs(_wire['runner'], _trade(), exits)
    assert acted == [] and _wire["resolved"] == []


# ── A4 in-progress guard → a concurrent poller tick does not double-fire ─────
@pytest.mark.asyncio
async def test_a4_inflight_guard_prevents_double_fire(monkeypatch, _wire):
    _set_summary(monkeypatch, "ACKNOWLEDGED")
    bridge._stuck_leg_inflight.add("LO1")                 # a prior cycle is mid-flight
    exits = [{"id": "LO1", "created_at": _iso(60)}]
    acted = await bridge._recover_stuck_exit_legs(_wire['runner'], _trade(), exits)
    assert acted == [] and _wire["resolved"] == []


def _trade():
    return types.SimpleNamespace(trade_id="T1", strike_label="S3")
