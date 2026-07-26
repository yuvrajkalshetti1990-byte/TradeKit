"""ATM window rules (PR-4 / M1): the STATIC v1 default + the shadow
expected-move computation, plus coverage-metric scoring — design §4.5.

v1 ships STATIC only (§4.5, §11-G, Appendix B item 2): fixed ATM±10, widened
to ATM±15 when India VIX exceeds its own 60-day 80th percentile, plus expiry-
day expansion and forced-includes (max pain, the live S1-S5 selection). The
expected-move rule runs in shadow — computed and coverage-logged daily, never
used to build the actual pack — until the §4.5 ≥60-session adoption gate.

All functions here are pure (design §4.5's formulas are closed-form; PR-4's
AC requires fixture-only tests, no network). `context_builder.py` (PR-5) is
the caller that supplies real VIX percentile / max-pain / straddle-price
inputs and persists the result + coverage metrics into the pack.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from app.routes.auto_strike_routes import _DEFAULT_ATM_STEP

STATIC_DEFAULT_HALF_WIDTH = 10
STATIC_HIGH_VIX_HALF_WIDTH = 15
STATIC_HIGH_VIX_PERCENTILE_THRESHOLD = 80.0  # design: "60-day 80th percentile"
NEXT_WEEKLY_HALF_WIDTH = 8

ADAPTIVE_EM_DEFAULT_K = 1.5
ADAPTIVE_EM_MIN_STRIKES = 8
ADAPTIVE_EM_MAX_STRIKES = 25


def strike_step_for_index(index_name: str) -> int:
    """The same per-index step the Strike Selection Master ladder uses
    (`app.routes.auto_strike_routes._DEFAULT_ATM_STEP`) — guarantees the AI's
    window strikes land on the same grid as S1-S5."""
    return _DEFAULT_ATM_STEP.get(index_name.upper(), 50)


@dataclass(frozen=True)
class WindowResult:
    rule: str                                  # "STATIC" | "ADAPTIVE_EM"
    atm_strike: float
    strike_step: float
    half_width_strikes: int                    # per side of ATM, current expiry
    window_lo: float
    window_hi: float
    include_next_weekly: bool
    next_weekly_half_width_strikes: int | None
    forced_include_strikes: tuple[float, ...]  # sorted, deduped
    reason: str | None                         # e.g. "VIX_PERCENTILE_WIDENED"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule, "atmStrike": self.atm_strike,
            "strikeStep": self.strike_step,
            "halfWidthStrikes": self.half_width_strikes,
            "windowLo": self.window_lo, "windowHi": self.window_hi,
            "includeNextWeekly": self.include_next_weekly,
            "nextWeeklyHalfWidthStrikes": self.next_weekly_half_width_strikes,
            "forcedIncludeStrikes": list(self.forced_include_strikes),
            "reason": self.reason,
        }


def compute_static_window(
    atm_strike: float,
    strike_step: float,
    vix_percentile: float | None,
    is_expiry_day: bool,
    max_pain_strike: float | None = None,
    selected_strikes: list[float] | None = None,
) -> WindowResult:
    """design §4.5 v1 default: ATM±10, widened to ATM±15 when `vix_percentile`
    (today's India VIX rank within its OWN trailing 60-day distribution, 0-100)
    exceeds the 80th percentile. On expiry, a next-weekly ±8 series is added
    (positioning already rolling). Max pain + the live S1-S5 selection are
    always force-included even if outside the symmetric range."""
    widened = vix_percentile is not None and vix_percentile > STATIC_HIGH_VIX_PERCENTILE_THRESHOLD
    half_width = STATIC_HIGH_VIX_HALF_WIDTH if widened else STATIC_DEFAULT_HALF_WIDTH

    forced: set[float] = set(selected_strikes or [])
    if max_pain_strike is not None:
        forced.add(max_pain_strike)

    return WindowResult(
        rule="STATIC",
        atm_strike=atm_strike, strike_step=strike_step,
        half_width_strikes=half_width,
        window_lo=atm_strike - half_width * strike_step,
        window_hi=atm_strike + half_width * strike_step,
        include_next_weekly=is_expiry_day,
        next_weekly_half_width_strikes=NEXT_WEEKLY_HALF_WIDTH if is_expiry_day else None,
        forced_include_strikes=tuple(sorted(forced)),
        reason="VIX_PERCENTILE_WIDENED" if widened else None,
    )


def compute_adaptive_window(
    atm_strike: float,
    strike_step: float,
    atm_straddle_price: float | None,
    k: float = ADAPTIVE_EM_DEFAULT_K,
    min_strikes: int = ADAPTIVE_EM_MIN_STRIKES,
    max_strikes: int = ADAPTIVE_EM_MAX_STRIKES,
) -> WindowResult:
    """design §4.5 shadow computation:
        expected_move_pts  = ATM_straddle_price(nearest expiry)
        half_width_strikes = ceil(k * expected_move_pts / strike_step)
        window             = clamp(half_width_strikes, min, max)
    Shadow-only: never force-includes anything (it isn't used to build the
    actual pack in v1 — purely a coverage-measurement exercise, §4.5).
    Missing/non-positive straddle price -> degrade to `min_strikes` with a
    tagged reason rather than raising (AC: 'window unit tests cover ...
    missing-straddle paths')."""
    if atm_straddle_price is None or atm_straddle_price <= 0:
        return WindowResult(
            rule="ADAPTIVE_EM", atm_strike=atm_strike, strike_step=strike_step,
            half_width_strikes=min_strikes,
            window_lo=atm_strike - min_strikes * strike_step,
            window_hi=atm_strike + min_strikes * strike_step,
            include_next_weekly=False, next_weekly_half_width_strikes=None,
            forced_include_strikes=(), reason="MISSING_STRADDLE_PRICE_FALLBACK_MIN",
        )

    raw_half_width = math.ceil(k * atm_straddle_price / strike_step)
    half_width = max(min_strikes, min(max_strikes, raw_half_width))
    reason = None
    if raw_half_width < min_strikes:
        reason = "CLAMPED_TO_MIN"
    elif raw_half_width > max_strikes:
        reason = "CLAMPED_TO_MAX"

    return WindowResult(
        rule="ADAPTIVE_EM", atm_strike=atm_strike, strike_step=strike_step,
        half_width_strikes=half_width,
        window_lo=atm_strike - half_width * strike_step,
        window_hi=atm_strike + half_width * strike_step,
        include_next_weekly=False, next_weekly_half_width_strikes=None,
        forced_include_strikes=(), reason=reason,
    )


def strikes_within_window(window: WindowResult, strikes: list[float]) -> set[float]:
    """Which of `strikes` fall inside window bounds OR are force-included."""
    included = {s for s in strikes if window.window_lo <= s <= window.window_hi}
    included |= set(window.forced_include_strikes)
    return included


@dataclass(frozen=True)
class CoverageMetrics:
    pct_oi_captured: float | None
    pct_volume_captured: float | None
    day_range_inside_window: bool | None  # None when the realized range is unknown
    all_recommended_strikes_inside: bool
    strike_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "pctOiCaptured": self.pct_oi_captured,
            "pctVolumeCaptured": self.pct_volume_captured,
            "dayRangeInsideWindow": self.day_range_inside_window,
            "allRecommendedStrikesInside": self.all_recommended_strikes_inside,
            "strikeCount": self.strike_count,
        }


def compute_window_coverage(
    window: WindowResult,
    full_chain_abs_oi_delta_by_strike: dict[float, float],
    full_chain_volume_by_strike: dict[float, float],
    realized_day_low: float | None,
    realized_day_high: float | None,
    recommended_strikes: list[float],
) -> CoverageMetrics:
    """design §4.5: '% of the day's total ΔOI captured, % of traded option
    volume captured, whether the realized day range and all recommended
    strikes stayed inside, and strike-count cost.' Both dicts are keyed by
    strike over the FULL chain (the universe the window is measured against);
    `full_chain_abs_oi_delta_by_strike` should already be the |ΔOI| (or
    ce+pe combined) magnitude per strike — this function only sums/ratios,
    it doesn't decide what "ΔOI magnitude" means (that's chain_features'
    job)."""
    all_strikes = set(full_chain_abs_oi_delta_by_strike) | set(full_chain_volume_by_strike)
    included = strikes_within_window(window, list(all_strikes))

    total_oi_delta = sum(full_chain_abs_oi_delta_by_strike.values())
    captured_oi_delta = sum(
        v for s, v in full_chain_abs_oi_delta_by_strike.items() if s in included
    )
    pct_oi = (100 * captured_oi_delta / total_oi_delta) if total_oi_delta > 0 else None

    total_volume = sum(full_chain_volume_by_strike.values())
    captured_volume = sum(
        v for s, v in full_chain_volume_by_strike.items() if s in included
    )
    pct_volume = (100 * captured_volume / total_volume) if total_volume > 0 else None

    if realized_day_low is None or realized_day_high is None:
        range_inside = None
    else:
        range_inside = (
            window.window_lo <= realized_day_low
            and realized_day_high <= window.window_hi
        )

    all_recommended_inside = all(
        window.window_lo <= s <= window.window_hi or s in window.forced_include_strikes
        for s in recommended_strikes
    ) if recommended_strikes else True

    return CoverageMetrics(
        pct_oi_captured=pct_oi, pct_volume_captured=pct_volume,
        day_range_inside_window=range_inside,
        all_recommended_strikes_inside=all_recommended_inside,
        strike_count=len(included),
    )
