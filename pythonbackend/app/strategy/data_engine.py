"""
Data Engine — per-strike CE+PE option candle fetching and synthetic straddle construction.

Replicates Pine Script's data pipeline exactly.
"""

from __future__ import annotations

import asyncio
import calendar
import logging
import random
import time
from dataclasses import dataclass, field
from datetime import date as _date
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.strategy.config import StrategyConfig
from app.strategy.constants import get_index_config, MARKET_OPEN_HOUR, MARKET_OPEN_MINUTE
from app.strategy.types import IndexType, StrikeLabel

logger = logging.getLogger(__name__)

_MARKET_TZ = ZoneInfo("Asia/Kolkata")


def _is_on_grid(ts_str: str, timeframe_minutes: int) -> bool:
    """Return True if this timestamp falls on the configured timeframe grid anchored at 09:15 IST."""
    try:
        dt = datetime.fromisoformat(ts_str)
        ist = dt.astimezone(_MARKET_TZ) if dt.tzinfo else dt
        minutes_since_open = (ist.hour * 60 + ist.minute) - (MARKET_OPEN_HOUR * 60 + MARKET_OPEN_MINUTE)
        MARKET_CLOSE_MINUTES = 375  # 15:30 - 09:15 IST
        return (
            0 <= ist.weekday() <= 4
            and 0 <= minutes_since_open <= MARKET_CLOSE_MINUTES
            and minutes_since_open % timeframe_minutes == 0
        )
    except Exception:
        return True  # never drop on parse error


def _reject_off_grid(candles: list[dict], sym: str, tf: int) -> list[dict]:
    """Filter off-grid candles, logging each rejection."""
    kept = []
    for i, c in enumerate(candles):
        if _is_on_grid(c["date"], tf):
            kept.append(c)
        else:
            prev_ts = candles[i - 1]["date"] if i > 0 else None
            actual_s: int | None = None
            if prev_ts:
                try:
                    actual_s = int(
                        (datetime.fromisoformat(c["date"]) - datetime.fromisoformat(prev_ts)).total_seconds()
                    )
                except Exception:
                    pass
            logger.warning(
                f"OFFGRID_CANDLE_REJECTED symbol={sym} timestamp={c['date']} "
                f"previous_timestamp={prev_ts} "
                f"expected_interval={tf * 60}s actual_interval={actual_s}s"
            )
    return kept


@dataclass
class StrikeCandleSet:
    """Aligned CE + PE + synthetic straddle candles for one strike."""
    label: StrikeLabel
    strike_price: float
    ce_candles: list[dict[str, Any]]
    pe_candles: list[dict[str, Any]]
    straddle_candles: list[dict[str, Any]]
    alignment_failures: list[str] = field(default_factory=list)

    # Day open values — None until explicitly set from a validated session-open candle.
    ce_day_open: float | None = None
    pe_day_open: float | None = None
    str_day_open: float | None = None


def _is_monthly_expiry(year: int, month: int, day: int) -> bool:
    """Return True if `day` is the last occurrence of its weekday in `month/year`.

    Fyers uses the month-name format (e.g. NSE:NIFTY26MAY23450CE) for the monthly
    contract (last expiry of that weekday in the month) and the compact numeric format
    (e.g. NSE:NIFTY2660923450CE) for all earlier weekly expiries.
    """
    weekday = _date(year, month, day).weekday()
    last_day = calendar.monthrange(year, month)[1]
    for d in range(day + 1, last_day + 1):
        if _date(year, month, d).weekday() == weekday:
            return False
    return True


_MONTH_COMPACT = {
    1: "1", 2: "2", 3: "3", 4: "4", 5: "5", 6: "6",
    7: "7", 8: "8", 9: "9", 10: "O", 11: "N", 12: "D",
}
_MONTH_NAME = {
    1: "JAN", 2: "FEB", 3: "MAR", 4: "APR", 5: "MAY", 6: "JUN",
    7: "JUL", 8: "AUG", 9: "SEP", 10: "OCT", 11: "NOV", 12: "DEC",
}


def build_fyers_symbol(
    index_name: str,
    strike_price: float,
    opt_type: str,  # "CE" or "PE"
    expiry_yy: int,
    expiry_mm: int,
    expiry_dd: int,
) -> str:
    """Build Fyers option symbol for monthly and weekly expiries.

    Monthly expiry (last occurrence of that weekday in the month):
        NSE:NIFTY26MAY23450CE  / NSE:BANKNIFTY26MAY50000CE / BSE:SENSEX26MAY65000CE

    Weekly expiry (any earlier occurrence of that weekday):
        NSE:NIFTY2660923450CE  / BSE:SENSEX2652175500CE
    """
    if index_name == "SENSEX":
        prefix = "BSE"
        sym_root = "SENSEX"
    elif index_name == "BANKNIFTY":
        prefix = "NSE"
        sym_root = "BANKNIFTY"
    else:
        prefix = "NSE"
        sym_root = "NIFTY"

    yy = str(expiry_yy).zfill(2)[-2:]
    strike_int = int(strike_price)
    full_year = expiry_yy if expiry_yy >= 2000 else 2000 + expiry_yy

    if _is_monthly_expiry(full_year, expiry_mm, expiry_dd):
        return f"{prefix}:{sym_root}{yy}{_MONTH_NAME[expiry_mm]}{strike_int}{opt_type}"

    m = _MONTH_COMPACT.get(expiry_mm, str(expiry_mm))
    dd = str(expiry_dd).zfill(2)
    return f"{prefix}:{sym_root}{yy}{m}{dd}{strike_int}{opt_type}"


