"""Phase C — server-side IST scheduler. Offline; no broker call; no real engine
start (boundaries mocked); no LIVE enablement. Covers IST time gating,
once-per-day idempotency, restart reconstruction, stale/manual fail-closed, and
the active-trade hot-reload guard.
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from app.services import auto_schedule as sch
from app.services import strike_selection_master as sm

IST = ZoneInfo("Asia/Kolkata")

_SETTINGS = {
    "autoStartPaperEngineEnabled": True,
    "autoStartPaperEngineTimeIst": "09:01",
    "autoStrikeSelectionEnabled": True,
    "autoStrikeSelectionTimeIst": "09:08",
    "autoStrikeSelectionSource": "LIVE_QUOTE",
    "autoStrikeManualOverrideAllowed": True,
    "defaultIndex": "NIFTY",
}

_PREVIEW_FRESH = {"status": "success", "data": {
    "validation": {"status": "PASS"},
    "reference": {"price": 24048.5, "referenceFresh": True, "source": "FYERS_QUOTE:X",
                  "quoteTime": "T", "ageSeconds": 1.0},
    "resolvedStrikes": [{"label": "S3", "strike": 24050}], "expiry": "2026-06-23"}}

_PREVIEW_STALE = {"status": "success", "data": {
    "validation": {"status": "PASS"},
    "reference": {"price": 24048.5, "referenceFresh": False},
    "resolvedStrikes": [{"label": "S3", "strike": 24050}], "expiry": "2026-06-23"}}


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "sched.db")
    await dbase.init_db()
    return dbase


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    sch._state = sch._SchedulerState()
    monkeypatch.setattr(sch.au, "load_settings", lambda: dict(_SETTINGS))
    monkeypatch.setattr(sch, "_is_market_day", lambda idx, now: True)
    yield


def _at(h, m, s=0):
    return datetime(2026, 6, 18, h, m, s, tzinfo=IST)


# ── time gating / IST ─────────────────────────────────────────────────────────

def test_hhmm_to_min():
    assert sch._hhmm_to_min("09:08") == 9 * 60 + 8


@pytest.mark.asyncio
async def test_before_times_no_actions(db_ready, monkeypatch):
    monkeypatch.setattr(sch, "_apply_and_start", _noop_apply())
    monkeypatch.setattr(sm, "run_auto_strike_preview", _aresult(_PREVIEW_FRESH))
    r = await sch.run_tick(_at(8, 59))
    assert r["actions"] == []


@pytest.mark.asyncio
async def test_prepare_fires_once(db_ready, monkeypatch):
    monkeypatch.setattr(sch, "_apply_and_start", _noop_apply())
    monkeypatch.setattr(sm, "run_auto_strike_preview", _aresult(_PREVIEW_FRESH))
    r1 = await sch.run_tick(_at(9, 1))
    assert "prepare" in r1["actions"]
    r2 = await sch.run_tick(_at(9, 2))
    assert "prepare" not in r2["actions"]  # idempotent


@pytest.mark.asyncio
async def test_select_fires_once_and_saves(db_ready, monkeypatch):
    applied = _recorder()
    monkeypatch.setattr(sch, "_apply_and_start", applied.fn)
    monkeypatch.setattr(sm, "run_auto_strike_preview", _aresult(_PREVIEW_FRESH))
    r1 = await sch.run_tick(_at(9, 8))
    assert "select" in r1["actions"]
    assert applied.calls == 1
    # master saved as AUTO
    assert (await sm.get_status("NIFTY", "2026-06-18"))["source"] == sm.SOURCE_AUTO
    r2 = await sch.run_tick(_at(9, 9))
    assert "select" not in r2["actions"]  # idempotent


# ── fail-closed ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_stale_quote_fails_closed(db_ready, monkeypatch):
    applied = _recorder()
    monkeypatch.setattr(sch, "_apply_and_start", applied.fn)
    monkeypatch.setattr(sm, "run_auto_strike_preview", _aresult(_PREVIEW_STALE))
    await sch.run_tick(_at(9, 8))
    assert applied.calls == 0  # engine NOT started
    assert await sm.get_current("NIFTY", "2026-06-18") is None  # nothing saved
    assert sch._state.warmup_status == "FAILED"


@pytest.mark.asyncio
async def test_manual_override_not_overwritten(db_ready, monkeypatch):
    await sm.save_manual_selection("NIFTY", "2026-06-18", [{"label": "S3", "strike": 24000}], "2026-06-23")
    applied = _recorder()
    monkeypatch.setattr(sch, "_apply_and_start", applied.fn)
    monkeypatch.setattr(sm, "run_auto_strike_preview", _aresult(_PREVIEW_FRESH))
    await sch.run_tick(_at(9, 8))
    cur = await sm.get_current("NIFTY", "2026-06-18")
    assert cur["source"] == sm.SOURCE_MANUAL and cur["strikes"][0]["strike"] == 24000
    assert applied.calls == 1  # still applies/starts using MANUAL strikes


# ── market-day / disabled gating ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_not_market_day_skips(db_ready, monkeypatch):
    monkeypatch.setattr(sch, "_is_market_day", lambda idx, now: False)
    monkeypatch.setattr(sch, "_apply_and_start", _noop_apply())
    r = await sch.run_tick(_at(9, 8))
    assert r["reason"] == "not_market_day" and r["actions"] == []


@pytest.mark.asyncio
async def test_automation_disabled_skips(db_ready, monkeypatch):
    monkeypatch.setattr(sch.au, "load_settings", lambda: {
        **_SETTINGS, "autoStartPaperEngineEnabled": False, "autoStrikeSelectionEnabled": False})
    r = await sch.run_tick(_at(9, 8))
    assert r["reason"] == "automation_disabled"


# ── restart-safe reconstruction ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_restart_no_duplicate_select(db_ready, monkeypatch):
    # Simulate: master already has today's AUTO row (prior process ran 09:08).
    await sm.save_auto_selection("NIFTY", "2026-06-18", {
        "strikes": [{"label": "S3", "strike": 24050}], "expiry": "2026-06-23",
        "quote_value": 24048.5, "fresh": True})
    applied = _recorder()
    monkeypatch.setattr(sch, "_apply_and_start", applied.fn)
    monkeypatch.setattr(sm, "run_auto_strike_preview", _aresult(_PREVIEW_FRESH))
    r = await sch.run_tick(_at(9, 9))  # fresh process state, but master row exists
    assert "select" not in r["actions"]  # reconstructed as done
    assert applied.calls == 0


# ── active-trade guard in _apply_and_start ────────────────────────────────────

@pytest.mark.asyncio
async def test_active_trade_blocks_apply(monkeypatch):
    import app.strategy.strategy_runner as sr
    fake_runner = SimpleNamespace(state=SimpleNamespace(
        engine_running=True, active_trades=[SimpleNamespace(is_active=True)], is_warming_up=False))
    monkeypatch.setattr(sr, "get_runner", lambda idx: fake_runner)

    def _boom(*a, **k):
        raise AssertionError("start_runner must NOT be called with an active trade")
    monkeypatch.setattr(sr, "start_runner", _boom)

    await sch._apply_and_start("NIFTY", {"strikes": [{"label": "S3", "strike": 24050}]}, "2026-06-18")
    assert sch._state.warmup_status == "SKIPPED"


# ── LIVE gate unchanged ───────────────────────────────────────────────────────

def test_capability_unchanged():
    from app.adapters import zerodha_live_adapter as zla
    assert zla.LIVE_SEND_CAPABILITY_IMPLEMENTED is False


# ── helpers ───────────────────────────────────────────────────────────────────

def _aresult(value):
    async def _f(*a, **k):
        return value
    return _f


def _noop_apply():
    async def _f(*a, **k):
        return None
    return _f


class _recorder:
    def __init__(self):
        self.calls = 0

    @property
    def fn(self):
        async def _f(*a, **k):
            self.calls += 1
        return _f
