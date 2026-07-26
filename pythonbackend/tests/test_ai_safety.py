"""PR-3 (M0) tests — kill switch + LLM circuit breaker (app/ai_intel/safety.py).

Proves (design §12, §12.8):
  - is_master_enabled() reads ai_settings.masterEnabled (default False, per
    the deployment-safety override — PR-2);
  - the circuit breaker opens on exactly the 3rd consecutive failure, not
    before, not counting successes in between;
  - a success resets the consecutive-failure count to zero;
  - once open, the circuit STAYS open — no automatic re-close on a later
    success (design: 'manual re-enable');
  - reset_circuit_breaker() is the only way to close it, and it fully clears
    state (count, open flag, reason);
  - circuit state is PERSISTED — a fresh process (simulated by re-reading
    from disk) sees the same open/closed state, honoring "manual" re-enable
    rather than silently self-healing on restart.
"""
from __future__ import annotations

import pytest

from app.ai_intel import safety
from app.services import ai_settings as ais


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(ais, "_path", lambda: tmp_path / "ai_settings.json")
    monkeypatch.setattr(safety, "_circuit_store_path", lambda: tmp_path / "ai_circuit_breaker.json")
    yield


# ── kill switch ───────────────────────────────────────────────────────────────

def test_master_disabled_by_default():
    assert safety.is_master_enabled() is False


def test_master_enabled_reflects_settings():
    ais.save_settings({"masterEnabled": True})
    assert safety.is_master_enabled() is True
    ais.save_settings({"masterEnabled": False})
    assert safety.is_master_enabled() is False


# ── circuit breaker: counting ────────────────────────────────────────────────

def test_circuit_starts_closed():
    assert safety.is_circuit_open() is False
    assert safety.get_circuit_state()["consecutiveFailures"] == 0


def test_circuit_stays_closed_below_threshold():
    safety.record_llm_result(False, reason="timeout")
    safety.record_llm_result(False, reason="timeout")
    assert safety.is_circuit_open() is False
    assert safety.get_circuit_state()["consecutiveFailures"] == 2


def test_circuit_opens_on_third_consecutive_failure():
    safety.record_llm_result(False, reason="timeout")
    safety.record_llm_result(False, reason="timeout")
    state = safety.record_llm_result(False, reason="timeout")
    assert state["open"] is True
    assert state["openedAt"] is not None
    assert safety.is_circuit_open() is True


def test_success_resets_consecutive_count():
    safety.record_llm_result(False, reason="timeout")
    safety.record_llm_result(False, reason="timeout")
    safety.record_llm_result(True)
    state = safety.record_llm_result(False, reason="timeout")
    assert state["consecutiveFailures"] == 1
    assert safety.is_circuit_open() is False


def test_non_consecutive_failures_never_open_circuit():
    for _ in range(10):
        safety.record_llm_result(False, reason="timeout")
        safety.record_llm_result(True)
    assert safety.is_circuit_open() is False


# ── circuit breaker: manual re-enable only ───────────────────────────────────

def test_circuit_does_not_auto_close_on_later_success():
    """design §12.8: 'manual re-enable' — a success after the circuit is open
    must NOT silently close it."""
    for _ in range(3):
        safety.record_llm_result(False, reason="timeout")
    assert safety.is_circuit_open() is True

    safety.record_llm_result(True)  # a later success
    assert safety.is_circuit_open() is True, "circuit must stay open until manually reset"


def test_reset_circuit_breaker_closes_and_clears_state():
    for _ in range(3):
        safety.record_llm_result(False, reason="timeout")
    assert safety.is_circuit_open() is True

    state = safety.reset_circuit_breaker(actor="yuvi")
    assert state["open"] is False
    assert state["consecutiveFailures"] == 0
    assert safety.is_circuit_open() is False
    assert "yuvi" in state["lastReason"]


def test_reset_when_already_closed_is_a_noop_safe_call():
    state = safety.reset_circuit_breaker()
    assert state["open"] is False
    assert state["consecutiveFailures"] == 0


# ── persistence across "restart" (fresh read from disk) ──────────────────────

def test_circuit_state_persists_across_reload():
    for _ in range(3):
        safety.record_llm_result(False, reason="timeout")
    assert safety.is_circuit_open() is True

    # Simulate a process restart: nothing is in-memory except the file path.
    reloaded = safety._load_circuit_state()
    assert reloaded["open"] is True
    assert reloaded["consecutiveFailures"] == 3


def test_corrupt_circuit_file_falls_back_to_closed_default(tmp_path):
    safety._circuit_store_path().write_text("{not json", encoding="utf-8")
    state = safety.get_circuit_state()
    assert state == safety._DEFAULT_CIRCUIT_STATE