async def fetch_strike_candles(
    config: StrategyConfig,
    strike_price: float,
    label: StrikeLabel,
    from_dt: datetime,
    to_dt: datetime,
    use_snapshots: bool = False,
) -> StrikeCandleSet | None:
    """Fetch and align CE+PE candles."""
    from app.adapters.fyers_adapter import FyersHistoricalDataAdapter as _HistAdapter
    from db.models import save_candle_snapshot, log_data_quality_event, detect_candle_revision

    index_config = get_index_config(config.index)
    resolution = str(index_config.timeframe_minutes)

    ce_sym = build_fyers_symbol(config.index.value, strike_price, "CE", config.expiry_yy, config.expiry_mm, config.expiry_dd)
    pe_sym = build_fyers_symbol(config.index.value, strike_price, "PE", config.expiry_yy, config.expiry_mm, config.expiry_dd)

    from_str = from_dt.strftime("%Y-%m-%d")
    to_str = to_dt.strftime("%Y-%m-%d")

    if use_snapshots:
        from db.models import get_db_connection
        async with get_db_connection() as db:
            ce_candles = [dict(row) for row in await (await db.execute("SELECT * FROM candles WHERE symbol = ? AND timestamp BETWEEN ? AND ? ORDER BY timestamp ASC", (ce_sym, from_dt.isoformat(), to_dt.isoformat()))).fetchall()]
            pe_candles = [dict(row) for row in await (await db.execute("SELECT * FROM candles WHERE symbol = ? AND timestamp BETWEEN ? AND ? ORDER BY timestamp ASC", (pe_sym, from_dt.isoformat(), to_dt.isoformat()))).fetchall()]
    else:
        _hist_adapter = _HistAdapter()
        ce_candles, pe_candles = await asyncio.gather(
            _hist_adapter.fetch_raw_candles(ce_sym, resolution, from_str, to_str),
            _hist_adapter.fetch_raw_candles(pe_sym, resolution, from_str, to_str)
        )

    if not ce_candles or not pe_candles:
        return None

    # Fix A: reject off-grid candles before DB persistence and straddle join
    if not use_snapshots:
        tf = index_config.timeframe_minutes
        ce_candles = _reject_off_grid(ce_candles, ce_sym, tf)
        pe_candles = _reject_off_grid(pe_candles, pe_sym, tf)
        if not ce_candles or not pe_candles:
            logger.warning(
                f"OFFGRID_FILTER_EMPTY strike={label.value} ce_kept={len(ce_candles)} pe_kept={len(pe_candles)}"
            )
            return None

    if not use_snapshots:
        for c in ce_candles:
            if await detect_candle_revision(ce_sym, c['date'], c):
                await log_data_quality_event("CANDLE_REVISION", ce_sym, f"Revision @ {c['date']}", details=c)
            await save_candle_snapshot(ce_sym, c['date'], c)
        for p in pe_candles:
            if await detect_candle_revision(pe_sym, p['date'], p):
                await log_data_quality_event("CANDLE_REVISION", pe_sym, f"Revision @ {p['date']}", details=p)
            await save_candle_snapshot(pe_sym, p['date'], p)

    straddle, failed_ts = align_and_build_straddle(ce_candles, pe_candles, label=label.value)

    if not use_snapshots and straddle:
        straddle_sym = f"STRADDLE:{config.index.value}:{int(strike_price)}"
        for s in straddle:
            await save_candle_snapshot(straddle_sym, s["date"], s, is_straddle=True)

    if not straddle and not failed_ts:
        return None

    result = StrikeCandleSet(
        label=label,
        strike_price=strike_price,
        ce_candles=ce_candles,
        pe_candles=pe_candles,
        straddle_candles=straddle,
        alignment_failures=failed_ts
    )

    if straddle:
        result.str_day_open = straddle[0]["open"]
    if ce_candles:
        result.ce_day_open = ce_candles[0]["open"]
    if pe_candles:
        result.pe_day_open = pe_candles[0]["open"]

    return result


