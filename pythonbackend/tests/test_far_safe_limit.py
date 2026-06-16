"""LIVE-6B far-safe BUY-LIMIT calculation — percentage/absolute/tick-aware.

Background: the old proposal subtracted a fixed 10 ticks (₹0.50) from LTP, which
is near-market for a high-premium option (₹277 LTP → ₹276.75 would likely fill).
The fix sets the distance below LTP to the DEEPEST of (5%·LTP, ₹5, 20 ticks),
rounds down to the tick grid, classifies fill risk honestly, and returns a NO-GO
(FAR_SAFE_LIMIT_UNAVAILABLE) when the LTP is too low to build a safe limit > 0.

Pure math tests — no DB, no network, no order. Nothing here places/cancels an
order or enables LIVE.
"""

from __future__ import annotations

from app.services.option_ltp import (
    _far_safe_limit_block,
    _fill_risk_pct,
    _FAR_SAFE_PCT,
    _FAR_SAFE_ABS_FLOOR,
    _FAR_SAFE_MIN_TICKS,
    _REASON_FAR_SAFE_UNAVAILABLE,
)


def _aligned(value: float, tick: float) -> bool:
    r = value / tick
    return abs(r - round(r)) < 1e-6


# ── Req test 1: high-premium option ──────────────────────────────────────────

def test_high_premium_limit_is_far_below_not_near_market():
    """LTP 277.25, tick 0.05 — limit must be MUCH lower than the old 276.75 and
    must NOT be classified FILL_LIKELY_NEAR_MARKET."""
    ltp, tick = 277.25, 0.05
    fs = _far_safe_limit_block(ltp, tick)

    # 5% dominates: distance ≈ 13.86 → limit ≈ 263.35 (old fixed-tick gave 276.75)
    assert fs["proposedFarSafeLimit"] < 276.75
    assert fs["proposedFarSafeLimit"] < 264.0
    assert fs["distanceBelowLtp"] > 13.0
    assert fs["distanceBelowPercent"] >= 5.0
    assert fs["fillRiskAssessment"] != "FILL_LIKELY_NEAR_MARKET"
    assert fs["fillRiskAssessment"] == "FAR_SAFE_RESTING"
    assert _aligned(fs["proposedFarSafeLimit"], tick)
    assert "far-safe resting" in fs["farSafeLimitExplanation"].lower()
    assert "NOT a trading decision" in fs["farSafeLimitExplanation"]


# ── Req test 2: medium-premium option ────────────────────────────────────────

def test_medium_premium_uses_absolute_floor():
    """LTP 80–100: 5%·ltp (4.0–5.0) vs ₹5 floor — the ₹5 absolute floor governs
    for LTP < 100, so the limit sits at least ₹5 below LTP."""
    for ltp in (80.0, 90.0, 100.0):
        tick = 0.05
        fs = _far_safe_limit_block(ltp, tick)
        expected_distance = max(_FAR_SAFE_PCT * ltp, _FAR_SAFE_ABS_FLOOR, _FAR_SAFE_MIN_TICKS * tick)
        assert fs["proposedFarSafeLimit"] > 0
        assert fs["distanceBelowLtp"] >= expected_distance - tick  # align-down only deepens
        assert _aligned(fs["proposedFarSafeLimit"], tick)
        assert fs["fillRiskAssessment"] == "FAR_SAFE_RESTING"


# ── Req test 3: low-premium option ───────────────────────────────────────────

def test_low_premium_returns_no_go():
    """LTP too low to leave a safe limit above zero → NO-GO FAR_SAFE_LIMIT_UNAVAILABLE."""
    fs = _far_safe_limit_block(3.0, 0.05)  # 3 - 5 floor < 0
    assert fs["proposedFarSafeLimit"] is None
    assert fs["fillRiskAssessment"] == _REASON_FAR_SAFE_UNAVAILABLE
    assert fs["farSafeLimitReason"] == _REASON_FAR_SAFE_UNAVAILABLE
    assert "NOT a trading decision" in fs["farSafeLimitExplanation"]


def test_low_premium_but_viable_is_positive_and_aligned():
    """A low-but-viable LTP yields a positive, tick-aligned safe limit (the other
    acceptable outcome per the spec)."""
    fs = _far_safe_limit_block(12.0, 0.05)  # 12 - 5 = 7 -> limit 7.0
    assert fs["proposedFarSafeLimit"] is not None
    assert fs["proposedFarSafeLimit"] > 0
    assert _aligned(fs["proposedFarSafeLimit"], 0.05)


def test_zero_or_negative_ltp_is_no_go():
    for bad in (0.0, -1.0):
        fs = _far_safe_limit_block(bad, 0.05)
        assert fs["proposedFarSafeLimit"] is None
        assert fs["fillRiskAssessment"] == _REASON_FAR_SAFE_UNAVAILABLE


# ── Req test 4: tick alignment across a range ────────────────────────────────

def test_all_generated_limits_are_tick_aligned():
    for ltp in (45.0, 77.7, 123.7, 277.25, 512.5, 1003.3):
        for tick in (0.05, 0.10):
            fs = _far_safe_limit_block(ltp, tick)
            if fs["proposedFarSafeLimit"] is not None:
                assert _aligned(fs["proposedFarSafeLimit"], tick)
                assert fs["tickAligned"] is True
                assert fs["proposedFarSafeLimit"] > 0
                assert fs["proposedFarSafeLimit"] < ltp


def test_invalid_tick_falls_back_to_default():
    fs = _far_safe_limit_block(277.25, 0.0)  # bad tick -> _DEFAULT_TICK 0.05
    assert fs["tickSize"] == 0.05
    assert _aligned(fs["proposedFarSafeLimit"], 0.05)


# ── Classifier thresholds (explicit, per spec) ───────────────────────────────

def test_fill_risk_classifier_thresholds():
    assert _fill_risk_pct(0.5) == "FILL_LIKELY_NEAR_MARKET"   # < 1%
    assert _fill_risk_pct(0.99) == "FILL_LIKELY_NEAR_MARKET"
    assert _fill_risk_pct(1.0) == "FILL_POSSIBLE"             # 1% .. < 3%
    assert _fill_risk_pct(2.99) == "FILL_POSSIBLE"
    assert _fill_risk_pct(3.0) == "FAR_SAFE_RESTING"          # >= 3%
    assert _fill_risk_pct(5.0) == "FAR_SAFE_RESTING"


def test_explanation_is_honest_for_near_market():
    """The explanation must never claim 'should not fill' for a near-market price."""
    near = _far_safe_explanation_sample(risk="FILL_LIKELY_NEAR_MARKET")
    assert "likely to fill" in near.lower()
    assert "should not fill" not in near.lower()


def _far_safe_explanation_sample(risk: str) -> str:
    from app.services.option_ltp import _far_safe_explanation
    return _far_safe_explanation(100.0, 99.5, 0.5, 0.5, 0.05, risk)
