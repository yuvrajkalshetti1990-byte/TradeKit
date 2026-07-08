"""StrategyRunner LIVE wiring via ExecutionService — PAPER unchanged; LIVE
dormant/fail-closed behind the readiness gate + guarded boundary. Offline; no
real broker call; no mutation.
"""
from __future__ import annotations

import pathlib
from types import SimpleNamespace

import pytest
import pytest_asyncio

from app.services.execution_service import ExecutionService
from app.adapters import zerodha_live_adapter as zla
from app.adapters import live_kill_switch as ks
from app.adapters import broker_rate_limit as rl
from app.adapters import zerodha_resolver as zr
from app.adapters.models import OrderResult

_BACKEND = pathlib.Path(__file__).resolve().parents[1]
_FIXTURE_MASTER = _BACKEND / "tests" / "fixtures" / "zerodha_instruments_min.csv"


def _use_fixture_master(monkeypatch):
    """Point the Zerodha resolver at the minimal fixture master (LIVE-7A T2B)."""
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", _FIXTURE_MASTER)


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "srlive.db")
    await dbase.init_db()
    from app.adapters.live_reconciliation import mark_reconciliation_clean
    await mark_reconciliation_clean()
    # LIVE-9A: safe risk limits so the runtime risk gate passes for ENTRY submits.
    # Isolate the persisted store to an absent temp file so these env limits are the
    # authority (store > env would otherwise let a developer-machine config block).
    from app.services import live_risk_config as _lrc
    monkeypatch.setattr(_lrc, "_store_path", lambda: tmp_path / "live_risk_config.json")
    for _v, _x in (("LIVE_DAILY_MTM_LIMIT", "100000"), ("LIVE_DAILY_LOSS_LIMIT", "100000"),
                   ("LIVE_MAX_LOTS_PER_ORDER", "10"), ("LIVE_MAX_OPEN_LIVE_ORDERS", "10")):
        monkeypatch.setenv(_v, _x)
    return dbase


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.delenv(ks.KILL_SWITCH_ENV_VAR, raising=False)
    ks.reset_for_tests()
    rl.reset_all_limiters()
    yield
    ks.reset_for_tests()
    rl.reset_all_limiters()


@pytest.fixture
def force_live(monkeypatch):
    """Routing follows the operator's SELECTED mode (single execution authority), not
    config.execution_mode or the effective readiness signal. Force SELECTED LIVE (and
    clear Emergency Stop) so the LIVE branch of ExecutionService is exercised."""
    monkeypatch.setattr("app.services.execution_orchestrator.get_selected_mode", lambda: "LIVE")
    monkeypatch.setattr("app.services.execution_orchestrator.is_emergency_stopped", lambda: False)


class _RecPaperAdapter:
    def __init__(self): self.opened = []; self.closed = []
    async def open_strategy_trade(self, **kw): self.opened.append(kw); return OrderResult(accepted=True, order_id="T1", raw={"x": 1})
    async def close_strategy_trade(self, **kw): self.closed.append(kw); return OrderResult(accepted=True, order_id="T1", raw={"x": 1})


class _LiveSendAdapter:
    def __init__(self): self.calls = []
    async def place_order(self, req): self.calls.append(("place", req)); return {"brokerOrderId": "Z9"}
    async def cancel_order(self, boid): self.calls.append(("cancel", boid)); return {"cancelled": True}


def _runner(mode="PAPER", paper=None, live_send=None):
    # Full strike + config so the LIVE-7A T2B two-leg resolver builder can run
    # (strike_price + per-leg LTP; expiry/lots/lot_size from config). Strike 24000
    # NIFTY matches the fixture master rows.
    strike = SimpleNamespace(strike_price=24000.0, ce_close=210.0, pe_close=190.0,
                             is_long=True)
    cfg = SimpleNamespace(
        execution_mode=mode,
        index=SimpleNamespace(value="NIFTY"),
        expiry_yy=26, expiry_mm=6, expiry_dd=23,
        short=SimpleNamespace(lots=2), long=SimpleNamespace(lots=6),
        index_config=SimpleNamespace(lot_size=65),
    )
    r = SimpleNamespace(config=cfg, paper_execution_adapter=paper or _RecPaperAdapter(),
                        strikes={"S3": strike})
    return r


