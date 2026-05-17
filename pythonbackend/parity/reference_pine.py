"""
Pine Script Reference Implementation — Pure Python, zero application dependencies.

This module is the authoritative ground truth for all indicator calculations.
Every function mirrors the exact mathematical behavior of Pine Script's built-in
ta.* functions, including warm-up periods (returning None for pre-seed bars,
matching Pine's `na` behaviour).

AUTHORITY RULE
--------------
If the live engine differs from this file, THE ENGINE MUST CHANGE.
This file must never be modified to match the engine.

Warm-up contract (matches Pine Script exactly):
  ta.rma(src, n)   → None for bars 0..n-2   (seeds with SMA of first n non-None values)
  ta.ema(src, n)   → None for bars 0..n-2   (seeds with SMA of first n values)
  ta.rsi(src, n)   → None for bars 0..n     (change is None at bar 0; rma needs n non-None changes)
  ta.atr(n)        → None for bars 0..n-2   (tr is valid from bar 0)
  +DI/-DI(n)       → None for bars 0..n     (change is None at bar 0 → plusDM None at bar 0)
  ADX(n, n)        → None for bars 0..2n-2  (rma(dx, n) seeds only after n valid dx values)
  ta.supertrend    → None for bars 0..n-2   (depends on atr)
  ta.ema(src, n)   → None for bars 0..n-2
  ta.vwma(src, n)  → None for bars 0..n-2   (rolling window)
  ta.vwap          → valid from bar 0        (resets on session/date change)
  ta.roc(src, n)   → None for bars 0..n-1
"""

from __future__ import annotations

import math
from typing import Optional


# ---------------------------------------------------------------------------
# 1. RMA — Wilder's Moving Average  (Pine: ta.rma)
# ---------------------------------------------------------------------------

def calc_rma(
    values: list[Optional[float]],
    length: int,
) -> list[Optional[float]]:
    """
    Pine Script ta.rma(source, length).

    Pine implementation:
        alpha = 1/length
        var float sum = na
        sum := na(sum) ? ta.sma(source, length) : alpha * source + (1-alpha) * sum

    Seeds with the SMA of the first `length` non-None values.
    Returns None for all bars before the seed point.
    After seeding, None in source propagates None output (source never goes na
    in practice for tr/gains/losses after bar 0, but we guard it).
    """
    n = len(values)
    result: list[Optional[float]] = [None] * n

    if length <= 0 or n == 0:
        return result

    alpha = 1.0 / length

    # Collect indices of non-None values to find the seed point
    non_none: list[int] = [i for i, v in enumerate(values) if v is not None]
    if len(non_none) < length:
        return result  # Not enough data to seed

    seed_idx = non_none[length - 1]          # Index of the length-th non-None value
    seed_vals = [values[i] for i in non_none[:length]]
    rma_val: float = sum(seed_vals) / length  # type: ignore[arg-type]
    result[seed_idx] = rma_val

    # Recursive continuation for all subsequent bars
    for i in range(seed_idx + 1, n):
        if values[i] is None:
            # Pine: na source → rma output = na (propagate)
            result[i] = None
            rma_val = math.nan  # sentinel — will cause next non-None to restart from None
        else:
            if math.isnan(rma_val):
                # Cannot continue a broken chain; stay None
                result[i] = None
            else:
                rma_val = alpha * values[i] + (1.0 - alpha) * rma_val  # type: ignore[operator]
                result[i] = rma_val

    return result


# ---------------------------------------------------------------------------
# 2. EMA — Exponential Moving Average  (Pine: ta.ema)
# ---------------------------------------------------------------------------

