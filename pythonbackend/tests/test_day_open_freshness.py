"""Day Open freshness — reliability gating + provisional live-tick seeding.

Root cause fixed:
  - day_open was seeded at ~09:18 from BROKER_OPTION_OPEN_0915 (broker option-open
    quote), which can be divergent/corrupt (observed ATM brokerOpen=420.85 vs true
    candle open 338.50), and was served as openReliable=true immediately.
  - LIVE_TICK_0915_PROVISIONAL had a brittle 5s window (usually missed).
  - openReliable = (day_open is not None) ignored day_open_confirmed.

Fixes proven here:
  - openReliable now requires day_open_confirmed (_day_open_reliable helper).
  - BROKER_OPTION_OPEN_0915 is provisional (confirmed=False) until the finalized
    candle confirms (match) or corrects (divergent).
  - live-tick provisional acceptance is a pure helper with a widened 90s window;
    previous-session / no-window ticks are still rejected.

Pure-logic tests — no DB, no network, no order, no LIVE.
"""

from __future__ import annotations

from app.routes.strategy_routes import _day_open_reliable
from app.strategy.strategy_runner import _live_tick_provisional_accept


# ── Req 1: divergent/unconfirmed BROKER_OPTION_OPEN_0915 → openReliable=false ──

def test_unconfirmed_day_open_is_not_reliable():
    # day_open present (e.g. divergent 420.85) but not yet confirmed by the candle
    assert _day_open_reliable(420.85, False) is False
    assert _day_open_reliable(338.5, False) is False


def test_confirmed_day_open_is_reliable():
    # after finalized-candle confirmation
    assert _day_open_reliable(338.5, True) is True


def test_none_day_open_is_not_reliable():
    assert _day_open_reliable(None, True) is False
    assert _day_open_reliable(None, False) is False


def test_reliable_requires_both_value_and_confirmation():
    assert _day_open_reliable(0.0, True) is False   # 0.0 is falsy → not a real open
    assert _day_open_reliable(100.0, 0) is False     # falsy confirmed
    assert _day_open_reliable(100.0, 1) is True       # truthy confirmed


# ── Provisional live-tick seeding (pure window decision) ──────────────────────
# session opens at 09:15:00 IST. Use a synthetic epoch for clarity.
_OPEN = 1_000_000          # session_open_ts
_TOL = 90                  # widened window (seconds)


# Req 4: a current-session valid tick within the window seeds provisional Day Open.
def test_current_session_tick_within_window_accepts():
    # both legs traded 3s and 7s after open, positive LTP
    assert _live_tick_provisional_accept(150.0, 188.0, _OPEN + 3, _OPEN + 7, _OPEN, _TOL) is True


def test_widened_window_accepts_late_first_tick():
    # first real trade tick at +45s — would FAIL the old 5s window, PASSES at 90s
    assert _live_tick_provisional_accept(150.0, 188.0, _OPEN + 45, _OPEN + 60, _OPEN, _TOL) is True
    # and confirm the old 5s window would have rejected it
    assert _live_tick_provisional_accept(150.0, 188.0, _OPEN + 45, _OPEN + 60, _OPEN, 5) is False


# Req 2: previous-session / pre-open tick cannot seed Day Open.
def test_previous_session_tick_rejected():
    # ltt BEFORE session open → negative offset → rejected
    assert _live_tick_provisional_accept(150.0, 188.0, _OPEN - 3600, _OPEN - 3600, _OPEN, _TOL) is False
    # one leg current, one leg previous-session → still rejected
    assert _live_tick_provisional_accept(150.0, 188.0, _OPEN + 2, _OPEN - 10, _OPEN, _TOL) is False


def test_tick_after_window_rejected():
    # both legs first traded > 90s after open → not an "open" tick
    assert _live_tick_provisional_accept(150.0, 188.0, _OPEN + 120, _OPEN + 130, _OPEN, _TOL) is False


# Req 3: no-volume / missing-ltt (broker snapshot) cannot seed reliable Day Open.
def test_missing_ltt_rejected():
    # ltt<=0 means no valid exchange timestamp (e.g. broker subscription snapshot) → reject
    assert _live_tick_provisional_accept(150.0, 188.0, 0, 0, _OPEN, _TOL) is False
    assert _live_tick_provisional_accept(150.0, 188.0, _OPEN + 2, 0, _OPEN, _TOL) is False


def test_zero_or_missing_ltp_rejected():
    assert _live_tick_provisional_accept(0.0, 188.0, _OPEN + 2, _OPEN + 2, _OPEN, _TOL) is False
    assert _live_tick_provisional_accept(None, 188.0, _OPEN + 2, _OPEN + 2, _OPEN, _TOL) is False
    assert _live_tick_provisional_accept(150.0, None, _OPEN + 2, _OPEN + 2, _OPEN, _TOL) is False


# Req 5 (confirm-on-match behavior) is exercised at runtime by the finalized-candle
# path (BROKER_OPTION_OPEN_CONFIRMED / _CORRECTED); the serialization half is proven
# by test_confirmed_day_open_is_reliable above (confirmed → openReliable true).
def test_boundary_offsets():
    assert _live_tick_provisional_accept(1.0, 1.0, _OPEN, _OPEN, _OPEN, _TOL) is True       # exactly at open
    assert _live_tick_provisional_accept(1.0, 1.0, _OPEN + _TOL, _OPEN + _TOL, _OPEN, _TOL) is True  # exactly at edge
    assert _live_tick_provisional_accept(1.0, 1.0, _OPEN + _TOL + 1, _OPEN, _OPEN, _TOL) is False    # 1s past edge
