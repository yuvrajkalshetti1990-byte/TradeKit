"""Regime features (PR-4 / M1): wraps the existing regime_engine classifiers.

Design §4.1 point 5: "Regime features: run existing regime_engine classifiers
over the daily series (read-only reuse)." This module does NOT reimplement
any indicator math — it feeds a straddle-candle series through the SAME pure
functions the live runner uses (`app.strategy.indicators.compute_all_indicators`
+ `get_latest_snapshot`) to obtain an IndicatorSnapshot, then classifies that
snapshot through `app.strategy.regime_engine`'s pure classifiers. Recomputing
from the same stored candle series via the canonical function is reuse, not
reimplementation — the alternative (reading indicator values out of the live
runner's in-memory state) is impossible: `strategy_runner` is on the forbidden
import list (app/ai_intel/safety.py) because it is a stateful, execution-owning
module, not a pure one.

All functions here are pure: no I/O, no fetching. Candle series are supplied
by the caller (context_builder.py, PR-5) — this keeps the module fixture-
testable with zero network (matches PR-4's AC).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.strategy.indicators import compute_all_indicators, get_latest_snapshot
from app.strategy.regime_engine import (
    classify_ind_reg,
    classify_indicator_regime,
    classify_price_regime,
    classify_trade_type,
)
from app.strategy.types import IndicatorSnapshot, RegimeState

# design's chop_threshold default (Constants & Candle Facts: "The 61.8 default
# preserves parity for parity tools that omit the argument").
DEFAULT_CHOP_THRESHOLD = 61.8


@dataclass(frozen=True)
class RegimeFeatures:
    """Everything the pack's regime section needs, derived from one straddle-
    candle series snapshot."""
    indicator_snapshot: IndicatorSnapshot
    price_regime: RegimeState
    indicator_regime: RegimeState
    trade_type: str          # "Buy CE" | "Buy PE" | "Buy Str" | "Sell Str" | "NoTrade"
    ind_reg_label: str        # "Bullish" | "Bearish" | "Neutral" | "NoTrend"

    def to_dict(self) -> dict[str, Any]:
        return {
            "indicators": self.indicator_snapshot.to_dict(),
            "priceRegime": self.price_regime.value,
            "indicatorRegime": self.indicator_regime.value,
            "tradeType": self.trade_type,
            "indRegLabel": self.ind_reg_label,
        }


def compute_regime_features(
    straddle_candles: list[dict[str, Any]],
    combined_ltp: float,
    combined_open: float,
    ce_gain: float,
    pe_gain: float,
    chop_threshold: float = DEFAULT_CHOP_THRESHOLD,
) -> RegimeFeatures | None:
    """Derive the full regime picture from a straddle-candle series.

    `straddle_candles` must be newest-last dicts with at minimum close/high/low
    and volume (or c_volume_total) keys — the same shape
    app.strategy.indicators.compute_all_indicators expects. Returns None if
    there isn't enough data to seed the indicators (mirrors
    IndicatorSnapshot()'s all-None default for a too-short buffer).
    """
    if not straddle_candles:
        return None

    series = compute_all_indicators(straddle_candles)
    if not series:
        return None
    snapshot = get_latest_snapshot(series)
    if snapshot.rsi is None or snapshot.adx is None:
        return None  # not enough bars to seed — same "no signal yet" contract as the runner

    price_regime = classify_price_regime(combined_ltp, combined_open, ce_gain, pe_gain)
    indicator_regime = classify_indicator_regime(snapshot)
    trade_type = classify_trade_type(
        indicator_regime, snapshot.chop, combined_ltp, combined_open,
        ce_gain, pe_gain, chop_threshold,
    )
    ind_reg_label = classify_ind_reg(snapshot)

    return RegimeFeatures(
        indicator_snapshot=snapshot,
        price_regime=price_regime,
        indicator_regime=indicator_regime,
        trade_type=trade_type,
        ind_reg_label=ind_reg_label,
    )