def calc_ema(
    values: list[Optional[float]],
    length: int,
) -> list[Optional[float]]:
    """
    Pine Script ta.ema(source, length).

    Pine implementation:
        alpha = 2/(length+1)
        var float sum = na
        sum := na(sum) ? ta.sma(source, length) : alpha * source + (1-alpha) * sum

    Seeds with SMA of first `length` non-None values.
    Returns None for bars before seed point.

    NOTE: Pine seeds EMA at bar index (length-1) using SMA over the first `length`
    bars. The engine currently seeds with INDICATOR_LENGTH (14) bars regardless of
    the EMA period (20). This reference uses the Pine-correct period, so a divergence
    will appear in the diff output for bars immediately after warmup.
    """
    n = len(values)
    result: list[Optional[float]] = [None] * n

    if length <= 0 or n == 0:
        return result

    multiplier = 2.0 / (length + 1)

    non_none: list[int] = [i for i, v in enumerate(values) if v is not None]
    if len(non_none) < length:
        return result

    seed_idx = non_none[length - 1]
    seed_vals = [values[i] for i in non_none[:length]]
    ema_val: float = sum(seed_vals) / length  # type: ignore[arg-type]
    result[seed_idx] = ema_val

    for i in range(seed_idx + 1, n):
        if values[i] is None:
            result[i] = None
        else:
            ema_val = multiplier * values[i] + (1.0 - multiplier) * ema_val  # type: ignore[operator]
            result[i] = ema_val

    return result


# ---------------------------------------------------------------------------
# 3. RSI — Relative Strength Index  (Pine: ta.rsi)
# ---------------------------------------------------------------------------

def calc_rsi(
    closes: list[float],
    length: int,
) -> list[Optional[float]]:
    """
    Pine Script ta.rsi(source, length).

    Pine implementation:
        u = math.max(source - source[1], 0)   // gain; na at bar 0
        d = math.max(source[1] - source, 0)   // loss; na at bar 0
        rs = ta.rma(u, length) / ta.rma(d, length)
        100 - 100 / (1 + rs)

    Warm-up:
        gain/loss are None at bar 0 (no source[1])
        ta.rma(gain, length) seeds at bar `length` (0-indexed)
        → RSI first valid at bar index `length`
    """
    n = len(closes)
    result: list[Optional[float]] = [None] * n

    if n < 2 or length <= 0:
        return result

    # Compute gain/loss series; None at bar 0
    gains: list[Optional[float]] = [None] * n
    losses: list[Optional[float]] = [None] * n
    for i in range(1, n):
        change = closes[i] - closes[i - 1]
        gains[i] = max(change, 0.0)
        losses[i] = max(-change, 0.0)

    avg_gain = calc_rma(gains, length)
    avg_loss = calc_rma(losses, length)

    for i in range(n):
        g = avg_gain[i]
        l = avg_loss[i]
        if g is None or l is None:
            continue
        if l == 0.0:
            result[i] = 100.0 if g > 0.0 else 0.0
        else:
            rs = g / l
            result[i] = 100.0 - (100.0 / (1.0 + rs))

    return result


# ---------------------------------------------------------------------------
# 4. ROC — Rate of Change  (Pine: ta.roc)
# ---------------------------------------------------------------------------

def calc_roc(
    closes: list[float],
    length: int,
) -> list[Optional[float]]:
    """
    Pine Script ta.roc(source, length) = (source - source[n]) / source[n] * 100.

    First valid at bar index `length`.
    """
    n = len(closes)
    result: list[Optional[float]] = [None] * n

    for i in range(length, n):
        base = closes[i - length]
        if base != 0.0:
            result[i] = (closes[i] - base) / base * 100.0

    return result


# ---------------------------------------------------------------------------
# 5. ATR — Average True Range  (Pine: ta.atr)
# ---------------------------------------------------------------------------

def _calc_tr_series(candles: list[dict]) -> list[float]:
    """
    True Range series. At bar 0, Pine uses high - low (no prev close).
    For bars 1+: max(high-low, |high-prev_close|, |low-prev_close|).
    """
    n = len(candles)
    tr: list[float] = [0.0] * n
    for i in range(n):
        h = candles[i]["high"]
        l = candles[i]["low"]
        if i == 0:
            tr[i] = h - l
        else:
            pc = candles[i - 1]["close"]
            tr[i] = max(h - l, abs(h - pc), abs(l - pc))
    return tr


