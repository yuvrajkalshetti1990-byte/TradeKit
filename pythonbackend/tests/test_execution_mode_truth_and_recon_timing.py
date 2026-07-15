"""Regression tests — execution_mode must reflect the real routing authority, and
reconciliation must not pin a block before the broker is logged in.

Two bugs, both surfaced by the 2026-07-15 first LIVE session:

B) execution_mode was reported as PAPER on a genuinely-LIVE trade.
   - broker_registry.ownership_for_role() hardcoded execution_mode="PAPER"
     ("coerced — LIVE blocked") → stamped on every strategy trades row.
   - broker_readiness_routes read config.execution_mode (demoted, always PAPER) and
     unconditionally warned LIVE_EXECUTION_NOT_WIRED (false — LIVE is wired).
   - live_readiness_routes hardcoded verdict["executionMode"]="PAPER".
   Fix: all three read execution_orchestrator.get_selected_mode() (the routing
   authority), fail-safe to PAPER.

A) Reconciliation pinned MANUAL_INTERVENTION_REQUIRED when it ran (startup) before the
   operator logged in to Zerodha (403). Fix: ensure_session_reconciliation_clean()
   DEFERS (no block) when no Zerodha creds are present, and the token-exchange handler
   re-runs it the instant a fresh token lands.

All offline; no broker network call.
"""
from __future__ import annotations

import pytest


# ── B1: trade-row ownership stamp reflects selected mode ─────────────────────

@pytest.fixture
def _sel_mode(monkeypatch):
    """Control the routing authority get_selected_mode() reads."""
    def _set(mode: str):
        monkeypatch.setattr(
            "app.services.execution_orchestrator.get_selected_mode", lambda: mode)
    return _set


# broker_registry reads the Selected Mode from the persisted orchestrator store via
# _selected_execution_mode() (NOT a get_selected_mode import — that would close a
# dependency cycle), so ownership tests patch that reader directly.

def test_ownership_stamps_live_when_selected_live(monkeypatch):
    monkeypatch.setattr(
        "app.services.broker_registry._selected_execution_mode", lambda: "LIVE")
    from app.services.broker_registry import ownership_for_role
    own = ownership_for_role("STRATEGY")
    assert own["execution_mode"] == "LIVE", (
        "A LIVE-selected strategy trade must be stamped LIVE, not PAPER.")


def test_ownership_stamps_paper_when_selected_paper(monkeypatch):
    monkeypatch.setattr(
        "app.services.broker_registry._selected_execution_mode", lambda: "PAPER")
    from app.services.broker_registry import ownership_for_role
    assert ownership_for_role("STRATEGY")["execution_mode"] == "PAPER"


def test_ownership_reader_fails_safe_to_paper(monkeypatch, tmp_path):
    """_selected_execution_mode() must return PAPER when the store is unreadable —
    a read fault must never stamp LIVE on a trade."""
    import app.config as cfg
    monkeypatch.setattr(cfg, "DATA_DIR", str(tmp_path))  # no store file here
    import app.services.broker_registry as reg
    assert reg._selected_execution_mode() == "PAPER"
    # And a LIVE store is read as LIVE.
    (tmp_path / "execution_orchestrator.json").write_text('{"selectedMode": "LIVE"}')
    assert reg._selected_execution_mode() == "LIVE"


# ── B2: live_readiness route executionMode reflects selected mode ────────────

@pytest.mark.asyncio
async def test_live_readiness_execution_mode_follows_selected(monkeypatch):
    monkeypatch.setattr(
        "app.services.execution_orchestrator.get_selected_mode", lambda: "LIVE")
    from app.routes.live_readiness_routes import live_readiness
    resp = await live_readiness()
    assert resp["data"]["executionMode"] == "LIVE"

    monkeypatch.setattr(
        "app.services.execution_orchestrator.get_selected_mode", lambda: "PAPER")
    resp = await live_readiness()
    assert resp["data"]["executionMode"] == "PAPER"


# ── B3: broker_readiness reports selected mode + drops the false "not wired" ──

@pytest.mark.asyncio
async def test_broker_readiness_reports_selected_mode_no_false_not_wired(monkeypatch):
    monkeypatch.setattr(
        "app.services.execution_orchestrator.get_selected_mode", lambda: "LIVE")
    # Capability is present (LIVE is wired).
    monkeypatch.setattr(
        "app.adapters.zerodha_live_adapter.is_live_execution_available", lambda: True)
    from app.routes.broker_readiness_routes import broker_readiness
    resp = await broker_readiness(index="NIFTY")
    data = resp["data"]
    assert data["executionEligibility"]["executionMode"] == "LIVE"
    assert "LIVE_EXECUTION_NOT_WIRED" not in (data.get("warnings") or []), (
        "The stale 'LIVE not wired' warning must be gone — LIVE execution is wired.")
    assert data["executionEligibility"]["liveAllowed"] is True


