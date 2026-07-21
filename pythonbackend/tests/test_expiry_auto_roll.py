"""EXP-ROLL (2026-07-08) — internal expiry management.

1. Trading-expiry semantics: CURRENT_WEEKLY = nearest future expiry. In the
   monthly-expiry week the nearest expiry IS the monthly contract, so the
   monthly is auto-selected (previously skipped to next month's first weekly).
   Monthly-only indices (BANKNIFTY) resolve instead of erroring.
2. The 09:08 auto-apply writes the selection's expiry into the saved config
   (previously only strikes were applied — the config expiry never rolled,
   which is how it got stuck on an expired date).
"""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest

import app.routes.auto_strike_routes as asr
import app.services.auto_schedule as sch
import app.services.symbol_master_autorefresh as ar


@pytest.fixture(autouse=True)
def _no_sm_auto_refresh(monkeypatch):
    """SM-AUTO: broker_expiries kicks a background master refresh when it
    computes STALE_MASTER_SUSPECTED. Stub it here so the stale-warning tests
    never trigger a real FYERS download — the refresh path has its own tests
    (test_symbol_master_autorefresh.py)."""
    async def _noop(trigger):
        return {"refreshed": False, "reason": "TEST_STUB"}
    monkeypatch.setattr(ar, "maybe_auto_refresh", _noop)


# NIFTY-like master: Tuesday weeklies; monthly = last expiry of each month.
# July 2026: weeklies 07,14,21 + monthly 28. August: 04,11,18 + monthly 25.
_EXPIRIES = [
    date(2026, 7, 7), date(2026, 7, 14), date(2026, 7, 21), date(2026, 7, 28),
    date(2026, 8, 4), date(2026, 8, 11), date(2026, 8, 18), date(2026, 8, 25),
    date(2026, 12, 29),  # far quarterly/LEAP-style monthly
]


def _resolve(monkeypatch, today: date, mode: str, expiries=None, custom=None):
    monkeypatch.setattr(asr.sm, "list_expiry_dates", lambda idx: list(expiries or _EXPIRIES))
    monkeypatch.setattr(asr, "_ist_today", lambda: today)
    return asr._resolve_expiry("NIFTY", mode, custom)


def test_normal_week_picks_current_weekly(monkeypatch):
    d, err = _resolve(monkeypatch, date(2026, 7, 8), "CURRENT_WEEKLY")
    assert err is None and d == date(2026, 7, 14)


def test_monthly_week_picks_the_monthly_contract(monkeypatch):
    """Jul 22–28 (after the 21st weekly): nearest expiry is the Jul-28 monthly.
    The old classification-based logic skipped to Aug 4 — wrong for an
    intraday weekly trader."""
    d, err = _resolve(monkeypatch, date(2026, 7, 22), "CURRENT_WEEKLY")
    assert err is None and d == date(2026, 7, 28)


def test_expiry_day_itself_still_selects_that_expiry(monkeypatch):
    d, err = _resolve(monkeypatch, date(2026, 7, 14), "CURRENT_WEEKLY")
    assert err is None and d == date(2026, 7, 14)


def test_next_weekly_is_second_nearest_across_monthly_boundary(monkeypatch):
    # From Jul 22: nearest = Jul 28 (monthly), next = Aug 4 (weekly).
    d, err = _resolve(monkeypatch, date(2026, 7, 22), "NEXT_WEEKLY")
    assert err is None and d == date(2026, 8, 4)


def test_next_weekly_skips_a_monthly_that_is_the_calendar_second_nearest(monkeypatch):
    """Reported bug: from Jul 21 (a genuine weekly, one week before the
    monthly), the old logic took the 2nd-nearest CALENDAR date (Jul 28, the
    monthly) as "Next Weekly" — showing the same contract as Monthly under a
    different label. Next Weekly must skip any monthly-classified date and
    resolve to the next genuine weekly: Aug 4."""
    d, err = _resolve(monkeypatch, date(2026, 7, 21), "NEXT_WEEKLY")
    assert err is None and d == date(2026, 8, 4)
    # Current Weekly and Monthly must NOT collide with this Next Weekly value.
    cw, _ = _resolve(monkeypatch, date(2026, 7, 21), "CURRENT_WEEKLY")
    mo, _ = _resolve(monkeypatch, date(2026, 7, 21), "MONTHLY")
    assert cw == date(2026, 7, 21)
    assert mo == date(2026, 7, 28)
    assert d not in (cw, mo)


def test_next_weekly_falls_back_to_next_monthly_for_monthly_only_index(monkeypatch):
    """BANKNIFTY-style master: no date is ever classified as a genuine weekly,
    so Next Weekly has no weekly candidate. Falls back to the next monthly
    after Current Weekly (operator-chosen behavior) instead of erroring."""
    monthlies_only = [date(2026, 7, 28), date(2026, 8, 25), date(2026, 9, 29)]
    d, err = _resolve(monkeypatch, date(2026, 7, 8), "NEXT_WEEKLY", expiries=monthlies_only)
    assert err is None and d == date(2026, 8, 25)


def test_monthly_only_index_resolves_instead_of_erroring(monkeypatch):
    """BANKNIFTY has no weeklies — CURRENT_WEEKLY must resolve to the nearest
    monthly (previously NO_EXPIRY_AVAILABLE)."""
    monthlies_only = [date(2026, 7, 28), date(2026, 8, 25), date(2026, 9, 29)]
    d, err = _resolve(monkeypatch, date(2026, 7, 8), "CURRENT_WEEKLY", expiries=monthlies_only)
    assert err is None and d == date(2026, 7, 28)


