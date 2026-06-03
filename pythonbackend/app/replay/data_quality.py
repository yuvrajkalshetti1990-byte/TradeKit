"""
Replay data-quality builder — Phase 5.1.

Pure: consumes already-loaded candle lists and produces a ReplayDataQuality.
Does not fetch, does not write. Off-grid detection reuses data_engine._is_on_grid
so the replay grid rule matches the live engine exactly.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo

from app.replay.models import ReplayDataQuality, StrikeDataQuality
from app.strategy.data_engine import _is_on_grid

_IST = ZoneInfo("Asia/Kolkata")


def _is_0915(ts_str: str) -> bool:
    try:
        dt = datetime.fromisoformat(ts_str)
        ist = dt.astimezone(_IST) if dt.tzinfo else dt
        return ist.hour == 9 and ist.minute == 15
    except Exception:
        return False


def build_strike_quality(
    *,
    label: str,
    strike_price: float,
    ce_symbol: str,
    pe_symbol: str,
    ce_candles: list[dict],      # TARGET-day CE candles
    pe_candles: list[dict],      # TARGET-day PE candles
    straddle_candles: list[dict],  # TARGET-day straddle candles
    alignment_failures: list[str],
    timeframe_minutes: int,
    expected_bars: int,
    warmup_straddle_count: int = 0,
    skip_reason: str | None = None,
) -> StrikeDataQuality:
    """Build per-strike data quality from TARGET-day loaded candles."""
    q = StrikeDataQuality(
        label=label,
        strike_price=strike_price,
        ce_symbol=ce_symbol,
        pe_symbol=pe_symbol,
        ce_candles_loaded=len(ce_candles),
        pe_candles_loaded=len(pe_candles),
        straddle_candles=len(straddle_candles),
        warmup_straddle_candles=warmup_straddle_count,
        alignment_failures=list(alignment_failures),
        skip_reason=skip_reason,
    )

    if skip_reason:
        q.status = "FAIL"
        q.warnings.append(skip_reason)
        return q

    timestamps = [str(c.get("date", "")) for c in straddle_candles]

    # Duplicates
    counts = Counter(timestamps)
    q.duplicate_timestamps = sorted([ts for ts, n in counts.items() if n > 1])

    # Off-grid
    q.offgrid_timestamps = [ts for ts in timestamps if ts and not _is_on_grid(ts, timeframe_minutes)]

    # 09:15 presence
    q.has_0915_candle = any(_is_0915(ts) for ts in timestamps)

    if timestamps:
        q.first_timestamp = timestamps[0]
        q.last_timestamp = timestamps[-1]

    # Status determination
    if q.straddle_candles == 0:
        q.status = "FAIL"
        q.warnings.append("NO_STRADDLE_CANDLES")
        return q

    degraded = False
    if q.straddle_candles < expected_bars:
        degraded = True
        q.warnings.append(f"INCOMPLETE_SESSION ({q.straddle_candles}/{expected_bars} bars)")
    if not q.has_0915_candle:
        degraded = True
        q.warnings.append("MISSING_0915_CANDLE")
    if q.duplicate_timestamps:
        degraded = True
        q.warnings.append(f"DUPLICATE_TIMESTAMPS ({len(q.duplicate_timestamps)})")
    if q.offgrid_timestamps:
        degraded = True
        q.warnings.append(f"OFFGRID_TIMESTAMPS ({len(q.offgrid_timestamps)})")
    if q.alignment_failures:
        degraded = True
        q.warnings.append(f"CE_PE_ALIGNMENT_FAILURES ({len(q.alignment_failures)})")

    q.status = "DEGRADED" if degraded else "OK"
    return q


def aggregate_data_quality(
    *,
    index: str,
    date: str,
    timeframe_minutes: int,
    expected_bars: int,
    symbols_requested: list[str],
    strike_qualities: list[StrikeDataQuality],
    warmup_days: int = 0,
    warmup_start: str | None = None,
    warmup_trading_days: list[str] | None = None,
) -> ReplayDataQuality:
    """Roll per-strike quality into the run-level report (TARGET-day status)."""
    dq = ReplayDataQuality(
        index=index,
        date=date,
        timeframe_minutes=timeframe_minutes,
        expected_bars=expected_bars,
        warmup_days=warmup_days,
        warmup_start=warmup_start,
        warmup_trading_days=list(warmup_trading_days or []),
        symbols_requested=list(symbols_requested),
        strikes=strike_qualities,
    )

    statuses = [s.status for s in strike_qualities]
    if not statuses or all(s == "FAIL" for s in statuses):
        dq.status = "FAIL"
        dq.warnings.append("NO_USABLE_STRIKE_DATA")
    elif any(s in ("FAIL", "DEGRADED") for s in statuses):
        dq.status = "DEGRADED"
    else:
        dq.status = "OK"

    # Warmup status: did each usable strike receive any warmup bars?
    if warmup_days <= 0:
        dq.warmup_status = "NOT_REQUESTED"
    else:
        usable = [s for s in strike_qualities if not s.skip_reason]
        if not usable:
            dq.warmup_status = "FAIL"
        elif all(s.warmup_straddle_candles > 0 for s in usable):
            dq.warmup_status = "OK"
        elif any(s.warmup_straddle_candles > 0 for s in usable):
            dq.warmup_status = "DEGRADED"
        else:
            dq.warmup_status = "FAIL"
            dq.warnings.append("NO_WARMUP_DATA_FETCHED")

    return dq
