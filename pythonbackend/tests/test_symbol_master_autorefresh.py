"""SM-AUTO — self-healing Symbol Master freshness tests.

Locks the permanent fix for the recurring 'Auto Strike preview shows monthly
only' regression: a static master snapshot outlives its weekly contracts after
every weekly roll. Staleness detection, the engine-running hard guard, the
throttle, and the fail-closed posture are all pinned here. Offline: symbol
master + refresh pipeline are monkeypatched; no network, no disk replacement.
"""
from __future__ import annotations

import asyncio
from datetime import date, timedelta
from zoneinfo import ZoneInfo
from datetime import datetime

import pytest

import app.models.symbol_master as sm
import app.services.symbol_master_autorefresh as ar

IST = ZoneInfo("Asia/Kolkata")
TODAY = datetime.now(IST).date()


def _dates(*offsets: int) -> list[date]:
    return [TODAY + timedelta(days=o) for o in offsets]


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    monkeypatch.setattr(ar, "_last_attempt_at", None)
    monkeypatch.setattr(ar, "_refresh_in_progress", False)
    monkeypatch.setattr(ar, "_last_result", None)
    monkeypatch.setattr(sm, "ensure_loaded", lambda: (True, None))
    # Default: no engines running (patched at the registry the guard reads).
    monkeypatch.setattr("app.strategy.strategy_runner.get_all_runners", lambda: {})
    yield


def _set_master(monkeypatch, expiries_by_index: dict[str, list[date]]):
    monkeypatch.setattr(sm, "list_expiry_dates",
                        lambda idx: expiries_by_index.get(idx, []))


# ── Staleness detection ──────────────────────────────────────────────────────
def test_fresh_master_with_future_weekly_is_not_stale(monkeypatch):
    # weeklies at +4/+11, monthly at +18 (max of month group ≈ monthly)
    _set_master(monkeypatch, {"NIFTY": _dates(-3, 4, 11, 18)})
    v = ar.detect_weekly_staleness()
    assert v["stale"] is False
    assert v["staleIndices"] == []


def test_all_weeklies_expired_only_monthly_left_is_stale(monkeypatch):
    # The exact production regression: weeklies all in the past, far monthlies
    # survive → nearest expiry silently becomes a monthly.
    _set_master(monkeypatch, {"NIFTY": _dates(-9, -2, 18, 46)})
    v = ar.detect_weekly_staleness()
    assert v["stale"] is True
    assert "NIFTY" in v["staleIndices"]


def test_monthly_only_index_never_reads_stale(monkeypatch):
    # BANKNIFTY-style master: one expiry per month everywhere → zero weeklies
    # by classification → structurally monthly-only, never staleness.
    m1 = TODAY + timedelta(days=18)
    m2 = m1 + timedelta(days=35)
    _set_master(monkeypatch, {"BANKNIFTY": [m1 - timedelta(days=63), m1, m2]})
    v = ar.detect_weekly_staleness()
    assert v["stale"] is False


def test_master_not_loaded_needs_refresh(monkeypatch):
    monkeypatch.setattr(sm, "ensure_loaded",
                        lambda: (False, "SYMBOL_MASTER_FILE_NOT_FOUND"))
    v = ar.detect_weekly_staleness()
    assert v["stale"] is True
    assert "MASTER_NOT_LOADED" in v["reason"]


# ── maybe_auto_refresh guards ────────────────────────────────────────────────
def _stale_master(monkeypatch):
    _set_master(monkeypatch, {"NIFTY": _dates(-9, -2, 18)})


def test_fresh_master_does_not_refresh(monkeypatch):
    _set_master(monkeypatch, {"NIFTY": _dates(4, 11, 18)})
    called = []
    monkeypatch.setattr(ar, "detect_weekly_staleness", ar.detect_weekly_staleness)
    res = asyncio.run(ar.maybe_auto_refresh("TEST"))
    assert res["refreshed"] is False and res["reason"] == "FRESH"
    assert called == []


def test_engine_running_hard_skips_refresh(monkeypatch):
    _stale_master(monkeypatch)
    monkeypatch.setattr(ar, "_any_engine_running", lambda: ["NIFTY"])
    res = asyncio.run(ar.maybe_auto_refresh("TEST"))
    assert res.get("skipped") is True
    assert "ENGINE_RUNNING" in res["reason"]


def test_unknown_engine_state_fails_closed(monkeypatch):
    # If the runner registry cannot be read, treat engines as running (no swap).
    _stale_master(monkeypatch)

    def _boom():
        raise RuntimeError("registry unavailable")
    monkeypatch.setattr("app.strategy.strategy_runner.get_all_runners", _boom)
    res = asyncio.run(ar.maybe_auto_refresh("TEST"))
    assert res.get("skipped") is True
    assert "ENGINE_RUNNING:UNKNOWN" in res["reason"]


def test_successful_refresh_replaces_and_reloads(monkeypatch):
    _stale_master(monkeypatch)
    events = []

    def _fake_run_refresh(replace_active=False):
        events.append(("run_refresh", replace_active))
        # After 'replacement', the master has future weeklies again.
        _set_master(monkeypatch, {"NIFTY": _dates(4, 11, 18)})
        return {"activeFileReplaced": True}

    monkeypatch.setattr("scripts.refresh_fyers_symbol_master.run_refresh",
                        _fake_run_refresh)
    monkeypatch.setattr(sm, "reload", lambda: (events.append("reload") or (True, None)))
    monkeypatch.setattr(sm, "master_info", lambda: {"rowCount": 15810})

    res = asyncio.run(ar.maybe_auto_refresh("TEST"))
    assert res["refreshed"] is True and res["reloadOk"] is True
    assert res["postRefreshStale"] is False
    assert events == [("run_refresh", True), "reload"]


def test_blocked_refresh_is_fail_closed(monkeypatch):
    _stale_master(monkeypatch)
    monkeypatch.setattr(
        "scripts.refresh_fyers_symbol_master.run_refresh",
        lambda replace_active=False: {"activeFileReplaced": False,
                                      "replacementBlocked": "VALIDATION_FAILED"})
    reloaded = []
    monkeypatch.setattr(sm, "reload", lambda: reloaded.append(1))
    res = asyncio.run(ar.maybe_auto_refresh("TEST"))
    assert res["refreshed"] is False
    assert "VALIDATION_FAILED" in res["reason"]
    assert reloaded == []  # old master untouched in-process


def test_throttle_one_attempt_per_interval(monkeypatch):
    _stale_master(monkeypatch)
    calls = []
    monkeypatch.setattr(
        "scripts.refresh_fyers_symbol_master.run_refresh",
        lambda replace_active=False: (calls.append(1),
                                      {"activeFileReplaced": False,
                                       "replacementBlocked": "X"})[1])
    asyncio.run(ar.maybe_auto_refresh("TEST"))
    res2 = asyncio.run(ar.maybe_auto_refresh("TEST"))
    assert len(calls) == 1
    assert res2.get("skipped") is True and res2["reason"] == "THROTTLED"
