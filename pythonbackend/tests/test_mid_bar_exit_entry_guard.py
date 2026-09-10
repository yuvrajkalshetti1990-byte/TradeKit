"""A strike that exited mid-bar must not re-enter on that same bar.

DIV-013 ("don't enter on the bar we just exited") is implemented by the
`exited_short` / `exited_long` flags, which only ever see exits taken by the
candle pass itself. A tick-path exit inside the same bar leaves both False.

Production 2026-09-10, S2 (NIFTY 23400):

    09:15:01.309379  market-open forced entry, SHORT, ep=241.5   (tick path)
    09:15:18         tick FIXED_SL at 261.5, strike goes flat    (tick path)
    09:18:07         candle pass over the 09:15 bar: flat, exited_short=False
                     -> second SHORT at the bar close 250.7, stamped 09:15:00

Two S2 entries one second apart in the P&L table, the later one first, because
candle-path entries are stamped at the BAR timestamp.

Pinned here:
  * a sub-second (tick-path) exit timestamp is recognised as mid-bar
  * a bar-timestamp (candle/replay/backfill) exit is NOT — that path is already
    covered by exited_short/exited_long, and this is what keeps replay
    certification byte-identical. Hence strictly '>'.
  * the guard covers exactly ONE bar; the next bar enters normally
  * it applies to LONG as well as SHORT (strike.xt carries both)
  * a naive xt fails OPEN to pre-guard behavior rather than raising
"""
from __future__ import annotations

import inspect
from datetime import datetime, timedelta

from app.strategy.bar_processor import BarProcessor
from app.strategy.utils import MARKET_TZ

BAR_0915 = datetime(2026, 9, 10, 9, 15, 0, tzinfo=MARKET_TZ)
BAR_0918 = datetime(2026, 9, 10, 9, 18, 0, tzinfo=MARKET_TZ)

# The real S2 numbers.
FORCED_ENTRY_ET = datetime(2026, 9, 10, 9, 15, 1, 309379, tzinfo=MARKET_TZ)
TICK_SL_XT = datetime(2026, 9, 10, 9, 15, 18, tzinfo=MARKET_TZ)
S2_FORCED_EP = 241.5
S2_TICK_SL_PRICE = 261.5
S2_BAR_0915_CLOSE = 250.7


def _exited_mid_bar(xt: datetime | None, current_time: datetime) -> bool:
    """The guard exactly as bar_processor evaluates it."""
    return xt is not None and xt.tzinfo is not None and xt > current_time


# --------------------------------------------------------------------------
# The 2026-09-10 S2 case
# --------------------------------------------------------------------------

def test_the_duplicate_entry_was_a_real_round_trip_inside_one_bar():
    """Entry, stop-out and re-entry all fall inside the 09:15 bar's window."""
    bar_end = BAR_0915 + timedelta(minutes=3)
    assert BAR_0915 < FORCED_ENTRY_ET < TICK_SL_XT < bar_end
    assert S2_TICK_SL_PRICE > S2_FORCED_EP, "the tick exit must be a real stop-out"
    assert S2_BAR_0915_CLOSE != S2_FORCED_EP, "the re-entry priced off the bar, not the tick"


def test_tick_exit_blocks_reentry_on_its_own_bar():
    """09:15:18 > 09:15:00 -> no second entry from the 09:15 bar."""
    assert _exited_mid_bar(TICK_SL_XT, BAR_0915) is True


def test_guard_covers_exactly_one_bar():
    """The NEXT bar is entirely after the exit, so entries resume."""
    assert _exited_mid_bar(TICK_SL_XT, BAR_0918) is False


# --------------------------------------------------------------------------
# Parity: the candle path must be untouched
# --------------------------------------------------------------------------

def test_bar_timestamp_exit_is_unaffected():
    """A candle-path exit is stamped at EXACTLY the bar time and is already
    covered by exited_short/exited_long — the guard must be dead code there."""
    assert _exited_mid_bar(BAR_0915, BAR_0915) is False


def test_replay_style_exits_never_trip_the_guard():
    """Every bar of a simulated session, exit stamped at the bar open."""
    t = BAR_0915
    for _ in range(125):
        assert _exited_mid_bar(t, t) is False, f"guard fired on a replay exit at {t}"
        t += timedelta(minutes=3)


def test_older_exit_on_a_later_bar_is_unaffected():
    """A strike that went flat on an earlier bar enters normally."""
    assert _exited_mid_bar(BAR_0915, BAR_0918) is False


def test_strictly_greater_not_greater_or_equal():
    """'>=' would block EVERY entry on the bar of any candle-path exit, which
    DIV-013 already handles, and would break replay parity."""
    assert (BAR_0915 >= BAR_0915) is True, "sanity: '>=' would match a bar-stamped exit"
    assert _exited_mid_bar(BAR_0915, BAR_0915) is False, "the guard must use strict '>'"


# --------------------------------------------------------------------------
# Fail-open and both-sides coverage
# --------------------------------------------------------------------------

def test_naive_exit_time_fails_open():
    """A naive xt must not raise inside the bar loop — it halts every strike."""
    naive = datetime(2026, 9, 10, 9, 15, 18)
    assert _exited_mid_bar(naive, BAR_0915) is False


def test_no_exit_time_is_not_mid_bar():
    assert _exited_mid_bar(None, BAR_0915) is False


def test_guard_is_wired_into_both_entry_blocks():
    """strike.xt carries LONG and SHORT alike, so both gates must consult it."""
    src = inspect.getsource(BarProcessor._process_bar)
    assert src.count("and not _exited_mid_bar") == 2, (
        "expected the guard on exactly the short and long entry blocks")
    assert "not exited_short and not _exited_mid_bar" in src
    assert "not exited_long and not _exited_mid_bar" in src
    assert "strike.xt > current_time" in src, "the comparison must be strictly '>'"
    assert "strike.xt >= current_time" not in src
