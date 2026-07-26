"""Event-driven Phase 2 re-run triggers (PR-12 / M4) — design §4.3, §7.2.

Armed from the Phase 2 baseline run until 11:00 IST (scheduler-owned window).
Debounced >= 10 min apart, capped at settings.phase2MaxRerunsPerDay (hard
ceiling 3, design §11-R12 "Hard caps (re-runs <= 3/day)").

Four triggers (design §4.3's own list, checked in that order — first match
wins):
  1. VWAP_CROSS  — price crosses VWAP AGAINST the standing direction.
  2. RANGE_BREAK — move >= RANGE_BREAK_THRESHOLD_PCT from today's open,
                   opposite the standing direction (design: "~break of
                   typical opening range").
  3. REGIME_FLIP — the regime_engine's price-regime label changes at all.
                   Design says "regime flip reported by the existing
                   regime_engine labels" with no "against" qualifier — any
                   observed flip is reported; whether it actually undermines
                   the standing call is exactly what the Phase-2 re-run's own
                   rules re-decision determines, not something pre-judged
                   here.
  4. OI_SHOCK    — ATM-window |OI| vs the 09:15 baseline snapshot shifts by
                   >= OI_SHOCK_THRESHOLD_PTS. Also carries no "against"
                   qualifier in the design text — a large positioning shift
                   is worth a fresh look regardless of direction.

FLAT/NO_TRADE predictions have no directional thesis for VWAP_CROSS/
RANGE_BREAK to violate, so those two never fire for them; REGIME_FLIP and
OI_SHOCK still can (a real shock is still worth reconsidering even with no
standing directional call).

Everything here is a PURE function — no I/O, no fetching, no module-level
mutable state (the scheduler owns debounce/cap/baseline state, mirroring the
existing `_AiSchedulerState` precedent) — this keeps the module replayable
against stored historical tick/candle sequences with zero mocking, matching
the execution plan's PR-12 AC ("each trigger fires (and debounces) correctly
on replayed historical sequences").
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

RANGE_BREAK_THRESHOLD_PCT = 0.35
# design §4.3: "ΔOI shift ... beyond a configurable threshold" — no number is
# given in the design doc itself. This is a documented, provisional starting
# magnitude (mirrors direction_rules.py's own "hand-set, not fitted"
# precedent) — NIFTY ATM-window combined OI commonly runs in the tens of
# millions of contracts; a half-million-unit swing inside a ~2 hour morning
# window is a meaningful, not noise-level, shift. Revisit once M4 Stage E
# data exists to tune it, exactly like the direction-rules weights.
OI_SHOCK_THRESHOLD_PTS = 500_000
DEBOUNCE_MIN_SECONDS = 600  # design: ">= 10 min apart"
MAX_EVENT_RERUNS_PER_DAY_CEILING = 3  # design §11-R12 hard cap


def _side(price: float, level: float) -> str:
    return "ABOVE" if price >= level else "BELOW"


def detect_vwap_cross(
    direction: str,
    prev_price: float | None, prev_vwap: float | None,
    curr_price: float | None, curr_vwap: float | None,
) -> bool:
    """A cross AGAINST an UP call means price just fell BELOW VWAP having
    been ABOVE it a check ago (and the mirror for DOWN). Needs both a
    previous and a current reading to detect a CROSS (a single snapshot can't
    tell "just crossed" from "has been on this side all morning") — the
    scheduler supplies the previous check's values."""
    if direction not in ("UP", "DOWN"):
        return False
    if prev_price is None or prev_vwap is None or curr_price is None or curr_vwap is None:
        return False
    prev_side = _side(prev_price, prev_vwap)
    curr_side = _side(curr_price, curr_vwap)
    if prev_side == curr_side:
        return False
    adverse_side = "BELOW" if direction == "UP" else "ABOVE"
    return curr_side == adverse_side


def detect_range_break(
    direction: str,
    open_price: float | None,
    current_price: float | None,
    threshold_pct: float = RANGE_BREAK_THRESHOLD_PCT,
) -> bool:
    if direction not in ("UP", "DOWN"):
        return False
    if not open_price or current_price is None:
        return False
    move_pct = (current_price - open_price) / open_price * 100
    if direction == "UP":
        return move_pct <= -threshold_pct
    return move_pct >= threshold_pct


def detect_regime_flip(
    prior_price_regime: str | None, current_price_regime: str | None,
) -> bool:
    if not prior_price_regime or not current_price_regime:
        return False
    return prior_price_regime != current_price_regime


def detect_oi_shock(
    baseline_atm_window_abs_oi: float | None,
    current_atm_window_abs_oi: float | None,
    threshold_pts: float = OI_SHOCK_THRESHOLD_PTS,
) -> bool:
    if baseline_atm_window_abs_oi is None or current_atm_window_abs_oi is None:
        return False
    return abs(current_atm_window_abs_oi - baseline_atm_window_abs_oi) >= threshold_pts


@dataclass(frozen=True)
class TriggerEvaluation:
    fired: bool
    trigger_type: str | None  # "EVENT_VWAP" | "EVENT_RANGE" | "EVENT_REGIME" | "EVENT_OI" | None
    reason: str | None

    def to_dict(self) -> dict[str, object]:
        return {"fired": self.fired, "triggerType": self.trigger_type, "reason": self.reason}


def evaluate_triggers(
    direction: str,
    prev_price: float | None, prev_vwap: float | None,
    curr_price: float | None, curr_vwap: float | None,
    open_price: float | None,
    prior_price_regime: str | None, current_price_regime: str | None,
    baseline_atm_window_abs_oi: float | None, current_atm_window_abs_oi: float | None,
) -> TriggerEvaluation:
    """First matching trigger wins, checked in design §4.3's own listed
    order. `direction` is the STANDING prediction's direction (Phase 2's
    latest READY row, or Phase 1's if Phase 2 hasn't run yet)."""
    if detect_vwap_cross(direction, prev_price, prev_vwap, curr_price, curr_vwap):
        return TriggerEvaluation(True, "EVENT_VWAP", "VWAP_CROSS_AGAINST_PREDICTION")
    if detect_range_break(direction, open_price, curr_price):
        return TriggerEvaluation(True, "EVENT_RANGE", "RANGE_BREAK_AGAINST_PREDICTION")
    if detect_regime_flip(prior_price_regime, current_price_regime):
        return TriggerEvaluation(True, "EVENT_REGIME", "REGIME_FLIP")
    if detect_oi_shock(baseline_atm_window_abs_oi, current_atm_window_abs_oi):
        return TriggerEvaluation(True, "EVENT_OI", "OI_SHOCK_VS_0915_BASELINE")
    return TriggerEvaluation(False, None, None)


def can_fire(
    now: datetime,
    last_trigger_at: datetime | None,
    fires_today: int,
    max_per_day: int,
    min_gap_seconds: float = DEBOUNCE_MIN_SECONDS,
) -> bool:
    """Debounce + daily-cap gate. The scheduler checks this FIRST so that
    once the cap is hit for the day, it can skip the live-evidence fetch
    entirely rather than gathering data only to discard the result."""
    effective_cap = min(max_per_day, MAX_EVENT_RERUNS_PER_DAY_CEILING)
    if fires_today >= effective_cap:
        return False
    if last_trigger_at is not None and (now - last_trigger_at).total_seconds() < min_gap_seconds:
        return False
    return True
