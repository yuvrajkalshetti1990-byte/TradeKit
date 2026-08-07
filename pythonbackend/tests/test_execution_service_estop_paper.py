"""Emergency Stop is a mode-agnostic ENTRY freeze (PAPER + LIVE).

Before this change the E-Stop check sat BELOW the PAPER return in
``ExecutionService.execute_entry``, so E-Stop was a LIVE-entry freeze only: with a
stop engaged in PAPER, candle-signal entries and market-open forced entries kept
opening paper trades. These tests pin the corrected contract:

  * E-Stop blocks a PAPER entry with an explicit EMERGENCY_STOP reason;
  * it blocks the market-open FORCED entry too (``is_forced_entry=True``);
  * it NEVER blocks an exit, in either mode — an engaged stop must not trap a position;
  * with E-Stop clear, the PAPER path is byte-identical pass-through;
  * a state-read fault fails CLOSED (blocks), matching _emergency_stopped();
  * the check stays ABOVE the mode branch (ordering regression guard).

Offline; no broker call; no real order.
"""
from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

from app.services.execution_service import ExecutionService


class _RecPaper:
    def __init__(self):
        self.opened = []
        self.closed = []

    async def open_strategy_trade(self, **kw):
        self.opened.append(kw)
        from app.adapters.models import OrderResult
        return OrderResult(accepted=True, order_id="T1", raw={})

    async def close_strategy_trade(self, **kw):
        self.closed.append(kw)
        from app.adapters.models import OrderResult
        return OrderResult(accepted=True, order_id="T1", raw={})


class _LiveSend:
    def __init__(self):
        self.calls = []

    async def place_order(self, req):
        self.calls.append(req)
        return {"accepted": True, "status": "ACKNOWLEDGED", "brokerOrderId": "Z"}

    async def cancel_order(self, boid):
        self.calls.append(("cancel", boid))
        return {"cancelled": True}


def _runner():
    strike = SimpleNamespace(strike_price=24000.0, ce_close=210.0, pe_close=190.0, is_long=True)
    cfg = SimpleNamespace(execution_mode="PAPER", index=SimpleNamespace(value="NIFTY"),
                          expiry_yy=26, expiry_mm=6, expiry_dd=23,
                          short=SimpleNamespace(lots=2), long=SimpleNamespace(lots=6),
                          index_config=SimpleNamespace(lot_size=65))
    return SimpleNamespace(config=cfg, paper_execution_adapter=_RecPaper(), strikes={"S3": strike})


_ENTRY_KW = dict(label="S3", direction=SimpleNamespace(value="LONG"), signal=None, source=None,
                 current_time="2026-06-17T10:00:00", effective_price=70.0, bar=None,
                 regime_str="X", mode_str="Y", t_type="Z")

_EXIT_KW = dict(trade_id="T1", label="S3", exit_price=80.0,
                exit_time="2026-06-17T11:00:00", exit_reason=None)


def _svc(monkeypatch, *, mode: str, estopped: bool):
    monkeypatch.setattr("app.services.execution_orchestrator.get_selected_mode", lambda: mode)
    monkeypatch.setattr("app.services.execution_orchestrator.is_emergency_stopped",
                        lambda: estopped)
    paper, live = _RecPaper(), _LiveSend()
    runner = _runner()
    runner.paper_execution_adapter = paper
    return ExecutionService(runner, live_send_adapter=live), paper, live


# ── The bug this change fixes ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_estop_blocks_paper_entry(monkeypatch):
    svc, paper, live = _svc(monkeypatch, mode="PAPER", estopped=True)
    r = await svc.execute_entry(**_ENTRY_KW)
    assert r.accepted is False
    assert r.error_code == "EMERGENCY_STOP"
    assert paper.opened == [], "PAPER entry must not reach the adapter under E-Stop"
    assert live.calls == []


@pytest.mark.asyncio
async def test_estop_blocks_paper_forced_market_open_entry(monkeypatch):
    # MarketOpenEntryService routes through _execute_entry → ExecutionService, so the
    # forced 09:15 entry is covered by the same gate with no extra code.
    svc, paper, _ = _svc(monkeypatch, mode="PAPER", estopped=True)
    r = await svc.execute_entry(is_forced_entry=True, **_ENTRY_KW)
    assert r.accepted is False and r.error_code == "EMERGENCY_STOP"
    assert paper.opened == []


# ── Exits are never gated (in either mode) ───────────────────────────────────

@pytest.mark.asyncio
async def test_estop_never_blocks_paper_exit(monkeypatch):
    svc, paper, _ = _svc(monkeypatch, mode="PAPER", estopped=True)
    r = await svc.execute_exit(**_EXIT_KW)
    assert r.accepted is True
    assert len(paper.closed) == 1, "an engaged stop must never trap an open position"


def test_execute_exit_has_no_emergency_gate():
    src = inspect.getsource(ExecutionService.execute_exit)
    assert "_emergency_stopped" not in src, (
        "execute_exit must stay ungated so positions can always be flattened"
    )


# ── No regression when the stop is clear ─────────────────────────────────────

@pytest.mark.asyncio
async def test_estop_clear_paper_passthrough_unchanged(monkeypatch):
    svc, paper, live = _svc(monkeypatch, mode="PAPER", estopped=False)
    r = await svc.execute_entry(**_ENTRY_KW)
    assert r.accepted is True and live.calls == []
    assert len(paper.opened) == 1
    # is_forced_entry is popped at the boundary and never forwarded to the PAPER adapter.
    assert paper.opened[0] == _ENTRY_KW


@pytest.mark.asyncio
async def test_estop_clear_paper_passthrough_drops_forced_flag(monkeypatch):
    svc, paper, _ = _svc(monkeypatch, mode="PAPER", estopped=False)
    await svc.execute_entry(is_forced_entry=True, **_ENTRY_KW)
    assert paper.opened == [_ENTRY_KW]


# ── Fail-closed + ordering guard ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_estop_read_fault_fails_closed_on_paper(monkeypatch):
    def _boom():
        raise RuntimeError("orchestrator state unreadable")

    monkeypatch.setattr("app.services.execution_orchestrator.get_selected_mode", lambda: "PAPER")
    monkeypatch.setattr("app.services.execution_orchestrator.is_emergency_stopped", _boom)
    runner = _runner()
    paper = runner.paper_execution_adapter
    svc = ExecutionService(runner, live_send_adapter=_LiveSend())
    r = await svc.execute_entry(**_ENTRY_KW)
    assert r.accepted is False and r.error_code == "EMERGENCY_STOP"
    assert paper.opened == []


def test_estop_check_precedes_mode_branch():
    """Ordering regression guard — the exact defect being fixed.

    While `_emergency_stopped()` sat below the PAPER return, E-Stop silently had no
    effect on PAPER. Pin the order so a future refactor cannot reintroduce it.
    """
    src = inspect.getsource(ExecutionService.execute_entry)
    estop_at = src.index("self._emergency_stopped()")
    paper_at = src.index("paper_execution_adapter.open_strategy_trade")
    assert estop_at < paper_at, (
        "Emergency Stop must be evaluated BEFORE the PAPER/LIVE branch, "
        "otherwise PAPER entries bypass the freeze"
    )
