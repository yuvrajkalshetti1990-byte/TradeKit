"""PR-12 (M4) tests — event_triggers.py, design §4.3/§7.2.

Pure-function module: no I/O, no fixtures, no mocking. Proves each of the
four triggers fires correctly on a replayed sequence of values (the AC's
"replayed historical sequences" requirement, satisfied here as ordered
before/after value pairs rather than a full tick-by-tick harness — the
detection logic itself is what needs proving, and it is stateless), plus the
debounce/cap gate.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from app.ai_intel import event_triggers as et


# ── VWAP cross ───────────────────────────────────────────────────────────────

def test_vwap_cross_against_up_call_fires():
    # Was above VWAP (consistent with UP), now below it — adverse cross.
    assert et.detect_vwap_cross("UP", 100.0, 99.0, 98.0, 99.0) is True


def test_vwap_cross_against_down_call_fires():
    assert et.detect_vwap_cross("DOWN", 99.0, 100.0, 101.0, 100.0) is True


def test_vwap_cross_same_side_does_not_fire():
    assert et.detect_vwap_cross("UP", 101.0, 100.0, 102.0, 100.0) is False


def test_vwap_cross_favorable_direction_does_not_fire():
    # UP call, price crosses FROM below TO above VWAP — favorable, not adverse.
    assert et.detect_vwap_cross("UP", 98.0, 99.0, 100.0, 99.0) is False


def test_vwap_cross_flat_or_no_trade_never_fires():
    assert et.detect_vwap_cross("FLAT", 100.0, 99.0, 98.0, 99.0) is False
    assert et.detect_vwap_cross("NO_TRADE", 100.0, 99.0, 98.0, 99.0) is False


def test_vwap_cross_missing_inputs_returns_false():
    assert et.detect_vwap_cross("UP", None, 99.0, 98.0, 99.0) is False
    assert et.detect_vwap_cross("UP", 100.0, None, 98.0, 99.0) is False


# ── Range break ──────────────────────────────────────────────────────────────

def test_range_break_against_up_call_fires():
    # 0.4% down move against an UP call, above the 0.35% threshold.
    assert et.detect_range_break("UP", 24500.0, 24500.0 * (1 - 0.004)) is True


def test_range_break_against_down_call_fires():
    assert et.detect_range_break("DOWN", 24500.0, 24500.0 * (1 + 0.004)) is True


def test_range_break_below_threshold_does_not_fire():
    assert et.detect_range_break("UP", 24500.0, 24500.0 * (1 - 0.001)) is False


def test_range_break_favorable_direction_does_not_fire():
    assert et.detect_range_break("UP", 24500.0, 24500.0 * (1 + 0.01)) is False


def test_range_break_flat_never_fires():
    assert et.detect_range_break("FLAT", 24500.0, 24000.0) is False


def test_range_break_missing_open_returns_false():
    assert et.detect_range_break("UP", None, 24000.0) is False
    assert et.detect_range_break("UP", 24500.0, None) is False


# ── Regime flip ──────────────────────────────────────────────────────────────

def test_regime_flip_fires_on_change():
    assert et.detect_regime_flip("BULLISH", "BEARISH") is True


def test_regime_flip_no_change_does_not_fire():
    assert et.detect_regime_flip("BULLISH", "BULLISH") is False


def test_regime_flip_missing_inputs_returns_false():
    assert et.detect_regime_flip(None, "BEARISH") is False
    assert et.detect_regime_flip("BULLISH", None) is False


# ── OI shock ─────────────────────────────────────────────────────────────────

def test_oi_shock_fires_above_threshold():
    assert et.detect_oi_shock(1_000_000, 1_600_000, threshold_pts=500_000) is True


def test_oi_shock_below_threshold_does_not_fire():
    assert et.detect_oi_shock(1_000_000, 1_200_000, threshold_pts=500_000) is False


def test_oi_shock_missing_baseline_returns_false():
    assert et.detect_oi_shock(None, 1_600_000) is False
    assert et.detect_oi_shock(1_000_000, None) is False


def test_oi_shock_fires_regardless_of_flat_direction():
    # No "direction" parameter at all — a shock is worth a look even with no
    # standing directional thesis (design carries no "against" qualifier here).
    assert et.detect_oi_shock(1_000_000, 2_000_000) is True


# ── Combined evaluate_triggers: first match wins, in design's listed order ──

def test_evaluate_triggers_vwap_takes_priority_over_range():
    """Both a VWAP cross AND a range break are present — VWAP is checked first."""
    result = et.evaluate_triggers(
        direction="UP",
        prev_price=100.0, prev_vwap=99.0, curr_price=95.0, curr_vwap=99.0,
        open_price=100.0,
        prior_price_regime="BULLISH", current_price_regime="BULLISH",
        baseline_atm_window_abs_oi=1_000_000, current_atm_window_abs_oi=1_000_000,
    )
    assert result.fired is True
    assert result.trigger_type == "EVENT_VWAP"


def test_evaluate_triggers_falls_through_to_oi_shock():
    result = et.evaluate_triggers(
        direction="FLAT",
        prev_price=None, prev_vwap=None, curr_price=None, curr_vwap=None,
        open_price=None,
        prior_price_regime="BULLISH", current_price_regime="BULLISH",
        baseline_atm_window_abs_oi=1_000_000, current_atm_window_abs_oi=1_700_000,
    )
    assert result.fired is True
    assert result.trigger_type == "EVENT_OI"


def test_evaluate_triggers_nothing_fires():
    result = et.evaluate_triggers(
        direction="UP",
        prev_price=100.0, prev_vwap=99.0, curr_price=101.0, curr_vwap=99.0,
        open_price=100.0,
        prior_price_regime="BULLISH", current_price_regime="BULLISH",
        baseline_atm_window_abs_oi=1_000_000, current_atm_window_abs_oi=1_050_000,
    )
    assert result.fired is False
    assert result.trigger_type is None


# ── can_fire: debounce + daily cap ───────────────────────────────────────────

def test_can_fire_true_when_never_fired_today():
    now = datetime(2026, 7, 27, 9, 30)
    assert et.can_fire(now, None, fires_today=0, max_per_day=3) is True


def test_can_fire_false_within_debounce_window():
    now = datetime(2026, 7, 27, 9, 30, 0)
    last = now - timedelta(minutes=5)
    assert et.can_fire(now, last, fires_today=1, max_per_day=3) is False


def test_can_fire_true_after_debounce_window():
    now = datetime(2026, 7, 27, 9, 30, 0)
    last = now - timedelta(minutes=11)
    assert et.can_fire(now, last, fires_today=1, max_per_day=3) is True


def test_can_fire_false_at_daily_cap():
    now = datetime(2026, 7, 27, 9, 30, 0)
    last = now - timedelta(hours=1)
    assert et.can_fire(now, last, fires_today=3, max_per_day=3) is False


def test_can_fire_hard_ceiling_overrides_a_higher_settings_value():
    """design §11-R12: 'Hard caps (re-runs <= 3/day)' — even if a caller
    somehow passed max_per_day > 3, the ceiling still applies (defense in
    depth; ai_settings.py itself already rejects > 3 at the settings layer)."""
    now = datetime(2026, 7, 27, 9, 30, 0)
    assert et.can_fire(now, None, fires_today=3, max_per_day=10) is False


def test_replayed_sequence_debounces_correctly():
    """A short replayed tick sequence: trigger conditions present at t0, t0+3min
    (should debounce), t0+11min (should fire, gap now >= 10 min from t0)."""
    t0 = datetime(2026, 7, 27, 9, 20, 0)
    fires_today = 0
    last_trigger_at = None
    fired_at: list[datetime] = []

    for offset_min in (0, 3, 11, 12):
        now = t0 + timedelta(minutes=offset_min)
        if et.can_fire(now, last_trigger_at, fires_today, max_per_day=3):
            fired_at.append(now)
            last_trigger_at = now
            fires_today += 1

    assert fired_at == [t0, t0 + timedelta(minutes=11)]
    assert fires_today == 2
