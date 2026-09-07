"""The booked exit price must be the exit engine's answer, not a re-read of strike.close.

`ExitResult.pnl_points` is computed by the frozen exit engine on the held instrument,
relative to the entry anchor, for every exit reason. `_execute_exit` used to discard it
and re-derive the price from `strike.close`, which is mutated by the 1 Hz tick loop on
every `await`.

Production 2026-09-07, S3 (NIFTY 23900): SHORT ep=157.95, fixedSL=20.0. The engine
returned FIXED_SL with pnl_points=-20.00 (stop level 177.95). The row booked exit_price
154.05 — the live LTP at 09:18:07 — and recorded **+3.90**. A stop loss booked as a gain,
a 23.90-point error on a single trade.

Pinned here:
  * SHORT  exit_price = ep - pnl_points
  * LONG   exit_price = epLong + pnl_points
  * level-based reasons book at the LEVEL (FIXED_SL / FIXED_TARGET / TRAILING_SL)
  * close-based reasons are unchanged by construction (ep - (ep - r_close) == r_close)
  * the S3 case books -20.00, never +3.90
  * a false PROFIT is equally impossible in the other direction
  * strike.close moving between decision and booking no longer changes the price
  * a missing/unusable anchor still books, via the resolve_exit_price fallback
"""
from __future__ import annotations

import math

import pytest

# The formula exactly as exit_coordinator._execute_exit evaluates it.
def booked_price(direction: str, ep: float | None, pnl_points, fallback: float) -> float:
    if (ep is not None
            and isinstance(pnl_points, (int, float))
            and not isinstance(pnl_points, bool)
            and math.isfinite(ep) and math.isfinite(pnl_points)):
        px = (ep - pnl_points) if direction == "SHORT" else (ep + pnl_points)
        if math.isfinite(px) and px > 0:
            return px
    return fallback


# --------------------------------------------------------------------------
# The 2026-09-07 S3 case
# --------------------------------------------------------------------------

S3_EP = 157.95
S3_FIXED_SL = 20.0
S3_STOP_LEVEL = 177.95
S3_TICK_CLOSE_AT_BOOKING = 154.05   # what the old path used


def test_s3_books_the_stop_level_not_the_live_close():
    """The exact production case: -20.00, never +3.90."""
    pnl = -(S3_FIXED_SL)                       # what check_short_exit returns
    px = booked_price("SHORT", S3_EP, pnl, fallback=S3_TICK_CLOSE_AT_BOOKING)
    assert px == pytest.approx(S3_STOP_LEVEL)
    assert (S3_EP - px) == pytest.approx(-20.00), "a stop must book its loss"


def test_s3_old_behaviour_is_what_we_reject():
    """Guards the test itself: the old path really did produce a gain."""
    old_points = S3_EP - S3_TICK_CLOSE_AT_BOOKING
    assert old_points == pytest.approx(3.90)
    assert old_points > 0, "the old path booked a PROFIT on a stop loss"
    new_points = S3_EP - booked_price("SHORT", S3_EP, -(S3_FIXED_SL), S3_TICK_CLOSE_AT_BOOKING)
    assert new_points < 0 < old_points
    assert abs(new_points - old_points) == pytest.approx(23.90)


# --------------------------------------------------------------------------
# Level-based reasons book at the level
# --------------------------------------------------------------------------

def test_short_fixed_sl_books_at_stop_level():
    assert booked_price("SHORT", 200.0, -(15.0), fallback=999.0) == pytest.approx(215.0)


def test_short_fixed_target_books_at_target_level():
    # check_short_exit: pnl = fixed_target
    assert booked_price("SHORT", 200.0, 30.0, fallback=999.0) == pytest.approx(170.0)


def test_short_trailing_sl_books_at_trail_level():
    # check_short_exit: pnl = ep - (ll + tsl_dist)
    ep, ll, dist = 200.0, 150.0, 10.0
    assert booked_price("SHORT", ep, ep - (ll + dist), fallback=999.0) == pytest.approx(160.0)


def test_long_fixed_sl_books_at_stop_level():
    # check_long_exit: pnl = -(long_fixed_sl); price = epLong - sl
    assert booked_price("LONG", 200.0, -(15.0), fallback=999.0) == pytest.approx(185.0)


def test_long_fixed_target_books_at_target_level():
    assert booked_price("LONG", 200.0, 30.0, fallback=999.0) == pytest.approx(230.0)


