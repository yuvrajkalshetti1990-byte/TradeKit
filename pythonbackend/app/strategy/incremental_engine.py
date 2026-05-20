"""
Incremental Indicator Engine — previous_state -> next_state updates.
Achieves 1:1 parity with Pine Script's recursive indicator logic.
"""

from __future__ import annotations
import math
from typing import Any
from app.strategy.types import IndicatorSnapshot, RecursiveState
from app.strategy.constants import (
    INDICATOR_LENGTH, EMA_LENGTH, ROC_LENGTH, VWMA_LENGTH,
    SUPERTREND_FACTOR, SUPERTREND_PERIOD
)

def update_indicators_incremental(
    prev: IndicatorSnapshot,
    current_candle: dict[str, Any],
    prev_candle: dict[str, Any] | None,
    length: int = INDICATOR_LENGTH,
    ema_length: int = EMA_LENGTH,
    vwma_length: int = VWMA_LENGTH,
) -> IndicatorSnapshot:
    """
    Compute the next indicator state based on the previous state and the new candle.
    No recomputation of historical series occurs here.
    """
    # 1. Extract values
    c = current_candle["close"]
    h = current_candle["high"]
    l = current_candle["low"]
    pc = prev_candle["close"] if prev_candle else c
    ph = prev_candle["high"] if prev_candle else h
    pl = prev_candle["low"] if prev_candle else l
    
    prev_rec = prev.recursive_state
    next_rec = RecursiveState()
    
    # --- RMA (Wilder's) Helper ---
    def rma_step(val: float, prev_rma: float | None, length: int) -> float:
        alpha = 1.0 / length
        if prev_rma is None: return val
        return alpha * val + (1 - alpha) * prev_rma

    # --- EMA Helper ---
    def ema_step(val: float, prev_ema: float | None, length: int) -> float:
        multiplier = 2.0 / (length + 1)
        if prev_ema is None: return val
        return (val * multiplier) + (prev_ema * (1 - multiplier))

    # 2. RSI Step
    change = c - pc
    gain = max(change, 0)
    loss = max(-change, 0)
    
    
    next_rec.rsi_avg_gain = rma_step(gain, prev_rec.rsi_avg_gain, length)
    next_rec.rsi_avg_loss = rma_step(loss, prev_rec.rsi_avg_loss, length)
    
    rsi = 100.0
    if next_rec.rsi_avg_loss > 0:
        rs = next_rec.rsi_avg_gain / next_rec.rsi_avg_loss
        rsi = 100.0 - (100.0 / (1.0 + rs))
    elif next_rec.rsi_avg_gain == 0:
        rsi = 0.0

    # 3. DMI / ADX Step
    tr = max(h - l, abs(h - pc), abs(l - pc))
    up = h - ph
    down = pl - l
    
    plus_dm = up if (up > down and up > 0) else 0.0
    minus_dm = down if (down > up and down > 0) else 0.0
    
    next_rec.adx_tr_rma = rma_step(tr, prev_rec.adx_tr_rma, length)
    next_rec.adx_plus_rma = rma_step(plus_dm, prev_rec.adx_plus_rma, length)
    next_rec.adx_minus_rma = rma_step(minus_dm, prev_rec.adx_minus_rma, length)
    
    plus_di = (100.0 * next_rec.adx_plus_rma / next_rec.adx_tr_rma) if next_rec.adx_tr_rma > 0 else 0.0
    minus_di = (100.0 * next_rec.adx_minus_rma / next_rec.adx_tr_rma) if next_rec.adx_tr_rma > 0 else 0.0
    
    dx = 0.0
    if (plus_di + minus_di) > 0:
        dx = 100.0 * abs(plus_di - minus_di) / (plus_di + minus_di)
        
    next_rec.adx_rma = rma_step(dx, prev_rec.adx_rma, length)

    # 4. EMA Step
    next_rec.ema_val = ema_step(c, prev_rec.ema_val if prev_rec.ema_val is not None else prev.ema, ema_length)

    # 5. ATR Step (for Supertrend)
    next_rec.atr_rma = rma_step(tr, prev_rec.atr_rma, SUPERTREND_PERIOD)

    # 6. Supertrend Step
    hl2 = (h + l) / 2
    upper = hl2 + SUPERTREND_FACTOR * next_rec.atr_rma
    lower = hl2 - SUPERTREND_FACTOR * next_rec.atr_rma
    
    prev_upper = prev_rec.st_upper if prev_rec.st_upper is not None else upper
    prev_lower = prev_rec.st_lower if prev_rec.st_lower is not None else lower
    prev_st = prev_rec.st_val if prev_rec.st_val is not None else upper
    prev_dir = prev_rec.st_dir if prev_rec.st_dir is not None else 1
    
    # Adjust bands
    if lower > prev_lower or pc < prev_lower:
        pass 
    else:
        lower = prev_lower
        
    if upper < prev_upper or pc > prev_upper:
        pass
    else:
        upper = prev_upper
        
    # Direction & ST value
    curr_dir = prev_dir
    if prev_st == prev_upper:
        curr_dir = 1 if c > upper else -1
    else:
        curr_dir = -1 if c < lower else 1
        
    st_val = lower if curr_dir == 1 else upper
    
    next_rec.st_upper = upper
    next_rec.st_lower = lower
    next_rec.st_dir = curr_dir
    next_rec.st_val = st_val

    # 7. VWAP Step — DIV-003: session-anchored, resets at day boundary.
    # Pine: ta.vwap(_c) resets automatically on each new session.
    # Typical price = (h + l + c) / 3
    tp = (h + l + c) / 3.0
    vol = current_candle.get("total_volume", current_candle.get("volume", 0))

    curr_date = str(current_candle.get("date", ""))[:10]
    prev_date = str(prev_candle.get("date", ""))[:10] if prev_candle else curr_date
    if curr_date != prev_date:
        next_rec.vwap_pv_sum = tp * vol
        next_rec.vwap_v_sum  = vol
    else:
        next_rec.vwap_pv_sum = prev_rec.vwap_pv_sum + (tp * vol)
        next_rec.vwap_v_sum  = prev_rec.vwap_v_sum + vol

    vwap = next_rec.vwap_pv_sum / next_rec.vwap_v_sum if next_rec.vwap_v_sum > 0 else tp

    # 8. VWMA Step — DIV-002: true rolling window, not EMA approximation.
    buf = prev_rec.vwma_buffer + [(c, vol)]
    if len(buf) > vwma_length:
        buf = buf[-vwma_length:]
    next_rec.vwma_buffer = buf
    pv_sum = sum(p * v for p, v in buf if v > 0)
    v_sum  = sum(v for _, v in buf if v > 0)
    vwma = pv_sum / v_sum if v_sum > 0 else c
    
    # DIV-012: Copy over bars_since_cross
    next_rec.bars_since_cross = prev_rec.bars_since_cross

    # 9. ROC Step — rolling window of ROC_LENGTH+1 closes
    roc_buf = list(prev_rec.roc_buffer) + [c]
    if len(roc_buf) > ROC_LENGTH + 1:
        roc_buf = roc_buf[-(ROC_LENGTH + 1):]
    next_rec.roc_buffer = roc_buf
    roc = None
    if len(roc_buf) >= ROC_LENGTH + 1:
        old_c = roc_buf[0]
        if old_c != 0 and math.isfinite(old_c):
            roc = ((c - old_c) / old_c) * 100

    # 10. CHOP Step — rolling window of length (high, low, tr) tuples
    chop_buf = list(prev_rec.chop_buffer) + [(h, l, tr)]
    if len(chop_buf) > length:
        chop_buf = chop_buf[-length:]
    next_rec.chop_buffer = chop_buf
    chop = None
    if len(chop_buf) >= length:
        tr_sum = sum(e[2] for e in chop_buf)
        highest = max(e[0] for e in chop_buf)
        lowest = min(e[1] for e in chop_buf)
        price_range = highest - lowest
        if tr_sum > 0 and price_range > 0:
            chop = 100 * (math.log10(tr_sum / price_range) / math.log10(length))

    return IndicatorSnapshot(
        rsi=rsi,
        roc=roc,
        plus_di=plus_di,
        minus_di=minus_di,
        adx=next_rec.adx_rma,
        chop=chop,
        ema=next_rec.ema_val,
        vwap=vwap,
        vwma=vwma,
        supertrend=st_val,
        supertrend_direction=curr_dir,
        recursive_state=next_rec
    )

