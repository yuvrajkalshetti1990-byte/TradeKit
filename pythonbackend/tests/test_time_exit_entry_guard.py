"""Server-side time-exit entry lifecycle guard (deliberate Pine-parity deviation,
StrategyRunner acceptance-layer only). Offline; no broker call; no DB mutation;
no LIVE enablement. entry_engine.py is NOT touched by this guard.

Covers:
  - strict ``>=`` cutoff blocks at/after the configured timeExit (SHORT + LONG)
  - entries strictly before the cutoff remain allowed
  - disabled timeExit never blocks on cutoff
  - re-entry lock after TIME_EXIT fires, per-direction
  - _execute_exit sets the lock ONLY for reason == "TIME_EXIT" (signal exit unaffected)
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.strategy.strategy_runner import StrategyRunner

IST = ZoneInfo("Asia/Kolkata")


def _cfg(short_te=(True, 14, 30), long_te=(True, 15, 10)):
    short = SimpleNamespace(
        time_exit_enabled=short_te[0], time_exit_hour=short_te[1], time_exit_minute=short_te[2],
    )
    long = SimpleNamespace(
        time_exit_enabled=long_te[0], time_exit_hour=long_te[1], time_exit_minute=long_te[2],
    )
    return SimpleNamespace(short=short, long=long)


def _self(fired=None, cfg=None):
    return SimpleNamespace(config=cfg or _cfg(), _time_exit_fired=set(fired or set()))


def _blocked(fired_self, direction, t):
    return StrategyRunner._entry_blocked_by_time_exit(fired_self, direction, t)


def _ist(h, m, s=0):
    return datetime(2026, 6, 18, h, m, s, tzinfo=IST)


# ── cutoff: strict >= ─────────────────────────────────────────────────────────

def test_short_before_cutoff_allowed():
    blocked, reason = _blocked(_self(), "SHORT", _ist(14, 27))
    assert blocked is False and reason == ""


def test_short_at_cutoff_blocked():
    blocked, reason = _blocked(_self(), "SHORT", _ist(14, 30, 0))
    assert blocked is True and reason == "ENTRY_BLOCKED_AFTER_TIME_EXIT_CUTOFF"


def test_short_after_cutoff_blocked():
    blocked, reason = _blocked(_self(), "SHORT", _ist(14, 33))
    assert blocked is True and reason == "ENTRY_BLOCKED_AFTER_TIME_EXIT_CUTOFF"


def test_long_at_cutoff_blocked():
    blocked, reason = _blocked(_self(), "LONG", _ist(15, 10, 0))
    assert blocked is True and reason == "ENTRY_BLOCKED_AFTER_TIME_EXIT_CUTOFF"


def test_long_after_cutoff_blocked():
    blocked, reason = _blocked(_self(), "LONG", _ist(15, 12))
    assert blocked is True and reason == "ENTRY_BLOCKED_AFTER_TIME_EXIT_CUTOFF"


def test_long_before_cutoff_allowed():
    blocked, _ = _blocked(_self(), "LONG", _ist(14, 30))  # before 15:10
    assert blocked is False


def test_disabled_time_exit_never_blocks_on_cutoff():
    s = _self(cfg=_cfg(short_te=(False, 14, 30)))
    blocked, reason = _blocked(s, "SHORT", _ist(14, 33))
    assert blocked is False and reason == ""


def test_naive_datetime_handled():
    # No tzinfo → treated as IST wall-clock; 14:33 still blocks SHORT.
    blocked, reason = _blocked(_self(), "SHORT", datetime(2026, 6, 18, 14, 33))
    assert blocked is True and reason == "ENTRY_BLOCKED_AFTER_TIME_EXIT_CUTOFF"


# ── re-entry lock (per-direction) ─────────────────────────────────────────────

def test_reentry_lock_short_blocks_before_cutoff():
    s = _self(fired={"SHORT"})
    blocked, reason = _blocked(s, "SHORT", _ist(11, 57))  # well before cutoff
    assert blocked is True and reason == "ENTRY_BLOCKED_AFTER_TIME_EXIT_FIRED"


def test_reentry_lock_is_per_direction():
    s = _self(fired={"SHORT"})
    # LONG not fired and before its cutoff → still allowed
    blocked, reason = _blocked(s, "LONG", _ist(11, 57))
    assert blocked is False and reason == ""


def test_reentry_lock_long_blocks():
    s = _self(fired={"LONG"})
    blocked, reason = _blocked(s, "LONG", _ist(11, 57))
    assert blocked is True and reason == "ENTRY_BLOCKED_AFTER_TIME_EXIT_FIRED"


# ── _execute_exit sets the session lock only for TIME_EXIT ─────────────────────

def _exit_self():
    class _ES:
        async def execute_exit(self, **kw):
            return SimpleNamespace(accepted=True, error_code=None, message=None)

    strike = SimpleNamespace(
        current_trade_id="T1", has_short=True, is_long=False,
        close=70.0, lSig=-1, lSigLong=0, xt=None, sl_safe=True,
    )
    return SimpleNamespace(
        strikes={"S3": strike}, _time_exit_fired=set(), execution_service=_ES(),
    ), strike


@pytest.mark.asyncio
async def test_execute_exit_time_exit_sets_short_lock():
    s, _ = _exit_self()
    exit_result = SimpleNamespace(reason="TIME_EXIT")
    await StrategyRunner._execute_exit(s, "S3", exit_result, None, _ist(14, 30, 22))
    assert "SHORT" in s._time_exit_fired


@pytest.mark.asyncio
async def test_execute_exit_signal_exit_does_not_lock():
    s, _ = _exit_self()
    exit_result = SimpleNamespace(reason="SIGNAL_EXIT")
    await StrategyRunner._execute_exit(s, "S3", exit_result, None, _ist(11, 15))
    assert s._time_exit_fired == set()


@pytest.mark.asyncio
async def test_execute_exit_time_exit_long_sets_long_lock():
    s, strike = _exit_self()
    strike.has_short = False
    strike.is_long = True
    exit_result = SimpleNamespace(reason="TIME_EXIT")
    await StrategyRunner._execute_exit(s, "S3", exit_result, None, _ist(15, 10, 9))
    assert "LONG" in s._time_exit_fired and "SHORT" not in s._time_exit_fired


# ── restart-near-cutoff scenario (14:30 re-entry blocked) ──────────────────────

def test_restart_session_at_cutoff_blocks_new_short():
    # Restart session re-enters at 14:30:00 (== cutoff) → must be blocked.
    blocked, reason = _blocked(_self(), "SHORT", _ist(14, 30, 0))
    assert blocked is True and reason == "ENTRY_BLOCKED_AFTER_TIME_EXIT_CUTOFF"
