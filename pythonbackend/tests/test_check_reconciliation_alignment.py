"""Issue #2 (2026-07-16) — the dashboard reconciliation step must agree with the
authoritative entry gate.

Before: _check_reconciliation counted only IN-FLIGHT orders, so today's terminal (FILLED)
orphan orders read dirty==0 → "Reconciliation clean" on the dashboard, while the
validation tab / submit gate showed RECONCILIATION_REQUIRED. Now it also consults
is_live_entry_blocked_by_reconciliation so all three surfaces agree.
"""
from __future__ import annotations

import pytest

from app.services.live_preparation import _check_reconciliation


def _wire(monkeypatch, *, dirty: int, gate_blocked: bool):
    async def _scan():
        return {"active_count": dirty, "unknown_count": 0, "recon_count": 0}
    monkeypatch.setattr(
        "app.services.live_lifecycle_runtime.scan_in_flight_live_orders", _scan)

    async def _gate(broker, account):
        return gate_blocked
    monkeypatch.setattr(
        "app.adapters.live_reconciliation.is_live_entry_blocked_by_reconciliation", _gate)


@pytest.mark.asyncio
async def test_clean_only_when_no_inflight_and_gate_clear(monkeypatch):
    _wire(monkeypatch, dirty=0, gate_blocked=False)
    ok, recoverable, msg = await _check_reconciliation()
    assert ok is True and "clean" in msg.lower()


@pytest.mark.asyncio
async def test_persisted_block_reported_even_with_no_inflight_orders(monkeypatch):
    """THE FIX: no in-flight orders but the gate blocks (persisted RECONCILIATION_REQUIRED)
    → NOT clean; recoverable (dashboard shows PREPARING, not a degrade)."""
    _wire(monkeypatch, dirty=0, gate_blocked=True)
    ok, recoverable, msg = await _check_reconciliation()
    assert ok is False
    assert recoverable is True
    assert "reconciliation required" in msg.lower()


@pytest.mark.asyncio
async def test_inflight_orders_still_block(monkeypatch):
    _wire(monkeypatch, dirty=2, gate_blocked=False)
    ok, _rec, msg = await _check_reconciliation()
    assert ok is False and "reconciling" in msg.lower()


@pytest.mark.asyncio
async def test_gate_error_fails_closed(monkeypatch):
    async def _scan():
        return {"active_count": 0, "unknown_count": 0, "recon_count": 0}
    monkeypatch.setattr(
        "app.services.live_lifecycle_runtime.scan_in_flight_live_orders", _scan)

    async def _boom(broker, account):
        raise RuntimeError("recon state unreadable")
    monkeypatch.setattr(
        "app.adapters.live_reconciliation.is_live_entry_blocked_by_reconciliation", _boom)

    ok, recoverable, msg = await _check_reconciliation()
    assert ok is False and recoverable is True  # fail-closed, not "clean"
