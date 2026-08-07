"""Engine lifecycle ⟂ execution routing (two independent concerns; NO third mode).

Verifies:
  * execution routing is exactly PAPER | LIVE, decided ONLY at the routing boundary;
  * routing follows the operator's SELECTED mode (readiness is a status, never a router);
  * selecting PAPER routes only paper orders;
  * selecting LIVE routes only live orders — a not-ready LIVE entry is REJECTED with an
    explicit reason, NEVER silently downgraded to the paper adapter;
  * engine warmup (AutoStartEngine in auto_schedule) is independent of execution
    routing — the auto-start decision does not read the orchestrator's selected mode.
Offline; no broker call; no real order.
"""
from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

from app.services.execution_service import ExecutionService


class _RecPaper:
    def __init__(self): self.opened = []; self.closed = []
    async def open_strategy_trade(self, **kw):
        self.opened.append(kw)
        from app.adapters.models import OrderResult
        return OrderResult(accepted=True, order_id="T1", raw={})
    async def close_strategy_trade(self, **kw):
        self.closed.append(kw)
        from app.adapters.models import OrderResult
        return OrderResult(accepted=True, order_id="T1", raw={})


class _LiveSend:
    def __init__(self): self.calls = []
    async def place_order(self, req): self.calls.append(req); return {"accepted": True, "status": "ACKNOWLEDGED", "brokerOrderId": "Z"}
    async def cancel_order(self, boid): self.calls.append(("cancel", boid)); return {"cancelled": True}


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


@pytest.mark.asyncio
async def test_paper_routes_paper_only(monkeypatch):
    monkeypatch.setattr("app.services.execution_orchestrator.get_selected_mode", lambda: "PAPER")
    # E-Stop now gates PAPER too (it is evaluated above the mode branch), so stub it
    # explicitly rather than letting this test read real on-disk orchestrator state.
    monkeypatch.setattr("app.services.execution_orchestrator.is_emergency_stopped", lambda: False)
    paper, live = _RecPaper(), _LiveSend()
    runner = _runner(); runner.paper_execution_adapter = paper
    svc = ExecutionService(runner, live_send_adapter=live)
    r = await svc.execute_entry(**_ENTRY_KW)
    assert r.accepted is True and len(paper.opened) == 1 and live.calls == []


@pytest.mark.asyncio
async def test_live_routes_live_only_never_paper(monkeypatch):
    # SELECTED LIVE → the live path is taken (and blocked by the readiness gate here),
    # but the PAPER adapter is NEVER touched. Proves routing follows SELECTED mode and a
    # not-ready LIVE entry is REJECTED, never silently downgraded to PAPER.
    monkeypatch.setattr("app.services.execution_orchestrator.get_selected_mode", lambda: "LIVE")
    monkeypatch.setattr("app.services.execution_orchestrator.is_emergency_stopped", lambda: False)
    paper, live = _RecPaper(), _LiveSend()
    runner = _runner(); runner.paper_execution_adapter = paper
    svc = ExecutionService(runner, live_send_adapter=live)
    r = await svc.execute_entry(**_ENTRY_KW)
    assert paper.opened == []                          # never routed paper
    assert r.accepted is False and r.error_code == "LIVE_NOT_READY"   # went to the live path


@pytest.mark.asyncio
async def test_emergency_stop_freezes_live_entry_never_paper(monkeypatch):
    # SELECTED LIVE + Emergency Stop → new LIVE entry is REJECTED with EMERGENCY_STOP,
    # and the PAPER adapter is NEVER touched (no silent downgrade).
    monkeypatch.setattr("app.services.execution_orchestrator.get_selected_mode", lambda: "LIVE")
    monkeypatch.setattr("app.services.execution_orchestrator.is_emergency_stopped", lambda: True)
    paper, live = _RecPaper(), _LiveSend()
    runner = _runner(); runner.paper_execution_adapter = paper
    svc = ExecutionService(runner, live_send_adapter=live)
    r = await svc.execute_entry(**_ENTRY_KW)
    assert paper.opened == [] and live.calls == []
    assert r.accepted is False and r.error_code == "EMERGENCY_STOP"


def test_routing_is_exactly_two_states():
    # No third routing mode anywhere in the boundary or the orchestrator.
    import app.services.execution_service as es
    import app.services.execution_orchestrator as orch
    assert orch._VALID_MODES == ("PAPER", "LIVE")
    for banned in ("OBSERVE", "PREVIEW", "DISABLED"):
        assert banned not in inspect.getsource(es.ExecutionService.execute_entry)
        assert banned not in inspect.getsource(es.ExecutionService.execute_exit)


def test_engine_autostart_is_independent_of_execution_routing():
    # AutoStartEngine (auto_schedule.run_tick) must NOT base the warmup/auto-start
    # decision on the orchestrator's selected execution mode — engine lifecycle is a
    # separate concern. Structural proof: run_tick reads no routing-mode source.
    import app.services.auto_schedule as sched
    src = inspect.getsource(sched.run_tick)
    assert "get_selected_mode" not in src
    assert "selectedMode" not in src
    # The renamed engine-lifecycle setting drives it (not a paper/live concept).
    assert "autoStartEngineEnabled" in src


def test_autostart_setting_renamed_with_back_compat():
    import app.services.automation_settings as a
    assert "autoStartEngineEnabled" in a.DEFAULTS and "autoStartEngineTimeIst" in a.DEFAULTS
    assert "autoStartPaperEngineEnabled" not in a.DEFAULTS
    # Old key still accepted (alias) so existing configs keep working.
    out = a.validate_settings({"autoStartPaperEngineEnabled": False})
    assert out["autoStartEngineEnabled"] is False
