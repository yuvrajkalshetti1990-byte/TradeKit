"""LIVE-13 — Execution Orchestrator state-machine tests.

Pure unit tests of the selected-mode / readiness-status state machine. Health assessment, the
readiness gate, and the enforcement-service drivers are all monkeypatched so these
tests are deterministic, offline, and have no disk/broker side effects. Async entry
points are driven with ``asyncio.run`` so no pytest-asyncio plugin is required.
"""
from __future__ import annotations

import asyncio

import pytest

from app.services import execution_orchestrator as orch
from app.services import live_preparation as prep
import app.services.live_readiness as lr


def _report(**over):
    base = {
        "steps": [],
        "technical_ready": True,
        "has_blocking_failure": False,
        "recoverable_pending": False,
        "operator_reason": None,
        "market_open": True,
        "market_data_fresh": True,
        "day_open_ok": True,
        "first_tick_ok": True,
        "static_ipv4_ok": True,
        "now_min_ist": 600,          # 10:00 IST
        "prep_warn_min": 552,        # 09:12
        "prep_crit_min": 555,        # 09:15
        "prep_warn_hhmm": "09:12",
        "prep_crit_hhmm": "09:15",
        "_instrument_recoverable": False,
        "_ws_recoverable": False,
        "recovered_any": False,
    }
    base.update(over)
    return base


def _make_async(value):
    async def _fn(*a, **k):
        return value
    return _fn


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    # Isolate the persisted store + neutralize side-effecting gate drivers.
    monkeypatch.setattr(orch, "_store_path", lambda: tmp_path / "exec_orch.json")
    monkeypatch.setattr(orch, "_arm_live", lambda reason: None)
    monkeypatch.setattr(orch, "_stand_down_live", lambda reason, engage_kill_switch=True: None)

    async def _ensure(_index):
        return False

    async def _recover(_index, report):
        return report

    monkeypatch.setattr(prep, "ensure_engine_running", _ensure)
    monkeypatch.setattr(prep, "auto_recover", _recover)
    # Default: no open positions (orphan guard off) unless a test overrides it.
    monkeypatch.setattr(prep, "has_active_positions", lambda idx: False)
    orch.reset_for_tests()
    yield
    orch.reset_for_tests()


def _set_readiness(monkeypatch, allowed: bool):
    async def _fake(**k):
        return {"strategyRunnerLiveAllowed": allowed,
                "blockers": [] if allowed else ["SOMETHING"]}
    monkeypatch.setattr(lr, "evaluate_live_readiness", _fake)


# ── Scenario 1: PAPER selected → routes PAPER ───────────────────────────────────
def test_paper_selected_routes_paper(monkeypatch):
    orch.set_selected_mode("PAPER")
    st = asyncio.run(orch.evaluate("NIFTY"))
    assert st["selectedMode"] == "PAPER"
    assert st["status"] == orch.STATUS_PAPER
    assert "effectiveMode" not in st  # LIVE-27: concept removed entirely


# ── Scenario 2: LIVE + everything healthy → routes LIVE ─────────────────────────
def test_live_all_green_routes_live(monkeypatch):
    monkeypatch.setattr(prep, "assess", _make_async(_report()))
    _set_readiness(monkeypatch, True)
    orch.set_selected_mode("LIVE")
    st = asyncio.run(orch.evaluate("NIFTY"))
    assert st["selectedMode"] == "LIVE"
    assert st["status"] == orch.STATUS_LIVE_ACTIVE
    assert st["reason"] is None


# ── Scenario 3: LIVE but a recoverable prerequisite pending → PREPARING, PAPER ──
def test_live_recoverable_pending_is_preparing(monkeypatch):
    rep = _report(technical_ready=False, has_blocking_failure=True,
                  recoverable_pending=True,
                  operator_reason="Broker session expired. Automatic retry in progress.")
    monkeypatch.setattr(prep, "assess", _make_async(rep))
    _set_readiness(monkeypatch, False)
    orch.set_selected_mode("LIVE")
    st = asyncio.run(orch.evaluate("NIFTY"))
    assert st["status"] == orch.STATUS_PREPARING
    assert "Broker session expired" in st["reason"]