def test_monthly_mode_unchanged(monkeypatch):
    d, err = _resolve(monkeypatch, date(2026, 7, 8), "MONTHLY")
    assert err is None and d == date(2026, 7, 28)


def test_no_future_expiry_still_errors(monkeypatch):
    d, err = _resolve(monkeypatch, date(2031, 1, 1), "CURRENT_WEEKLY")
    assert d is None and err["errorCode"] == "NO_EXPIRY_AVAILABLE"


# ── auto-apply writes expiry into config ─────────────────────────────────────

class _FakeConfig:
    def __init__(self):
        self.execution_mode = "PAPER"
        self.expiry_dd, self.expiry_mm, self.expiry_yy = 7, 7, 26  # stale
        self.saved = False
        self.strikes = []
        self.index = SimpleNamespace(value="NIFTY")

    def save_to_disk(self):
        self.saved = True


@pytest.mark.asyncio
async def test_apply_and_start_rolls_config_expiry(monkeypatch):
    cfg = _FakeConfig()
    from app.strategy.config import StrategyConfig
    monkeypatch.setattr(StrategyConfig, "load_from_disk", classmethod(lambda cls, idx: cfg))
    monkeypatch.setattr(sch, "_apply_strikes_to_config", lambda c, s: 5)

    from app.runtime import registry
    started = {}
    async def _fake_start(config):
        started["config"] = config
        return SimpleNamespace(state=SimpleNamespace(is_warming_up=False))
    monkeypatch.setattr(registry, "get_runner", lambda idx: None)
    monkeypatch.setattr(registry, "start_runner", _fake_start)
    monkeypatch.setattr(sch.sm, "mark_applied", _async_noop)

    await sch._apply_and_start(
        "NIFTY", {"strikes": [1, 2, 3, 4, 5], "expiry": "2026-07-14"}, "2026-07-09")

    assert (cfg.expiry_dd, cfg.expiry_mm, cfg.expiry_yy) == (14, 7, 26)
    assert cfg.saved and started["config"] is cfg


@pytest.mark.asyncio
async def test_apply_and_start_missing_expiry_fails_open(monkeypatch):
    """No expiry in the selection → config expiry untouched (never corrupted)."""
    cfg = _FakeConfig()
    from app.strategy.config import StrategyConfig
    monkeypatch.setattr(StrategyConfig, "load_from_disk", classmethod(lambda cls, idx: cfg))
    monkeypatch.setattr(sch, "_apply_strikes_to_config", lambda c, s: 5)

    from app.runtime import registry
    async def _fake_start(config):
        return SimpleNamespace(state=SimpleNamespace(is_warming_up=False))
    monkeypatch.setattr(registry, "get_runner", lambda idx: None)
    monkeypatch.setattr(registry, "start_runner", _fake_start)
    monkeypatch.setattr(sch.sm, "mark_applied", _async_noop)

    await sch._apply_and_start("NIFTY", {"strikes": [1, 2, 3, 4, 5]}, "2026-07-09")
    assert (cfg.expiry_dd, cfg.expiry_mm, cfg.expiry_yy) == (7, 7, 26)


async def _async_noop(*a, **k):
    return None


# ── stale-master guard (broker_expiries warnings) ────────────────────────────

@pytest.mark.asyncio
async def test_stale_master_warning_fires_for_weekly_index(monkeypatch):
    """Stale-master shape (only monthlies survive): currentWeekly falls back to
    a monthly AND the STALE_MASTER_SUSPECTED warning must fire."""
    stale = [date(2026, 7, 28), date(2026, 8, 25), date(2026, 12, 29)]
    monkeypatch.setattr(asr.sm, "ensure_loaded", lambda: (True, None))
    monkeypatch.setattr(asr.sm, "master_info", lambda: {"rowCount": 3})
    monkeypatch.setattr(asr.sm, "list_expiry_dates", lambda idx: list(stale))
    monkeypatch.setattr(asr, "_ist_today", lambda: date(2026, 7, 8))
    res = await asr.broker_expiries(index="NIFTY")
    assert res["status"] == "success"
    assert res["data"]["currentWeekly"] == "2026-07-28"
    assert any(w.startswith("STALE_MASTER_SUSPECTED") for w in res["data"]["warnings"])


@pytest.mark.asyncio
async def test_no_stale_warning_with_fresh_master(monkeypatch):
    monkeypatch.setattr(asr.sm, "ensure_loaded", lambda: (True, None))
    monkeypatch.setattr(asr.sm, "master_info", lambda: {"rowCount": 9})
    monkeypatch.setattr(asr.sm, "list_expiry_dates", lambda idx: list(_EXPIRIES))
    monkeypatch.setattr(asr, "_ist_today", lambda: date(2026, 7, 8))
    res = await asr.broker_expiries(index="NIFTY")
    assert res["data"]["currentWeekly"] == "2026-07-14"
    assert not any(w.startswith("STALE_MASTER_SUSPECTED") for w in res["data"]["warnings"])


@pytest.mark.asyncio
async def test_no_stale_warning_for_monthly_only_banknifty(monkeypatch):
    monthlies = [date(2026, 7, 28), date(2026, 8, 25)]
    monkeypatch.setattr(asr.sm, "ensure_loaded", lambda: (True, None))
    monkeypatch.setattr(asr.sm, "master_info", lambda: {"rowCount": 2})
    monkeypatch.setattr(asr.sm, "list_expiry_dates", lambda idx: list(monthlies))
    monkeypatch.setattr(asr, "_ist_today", lambda: date(2026, 7, 8))
    res = await asr.broker_expiries(index="BANKNIFTY")
    assert res["data"]["currentWeekly"] == "2026-07-28"
    assert not any(w.startswith("STALE_MASTER_SUSPECTED") for w in res["data"]["warnings"])
