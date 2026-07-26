"""PR-4 (M1) tests — ATM window rules (app/ai_intel/window.py), design §4.5.

AC: "window unit tests cover normal/high-VIX/expiry/missing-straddle paths."
Also covers: strike-step-per-index reuse (matches the Strike Master ladder),
coverage-metric arithmetic, and the shadow-EM clamp bounds.
"""
from __future__ import annotations

import pytest

from app.ai_intel import window as win


# ── strike_step_for_index ────────────────────────────────────────────────────

def test_strike_step_matches_strike_master_conventions():
    assert win.strike_step_for_index("NIFTY") == 50
    assert win.strike_step_for_index("BANKNIFTY") == 100
    assert win.strike_step_for_index("SENSEX") == 100
    assert win.strike_step_for_index("nifty") == 50  # case-insensitive


# ── STATIC window: normal path ────────────────────────────────────────────────

def test_static_normal_path_default_half_width():
    w = win.compute_static_window(
        atm_strike=24500, strike_step=50, vix_percentile=45.0,
        is_expiry_day=False,
    )
    assert w.rule == "STATIC"
    assert w.half_width_strikes == 10
    assert w.window_lo == 24500 - 10 * 50
    assert w.window_hi == 24500 + 10 * 50
    assert w.include_next_weekly is False
    assert w.forced_include_strikes == ()
    assert w.reason is None


# ── STATIC window: high-VIX path ─────────────────────────────────────────────

def test_static_high_vix_widens_to_15():
    w = win.compute_static_window(
        atm_strike=24500, strike_step=50, vix_percentile=85.0,
        is_expiry_day=False,
    )
    assert w.half_width_strikes == 15
    assert w.reason == "VIX_PERCENTILE_WIDENED"


def test_static_vix_percentile_exactly_at_threshold_does_not_widen():
    """design: '> its 60-day 80th percentile' — strictly greater, not >=."""
    w = win.compute_static_window(
        atm_strike=24500, strike_step=50, vix_percentile=80.0,
        is_expiry_day=False,
    )
    assert w.half_width_strikes == 10
    assert w.reason is None


def test_static_missing_vix_percentile_does_not_widen():
    w = win.compute_static_window(
        atm_strike=24500, strike_step=50, vix_percentile=None,
        is_expiry_day=False,
    )
    assert w.half_width_strikes == 10
    assert w.reason is None


# ── STATIC window: expiry path ────────────────────────────────────────────────

def test_static_expiry_day_adds_next_weekly_series():
    w = win.compute_static_window(
        atm_strike=24500, strike_step=50, vix_percentile=45.0,
        is_expiry_day=True,
    )
    assert w.include_next_weekly is True
    assert w.next_weekly_half_width_strikes == 8


def test_static_forced_includes_max_pain_and_selected_strikes():
    w = win.compute_static_window(
        atm_strike=24500, strike_step=50, vix_percentile=45.0,
        is_expiry_day=False, max_pain_strike=25200,
        selected_strikes=[24400, 24450, 24500, 24550, 24600],
    )
    # 25200 is outside the ±10*50=500 window (24000-25000) -> still forced in.
    assert 25200.0 in w.forced_include_strikes
    assert 24400.0 in w.forced_include_strikes
    assert w.forced_include_strikes == tuple(sorted(w.forced_include_strikes))


def test_static_forced_includes_dedupe():
    w = win.compute_static_window(
        atm_strike=24500, strike_step=50, vix_percentile=45.0,
        is_expiry_day=False, max_pain_strike=24500,
        selected_strikes=[24500, 24500],
    )
    assert w.forced_include_strikes == (24500.0,)


# ── ADAPTIVE_EM (shadow) window ──────────────────────────────────────────────

def test_adaptive_em_normal_path():
    # k=1.5, straddle=300, step=50 -> raw = ceil(1.5*300/50) = ceil(9)=9
    w = win.compute_adaptive_window(
        atm_strike=24500, strike_step=50, atm_straddle_price=300,
    )
    assert w.rule == "ADAPTIVE_EM"
    assert w.half_width_strikes == 9
    assert w.window_lo == 24500 - 9 * 50
    assert w.window_hi == 24500 + 9 * 50
    assert w.forced_include_strikes == ()
    assert w.reason is None


def test_adaptive_em_clamps_to_min():
    # raw = ceil(1.5*100/50)=3 -> clamp to min=8
    w = win.compute_adaptive_window(
        atm_strike=24500, strike_step=50, atm_straddle_price=100,
    )
    assert w.half_width_strikes == 8
    assert w.reason == "CLAMPED_TO_MIN"


