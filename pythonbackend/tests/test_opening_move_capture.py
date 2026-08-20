"""Opening Move Strike — outcome-capture guards (post-review regression locks).

Covers the two failure modes that would silently corrupt the PRIMARY metric:
  1. armed after 09:15 (mid-window restart) → must NOT sample, must leave the
     candle fallback free to own the capture;
  2. the first sample must be a real today-session trade, never yesterday's
     closing print (which would fold the overnight gap into MFE/hit10).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

import app.services.opening_move_service as svc
from db.opening_move_models import ensure_opening_move_tables, get_outcomes

_IST = ZoneInfo("Asia/Kolkata")
_DAY = "2026-08-19"

_MASTER = {"strikes": [
    {"label": "S3", "strike": 24000, "ceSymbol": "NSE:CE1", "peSymbol": "NSE:PE1"},
]}


@pytest.fixture()
def throwaway_db(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "om_capture.db")
    return dbase


@pytest_asyncio.fixture()
async def capture_env(throwaway_db, monkeypatch):
    await ensure_opening_move_tables()

    async def fake_master(index, date):
        return _MASTER

    from app.services import strike_selection_master as sm
    monkeypatch.setattr(sm, "get_current", fake_master)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(svc.asyncio, "sleep", no_sleep)
    return monkeypatch


def _clock(start: datetime, step_s: float, hold: int = 2):
    """Monotonic fake IST clock. The first `hold` calls return `start` unchanged
    — capture_outcomes reads the clock twice up front (open_dt, then wait)
    before the sampling loop begins; advancing during that would fake a late
    arm. Subsequent calls advance `step_s` each."""
    state = {"n": 0}

    def _now():
        n = state["n"]
        state["n"] += 1
        if n < hold:
            return start
        return start + timedelta(seconds=step_s * (n - hold + 1))
    return _now


@pytest.mark.asyncio
async def test_late_arm_refuses_to_sample(capture_env, monkeypatch):
    """Restart at 09:16: sampling from here would anchor openPremium mid-window
    and write SAMPLER_1S rows that suppress the candle fallback."""
    monkeypatch.setattr(svc, "_now_ist",
                        lambda: datetime(2026, 8, 19, 9, 16, 0, tzinfo=_IST))
    called = {"quotes": 0}

    def fake_quotes(symbols):
        called["quotes"] += 1
        return {s: {"lp": 100.0, "volume": 5} for s in symbols}

    monkeypatch.setattr(svc, "_quotes_map", fake_quotes)

    res = await svc.capture_outcomes("NIFTY", _DAY)
    assert res == {"status": "SKIPPED", "reason": "LATE_ARM"}
    assert called["quotes"] == 0
    assert await get_outcomes(_DAY, "NIFTY") == []  # fallback stays free to run


@pytest.mark.asyncio
async def test_on_time_arm_still_samples(capture_env, monkeypatch):
    """The late-arm guard must not break the normal 09:14:30 arming path."""
    monkeypatch.setattr(svc, "_now_ist",
                        _clock(datetime(2026, 8, 19, 9, 14, 59, tzinfo=_IST), 30.0))
    monkeypatch.setattr(svc, "_quotes_map",
                        lambda symbols: {s: {"lp": 100.0, "volume": 5} for s in symbols})
    res = await svc.capture_outcomes("NIFTY", _DAY)
    assert res["status"] == "OK"
    assert res["rows"] > 0


@pytest.mark.asyncio
async def test_first_sample_must_be_a_today_session_trade(capture_env, monkeypatch):
    """volume==0 means the print is still yesterday's close — rejected as the
    open anchor. openPremium must be the first volume>0 price."""
    monkeypatch.setattr(svc, "_now_ist",
                        _clock(datetime(2026, 8, 19, 9, 15, 0, tzinfo=_IST), 10.0))

    seq = {"n": 0}

    def fake_quotes(symbols):
        seq["n"] += 1
        # First two polls: yesterday's stale print (no volume today).
        if seq["n"] <= 2:
            return {s: {"lp": 250.0, "volume": 0} for s in symbols}
        return {s: {"lp": 100.0 + seq["n"], "volume": 400} for s in symbols}

    monkeypatch.setattr(svc, "_quotes_map", fake_quotes)

    await svc.capture_outcomes("NIFTY", _DAY)
    rows = await get_outcomes(_DAY, "NIFTY")
    assert rows, "expected captured rows"
    # 250.0 (yesterday) must never become the anchor.
    assert all(r["openPremium"] != 250.0 for r in rows)
    assert all(r["openPremium"] == 103.0 for r in rows)


@pytest.mark.asyncio
async def test_leg_with_no_today_trade_is_not_invented(capture_env, monkeypatch):
    """A leg that never trades produces NO rows rather than a fabricated flat
    series built from yesterday's price."""
    monkeypatch.setattr(svc, "_now_ist",
                        _clock(datetime(2026, 8, 19, 9, 15, 0, tzinfo=_IST), 10.0))
    monkeypatch.setattr(svc, "_quotes_map", lambda symbols: {
        "NSE:CE1": {"lp": 120.0, "volume": 300},
        "NSE:PE1": {"lp": 90.0, "volume": 0},      # never trades today
    })
    await svc.capture_outcomes("NIFTY", _DAY)
    rows = await get_outcomes(_DAY, "NIFTY")
    assert {r["optionType"] for r in rows} == {"CE"}