_ENTRY_KW = dict(label="S3", direction=SimpleNamespace(value="LONG"), signal=None,
                 source=None, current_time="2026-06-17T10:00:00", effective_price=70.0,
                 bar=None, regime_str="X", mode_str="Y", t_type="Z")
_EXIT_KW = dict(trade_id="T1", label="S3", exit_price=72.0, exit_time="2026-06-17T10:05:00",
                exit_reason="SIGNAL", source=None)


# ── PAPER unchanged ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_paper_entry_delegates_unchanged():
    paper = _RecPaperAdapter()
    svc = ExecutionService(_runner("PAPER", paper))
    r = await svc.execute_entry(**_ENTRY_KW)
    assert r.accepted is True and len(paper.opened) == 1 and paper.opened[0] == _ENTRY_KW


@pytest.mark.asyncio
async def test_paper_exit_delegates_unchanged():
    paper = _RecPaperAdapter()
    svc = ExecutionService(_runner("PAPER", paper))
    r = await svc.execute_exit(**_EXIT_KW)
    assert r.accepted is True and len(paper.closed) == 1 and paper.closed[0] == _EXIT_KW


# ── LIVE blocked by default (readiness NO-GO) ────────────────────────────────

@pytest.mark.asyncio
async def test_live_entry_blocked_gates_off(db_ready, force_live):
    paper = _RecPaperAdapter()
    live = _LiveSendAdapter()
    svc = ExecutionService(_runner("LIVE", paper, live), live_send_adapter=live)
    r = await svc.execute_entry(**_ENTRY_KW)
    assert r.accepted is False and r.error_code == "LIVE_NOT_READY"
    assert paper.opened == [] and live.calls == []


@pytest.mark.asyncio
async def test_live_entry_blocked_kill_switch_after_readiness(db_ready, monkeypatch, force_live):
    # readiness forced allowed → exercise the guarded boundary; kill switch blocks send
    async def _ready(**kw): return {"strategyRunnerLiveAllowed": True, "blockers": []}
    monkeypatch.setattr("app.services.live_readiness.evaluate_live_readiness", _ready)
    _use_fixture_master(monkeypatch)
    live = _LiveSendAdapter()
    svc = ExecutionService(_runner("LIVE", live_send=live), live_send_adapter=live)
    r = await svc.execute_entry(**_ENTRY_KW)
    # Two-leg: both legs blocked by the kill switch inside submit_live_order; the
    # per-leg block reasons are aggregated into the message. No send reached.
    assert r.accepted is False and "KILL_SWITCH" in (r.message or "") and live.calls == []


@pytest.mark.asyncio
async def test_live_entry_blocked_duplicate(db_ready, monkeypatch, force_live):
    async def _ready(**kw): return {"strategyRunnerLiveAllowed": True, "blockers": []}
    monkeypatch.setattr("app.services.live_readiness.evaluate_live_readiness", _ready)
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    monkeypatch.setattr(zla, "live_send_allowed", lambda: True)
    # LIVE-11B — operator capability is now a submit-boundary gate; enable in mock.
    monkeypatch.setattr("app.services.live_capability.is_capability_enabled", lambda: True)
    _use_fixture_master(monkeypatch)
    import db.live_models as lm
    # Two-leg: seed a terminal duplicate for BOTH legs' correlation ids so BOTH legs
    # are duplicate-blocked → no send reached (isolates the duplicate guard from the
    # partial-fill path). New correlation id format: SR-{intent}-{label}-{leg}-{time}.
    # New T2D correlation id format: {straddle_group_id}_{leg} where group is
    # SR_{direction}_{intent}_{label}_{time}. _runner() is is_long=True → LONG.
    for _i, _leg in enumerate(("CE", "PE")):
        await lm.insert_live_order({"id": f"DUP{_i}", "status": "CREATED",
                                    "execution_broker": "ZERODHA", "broker_symbol": "OTHER",
                                    "order_side": "BUY", "transaction_type": "BUY",
                                    "correlation_id": f"SR_LONG_ENTRY_S3_2026-06-17T10:00:00_{_leg}",
                                    "requested_qty": 130})
        await lm.update_live_order_status(f"DUP{_i}", "FILLED", enforce_transition=False)
    live = _LiveSendAdapter()
    svc = ExecutionService(_runner("LIVE", live_send=live), live_send_adapter=live)
    r = await svc.execute_entry(**_ENTRY_KW)
    assert r.accepted is False and "DUPLICATE" in (r.message or "") and live.calls == []