def align_and_build_straddle(
    ce_candles: list[dict[str, Any]],
    pe_candles: list[dict[str, Any]],
    label: str = "UNKNOWN"
) -> tuple[list[dict[str, Any]], list[str]]:
    """
    STRICT SYNTHETIC CANDLE AUTHORITY LAYER.
    """
    pe_by_date = {p["date"]: p for p in pe_candles}
    ce_by_date = {c["date"]: c for c in ce_candles}
    all_timestamps = sorted(list(set(ce_by_date.keys()) | set(pe_by_date.keys())))
    
    straddle = []
    failed_ts = []

    for ts in all_timestamps:
        ce = ce_by_date.get(ts)
        pe = pe_by_date.get(ts)
        
        if ce is None or pe is None:
            failed_ts.append(ts)
            logger.error(f"CRITICAL_ALIGNMENT_FAILURE [{label}] @ {ts}: Missing {'CE' if ce is None else 'PE'} leg.")
            continue

        str_open = ce["open"] + pe["open"]
        str_close = ce["close"] + pe["close"]
        # Pine-equivalent synthetic OHLC: opposite-leg extremes capture intra-bar
        # straddle range. When underlying moves up, CE hits high while PE hits low,
        # and vice versa — both combinations are straddle-high candidates.
        high_at_underlying_high = ce["high"] + pe["low"]
        high_at_underlying_low  = ce["low"] + pe["high"]
        str_high = max(str_open, str_close, high_at_underlying_high, high_at_underlying_low)
        str_low  = min(str_open, str_close, high_at_underlying_high, high_at_underlying_low)
        str_vol = ce.get("volume", 0) + pe.get("volume", 0)

        straddle.append({
            "date": ts,
            "open": str_open,
            "high": str_high,
            "low": str_low,
            "close": str_close,
            "volume": str_vol,
            "ce_open": ce["open"],
            "ce_close": ce["close"],
            "pe_open": pe["open"],
            "pe_close": pe["close"],
            # Fix B — per-leg bar extremes for single-leg (CE_ONLY/PE_ONLY) risk
            # controls. PURELY ADDITIVE: the synthetic OHLC above is unchanged, and
            # nothing hashes or persists these — calculate_candle_signature() and
            # save_candle_snapshot() (db/models.py) read explicit OHLCV keys, and
            # CANDLE_CLOSE_CHECKSUM picks an explicit key set. Indicators read only
            # open/high/low/close/volume. No schema change, no migration.
            "ce_high": ce["high"],
            "ce_low": ce["low"],
            "pe_high": pe["high"],
            "pe_low": pe["low"],
            "is_synthetic": True
        })

    return straddle, failed_ts


async def fetch_all_strikes(
    config: StrategyConfig,
    from_dt: datetime,
    to_dt: datetime,
    use_snapshots: bool = False,
) -> dict[StrikeLabel, StrikeCandleSet]:
    """Fetch all strikes."""
    results = {}
    label_map = {"S1": StrikeLabel.S1, "S2": StrikeLabel.S2, "S3": StrikeLabel.S3, "S4": StrikeLabel.S4, "S5": StrikeLabel.S5}
    
    tasks = []
    labels = []

    spot_price = None
    for sc in config.strikes:
        if sc.enabled and sc.price <= 0:
            from app.models.fyers_model import fetch_nifty_price
            n_data = fetch_nifty_price()
            if n_data: spot_price = n_data["price"]
            break

    for sc in config.strikes:
        if not sc.enabled: continue
        price = sc.price
        if price <= 0 and spot_price:
            step = 100 if config.index == IndexType.BANKNIFTY else 50
            price = round(spot_price / step) * step
        
        label = label_map.get(sc.label)
        if label:
            labels.append(label)
            tasks.append(fetch_strike_candles(config, price, label, from_dt, to_dt, use_snapshots))

    if not tasks: return results

    sem = asyncio.Semaphore(3)
    t0 = time.monotonic()
    success_count = 0
    failure_count = 0

    async def _throttled(lbl, coro):
        async with sem:
            res = await coro
            await asyncio.sleep(random.uniform(0.2, 0.3))
        return lbl, res

    outcomes = await asyncio.gather(
        *[_throttled(lbl, t) for lbl, t in zip(labels, tasks)],
        return_exceptions=True,
    )

    for outcome in outcomes:
        if isinstance(outcome, Exception):
            failure_count += 1
            logger.error(f"STRIKE_DROPPED strike=UNKNOWN reason=exception error={outcome}")
            continue
        _lbl, res = outcome
        if res:
            results[_lbl] = res
            success_count += 1
        else:
            failure_count += 1
            logger.warning(f"STRIKE_DROPPED strike={_lbl.value} reason=fetch_returned_none")

    duration = time.monotonic() - t0
    logger.info(
        f"HISTORY_FETCH_METRICS "
        f"request_count={len(labels) * 2} "
        f"duration={duration:.2f}s "
        f"success_count={success_count} "
        f"failure_count={failure_count}"
    )

    return results
