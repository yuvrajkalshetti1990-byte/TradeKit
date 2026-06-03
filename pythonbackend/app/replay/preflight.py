"""
Replay data-availability preflight scanner — Phase 5.4A.

Read-only diagnostic that probes FYERS REST historical-candle availability for a
range of candidate dates BEFORE running Phase 5.4 trade simulation, so we don't
waste runs on dates where the broker returns no candles.

Hard isolation (same as Phase 5.2/5.4):
  - No StrategyRunner, no live WS, no broker orders, no production DB write.
  - Uses FyersHistoricalDataAdapter.fetch_raw_candles (REST historical only).
  - assert_replay_safe() guards REPLAY_MODE / ALLOW_BROKER_ORDER / ALLOW_LIVE_WS.

Output: data/backtests/preflight_<INDEX>_<YYYYMMDD_HHMMSS>/preflight_report.json
"""

from __future__ import annotations

import json
import sys
from datetime import date as _date
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.replay import (
    ALLOW_BROKER_ORDER,
    ALLOW_LIVE_WS,
    ALLOW_PRODUCTION_DB_WRITE,
    REPLAY_MODE,
    assert_replay_safe,
)
from app.strategy.config import StrategyConfig
from app.strategy.constants import get_index_config
from app.strategy.data_engine import (
    _reject_off_grid,
    align_and_build_straddle,
    build_fyers_symbol,
)
from app.strategy.types import IndexType

_IST = ZoneInfo("Asia/Kolkata")
_BACKTESTS_DIR = Path(__file__).resolve().parents[2] / "data" / "backtests"
_SESSION_MINUTES = 375


def _date_of(candle: dict) -> str:
    return str(candle.get("date", ""))[:10]


def _walk_trading_days_back(target: _date, n: int) -> _date:
    """Walk back N NSE trading days from target (skip weekends/holidays)."""
    if n <= 0:
        return target
    from app.models.nse_holidays import is_nse_holiday
    d = target
    count = 0
    guard = 0
    while count < n and guard < 60:
        d = d - timedelta(days=1)
        guard += 1
        dt = datetime(d.year, d.month, d.day, tzinfo=_IST)
        if d.weekday() < 5 and not is_nse_holiday(dt):
            count += 1
    return d


def _classify_date(*, target_d: _date) -> tuple[bool, bool]:
    """Return (is_holiday, is_session_day)."""
    from app.models.nse_holidays import is_nse_holiday
    dt = datetime(target_d.year, target_d.month, target_d.day, tzinfo=_IST)
    is_holiday = bool(is_nse_holiday(dt))
    is_weekend = target_d.weekday() >= 5
    is_session_day = not (is_holiday or is_weekend)
    return is_holiday, is_session_day


def _date_range(start: _date, end: _date) -> list[_date]:
    if end < start:
        return []
    days: list[_date] = []
    d = start
    while d <= end:
        days.append(d)
        d = d + timedelta(days=1)
    return days


