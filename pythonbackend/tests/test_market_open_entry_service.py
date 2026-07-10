"""LIVE-25 — MarketOpenEntryService unit tests.

Drives the real service over a fake runner (offline; no broker, no DB). Covers
the operator-approved semantics:
  * arm at start_time INCLUDING seconds (old helper dropped them),
  * execute as soon as both legs are session-valid (fresh path and late-tick path),
  * entry price = live CE+PE at execution (not first-session tick),
  * bounded wait: expire loudly at start_time + MARKET_OPEN_TICK_WAIT_SEC,
  * one-shot per strike per session (forced_entry_used semantics unchanged),
  * account-halt / time-exit / disabled-checkbox guards,
  * handoff via runner._execute_entry with is_forced_entry=True (single boundary).
Do not delete or skip.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.strategy.market_open_entry_service import (
    MarketOpenEntryService, MARKET_OPEN_TICK_WAIT_SEC, parse_start_time,
)
from app.strategy.types import StrikeLabel
from app.strategy.utils import MARKET_TZ


# ── fakes ────────────────────────────────────────────────────────────────────
def _days():
    return SimpleNamespace(is_enabled=lambda wd: True)


def _scope(allowed=True):
    return SimpleNamespace(is_in_scope=lambda v: allowed)


def _leg(*, ignore_logic=True, enabled=True, start_time="09:15:40", scope_allowed=True,
         restrict_scope=True):
    return SimpleNamespace(
        ignore_logic=ignore_logic, enabled=enabled, start_time=start_time,
        scope=_scope(scope_allowed), restrict_scope=restrict_scope,
        max_trades=5, days=_days(), adx_threshold=20.0, strict_entry=False,
    )


def _strike(*, ce_valid=True, pe_valid=True, forced_used=False):
    return SimpleNamespace(
        is_flat=True, forced_entry_used=forced_used,
        ce_session_tick_valid=ce_valid, pe_session_tick_valid=pe_valid,
        ce_first_session_ltp=70.0, pe_first_session_ltp=65.0,
        ce_first_session_ltt=1, pe_first_session_ltt=1,
        lSig=0, lSigLong=0, cnt_short=0, cnt_long=0,
        indicators=None,
    )


def _runner(*, short=None, long_=None, halted=False, te_blocked=False):
    r = SimpleNamespace()
    r.config = SimpleNamespace(short=short or _leg(),
                               long=long_ or _leg(ignore_logic=False))
    r._mtm_halted = {"account": halted}
    r._entry_blocked_by_time_exit = lambda side, now: (te_blocked, "ENTRY_BLOCKED_TIME_EXIT")
    r._execute_entry = AsyncMock()
    return r


def _bar():
    return SimpleNamespace(ema=0.0, vwma=0.0, vwap=0.0)


def _ist(h, m, s):
    """A weekday (Fri 2026-07-10) IST timestamp inside the trading session."""
    return datetime(2026, 7, 10, h, m, s, tzinfo=MARKET_TZ)


async def _tick(runner, strike, now, *, ce=71.5, pe=66.25):
    await MarketOpenEntryService(runner).on_tick(
        label=StrikeLabel.S3, strike=strike,
        strike_cfg=SimpleNamespace(enabled=True), bar=_bar(),
        ce_ltp=ce, pe_ltp=pe, now=now,
    )


# ── parse_start_time honours seconds ─────────────────────────────────────────
def test_parse_start_time_honours_seconds():
    now = _ist(9, 0, 0)
    assert parse_start_time(now, "09:15:40").second == 40
    assert parse_start_time(now, "09:15").second == 0
    assert parse_start_time(now, "0915") == parse_start_time(now, "09:15")
    assert parse_start_time(now, None) is None
    assert parse_start_time(now, "junk") is None


# ── happy path: ticks valid at start → enter at live price ──────────────────
@pytest.mark.asyncio
async def test_enters_at_start_time_with_live_price():
    r = _runner()
    s = _strike()
    await _tick(r, s, _ist(9, 15, 41), ce=71.5, pe=66.25)
    assert s.forced_entry_used is True
    r._execute_entry.assert_awaited_once()
    kwargs = r._execute_entry.await_args.kwargs
    # entry price = live CE+PE at execution, NOT first-session sum (70+65)
    assert kwargs["override_entry_price"] == pytest.approx(137.75)
    assert kwargs["is_forced_entry"] is True
    sig = r._execute_entry.await_args.args[1]
    assert sig.sell is True and sig.trig == "FORCED_TICK"


@pytest.mark.asyncio
async def test_not_armed_before_start_time_seconds_respected():
    """09:15:10 with start 09:15:40 must NOT enter — the old helper dropped the
    seconds and would have armed (and expired) a 09:15:00–09:15:07 window."""
    r = _runner()
    s = _strike()
    await _tick(r, s, _ist(9, 15, 10))
    r._execute_entry.assert_not_awaited()
    assert s.forced_entry_used is False  # still pending, not consumed


# ── late ticks: waits, then enters when legs become valid ────────────────────
@pytest.mark.asyncio
async def test_waits_for_late_ticks_then_enters():
    r = _runner()
    s = _strike(ce_valid=False, pe_valid=False)
    # 09:15:45 — armed but legs not session-valid yet → wait, no consume.
    await _tick(r, s, _ist(9, 15, 45))
    r._execute_entry.assert_not_awaited()
    assert s.forced_entry_used is False
    # 09:16:30 — ticks became valid (inside the 120s wait) → enter.
    s.ce_session_tick_valid = True
    s.pe_session_tick_valid = True
    await _tick(r, s, _ist(9, 16, 30), ce=80.0, pe=75.0)
    r._execute_entry.assert_awaited_once()
    assert r._execute_entry.await_args.kwargs["override_entry_price"] == pytest.approx(155.0)
    assert s.forced_entry_used is True


# ── deadline: expires loudly, one-shot ───────────────────────────────────────
@pytest.mark.asyncio
async def test_expires_after_wait_window_no_entry():
    r = _runner()
    s = _strike(ce_valid=False, pe_valid=False)
    late = _ist(9, 15, 41) + timedelta(seconds=MARKET_OPEN_TICK_WAIT_SEC + 30)
    await _tick(r, s, late)
    r._execute_entry.assert_not_awaited()
    assert s.forced_entry_used is True  # consumed → normal signals take over


@pytest.mark.asyncio
async def test_one_shot_never_refires():
    r = _runner()
    s = _strike()
    await _tick(r, s, _ist(9, 15, 41))
    await _tick(r, s, _ist(9, 15, 42))
    await _tick(r, s, _ist(9, 15, 43))
    assert r._execute_entry.await_count == 1


# ── guards ───────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_checkbox_off_is_noop():
    r = _runner(short=_leg(ignore_logic=False))
    s = _strike()
    await _tick(r, s, _ist(9, 15, 41))
    r._execute_entry.assert_not_awaited()
    assert s.forced_entry_used is False


@pytest.mark.asyncio
async def test_account_halt_blocks():
    r = _runner(halted=True)
    s = _strike()
    await _tick(r, s, _ist(9, 15, 41))
    r._execute_entry.assert_not_awaited()


@pytest.mark.asyncio
async def test_out_of_scope_strike_blocks():
    r = _runner(short=_leg(scope_allowed=False))
    s = _strike()
    await _tick(r, s, _ist(9, 15, 41))
    r._execute_entry.assert_not_awaited()
    assert s.forced_entry_used is False


@pytest.mark.asyncio
async def test_time_exit_block_consumes_without_entry():
    """Mirrors the old path: time-exit block marks used and skips the entry."""
    r = _runner(te_blocked=True)
    s = _strike()
    await _tick(r, s, _ist(9, 15, 41))
    r._execute_entry.assert_not_awaited()
    assert s.forced_entry_used is True


@pytest.mark.asyncio
async def test_not_flat_strike_is_ignored():
    r = _runner()
    s = _strike()
    s.is_flat = False
    await _tick(r, s, _ist(9, 15, 41))
    r._execute_entry.assert_not_awaited()


# ── long side ────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_long_side_enters_when_configured():
    r = _runner(short=_leg(ignore_logic=False),
                long_=_leg(ignore_logic=True, start_time="09:15:40"))
    s = _strike()
    await _tick(r, s, _ist(9, 15, 41), ce=71.5, pe=66.25)
    r._execute_entry.assert_awaited_once()
    sig = r._execute_entry.await_args.args[1]
    assert sig.buy is True
    assert s.forced_entry_used is True