def test_adaptive_em_clamps_to_max():
    # raw = ceil(1.5*2000/50)=60 -> clamp to max=25
    w = win.compute_adaptive_window(
        atm_strike=24500, strike_step=50, atm_straddle_price=2000,
    )
    assert w.half_width_strikes == 25
    assert w.reason == "CLAMPED_TO_MAX"


# ── ADAPTIVE_EM: missing-straddle path (explicit AC item) ───────────────────

def test_adaptive_em_missing_straddle_price_falls_back_to_min():
    w = win.compute_adaptive_window(
        atm_strike=24500, strike_step=50, atm_straddle_price=None,
    )
    assert w.half_width_strikes == win.ADAPTIVE_EM_MIN_STRIKES
    assert w.reason == "MISSING_STRADDLE_PRICE_FALLBACK_MIN"


def test_adaptive_em_non_positive_straddle_price_falls_back_to_min():
    w = win.compute_adaptive_window(
        atm_strike=24500, strike_step=50, atm_straddle_price=0,
    )
    assert w.reason == "MISSING_STRADDLE_PRICE_FALLBACK_MIN"
    w2 = win.compute_adaptive_window(
        atm_strike=24500, strike_step=50, atm_straddle_price=-5,
    )
    assert w2.reason == "MISSING_STRADDLE_PRICE_FALLBACK_MIN"


# ── strikes_within_window ────────────────────────────────────────────────────

def test_strikes_within_window_includes_forced_outliers():
    w = win.compute_static_window(
        atm_strike=24500, strike_step=50, vix_percentile=45.0,
        is_expiry_day=False, max_pain_strike=26000,
    )
    included = win.strikes_within_window(w, [24500, 24000, 25000, 23999, 25001])
    assert 24000.0 in included and 25000.0 in included
    assert 23999.0 not in included and 25001.0 not in included
    assert 26000.0 in included  # forced include, far outside the range


# ── compute_window_coverage ───────────────────────────────────────────────────

def test_coverage_hand_computed():
    w = win.compute_static_window(
        atm_strike=100, strike_step=10, vix_percentile=45.0, is_expiry_day=False,
    )
    # window is [100-100, 100+100] = [0, 200] (half_width=10, step=10)
    oi_delta = {0.0: 50, 50.0: 100, 100.0: 200, 150.0: 100, 500.0: 900}
    volume = {0.0: 10, 50.0: 20, 100.0: 30, 150.0: 20, 500.0: 500}
    metrics = win.compute_window_coverage(
        w, oi_delta, volume,
        realized_day_low=20.0, realized_day_high=180.0,
        recommended_strikes=[100.0, 150.0],
    )
    # captured OI = 50+100+200+100=450 of total 1350 -> 33.33...%
    assert metrics.pct_oi_captured == pytest.approx(450 / 1350 * 100)
    # captured volume = 10+20+30+20=80 of total 580 -> 13.7931...%
    assert metrics.pct_volume_captured == pytest.approx(80 / 580 * 100)
    assert metrics.day_range_inside_window is True
    assert metrics.all_recommended_strikes_inside is True
    assert metrics.strike_count == 4  # 0,50,100,150 inside; 500 excluded


def test_coverage_day_range_outside_window():
    w = win.compute_static_window(
        atm_strike=100, strike_step=10, vix_percentile=45.0, is_expiry_day=False,
    )
    metrics = win.compute_window_coverage(
        w, {}, {}, realized_day_low=-50.0, realized_day_high=180.0,
        recommended_strikes=[],
    )
    assert metrics.day_range_inside_window is False


def test_coverage_unknown_realized_range_is_none():
    w = win.compute_static_window(
        atm_strike=100, strike_step=10, vix_percentile=45.0, is_expiry_day=False,
    )
    metrics = win.compute_window_coverage(
        w, {}, {}, realized_day_low=None, realized_day_high=None,
        recommended_strikes=[],
    )
    assert metrics.day_range_inside_window is None


def test_coverage_recommended_strike_outside_window_is_flagged():
    w = win.compute_static_window(
        atm_strike=100, strike_step=10, vix_percentile=45.0, is_expiry_day=False,
    )
    metrics = win.compute_window_coverage(
        w, {}, {}, realized_day_low=None, realized_day_high=None,
        recommended_strikes=[100.0, 9999.0],  # 9999 is way outside
    )
    assert metrics.all_recommended_strikes_inside is False


def test_coverage_no_data_returns_none_pcts():
    w = win.compute_static_window(
        atm_strike=100, strike_step=10, vix_percentile=45.0, is_expiry_day=False,
    )
    metrics = win.compute_window_coverage(
        w, {}, {}, realized_day_low=None, realized_day_high=None,
        recommended_strikes=[],
    )
    assert metrics.pct_oi_captured is None
    assert metrics.pct_volume_captured is None
    assert metrics.strike_count == 0