def calc_atr(
    candles: list[dict],
    length: int,
) -> list[Optional[float]]:
    """
    Pine Script ta.atr(length) = ta.rma(ta.tr(true), length).

    tr is valid from bar 0, so ATR seeds at bar index `length - 1`.
    """
    tr = _calc_tr_series(candles)
    return calc_rma(tr, length)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 6. DMI / ADX  (Pine: ta.dmi)
# ---------------------------------------------------------------------------

def calc_dmi(
    candles: list[dict],
    length: int,
    adx_length: Optional[int] = None,
) -> tuple[list[Optional[float]], list[Optional[float]], list[Optional[float]]]:
    """
    Pine Script ta.dmi(diLength, adxSmoothing).

    Returns (plus_di, minus_di, adx).

    Pine implementation:
        up   = ta.change(high)   → None at bar 0
        down = -ta.change(low)   → None at bar 0
        plusDM  = up > down and up > 0 ? up : 0    (None if up is None)
        minusDM = down > up and down > 0 ? down : 0 (None if down is None)
        truerange = ta.rma(ta.tr, diLength)          → seeds at bar diLength-1
        plus  = 100 * ta.rma(plusDM, diLength) / truerange   → seeds at bar diLength
        minus = 100 * ta.rma(minusDM, diLength) / truerange  → seeds at bar diLength
        dx    = 100 * |plus - minus| / (plus + minus)         → valid where plus/minus valid
        adx   = 100 * ta.rma(dx, adxSmoothing)               → seeds at bar diLength + adxSmoothing - 1

    Warm-up summary (for length=14, adxlen=14):
        +DI/-DI : first valid at bar 14  (0-indexed)
        ADX     : first valid at bar 27  (0-indexed)

    NOTE: The live engine seeds ADX with the first DX value at bar 14 (1-bar SMA),
    which diverges from Pine's ADX that needs 14 additional bars after first valid DX.
    This divergence will appear in the diff output.
    """
    if adx_length is None:
        adx_length = length

    n = len(candles)
    plus_di_out: list[Optional[float]] = [None] * n
    minus_di_out: list[Optional[float]] = [None] * n
    adx_out: list[Optional[float]] = [None] * n

    if n == 0:
        return plus_di_out, minus_di_out, adx_out

    # True Range series (valid from bar 0)
    tr_series = _calc_tr_series(candles)

    # +DM / -DM series (None at bar 0, ta.change is na)
    plus_dm: list[Optional[float]] = [None] * n
    minus_dm: list[Optional[float]] = [None] * n
    for i in range(1, n):
        h_curr = candles[i]["high"]
        h_prev = candles[i - 1]["high"]
        l_curr = candles[i]["low"]
        l_prev = candles[i - 1]["low"]
        up   =  h_curr - h_prev   # ta.change(high)
        down =  l_prev - l_curr   # -ta.change(low)
        plus_dm[i]  = up   if (up > down and up > 0)     else 0.0
        minus_dm[i] = down if (down > up and down > 0)   else 0.0

    # RMA of TR (seeds at bar length-1)
    tr_rma = calc_rma(tr_series, length)  # type: ignore[arg-type]

    # RMA of +DM / -DM (None at bar 0 → seeds at bar length, 0-indexed)
    plus_rma  = calc_rma(plus_dm, length)
    minus_rma = calc_rma(minus_dm, length)

    # +DI / -DI (valid where both rma and tr_rma are not None and tr_rma > 0)
    dx_series: list[Optional[float]] = [None] * n
    for i in range(n):
        p_rma = plus_rma[i]
        m_rma = minus_rma[i]
        t_rma = tr_rma[i]
        if p_rma is None or m_rma is None or t_rma is None or t_rma == 0.0:
            continue
        pdi = 100.0 * p_rma / t_rma
        mdi = 100.0 * m_rma / t_rma
        plus_di_out[i]  = pdi
        minus_di_out[i] = mdi
        total = pdi + mdi
        if total > 0.0:
            dx_series[i] = 100.0 * abs(pdi - mdi) / total

    # ADX = ta.rma(dx, adxSmoothing) — seeds when it has adx_length non-None dx values
    adx_rma = calc_rma(dx_series, adx_length)
    # Pine wraps the whole expression in fixnan() but for our purposes we report None as-is
    adx_out = adx_rma

    return plus_di_out, minus_di_out, adx_out