# ── Scenario 3b: LIVE but a NON-recoverable failure → DEGRADED_PAPER ────────────
def test_live_hard_failure_is_degraded(monkeypatch):
    rep = _report(technical_ready=False, has_blocking_failure=True,
                  recoverable_pending=False,
                  operator_reason="Static IP is not allowlisted.")
    monkeypatch.setattr(prep, "assess", _make_async(rep))
    _set_readiness(monkeypatch, False)
    orch.set_selected_mode("LIVE")
    st = asyncio.run(orch.evaluate("NIFTY"))
    assert st["status"] == orch.STATUS_DEGRADED
    assert st["reason"] == "Static IP is not allowlisted."


# ── Finding 2 (P0): open-position orphan guard — NEVER demote to PAPER with open positions
def test_open_position_orphan_guard_holds_live(monkeypatch):
    """LIVE health degrades (session lost) WHILE a real position is open → status is
    held in the LIVE-family degraded state (never a PAPER degrade); routing stays on
    SELECTED=LIVE so the exit is not fake-closed. Critical alert."""
    rep = _report(technical_ready=False, has_blocking_failure=True, recoverable_pending=False,
                  operator_reason="Broker session expired. Automatic retry in progress.")
    monkeypatch.setattr(prep, "assess", _make_async(rep))
    monkeypatch.setattr(prep, "has_active_positions", lambda idx: True)
    _set_readiness(monkeypatch, False)
    orch.set_selected_mode("LIVE")
    st = asyncio.run(orch.evaluate("NIFTY"))
    assert st["status"] == orch.STATUS_DEGRADED_OPEN_POSITIONS
    assert "CRITICAL" in (st["reason"] or "")


def test_degrade_to_paper_safe_when_no_open_positions(monkeypatch):
    """Contrast: same degradation with NO open positions → safe PAPER degrade."""
    rep = _report(technical_ready=False, has_blocking_failure=True, recoverable_pending=False,
                  operator_reason="Static IP is not allowlisted.")
    monkeypatch.setattr(prep, "assess", _make_async(rep))
    monkeypatch.setattr(prep, "has_active_positions", lambda idx: False)
    _set_readiness(monkeypatch, False)
    orch.set_selected_mode("LIVE")
    st = asyncio.run(orch.evaluate("NIFTY"))
    assert st["status"] == orch.STATUS_DEGRADED


# ── Open-position guard fires ONLY on a genuine degrade, never on benign warming ──
# Regression for the 2026-07-16 market-open false alarm: a position opened at 09:15
# saw a benign WAITING_FOR_FIRST_TICK (market_data_fresh bar-derived, not ready until the
# ~09:18 bar) flipped into a CRITICAL "broker health degraded / manual intervention"
# state, because the guard fired on `status != LIVE_ACTIVE`. It now fires only on the
# genuine PAPER-family degrade (STATUS_DEGRADED).
def test_open_position_waiting_first_tick_stays_benign(monkeypatch):
    """Open position + benign WAITING_FOR_FIRST_TICK (market-open freshness window) must
    NOT become LIVE_DEGRADED_OPEN_POSITIONS and must NOT raise a broker-degraded /
    manual-intervention warning."""
    rep = _report(market_data_fresh=False, first_tick_ok=False)
    monkeypatch.setattr(prep, "assess", _make_async(rep))
    monkeypatch.setattr(prep, "has_active_positions", lambda idx: True)
    _set_readiness(monkeypatch, False)   # readiness NO-GO purely due to freshness
    orch.set_selected_mode("LIVE")
    st = asyncio.run(orch.evaluate("NIFTY"))
    assert st["status"] == orch.STATUS_WAITING_FIRST_TICK
    assert st["status"] != orch.STATUS_DEGRADED_OPEN_POSITIONS
    assert "CRITICAL" not in (st["reason"] or "")
    assert "manual intervention" not in (st["reason"] or "").lower()
    assert st["reason"] == "Waiting for first market tick."