def test_long_trailing_sl_books_at_trail_level():
    # check_long_exit: pnl = (hh - tsl_long_dist) - epLong
    ep, hh, dist = 200.0, 260.0, 10.0
    assert booked_price("LONG", ep, (hh - dist) - ep, fallback=999.0) == pytest.approx(250.0)


# --------------------------------------------------------------------------
# Close-based reasons are unchanged by construction
# --------------------------------------------------------------------------

@pytest.mark.parametrize("r_close", [40.0, 153.35, 200.0, 512.75])
def test_short_close_based_reasons_are_identical_to_the_old_path(r_close):
    """TIME_EXIT / SMART_EXIT / SIGNAL_EXIT: pnl = ep - r_close, so ep - pnl == r_close."""
    ep = 157.95
    assert booked_price("SHORT", ep, ep - r_close, fallback=-1.0) == pytest.approx(r_close)


@pytest.mark.parametrize("r_close", [40.0, 153.35, 200.0, 512.75])
def test_long_close_based_reasons_are_identical_to_the_old_path(r_close):
    """STRUCTURE_BREAK / TIME_EXIT / PANIC_EXIT: pnl = r_close - epLong."""
    ep = 231.80
    assert booked_price("LONG", ep, r_close - ep, fallback=-1.0) == pytest.approx(r_close)


# --------------------------------------------------------------------------
# The mutation race, and the false-profit direction
# --------------------------------------------------------------------------

def test_price_is_immune_to_strike_close_moving_before_booking():
    """The whole point: the tick loop overwrites strike.close on every await."""
    ep, pnl = 157.95, -(20.0)
    prices = {booked_price("SHORT", ep, pnl, fallback=f) for f in (10.0, 154.05, 900.0)}
    assert prices == {177.95}, "the booked price must not depend on the fallback at all"


def test_a_stop_can_never_book_a_profit():
    """SHORT stop: pnl is negative, so the price must sit ABOVE the entry."""
    for ep in (50.0, 157.95, 400.0):
        for sl in (5.0, 20.0, 75.0):
            px = booked_price("SHORT", ep, -(sl), fallback=0.01)
            assert px > ep, "a short stop settles above its entry"
            assert (ep - px) == pytest.approx(-sl)


def test_a_target_can_never_book_a_loss():
    for ep in (50.0, 157.95, 400.0):
        for tgt in (5.0, 30.0, 40.0):
            px = booked_price("SHORT", ep, tgt, fallback=999.0)
            assert px < ep, "a short target settles below its entry"
            assert (ep - px) == pytest.approx(tgt)


# --------------------------------------------------------------------------
# Fallback — a must-complete exit still books
# --------------------------------------------------------------------------

def test_missing_anchor_falls_back():
    assert booked_price("SHORT", None, -(20.0), fallback=154.05) == pytest.approx(154.05)


def test_missing_pnl_points_falls_back():
    assert booked_price("SHORT", 157.95, None, fallback=154.05) == pytest.approx(154.05)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_pnl_points_falls_back(bad):
    assert booked_price("SHORT", 157.95, bad, fallback=154.05) == pytest.approx(154.05)


def test_non_positive_derivation_falls_back():
    """A short whose points exceed the entry would derive a negative price."""
    assert booked_price("SHORT", 100.0, 250.0, fallback=12.5) == pytest.approx(12.5)


def test_bool_is_not_a_valid_points_value():
    """isinstance(True, int) is True in Python — the guard must reject it."""
    assert booked_price("SHORT", 157.95, True, fallback=154.05) == pytest.approx(154.05)


def test_wiring_is_present_in_the_coordinator():
    import inspect
    from app.strategy.exit_coordinator import ExitCoordinator
    src = inspect.getsource(ExitCoordinator._execute_exit)
    assert "_pnl_points" in src and "pnl_points" in src
    assert "_exit_ep - _pnl_points" in src, "SHORT derivation"
    assert "_exit_ep + _pnl_points" in src, "LONG derivation"
    assert "resolve_exit_price" in src, "fallback must remain"


def test_exit_never_fails_on_a_missing_anchor_attribute():
    """The method's standing contract: an exit must NEVER fail on a lookup.

    A partially-constructed strike (no ep/epLong) must fall through to the
    fallback, not raise — a raise here would abort a must-complete exit.
    """
    import inspect
    from app.strategy.exit_coordinator import ExitCoordinator
    src = inspect.getsource(ExitCoordinator._execute_exit)
    assert 'getattr(strike, "ep", None)' in src
    assert 'getattr(strike, "epLong", None)' in src
    assert "strike.ep if" not in src, "direct attribute access raises on a stub strike"