# ---------------------------------------------------------------------------
# 7. SuperTrend  (Pine: ta.supertrend)
# ---------------------------------------------------------------------------

def calc_supertrend(
    candles: list[dict],
    factor: float,
    period: int,
) -> tuple[list[Optional[float]], list[Optional[int]]]:
    """
    Pine Script ta.supertrend(factor, ATR_length).

    Returns (supertrend_values, directions).
    direction: 1 = uptrend (price > lower band), -1 = downtrend (price <= upper band).

    First valid bar: index `period - 1` (same as ATR seed point).

    Pine band-adjustment logic (exact transcription):
        // Lower band: only raise floor, never lower it unless close breaks below
        nLower = lower > nLower[1] or close[1] < nLower[1] ? lower : nLower[1]
        // Upper band: only lower ceiling, never raise it unless close breaks above
        nUpper = upper < nUpper[1] or close[1] > nUpper[1] ? upper : nUpper[1]

    Direction rule:
        if supertrend[1] == nUpper[1]   // was in downtrend
            dir = close > nUpper ? 1 : -1
        else                             // was in uptrend
            dir = close < nLower ? -1 : 1
    """
    n = len(candles)
    st_values: list[Optional[float]] = [None] * n
    st_dirs:   list[Optional[int]]   = [None] * n

    if n == 0 or period <= 0:
        return st_values, st_dirs

    atr = calc_atr(candles, period)

    # Raw bands (before adjustment)
    raw_upper: list[Optional[float]] = [None] * n
    raw_lower: list[Optional[float]] = [None] * n
    for i in range(n):
        if atr[i] is None:
            continue
        hl2 = (candles[i]["high"] + candles[i]["low"]) / 2.0
        raw_upper[i] = hl2 + factor * atr[i]   # type: ignore[operator]
        raw_lower[i] = hl2 - factor * atr[i]   # type: ignore[operator]

    # Adjusted bands and direction — Pine's stateful loop
    adj_upper: list[Optional[float]] = [None] * n
    adj_lower: list[Optional[float]] = [None] * n

    prev_upper: Optional[float] = None
    prev_lower: Optional[float] = None
    prev_st:    Optional[float] = None

    for i in range(n):
        if raw_upper[i] is None or raw_lower[i] is None:
            continue

        curr_upper = raw_upper[i]
        curr_lower = raw_lower[i]
        prev_close = candles[i - 1]["close"] if i > 0 else candles[i]["close"]
        curr_close = candles[i]["close"]

        # --- Band adjustment (matches Pine's nLower / nUpper logic) ---
        if prev_lower is None:
            adj_lower_i = curr_lower
        else:
            # Raise floor unless prev_close broke below prev_lower
            if curr_lower > prev_lower or prev_close < prev_lower:  # type: ignore[operator]
                adj_lower_i = curr_lower
            else:
                adj_lower_i = prev_lower

        if prev_upper is None:
            adj_upper_i = curr_upper
        else:
            # Lower ceiling unless prev_close broke above prev_upper
            if curr_upper < prev_upper or prev_close > prev_upper:  # type: ignore[operator]
                adj_upper_i = curr_upper
            else:
                adj_upper_i = prev_upper

        adj_lower[i] = adj_lower_i
        adj_upper[i] = adj_upper_i

        # --- Direction ---
        if prev_st is None:
            # First valid bar: direction based on close vs midpoint
            curr_dir = 1 if curr_close > (adj_upper_i + adj_lower_i) / 2.0 else -1
        elif prev_st == prev_upper:
            # Was tracking upper band (downtrend)
            curr_dir = 1 if curr_close > adj_upper_i else -1
        else:
            # Was tracking lower band (uptrend)
            curr_dir = -1 if curr_close < adj_lower_i else 1

        st_val = adj_lower_i if curr_dir == 1 else adj_upper_i

        st_values[i] = st_val
        st_dirs[i]   = curr_dir

        prev_upper = adj_upper_i
        prev_lower = adj_lower_i
        prev_st    = st_val

    return st_values, st_dirs


