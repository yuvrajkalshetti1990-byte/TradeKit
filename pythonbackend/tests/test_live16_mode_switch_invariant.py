"""LIVE-16 — LIVE→PAPER routing invariant.

A switch to PAPER routing is FORBIDDEN while any unresolved LIVE broker exposure exists
(open position, pending/in-flight order, or reconciliation-required item). The switch is
REJECTED with an explicit reason — never queued, never silently accepted. Switching to
LIVE (or PAPER→PAPER) is always allowed. After a restart into an inconsistent
PAPER-with-exposure state, ``evaluate()`` auto-heals SELECTED → LIVE so an exit never
routes to the PAPER adapter over a real position.

``request_selected_mode`` is the single guarded entry BOTH mode-change routes
(``/api/v1/live/execution-mode`` and the deprecated ``/strategy/request-live`` shim)
call, so exercising it here covers every mode-change path. Offline; async driven with
``asyncio.run`` (no pytest-asyncio needed); disk store isolated to tmp_path.
"""
from __future__ import annotations

import asyncio

import pytest

from app.services import execution_orchestrator as orch
from app.services import live_preparation as prep
import app.services.live_readiness as lr
import db.live_models as live_models


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(orch, "_store_path", lambda: tmp_path / "exec_orch.json")
    monkeypatch.setattr(orch, "_arm_live", lambda reason: None)
    monkeypatch.setattr(orch, "_stand_down_live", lambda reason, engage_kill_switch=True: None)
    # Default flat: no runtime positions, no open orders (tests override as needed).
    monkeypatch.setattr(prep, "has_active_positions", lambda idx: False)

    async def _no_orders():
        return []
    monkeypatch.setattr(live_models, "get_open_live_orders", _no_orders)
    monkeypatch.setattr(live_models, "get_current_session_live_orders", _no_orders)
    orch.reset_for_tests()
    yield
    orch.reset_for_tests()


def _seed_live():
    """Persist SELECTED=LIVE (flat, so the sync net allows it)."""
    orch.set_selected_mode("LIVE")
    assert orch.get_selected_mode() == "LIVE"


def _open_orders(monkeypatch, orders):
    async def _fn():
        return orders
    monkeypatch.setattr(live_models, "get_open_live_orders", _fn)
    monkeypatch.setattr(live_models, "get_current_session_live_orders", _fn)


# ── Rejections ───────────────────────────────────────────────────────────────────
def test_reject_live_to_paper_with_open_positions(monkeypatch):
    _seed_live()
    monkeypatch.setattr(prep, "has_active_positions", lambda idx: True)
    with pytest.raises(orch.ModeSwitchRejected) as ei:
        asyncio.run(orch.request_selected_mode("PAPER", index="NIFTY"))
    assert ei.value.code == "LIVE_EXPOSURE_OPEN"
    assert "OPEN_LIVE_POSITIONS" in ei.value.reasons
    # Not persisted — still LIVE.
    assert orch.get_selected_mode() == "LIVE"


def test_reject_live_to_paper_with_pending_orders(monkeypatch):
    _seed_live()
    _open_orders(monkeypatch, [{"status": "ACKNOWLEDGED", "id": "o1"}])
    with pytest.raises(orch.ModeSwitchRejected) as ei:
        asyncio.run(orch.request_selected_mode("PAPER", index="NIFTY"))
    assert "PENDING_LIVE_ORDERS" in ei.value.reasons
    assert orch.get_selected_mode() == "LIVE"


def test_reject_live_to_paper_with_reconciliation_required(monkeypatch):
    _seed_live()
    _open_orders(monkeypatch, [{"status": "RECONCILIATION_REQUIRED", "id": "o1"}])
    with pytest.raises(orch.ModeSwitchRejected) as ei:
        asyncio.run(orch.request_selected_mode("PAPER", index="NIFTY"))
    assert "RECONCILIATION_REQUIRED" in ei.value.reasons
    assert orch.get_selected_mode() == "LIVE"


