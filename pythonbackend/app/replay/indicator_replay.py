"""
Indicator replay — Phase 5.1.

Reproduces the LIVE ENGINE's indicator warmup exactly: seed_recursive_state() at
bar INDICATOR_LENGTH+1, then update_indicators_incremental() per bar — mirroring
strategy_runner._update_strike_data() (the backfill seeding block). Both functions
are the existing pure indicator primitives; this module only re-creates the same
call sequence so replay indicators equal live-engine indicators bar-for-bar.

Pre-seed bars (0..INDICATOR_LENGTH-1) emit None indicators, exactly as the live
engine does before its recursive state is established.
"""

from __future__ import annotations

from app.replay.models import IndicatorRow, StrikeIndicatorReplay
from app.strategy.constants import INDICATOR_LENGTH
from app.strategy.incremental_engine import update_indicators_incremental
from app.strategy.indicators import seed_recursive_state
from app.strategy.types import IndicatorSnapshot


def _row(i: int, candle: dict, snap: IndicatorSnapshot) -> IndicatorRow:
    return IndicatorRow(
        bar_index=i,
        date=str(candle.get("date", "")),
        open=float(candle.get("open", 0.0)),
        high=float(candle.get("high", 0.0)),
        low=float(candle.get("low", 0.0)),
        close=float(candle.get("close", 0.0)),
        volume=float(candle.get("volume", 0.0)),
        rsi=snap.rsi,
        roc=snap.roc,
        plus_di=snap.plus_di,
        minus_di=snap.minus_di,
        adx=snap.adx,
        chop=snap.chop,
        ema=snap.ema,
        vwap=snap.vwap,
        vwma=snap.vwma,
        supertrend=snap.supertrend,
        supertrend_direction=snap.supertrend_direction,
    )


def replay_strike_indicators(
    *,
    label: str,
    strike_price: float,
    straddle_candles: list[dict],
    ema_length: int,
    vwma_length: int,
) -> StrikeIndicatorReplay:
    """Replay one strike's indicators using the live engine's seed+increment path."""
    result = StrikeIndicatorReplay(label=label, strike_price=strike_price)
    if not straddle_candles:
        return result

    buffer: list[dict] = []
    indicators = IndicatorSnapshot()
    prev_candle: dict | None = None

    for i, candle in enumerate(straddle_candles):
        # Mirror live engine buffer append (dedup by timestamp — no-op on clean candles)
        if not any(c.get("date") == candle.get("date") for c in buffer):
            buffer.append(candle)

        if not indicators.recursive_state.rsi_avg_gain:
            # Warmup / seed — fires once buffer reaches INDICATOR_LENGTH+1
            if len(buffer) >= INDICATOR_LENGTH + 1:
                indicators = seed_recursive_state(
                    buffer, ema_length=ema_length, vwma_length=vwma_length,
                )
            # else: indicators stays empty (None values) — matches live pre-seed bars
        else:
            indicators = update_indicators_incremental(
                prev=indicators,
                current_candle=candle,
                prev_candle=prev_candle,
                ema_length=ema_length,
                vwma_length=vwma_length,
            )

        prev_candle = candle
        result.rows.append(_row(i, candle, indicators))

    result.bars = len(result.rows)
    return result