async def _probe_one_date(
    *,
    target_d: _date,
    warmup_days: int,
    cfg: StrategyConfig,
    tf: int,
    expected_bars: int,
    adapter,
) -> dict[str, Any]:
    """Probe historical availability for one date. Returns the per-date JSON record."""
    date_str = target_d.strftime("%Y-%m-%d")
    is_holiday, is_session_day = _classify_date(target_d=target_d)

    record: dict[str, Any] = {
        "date": date_str,
        "is_holiday": is_holiday,
        "is_session_day": is_session_day,
        "status": "FAIL",
        "expected_symbols_count": 0,
        "strikes_expected": [],
        "strikes_loaded": 0,
        "missing_strikes": [],
        "bars_by_strike": {},
        "first_bar_by_strike": {},
        "last_bar_by_strike": {},
        "has_0915_bar_by_strike": {},
        "warmup_status": "NOT_REQUESTED" if warmup_days <= 0 else "FAIL",
        "warmup_bars_by_strike": {},
        "warmup_first_bar_by_strike": {},
        "errors": [],
        "recommended_for_replay": False,
        "reason": "",
    }

    if not is_session_day:
        record["reason"] = "HOLIDAY" if is_holiday else "WEEKEND"
        return record

    # Strikes expected from config
    enabled_strikes = [sc for sc in cfg.strikes if sc.enabled and sc.price > 0]
    record["strikes_expected"] = [
        {"label": sc.label, "price": float(sc.price)} for sc in enabled_strikes
    ]
    record["expected_symbols_count"] = 2 * len(enabled_strikes)
    if not enabled_strikes:
        record["reason"] = "NO_ENABLED_STRIKES_IN_CONFIG"
        return record

    warmup_start_d = _walk_trading_days_back(target_d, warmup_days) if warmup_days > 0 else target_d
    fetch_from = warmup_start_d.strftime("%Y-%m-%d")
    fetch_to = date_str

    loaded_count = 0
    missing: list[str] = []
    for sc in enabled_strikes:
        label, price = sc.label, float(sc.price)
        ce_sym = build_fyers_symbol(cfg.index.value, price, "CE",
                                    cfg.expiry_yy, cfg.expiry_mm, cfg.expiry_dd)
        pe_sym = build_fyers_symbol(cfg.index.value, price, "PE",
                                    cfg.expiry_yy, cfg.expiry_mm, cfg.expiry_dd)

        ce_raw = pe_raw = []
        leg_error: str | None = None
        try:
            ce_raw = await adapter.fetch_raw_candles(ce_sym, str(tf), fetch_from, fetch_to)
            pe_raw = await adapter.fetch_raw_candles(pe_sym, str(tf), fetch_from, fetch_to)
        except Exception as e:  # noqa: BLE001
            leg_error = f"FETCH_ERROR {label}: {type(e).__name__}: {e}"

        ce_f = _reject_off_grid(ce_raw, ce_sym, tf) if ce_raw else []
        pe_f = _reject_off_grid(pe_raw, pe_sym, tf) if pe_raw else []
        if ce_f and pe_f:
            full_straddle, _failed = align_and_build_straddle(ce_f, pe_f, label=label)
        else:
            full_straddle = []
            if leg_error is None and not (ce_f or pe_f):
                leg_error = f"NO_CANDLES_RETURNED {label}"

        target_straddle = [c for c in full_straddle if _date_of(c) == date_str]
        warmup_straddle = [c for c in full_straddle if _date_of(c) < date_str]

        bars = len(target_straddle)
        record["bars_by_strike"][label] = bars
        record["first_bar_by_strike"][label] = target_straddle[0]["date"] if target_straddle else None
        record["last_bar_by_strike"][label] = target_straddle[-1]["date"] if target_straddle else None
        record["has_0915_bar_by_strike"][label] = any(
            "09:15:00" in str(c.get("date", "")) for c in target_straddle
        )
        record["warmup_bars_by_strike"][label] = len(warmup_straddle)
        record["warmup_first_bar_by_strike"][label] = (
            warmup_straddle[0]["date"] if warmup_straddle else None
        )

        if bars > 0:
            loaded_count += 1
        else:
            missing.append(label)

        if leg_error:
            record["errors"].append(leg_error)

    record["strikes_loaded"] = loaded_count
    record["missing_strikes"] = missing

    # Per-strike status + overall status
    expected = len(enabled_strikes)
    if loaded_count == 0:
        record["status"] = "FAIL"
        record["reason"] = "NO_USABLE_STRIKE_DATA"
        return record

    min_bars_required = max(1, int(expected_bars * 0.8))  # ≥ 80% of session
    all_full = all(
        record["bars_by_strike"].get(sc.label, 0) >= min_bars_required for sc in enabled_strikes
    )
    all_0915 = all(record["has_0915_bar_by_strike"].get(sc.label, False) for sc in enabled_strikes)

    # Warmup gauge: require at least 1 warmup bar per strike when warmup was requested
    if warmup_days > 0:
        any_warmup = all(
            record["warmup_bars_by_strike"].get(sc.label, 0) > 0 for sc in enabled_strikes
        )
        record["warmup_status"] = "OK" if any_warmup else "FAIL"

    partial = loaded_count < expected or not all_full or not all_0915
    if loaded_count == expected and all_full and all_0915 and (
        warmup_days <= 0 or record["warmup_status"] == "OK"
    ):
        record["status"] = "OK"
        record["recommended_for_replay"] = True
        record["reason"] = "ALL_STRIKES_LOADED_WITH_0915_AND_WARMUP"
    elif partial:
        record["status"] = "PARTIAL"
        record["recommended_for_replay"] = False
        sub: list[str] = []
        if loaded_count < expected:
            sub.append(f"missing_strikes={missing}")
        if not all_0915:
            sub.append("missing_0915_bar")
        if not all_full:
            sub.append(f"bars_below_{min_bars_required}")
        if warmup_days > 0 and record["warmup_status"] != "OK":
            sub.append("warmup_insufficient")
        record["reason"] = "PARTIAL_DATA: " + ", ".join(sub) if sub else "PARTIAL_DATA"
    else:
        record["status"] = "OK"
        record["recommended_for_replay"] = True
        record["reason"] = "ALL_STRIKES_LOADED"
    return record