# ---------------------------------------------------------------------------
# 8. VWMA — Volume Weighted Moving Average  (Pine: ta.vwma)
# ---------------------------------------------------------------------------

def calc_vwma(
    closes: list[float],
    volumes: list[float],
    length: int,
) -> list[Optional[float]]:
    """
    Pine Script ta.vwma(source, length) = sum(source * volume, n) / sum(volume, n).

    True rolling window — NOT an EMA approximation.
    First valid at bar index `length - 1`.
    Returns None if volume sum in window is zero (avoids division by zero).
    """
    n = len(closes)
    result: list[Optional[float]] = [None] * n

    if length <= 0 or n == 0:
        return result

    for i in range(length - 1, n):
        pv_sum = 0.0
        v_sum  = 0.0
        for j in range(i - length + 1, i + 1):
            v = volumes[j]
            if v > 0:
                pv_sum += closes[j] * v
                v_sum  += v
        if v_sum > 0.0:
            result[i] = pv_sum / v_sum

    return result


# ---------------------------------------------------------------------------
# 9. VWAP — Volume Weighted Average Price  (Pine: ta.vwap, session-anchored)
# ---------------------------------------------------------------------------

def calc_vwap(candles: list[dict]) -> list[float]:
    """
    Pine Script ta.vwap (session-anchored, resets on each new trading day).

    Typical price = (high + low + close) / 3
    VWAP = cumulative(typical_price * volume) / cumulative(volume)

    Date is read from candle["date"] as a YYYY-MM-DD string (first 10 chars).
    Valid from bar 0 (no warm-up period).

    If volume is zero on the first bar of a session, VWAP falls back to
    typical price to avoid division by zero.
    """
    n = len(candles)
    result: list[float] = [0.0] * n

    pv_sum: float = 0.0
    v_sum:  float = 0.0
    session_date: str = ""

    for i, c in enumerate(candles):
        h   = c["high"]
        l   = c["low"]
        cl  = c["close"]
        vol = float(c.get("total_volume", c.get("volume", 0)))
        tp  = (h + l + cl) / 3.0

        curr_date = str(c.get("date", ""))[:10]

        # Session reset when date changes
        if curr_date != session_date:
            pv_sum       = tp * vol
            v_sum        = vol
            session_date = curr_date
        else:
            pv_sum += tp * vol
            v_sum  += vol

        result[i] = pv_sum / v_sum if v_sum > 0.0 else tp

    return result


# ---------------------------------------------------------------------------
# 10. Synthetic Straddle Candle Builder
# ---------------------------------------------------------------------------

def calc_synthetic_candles(
    ce_candles: list[dict],
    pe_candles: list[dict],
) -> list[dict]:
    """
    Build combined CE+PE straddle candles from individual CE and PE candle lists.

    Straddle OHLCV:
        open   = ce_open + pe_open
        high   = ce_high + pe_high
        low    = ce_low  + pe_low
        close  = ce_close + pe_close
        volume = ce_volume + pe_volume  (total_volume in output)

    Timestamps must be aligned 1:1. Any misalignment raises ValueError.
    Candle dict fields consumed: open, high, low, close, volume (or ce_volume/pe_volume
    on their respective dicts), date, timestamp.
    """
    if len(ce_candles) != len(pe_candles):
        raise ValueError(
            f"CE and PE candle counts differ: {len(ce_candles)} vs {len(pe_candles)}"
        )

    result: list[dict] = []
    for i, (ce, pe) in enumerate(zip(ce_candles, pe_candles)):
        ce_ts = str(ce.get("timestamp", ""))
        pe_ts = str(pe.get("timestamp", ""))
        if ce_ts and pe_ts and ce_ts != pe_ts:
            raise ValueError(
                f"Timestamp mismatch at bar {i}: CE={ce_ts!r} PE={pe_ts!r}"
            )

        ce_vol = float(ce.get("volume", ce.get("ce_volume", 0)))
        pe_vol = float(pe.get("volume", pe.get("pe_volume", 0)))

        result.append({
            "timestamp":    ce.get("timestamp", ""),
            "date":         str(ce.get("date", ce.get("timestamp", "")))[:10],
            "open":         ce["open"]  + pe["open"],
            "high":         ce["high"]  + pe["high"],
            "low":          ce["low"]   + pe["low"],
            "close":        ce["close"] + pe["close"],
            "ce_close":     ce["close"],
            "pe_close":     pe["close"],
            "total_volume": ce_vol + pe_vol,
            "volume":       ce_vol + pe_vol,
        })

    return result


