"""Price features (PR-4 / M1): prev-day OHLC/VWAP, gap history, volume profile
(POC/VAH/VAL), and daily ATR context — design §4.1 point 4.

All functions are pure: candle series are supplied by the caller
(context_builder.py, PR-5), which owns fetching (DB read of the `candles`
table and/or `fyers_model.fetch_symbol_history` — design §2.2). This keeps
this module fixture-testable with zero network (PR-4's AC).

Reuse boundary: VWAP reuses the EXACT cumulative formula the live engine uses
(`app.models.indicator_model.compute_vwap_series`) — called here over a single
day's own bars to get "VWAP at close" for that day, which is a different
question than the runner's live running VWAP but the same underlying math
(no reimplementation). Volume profile (POC/VAH/VAL) and daily ATR have no
existing counterpart anywhere in this codebase — the runner's SuperTrend ATR
is a 3-min-timeframe recursive value for a different purpose (live band
tracking); these are new, non-overlapping computations, not reimplementations.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.models.indicator_model import compute_vwap_series, get_last_finite_value


def _candle_volume(c: dict[str, Any]) -> float:
    return c.get("volume", c.get("c_volume_total", 0)) or 0


@dataclass(frozen=True)
class PrevDayPriceContext:
    open: float
    high: float
    low: float
    close: float
    vwap_at_close: float | None


def compute_prev_day_price_context(
    prev_day_intraday_candles: list[dict[str, Any]],
) -> PrevDayPriceContext | None:
    """OHLC + VWAP-at-close for the previous trading day, derived from that
    day's OWN 3-min candles (VWAP resets daily — passing only one day's bars
    is how that reset is expressed; compute_vwap_series has no built-in
    session boundary, by design, so the caller controls it)."""
    if not prev_day_intraday_candles:
        return None
    opens = [c["open"] for c in prev_day_intraday_candles]
    highs = [c["high"] for c in prev_day_intraday_candles]
    lows = [c["low"] for c in prev_day_intraday_candles]
    closes = [c["close"] for c in prev_day_intraday_candles]
    volumes = [_candle_volume(c) for c in prev_day_intraday_candles]
    vwap_series = compute_vwap_series(highs, lows, closes, volumes)
    return PrevDayPriceContext(
        open=opens[0], high=max(highs), low=min(lows), close=closes[-1],
        vwap_at_close=get_last_finite_value(vwap_series),
    )


@dataclass(frozen=True)
class GapRecord:
    date: str
    gap_pts: float
    gap_pct: float
    day_range_pts: float
    day_direction: str   # "UP" | "DOWN" | "FLAT" (close vs that day's own open)
    gap_filled: bool     # day's range crossed back to the prior close

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.date, "gapPts": self.gap_pts, "gapPct": self.gap_pct,
            "dayRangePts": self.day_range_pts, "dayDirection": self.day_direction,
            "gapFilled": self.gap_filled,
        }


def compute_gap_history(
    daily_ohlc: list[dict[str, Any]], lookback: int = 20,
) -> list[GapRecord]:
    """Gap (this day's open vs prior day's close) + that day's own behavior,
    for up to the trailing `lookback` days. `daily_ohlc` must be sorted
    oldest-first with at least date/open/high/low/close keys; the FIRST day
    has no prior close and is excluded (needs day i-1)."""
    records: list[GapRecord] = []
    for i in range(1, len(daily_ohlc)):
        prev_close = daily_ohlc[i - 1]["close"]
        day = daily_ohlc[i]
        if not prev_close:
            continue
        gap_pts = day["open"] - prev_close
        gap_pct = (gap_pts / prev_close) * 100
        day_range = day["high"] - day["low"]
        if day["close"] > day["open"]:
            direction = "UP"
        elif day["close"] < day["open"]:
            direction = "DOWN"
        else:
            direction = "FLAT"
        if gap_pts > 0:
            filled = day["low"] <= prev_close
        elif gap_pts < 0:
            filled = day["high"] >= prev_close
        else:
            filled = True  # no gap to fill
        records.append(GapRecord(
            date=day.get("date", ""), gap_pts=gap_pts, gap_pct=gap_pct,
            day_range_pts=day_range, day_direction=direction, gap_filled=filled,
        ))
    return records[-lookback:]


@dataclass(frozen=True)
class VolumeProfile:
    poc: float
    vah: float
    val: float
    total_volume: float
    value_area_volume_pct: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "poc": self.poc, "vah": self.vah, "val": self.val,
            "totalVolume": self.total_volume,
            "valueAreaVolumePct": self.value_area_volume_pct,
        }


def compute_volume_profile(
    intraday_candles: list[dict[str, Any]], price_step: float,
    value_area_pct: float = 0.70,
) -> VolumeProfile | None:
    """Point of Control + Value Area High/Low for one session's 3-min candles.
    Standard market-profile algorithm: bucket typical price by `price_step`,
    POC = highest-volume bucket, then expand outward toward whichever
    neighbor holds more volume until >= value_area_pct of total volume is
    included."""
    if not intraday_candles or price_step <= 0:
        return None

    buckets: dict[float, float] = {}
    for c in intraday_candles:
        typical = (c["high"] + c["low"] + c["close"]) / 3.0
        bucket = round(typical / price_step) * price_step
        buckets[bucket] = buckets.get(bucket, 0.0) + _candle_volume(c)

    total_volume = sum(buckets.values())
    if total_volume <= 0:
        return None

    sorted_prices = sorted(buckets.keys())
    poc = max(buckets, key=lambda p: buckets[p])
    poc_idx = sorted_prices.index(poc)

    lo_idx = hi_idx = poc_idx
    included_volume = buckets[poc]
    target = total_volume * value_area_pct
    while included_volume < target and (lo_idx > 0 or hi_idx < len(sorted_prices) - 1):
        next_lo_vol = buckets[sorted_prices[lo_idx - 1]] if lo_idx > 0 else -1.0
        next_hi_vol = buckets[sorted_prices[hi_idx + 1]] if hi_idx < len(sorted_prices) - 1 else -1.0
        if next_hi_vol >= next_lo_vol:
            hi_idx += 1
            included_volume += buckets[sorted_prices[hi_idx]]
        else:
            lo_idx -= 1
            included_volume += buckets[sorted_prices[lo_idx]]

    return VolumeProfile(
        poc=poc, vah=sorted_prices[hi_idx], val=sorted_prices[lo_idx],
        total_volume=total_volume,
        value_area_volume_pct=round(100 * included_volume / total_volume, 2),
    )


@dataclass(frozen=True)
class AtrContext:
    atr: float
    period: int

    def to_dict(self) -> dict[str, Any]:
        return {"atr": self.atr, "period": self.period}


def compute_atr_context(
    daily_ohlc: list[dict[str, Any]], period: int = 14,
) -> AtrContext | None:
    """Daily-timeframe Average True Range (Wilder RMA), trailing `period` days.
    Needs period+1 days (the extra day supplies the first bar's prior close).
    """
    if len(daily_ohlc) < period + 1:
        return None
    true_ranges: list[float] = []
    for i in range(1, len(daily_ohlc)):
        h, l = daily_ohlc[i]["high"], daily_ohlc[i]["low"]
        prev_close = daily_ohlc[i - 1]["close"]
        true_ranges.append(max(h - l, abs(h - prev_close), abs(l - prev_close)))

    atr = sum(true_ranges[:period]) / period
    for tr in true_ranges[period:]:
        atr = (atr * (period - 1) + tr) / period
    return AtrContext(atr=atr, period=period)


def gap_in_atr_multiples(gap_pts: float, atr: float | None) -> float | None:
    """Express a gap as a multiple of the daily ATR (design §4.2: 'gap
    computation ... expressed in points, %, and ATR multiples')."""
    if not atr or atr <= 0:
        return None
    return gap_pts / atr