async def run_preflight(
    *,
    index: str,
    start_date: str,
    end_date: str,
    warmup_days: int = 0,
    out_root: str | None = None,
) -> dict[str, Any]:
    """Probe a date range and return the summary dict (also written to disk)."""
    assert_replay_safe()
    if not start_date or not end_date:
        raise ValueError("start_date and end_date required (YYYY-MM-DD)")

    # Load Fyers token best-effort (read-only)
    try:
        from app.models import fyers_model
        fyers_model.load_token()
    except Exception:
        pass

    idx = IndexType(index)
    cfg = StrategyConfig.load_from_disk(idx)
    idx_cfg = get_index_config(idx)
    tf = cfg.timeframe_minutes or idx_cfg.timeframe_minutes
    expected_bars = _SESSION_MINUTES // tf

    start_d = datetime.strptime(start_date, "%Y-%m-%d").date()
    end_d = datetime.strptime(end_date, "%Y-%m-%d").date()
    dates = _date_range(start_d, end_d)

    now = datetime.now(_IST)
    run_id = f"preflight_{idx.value}_{now.strftime('%Y%m%d_%H%M%S')}"
    out_dir = (Path(out_root) if out_root else _BACKTESTS_DIR) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)

    from app.adapters.fyers_adapter import FyersHistoricalDataAdapter
    adapter = FyersHistoricalDataAdapter()

    candidates: list[dict[str, Any]] = []
    for target_d in dates:
        rec = await _probe_one_date(
            target_d=target_d, warmup_days=warmup_days, cfg=cfg,
            tf=tf, expected_bars=expected_bars, adapter=adapter,
        )
        candidates.append(rec)

    recommended = [c["date"] for c in candidates if c["recommended_for_replay"]]
    warnings: list[str] = []
    if not recommended:
        warnings.append("NO_RECOMMENDED_DATES_IN_RANGE")
    if any(c["status"] == "FAIL" and c["is_session_day"] for c in candidates):
        warnings.append("ONE_OR_MORE_SESSION_DAYS_HAVE_NO_DATA")

    report = {
        "index": idx.value,
        "date_range": {"start": start_date, "end": end_date},
        "warmup_days": warmup_days,
        "generated_at": now.isoformat(),
        "run_id": run_id,
        "expected_bars_per_strike": expected_bars,
        "timeframe_minutes": tf,
        "safety": {
            "REPLAY_MODE": REPLAY_MODE,
            "ALLOW_PRODUCTION_DB_WRITE": ALLOW_PRODUCTION_DB_WRITE,
            "ALLOW_BROKER_ORDER": ALLOW_BROKER_ORDER,
            "ALLOW_LIVE_WS": ALLOW_LIVE_WS,
        },
        "candidate_dates": candidates,
        "selected_recommended_dates": recommended,
        "warnings": warnings,
        "limitations": [
            "Probes REST historical-candle availability only. Does NOT guarantee replay "
            "P&L correctness (see Phase 5.4 TradingView cross-validation pending).",
            "Holiday detection uses local nse_holidays calendar — out-of-date calendar may "
            "miss-classify rare holidays.",
            "0.8×expected_bars threshold is heuristic; partial-data dates are flagged but "
            "may still be runnable manually.",
            "Warmup gauge requires >=1 warmup bar per strike across requested warmup_days; "
            "deeper warmup quality is not graded here.",
        ],
        "files_generated": ["preflight_report.json"],
        "note": (
            "Phase 5.4A diagnostic. Read-only probe of FYERS REST historical candles. "
            "No StrategyRunner, no live WS, no broker orders, no production DB writes."
        ),
    }

    out_path = out_dir / "preflight_report.json"
    with open(out_path, "w") as f:
        json.dump(report, f, indent=2, default=str)

    return {
        "run_id": run_id,
        "run_dir": str(out_dir),
        "candidates": candidates,
        "recommended": recommended,
        "warnings": warnings,
        "files": [str(out_path)],
        "versions": {"python": sys.version.split()[0], "phase": "5.4A"},
    }
