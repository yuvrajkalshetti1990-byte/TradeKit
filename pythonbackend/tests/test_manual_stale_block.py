"""Phase 1 — manual/QTP PAPER entry is blocked (409 TICK_STALE) when the selected
strike's ticks are stale. Same freshness authority as strategy entries.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.routes.manual_trade_routes as mtr  # noqa: E402
import db.manual_models as mm  # noqa: E402
from app.strategy.types import StrikeLabel  # noqa: E402


def _patch_common(monkeypatch, *, frozen):
    monkeypatch.setattr(mtr, "_is_market_session", lambda: True)

    async def _no_halt(idx):
        return {"scopes": {"account": {"halted": False}}}
    monkeypatch.setattr(mm, "load_mtm_state", _no_halt)

    runner = SimpleNamespace(
        state=SimpleNamespace(engine_running=True),
        strikes={StrikeLabel.S3: object()},
        _trading_frozen_for=lambda label, now=None: frozen,
    )
    monkeypatch.setattr(mtr, "get_runner", lambda idx: runner)
    return runner


@pytest.mark.asyncio
async def test_manual_entry_blocked_when_strike_stale(monkeypatch):
    _patch_common(monkeypatch, frozen=True)
    req = mtr.ManualEntryRequest(index="NIFTY", label="S3", direction="LONG",
                                 source="QTP", price_mode="MARKET")
    with pytest.raises(HTTPException) as ei:
        await mtr.create_manual_entry(req)
    assert ei.value.status_code == 409
    assert "TICK_STALE" in str(ei.value.detail)


@pytest.mark.asyncio
async def test_manual_entry_passes_gate_when_fresh(monkeypatch):
    """When fresh, the stale gate must NOT raise 409 — it proceeds (and may fail later
    on price resolution, which is a DIFFERENT error). We only assert it is not the
    409 TICK_STALE block."""
    _patch_common(monkeypatch, frozen=False)
    req = mtr.ManualEntryRequest(index="NIFTY", label="S3", direction="LONG",
                                 source="QTP", price_mode="MARKET")
    try:
        await mtr.create_manual_entry(req)
    except HTTPException as exc:
        assert not (exc.status_code == 409 and "TICK_STALE" in str(exc.detail))