def replay_indicator_series(
    candles: list[dict[str, Any]],
    ema_length: int = EMA_LENGTH,
    vwma_length: int = VWMA_LENGTH,
) -> list[IndicatorSnapshot]:
    """
    Replay indicator computation bar-by-bar, returning one snapshot per input candle.
    Index-aligned: result[i] is the indicator state AFTER processing candles[i].
    Uses the same incremental formulas as the live engine — no recomputation divergence.
    """
    if not candles:
        return []
    snaps: list[IndicatorSnapshot] = []
    prev_snap = IndicatorSnapshot()
    for i, candle in enumerate(candles):
        prev_candle = candles[i - 1] if i > 0 else None
        snap = update_indicators_incremental(
            prev=prev_snap,
            current_candle=candle,
            prev_candle=prev_candle,
            ema_length=ema_length,
            vwma_length=vwma_length,
        )
        snaps.append(snap)
        prev_snap = snap
    return snaps


def bootstrap_from_series(
    candles: list[dict[str, Any]],
    ema_length: int = EMA_LENGTH,
    vwma_length: int = VWMA_LENGTH,
) -> IndicatorSnapshot:
    """
    Build the full recursive state by replaying a series of candles.
    Ensures that the engine starts with a state identical to a continuous run.
    """
    if len(candles) < 2:
        return IndicatorSnapshot()

    snap = IndicatorSnapshot()
    for i in range(1, len(candles)):
        snap = update_indicators_incremental(
            prev=snap,
            current_candle=candles[i],
            prev_candle=candles[i - 1],
            ema_length=ema_length,
            vwma_length=vwma_length,
        )

    return snap
