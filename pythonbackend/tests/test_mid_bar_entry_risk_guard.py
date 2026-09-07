"""A position opened mid-bar must not be risk-checked against that bar's extremes.

2026-09-07, S3 (NIFTY 23900). The 09:15 three-minute bar:

    CE  o=119.25 h=119.25 l=47.00  c=52.65
    PE  o=69.30  h=106.50 l=66.35  c=100.70
    STR o=188.55 h=188.55 l=153.35 c=153.35     <- the high IS the open

The market-open forced entry opened SHORT at 09:15:00.660308 with ep=157.95
(live ticks CE 81.75 + PE 76.20) and fixedSL=20.0, putting the stop at 177.95.

The bar's high of 188.55 was printed at 09:15:00.000 — 660 ms BEFORE the position
existed. At the 09:18:03 candle pass check_short_exit saw bar_high >= stop and
fired FIXED_SL. The straddle never traded through 177.95 after the entry, which is
why the 1 Hz tick loop — which owns risk for that bar — correctly never fired.

Pinned here:
  * a sub-second (tick-path) entry timestamp is recognised as mid-bar
  * a bar-timestamp (candle/replay/backfill) entry is NOT — this is what keeps
    replay certification byte-identical, and it is the whole reason the comparison
    is strictly '>'
  * the guard covers exactly ONE bar; the next bar is risk-checked normally
  * it applies to LONG as well as SHORT (strike.et carries both)
  * a naive et fails OPEN to pre-guard behavior rather than raising
"""
from __future__ import annotations

import inspect
from datetime import datetime, timedelta

from app.strategy.bar_processor import BarProcessor
from app.strategy.utils import MARKET_TZ

BAR_0915 = datetime(2026, 9, 7, 9, 15, 0, tzinfo=MARKET_TZ)
BAR_0918 = datetime(2026, 9, 7, 9, 18, 0, tzinfo=MARKET_TZ)

# The real S3 numbers.
FORCED_ENTRY_ET = datetime(2026, 9, 7, 9, 15, 0, 660308, tzinfo=MARKET_TZ)
S3_EP = 157.95
S3_FIXED_SL = 20.0
S3_BAR_HIGH = 188.55


def _entered_mid_bar(et: datetime | None, current_time: datetime) -> bool:
    """The guard exactly as bar_processor evaluates it."""
    return et is not None and et.tzinfo is not None and et > current_time


# --------------------------------------------------------------------------
# The 2026-09-07 S3 case
# --------------------------------------------------------------------------

def test_the_0915_bar_high_would_breach_the_stop():
    """Without the guard the false exit is arithmetic, not chance."""
    stop = S3_EP + S3_FIXED_SL
    assert stop == 177.95
    assert S3_BAR_HIGH >= stop, "the bar high must breach the stop, else this test proves nothing"


def test_forced_entry_is_not_risk_checked_against_its_own_entry_bar():
    """09:15:00.660308 > 09:15:00 -> the 09:15 bar's extremes are skipped."""
    assert _entered_mid_bar(FORCED_ENTRY_ET, BAR_0915) is True


def test_guard_covers_exactly_one_bar():
    """The NEXT bar is entirely after the entry, so normal risk resumes."""
    assert _entered_mid_bar(FORCED_ENTRY_ET, BAR_0918) is False


# --------------------------------------------------------------------------
# Parity: the candle path must be untouched
# --------------------------------------------------------------------------

def test_bar_timestamp_entry_is_unaffected():
    """A candle-path signal entry is stamped at EXACTLY the bar time.

    This is what keeps replay/backfill byte-identical — the guard must be dead
    code off the tick path.
    """
    assert _entered_mid_bar(BAR_0915, BAR_0915) is False


def test_replay_style_entries_never_trip_the_guard():
    """Every bar of a simulated session, entry stamped at the bar open."""
    t = BAR_0915
    for _ in range(125):
        assert _entered_mid_bar(t, t) is False, f"guard fired on a replay entry at {t}"
        t += timedelta(minutes=3)


def test_older_entry_on_a_later_bar_is_unaffected():
    """A position opened on an earlier bar is risk-checked normally."""
    assert _entered_mid_bar(BAR_0915, BAR_0918) is False


def test_strictly_greater_not_greater_or_equal():
    """'>=' would skip the risk check for EVERY candle-path position, every bar.

    That would silently disable candle-path risk management across the board and
    break replay parity. This is the single most important assertion in the file.
    """
    assert (BAR_0915 >= BAR_0915) is True, "sanity: '>=' would match a bar-stamped entry"
    assert _entered_mid_bar(BAR_0915, BAR_0915) is False, "the guard must use strict '>'"


# --------------------------------------------------------------------------
# Fail-open and both-sides coverage
# --------------------------------------------------------------------------

def test_naive_entry_time_fails_open():
    """A naive et must not raise inside the bar loop — it halts every strike."""
    naive = datetime(2026, 9, 7, 9, 15, 0, 660308)
    assert _entered_mid_bar(naive, BAR_0915) is False


def test_no_entry_time_is_not_mid_bar():
    assert _entered_mid_bar(None, BAR_0915) is False


def test_guard_is_wired_into_both_exit_blocks():
    """strike.et carries LONG and SHORT alike, so both blocks must consult it."""
    src = inspect.getsource(BarProcessor._process_bar)
    assert "_entered_mid_bar" in src
    assert src.count("and not _entered_mid_bar") == 2, (
        "expected the guard on exactly the short and long exit blocks")
    assert "strike.has_short and not _entered_mid_bar" in src
    assert "strike.has_long and not _entered_mid_bar" in src
    assert "strike.et > current_time" in src, "the comparison must be strictly '>'"
    assert "strike.et >= current_time" not in src