def test_open_position_live_active_untouched(monkeypatch):
    """Open position + all-green LIVE_ACTIVE stays LIVE_ACTIVE (guard does not fire)."""
    monkeypatch.setattr(prep, "assess", _make_async(_report()))
    monkeypatch.setattr(prep, "has_active_positions", lambda idx: True)
    _set_readiness(monkeypatch, True)
    orch.set_selected_mode("LIVE")
    st = asyncio.run(orch.evaluate("NIFTY"))
    assert st["status"] == orch.STATUS_LIVE_ACTIVE
    assert st["reason"] is None


def test_open_position_genuine_degrade_still_alerts(monkeypatch):
    """Open position + a GENUINE STATUS_DEGRADED (real technical prerequisite failed)
    still escalates to LIVE_DEGRADED_OPEN_POSITIONS with the CRITICAL alert — the
    routing-safety guard is preserved."""
    rep = _report(technical_ready=False, has_blocking_failure=True, recoverable_pending=False,
                  operator_reason="Broker session expired.")
    monkeypatch.setattr(prep, "assess", _make_async(rep))
    monkeypatch.setattr(prep, "has_active_positions", lambda idx: True)
    _set_readiness(monkeypatch, False)
    orch.set_selected_mode("LIVE")
    st = asyncio.run(orch.evaluate("NIFTY"))
    assert st["status"] == orch.STATUS_DEGRADED_OPEN_POSITIONS
    assert "CRITICAL" in (st["reason"] or "")


# ── Scenario 5: market not open → WAITING_FOR_MARKET (not a failure) ────────────
def test_live_market_closed_waits(monkeypatch):
    rep = _report(market_open=False, day_open_ok=False, first_tick_ok=False)
    monkeypatch.setattr(prep, "assess", _make_async(rep))
    _set_readiness(monkeypatch, True)
    orch.set_selected_mode("LIVE")
    st = asyncio.run(orch.evaluate("NIFTY"))
    assert st["status"] == orch.STATUS_WAITING_MARKET
    assert st["reason"] == "Waiting for market open."


# ── Scenario 6: day-open not captured → WAITING_FOR_DAY_OPEN ────────────────────
def test_live_waiting_day_open(monkeypatch):
    rep = _report(day_open_ok=False, first_tick_ok=False)
    monkeypatch.setattr(prep, "assess", _make_async(rep))
    _set_readiness(monkeypatch, True)
    orch.set_selected_mode("LIVE")
    st = asyncio.run(orch.evaluate("NIFTY"))
    assert st["status"] == orch.STATUS_WAITING_DAY_OPEN
    assert st["reason"] == "Waiting for Day Open."


# ── Scenario: first tick pending → WAITING_FOR_FIRST_TICK ───────────────────────
def test_live_waiting_first_tick(monkeypatch):
    rep = _report(first_tick_ok=False)
    monkeypatch.setattr(prep, "assess", _make_async(rep))
    _set_readiness(monkeypatch, True)
    orch.set_selected_mode("LIVE")
    st = asyncio.run(orch.evaluate("NIFTY"))
    assert st["status"] == orch.STATUS_WAITING_FIRST_TICK
    assert st["reason"] == "Waiting for first market tick."


# ── Emergency stop forces PAPER regardless of health ────────────────────────────
def test_emergency_stop_forces_paper(monkeypatch):
    monkeypatch.setattr(prep, "assess", _make_async(_report()))
    _set_readiness(monkeypatch, True)
    orch.set_selected_mode("LIVE")
    orch.set_emergency_stop(True, reason="operator brake")
    st = asyncio.run(orch.evaluate("NIFTY"))
    assert st["selectedMode"] == "LIVE"  # selection unchanged
    assert st["status"] == orch.STATUS_EMERGENCY
    # clearing it allows auto-restore to LIVE
    orch.set_emergency_stop(False)
    st2 = asyncio.run(orch.evaluate("NIFTY"))
    assert st2["status"] == orch.STATUS_LIVE_ACTIVE