def test_reject_when_order_state_unknown_fail_closed(monkeypatch):
    _seed_live()

    async def _boom():
        raise RuntimeError("db down")
    monkeypatch.setattr(live_models, "get_open_live_orders", _boom)
    monkeypatch.setattr(live_models, "get_current_session_live_orders", _boom)
    with pytest.raises(orch.ModeSwitchRejected) as ei:
        asyncio.run(orch.request_selected_mode("PAPER", index="NIFTY"))
    assert "LIVE_ORDER_STATE_UNKNOWN" in ei.value.reasons
    assert orch.get_selected_mode() == "LIVE"


def test_sync_safety_net_blocks_paper_with_open_positions(monkeypatch):
    # Even a DIRECT sync set_selected_mode('PAPER') cannot bypass the invariant when
    # runtime positions are open.
    _seed_live()
    monkeypatch.setattr(prep, "has_active_positions", lambda idx: True)
    with pytest.raises(orch.ModeSwitchRejected):
        orch.set_selected_mode("PAPER")
    assert orch.get_selected_mode() == "LIVE"


# ── Allowed transitions ────────────────────────────────────────────────────────────
def test_allow_live_to_paper_when_flat(monkeypatch):
    _seed_live()  # flat by default
    rec = asyncio.run(orch.request_selected_mode("PAPER", index="NIFTY"))
    assert rec["selectedMode"] == "PAPER"
    assert orch.get_selected_mode() == "PAPER"


def test_switch_to_live_never_blocked_by_exposure(monkeypatch):
    # From PAPER → LIVE is always allowed (going TO live never fake-closes anything),
    # even with exposure present.
    orch.set_selected_mode("PAPER")
    monkeypatch.setattr(prep, "has_active_positions", lambda idx: True)
    _open_orders(monkeypatch, [{"status": "RECONCILIATION_REQUIRED", "id": "o1"}])
    rec = asyncio.run(orch.request_selected_mode("LIVE", index="NIFTY"))
    assert rec["selectedMode"] == "LIVE"


# ── Restart / inconsistent-state heal ──────────────────────────────────────────────
def test_restart_heal_forces_live_when_paper_with_exposure(monkeypatch):
    # Simulate a restart into an inconsistent SELECTED=PAPER state while LIVE exposure
    # exists. evaluate() must force SELECTED → LIVE (never route PAPER over a position).
    orch.set_selected_mode("PAPER")           # seed PAPER while flat
    assert orch.get_selected_mode() == "PAPER"

    async def _exposed(index):
        return {"blocked": True, "reasons": ["PENDING_LIVE_ORDERS"], "evidence": {}}
    monkeypatch.setattr(prep, "unresolved_live_exposure", _exposed)
    monkeypatch.setattr(prep, "warmup_warning", lambda idx: None)

    async def _ensure(_index):
        return False
    monkeypatch.setattr(prep, "ensure_engine_running", _ensure)

    async def _assess(_index):
        return {
            "steps": [], "technical_ready": False, "has_blocking_failure": True,
            "recoverable_pending": True, "operator_reason": "preparing",
            "market_open": False, "market_data_fresh": False, "day_open_ok": False,
            "first_tick_ok": False, "static_ipv4_ok": False, "recovered_any": False,
            "now_min_ist": 500, "prep_warn_min": 552, "prep_crit_min": 555,
            "prep_warn_hhmm": "09:12", "prep_crit_hhmm": "09:15",
        }
    monkeypatch.setattr(prep, "assess", _assess)

    async def _recover(_index, report):
        return report
    monkeypatch.setattr(prep, "auto_recover", _recover)

    async def _readiness(**k):
        return {"strategyRunnerLiveAllowed": False, "blockers": ["X"]}
    monkeypatch.setattr(lr, "evaluate_live_readiness", _readiness)

    asyncio.run(orch.evaluate("NIFTY"))
    # Healed: routing authority is now LIVE, so exits route to the broker (never PAPER).
    assert orch.get_selected_mode() == "LIVE"