# ---------------------------------------------------------------------------
# 11. CHOP — Choppiness Index  (Pine: ta.chop)
# ---------------------------------------------------------------------------

def calc_chop(
    candles: list[dict],
    length: int,
) -> list[Optional[float]]:
    """
    Pine Script ta.chop(high, low, close, length).

    CHOP = 100 * log10(sum(ATR(1), length) / (highest(high, length) - lowest(low, length)))
               / log10(length)

    Where ATR(1) = single-bar true range (not smoothed).
    First valid at bar index length - 1.
    Returns None when price_range == 0 (flat candles) or tr_sum == 0.

    Range: 0..100.  > 61.8 = choppy / ranging.  < 38.2 = trending.
    """
    n = len(candles)
    result: list[Optional[float]] = [None] * n

    if length <= 1 or n == 0:
        return result

    tr_series = _calc_tr_series(candles)
    log_length = math.log10(length)

    for i in range(length - 1, n):
        window_start = i - length + 1
        window_candles = candles[window_start : i + 1]
        window_tr = tr_series[window_start : i + 1]

        tr_sum = sum(window_tr)
        highest = max(c["high"] for c in window_candles)
        lowest  = min(c["low"]  for c in window_candles)
        price_range = highest - lowest

        if tr_sum > 0 and price_range > 0 and log_length > 0:
            result[i] = 100.0 * math.log10(tr_sum / price_range) / log_length

    return result


# ---------------------------------------------------------------------------
# 12. Full Series Runner — convenience wrapper
# ---------------------------------------------------------------------------

def compute_reference_series(
    candles: list[dict],
    indicator_length: int   = 14,
    ema_length: int         = 20,
    roc_length: int         = 14,
    vwma_length: int        = 35,
    supertrend_factor: float = 3.0,
    supertrend_period: int  = 10,
    adx_length: Optional[int] = None,
) -> dict[str, list]:
    """
    Compute all indicator series for a list of synthetic straddle candles.

    Returns a dict keyed by field name. Values are lists of the same length
    as `candles`. None entries represent pre-warmup (na in Pine).

    Diffable fields:
        vwap, vwma, rsi, roc, ema, atr, chop,
        plus_di, minus_di, adx,
        supertrend_value, supertrend_direction
    """
    if not candles:
        return {}

    closes  = [c["close"] for c in candles]
    volumes = [float(c.get("total_volume", c.get("volume", 0))) for c in candles]

    plus_di, minus_di, adx = calc_dmi(
        candles, indicator_length, adx_length
    )

    st_values, st_dirs = calc_supertrend(candles, supertrend_factor, supertrend_period)

    return {
        "rsi":                  calc_rsi(closes, indicator_length),
        "roc":                  calc_roc(closes, roc_length),
        "ema":                  calc_ema(closes, ema_length),
        "vwma":                 calc_vwma(closes, volumes, vwma_length),
        "vwap":                 calc_vwap(candles),
        "atr":                  calc_atr(candles, supertrend_period),
        "chop":                 calc_chop(candles, indicator_length),
        "plus_di":              plus_di,
        "minus_di":             minus_di,
        "adx":                  adx,
        "supertrend_value":     st_values,
        "supertrend_direction": st_dirs,
    }