# ── Selecting PAPER immediately stands LIVE down (no waiting for a tick) ─────────
def test_select_paper_immediately_stands_down(monkeypatch):
    monkeypatch.setattr(prep, "assess", _make_async(_report()))
    _set_readiness(monkeypatch, True)
    orch.set_selected_mode("LIVE")
    asyncio.run(orch.evaluate("NIFTY"))
    assert orch.get_state()["status"] == orch.STATUS_LIVE_ACTIVE
    orch.set_selected_mode("PAPER")  # synchronous stand-down
    assert orch.get_state()["status"] == orch.STATUS_PAPER
    assert orch.get_selected_mode() == "PAPER"


# ── Timeout overlay: warning only AFTER market open + grace (elapsed-since-open) ────
def test_prep_timeout_critical_warning(monkeypatch):
    # Market OPEN and preparation still pending past the grace → warning anchored to
    # minutes-since-open (NOT a fixed clock deadline).
    rep = _report(market_open=True, day_open_ok=False, first_tick_ok=False,
                  now_min_ist=555 + 6)  # 6 min after 09:15 open
    monkeypatch.setattr(prep, "assess", _make_async(rep))
    _set_readiness(monkeypatch, True)
    orch.set_selected_mode("LIVE")
    st = asyncio.run(orch.evaluate("NIFTY"))
    assert any("taking longer than expected" in w for w in st["warnings"])


def test_no_prep_warning_before_market_open(monkeypatch):
    # Pre-market: waiting for the market to open is normal — NEVER a timeout warning,
    # even well "past" the old 09:12/09:15 clock thresholds.
    rep = _report(market_open=False, day_open_ok=False, first_tick_ok=False,
                  now_min_ist=556)
    monkeypatch.setattr(prep, "assess", _make_async(rep))
    monkeypatch.setattr(prep, "warmup_warning", lambda idx: None)
    _set_readiness(monkeypatch, True)
    orch.set_selected_mode("LIVE")
    st = asyncio.run(orch.evaluate("NIFTY"))
    assert st["warnings"] == []
    assert st["status"] == "WAITING_FOR_MARKET"


# ── Default posture: readiness status is PAPER before any evaluation ────────────
def test_default_status_is_paper():
    orch.reset_for_tests()
    assert orch.get_state()["status"] == orch.STATUS_PAPER


# ── Restart safety: readiness status is never trusted from disk (recomputed) ────
def test_restart_recomputes_status(monkeypatch):
    # Persist LIVE selection, then simulate a fresh process (reset runtime only).
    monkeypatch.setattr(prep, "assess", _make_async(_report()))
    _set_readiness(monkeypatch, True)
    orch.set_selected_mode("LIVE")
    asyncio.run(orch.evaluate("NIFTY"))
    assert orch.get_state()["status"] == orch.STATUS_LIVE_ACTIVE
    orch.reset_for_tests()                      # fresh process
    assert orch.get_state()["status"] == orch.STATUS_PAPER  # never trusted from disk
    assert orch.get_selected_mode() == "LIVE"    # selection survives


# ── LIVE-27 regression: PAPER→LIVE→PAPER→LIVE→PAPER — routing flips immediately ─
def test_mode_flips_route_immediately_no_stale_state(monkeypatch):
    """Selected mode is the ONLY execution authority. Every flip must be visible
    IMMEDIATELY at the routing boundary (ExecutionService._mode) with no stale
    runtime state left behind — no second mode field exists to disagree with it."""
    from app.services.execution_service import ExecutionService

    async def _no_exposure(_idx):
        return {"blocked": False, "reasons": [], "evidence": {}}
    monkeypatch.setattr(prep, "unresolved_live_exposure", _no_exposure)
    svc = ExecutionService(runner=None)

    for target in ("PAPER", "LIVE", "PAPER", "LIVE", "PAPER"):
        asyncio.run(orch.request_selected_mode(target, index="NIFTY"))
        st = orch.get_state()
        assert orch.get_selected_mode() == target      # persisted authority
        assert st["selectedMode"] == target            # status API agrees
        assert svc._mode == target                     # routing boundary agrees NOW
        assert "effectiveMode" not in st               # no duplicate mode state
        if target == "PAPER":
            # Synchronous stand-down: no stale LIVE readiness status survives the flip.
            assert st["status"] == orch.STATUS_PAPER