@pytest.mark.asyncio
async def test_broker_readiness_token_expiry_is_next_0600_ist(monkeypatch):
    """tokenExpiry must report the real daily 06:00 IST boundary, not 'UNKNOWN'."""
    monkeypatch.setattr(
        "app.services.execution_orchestrator.get_selected_mode", lambda: "PAPER")
    import app.models.fyers_model as fm
    monkeypatch.setattr(fm, "_access_token", "present", raising=False)
    from app.routes.broker_readiness_routes import broker_readiness
    resp = await broker_readiness(index="NIFTY")
    expiry = resp["data"]["auth"]["tokenExpiry"]
    assert expiry not in (None, "UNKNOWN"), "tokenExpiry must be a real timestamp."
    assert "T06:00:00" in expiry, f"expiry should land on 06:00 IST, got {expiry}"


# ── A: reconciliation defers (no block) when broker token absent ─────────────

@pytest.mark.asyncio
async def test_reconciliation_defers_when_no_broker_token(monkeypatch):
    import app.services.live_lifecycle_runtime as llr

    # Enabled, not already clean, and NO Zerodha creds present.
    monkeypatch.setattr(llr, "is_runtime_reconciliation_enabled", lambda: True)
    monkeypatch.setattr(
        "app.adapters.zerodha_readonly.get_readonly_zerodha_creds", lambda: None)

    async def _no_state(*a, **k):
        return None
    monkeypatch.setattr(
        "app.adapters.live_reconciliation.get_reconciliation_state", _no_state)

    # If it wrongly RAN, this would be called and pin a block — make that a failure.
    async def _must_not_run(*a, **k):
        raise AssertionError("reconciliation ran despite absent broker token")
    monkeypatch.setattr(llr, "run_position_reconciliation", _must_not_run)

    result = await llr.ensure_session_reconciliation_clean(reason="TEST_NO_TOKEN")
    assert result["ran"] is False
    assert result.get("deferred") is True
    assert result["reason"] == "BROKER_TOKEN_NOT_PRESENT"


@pytest.mark.asyncio
async def test_concurrent_token_events_do_not_overlap_or_double_run(monkeypatch):
    """Two rapid Zerodha token events must NOT launch overlapping reconciliation runs.
    The lock serializes them; once the first records CLEAN this session, the second
    no-ops. (User-flagged idempotency requirement for the token-set auto-run.)"""
    import asyncio
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import app.services.live_lifecycle_runtime as llr

    monkeypatch.setattr(llr, "is_runtime_reconciliation_enabled", lambda: True)
    monkeypatch.setattr(
        "app.adapters.zerodha_readonly.get_readonly_zerodha_creds",
        lambda: ("api_key", "access_token"))

    recorded_clean = {"v": False}
    now_ist = datetime.now(ZoneInfo("Asia/Kolkata")).isoformat()

    async def _state(*a, **k):
        # Reflect what a completed run persisted: CLEAN this session once recorded.
        return {"status": "CLEAN", "checked_at": now_ist} if recorded_clean["v"] else None
    monkeypatch.setattr(
        "app.adapters.live_reconciliation.get_reconciliation_state", _state)

    track = {"cur": 0, "max": 0, "runs": 0}

    async def _run(*a, **k):
        track["cur"] += 1
        track["runs"] += 1
        track["max"] = max(track["max"], track["cur"])
        await asyncio.sleep(0.05)  # hold, so any overlap would register
        track["cur"] -= 1
        recorded_clean["v"] = True  # first run records CLEAN this session
        return {"ok": True, "blocked": False, "overallStatus": "OK", "blockingReasons": []}
    monkeypatch.setattr(llr, "run_position_reconciliation", _run)

    await asyncio.gather(
        llr.ensure_session_reconciliation_clean(reason="TOKEN_EVENT_A"),
        llr.ensure_session_reconciliation_clean(reason="TOKEN_EVENT_B"),
    )

    assert track["max"] == 1, "reconciliation runs overlapped — the lock failed"
    assert track["runs"] == 1, (
        "the second token event re-ran reconciliation instead of no-opping on the "
        "CLEAN verdict the first recorded")


@pytest.mark.asyncio
async def test_reconciliation_runs_when_broker_token_present(monkeypatch):
    """With creds present it must proceed to run (not defer)."""
    import app.services.live_lifecycle_runtime as llr

    monkeypatch.setattr(llr, "is_runtime_reconciliation_enabled", lambda: True)
    monkeypatch.setattr(
        "app.adapters.zerodha_readonly.get_readonly_zerodha_creds",
        lambda: ("api_key", "access_token"))

    async def _no_state(*a, **k):
        return None
    monkeypatch.setattr(
        "app.adapters.live_reconciliation.get_reconciliation_state", _no_state)

    ran = {"v": False}

    async def _run(*a, **k):
        ran["v"] = True
        return {"ok": True, "blocked": False, "overallStatus": "OK", "blockingReasons": []}
    monkeypatch.setattr(llr, "run_position_reconciliation", _run)

    result = await llr.ensure_session_reconciliation_clean(reason="TEST_TOKEN_PRESENT")
    assert ran["v"] is True
    assert result["clean"] is True
    assert result.get("deferred") is not True