@pytest.mark.asyncio
async def test_live_entry_all_green_reaches_mock_send_only(db_ready, monkeypatch, force_live):
    async def _ready(**kw): return {"strategyRunnerLiveAllowed": True, "blockers": []}
    monkeypatch.setattr("app.services.live_readiness.evaluate_live_readiness", _ready)
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    monkeypatch.setattr(zla, "live_send_allowed", lambda: True)
    # LIVE-11B — operator capability is now a submit-boundary gate; enable in mock.
    monkeypatch.setattr("app.services.live_capability.is_capability_enabled", lambda: True)
    _use_fixture_master(monkeypatch)
    live = _LiveSendAdapter()
    svc = ExecutionService(_runner("LIVE", live_send=live), live_send_adapter=live)
    r = await svc.execute_entry(**_ENTRY_KW)
    # All-green two-leg: the guarded path reaches the (mock) send adapter — at least
    # the CE leg places. No real broker; mock only.
    assert live.calls and live.calls[0][0] == "place"


# ── Capability helper ────────────────────────────────────────────────────────

def test_capability_helper_prod_false():
    assert zla.is_live_send_capability_available() is False


def test_capability_helper_env_false_blocks(monkeypatch):
    monkeypatch.setattr(zla, "is_live_execution_available", lambda: True)
    # env not enabled → still false
    assert zla.is_live_send_capability_available(kill_switch_disengaged=True) is False


def test_capability_helper_all_green_true(monkeypatch):
    monkeypatch.setattr(zla, "is_live_execution_available", lambda: True)
    monkeypatch.setattr("app.services.live_execution_arm.is_execution_armed", lambda: True)
    assert zla.is_live_send_capability_available(kill_switch_disengaged=True) is True


def test_capability_constant_remains_false_after_reload():
    import importlib
    importlib.reload(zla)
    assert zla.live_send_allowed() is False


# ── Invariants ───────────────────────────────────────────────────────────────

def test_strategy_runner_imports_execution_service_not_broker():
    src = (_BACKEND / "app/strategy/strategy_runner.py").read_text()
    assert "from app.services.execution_service import ExecutionService" in src
    for banned in ("zerodha_live_adapter", "ZerodhaSendCapableAdapter",
                   "_KITE_PLACE_ORDER_URL", "submit_manual_test_limit_order"):
        assert banned not in src, f"strategy_runner must not reference {banned}"


def test_config_route_still_blocks_live():
    src = (_BACKEND / "app/routes/strategy_routes.py").read_text()
    assert "LIVE_MODE_BLOCKED_BY_BROKER_REGISTRY" in src


def test_paper_call_sites_routed_through_execution_service():
    """The _execute_entry/_execute_exit sites route through ExecutionService.
    (Other PAPER close paths — book_trade, MTM square-off — legitimately remain
    on the adapter and are out of scope for LIVE entry/exit wiring.)"""
    # Phase 7: entry/exit execution wiring lives in the coordinators (which
    # operate on the runner as self._r); the boundary is unchanged.
    entry_src = (_BACKEND / "app/strategy/entry_coordinator.py").read_text()
    exit_src = (_BACKEND / "app/strategy/exit_coordinator.py").read_text()
    assert "self._r.execution_service.execute_entry(" in entry_src
    assert "self._r.execution_service.execute_exit(" in exit_src
    # the canonical entry site no longer calls the adapter's open directly
    assert "self._r.paper_execution_adapter.open_strategy_trade(" not in entry_src
    runner_src = (_BACKEND / "app/strategy/strategy_runner.py").read_text()
    assert "self.paper_execution_adapter.open_strategy_trade(" not in runner_src
