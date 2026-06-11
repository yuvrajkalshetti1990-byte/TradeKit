"""
Replay-2 core — one-week diagnostic replay batch (replay lab only, read-only).

This module holds the callable batch logic so it can be invoked from BOTH:
  - the CLI wrapper  scripts/run_weekly_diagnostic_replay.py
  - the Backtest Lab route  POST /api/v1/backtest/weekly-replay  (Replay-3)

For each trading date in [start_date, end_date] it:
  1. Classifies the date (WEEKEND / HOLIDAY / TRADING_DAY) via the NSE calendar.
  2. Resolves THAT DATE's own moneyness ladder (ATM + S1-S5) and expiry via
     daily_moneyness_resolver — never reuses another day's strikes.
  3. Validates the CE/PE symbols against the Fyers symbol master.
  4. Runs the existing isolated one-day replay (run_replay) with the resolved
     daily strikes + expiry injected as overrides.
  5. Records a per-day summary into a weekly diagnostic report.

Safety: read-only. NIFTY only. trade_simulation_trusted=false, headline_pnl=null.
SENSEX/BSE holiday logic is deliberately NOT implemented in this phase.

DOES NOT: start the live engine, open a websocket, place broker orders, mutate
StrategyRunner/config, or write to production DB tables.
"""

from __future__ import annotations

import json
from datetime import date as _date
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.replay import assert_replay_safe
from app.replay.daily_moneyness_resolver import resolve_daily_moneyness
from app.replay.replay_runner import run_replay

_IST = ZoneInfo("Asia/Kolkata")
_BACKTESTS_DIR = Path(__file__).resolve().parents[2] / "data" / "backtests"
_SUPPORTED_INDICES = frozenset({"NIFTY"})
_EXPIRY_SOURCE = "FYERS_SYMBOL_MASTER"
_EXPIRY_ANCHORED_ON = "trade_date"


def _classify_session(d: _date) -> tuple[str, str | None]:
    """Return (sessionStatus, reason). WEEKEND / HOLIDAY / TRADING_DAY."""
    if d.weekday() >= 5:
        return "WEEKEND", "WEEKEND"
    from app.models.nse_holidays import is_nse_holiday
    if is_nse_holiday(datetime(d.year, d.month, d.day, tzinfo=_IST)):
        return "HOLIDAY", "NSE_HOLIDAY"
    return "TRADING_DAY", None


def _daterange(start: _date, end: _date):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def _write_json(path: Path, obj) -> None:
    with open(path, "w") as f:
        json.dump(obj, f, indent=2, default=str)


async def run_weekly_diagnostic_replay(
    index: str,
    start_date: str,
    end_date: str,
    expiry_mode: str = "CURRENT_WEEKLY",
    reference_source: str = "REST_INDEX_QUOTE_HISTORY",
    allow_degraded: bool = False,
    warmup_days: int = 0,
    out_root: str | None = None,
) -> dict:
    """Run the one-week diagnostic replay batch and write weekly_report.json.

    Returns the weekly report dict (also persisted to disk). NIFTY only;
    non-NIFTY short-circuits with errorCode=REPLAY_INDEX_NOT_SUPPORTED_IN_PHASE.
    trade_simulation_trusted is always false and headlinePnl always null.
    """
    assert_replay_safe()

    idx = (index or "").strip().upper()
    now = datetime.now(_IST)
    run_id = f"weekly_{idx}_{start_date}_{end_date}_{now.strftime('%Y%m%d_%H%M%S')}"
    out_dir = (Path(out_root) if out_root else _BACKTESTS_DIR) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)

    base = {
        "runId": run_id,
        "index": idx,
        "startDate": start_date,
        "endDate": end_date,
        "mode": "DIAGNOSTIC_WEEKLY",
        "expiryMode": expiry_mode,
        "referenceSource": reference_source,
        "allowDegraded": allow_degraded,
        "warmupDays": warmup_days,
        "tradeSimulationTrusted": False,   # diagnostic only — never trusted
        "headlinePnl": None,               # never a trusted headline
        "createdAt": now.isoformat(),
        "runDir": str(out_dir),
    }

    # ── REPLAY-2A: NIFTY/NSE only ───────────────────────────────────────────
    if idx not in _SUPPORTED_INDICES:
        report = {
            **base,
            "errorCode": "REPLAY_INDEX_NOT_SUPPORTED_IN_PHASE",
            "errorMessage": f"{idx} is out of scope (NIFTY/NSE only in this phase).",
            "days": [],
            "summary": {},
        }
        _write_json(out_dir / "weekly_report.json", report)
        return report

    start_d = datetime.strptime(start_date, "%Y-%m-%d").date()
    end_d = datetime.strptime(end_date, "%Y-%m-%d").date()

    days: list[dict] = []
    trading_days = passed = failed = skipped = total_trades = 0
    diagnostic_pnl_total = 0.0
    blocking: list[str] = []

    for d in _daterange(start_d, end_d):
        iso = d.isoformat()
        session_status, session_reason = _classify_session(d)

        if session_status != "TRADING_DAY":
            days.append({
                "date": iso, "sessionStatus": session_status,
                "moneynessStatus": "SKIPPED", "dataQualityStatus": "NOT_RUN",
                "replayStatus": "SKIPPED", "skipReason": session_reason,
                "atm": None, "expiry": None, "resolvedExpiry": None,
                "expiryMode": expiry_mode, "expirySource": _EXPIRY_SOURCE,
                "expiryAnchoredOn": _EXPIRY_ANCHORED_ON,
                "availableExpiriesConsidered": [],
                "strikes": {}, "symbols": {},
                "tradesCount": 0, "diagnosticPnl": None, "warnings": [], "errors": [],
            })
            skipped += 1
            continue

        trading_days += 1

        # ── Resolve THIS date's own moneyness ──────────────────────────────
        resolution = await resolve_daily_moneyness(
            index=idx, trade_date=d, expiry_mode=expiry_mode,
            reference_source=reference_source, allow_degraded=allow_degraded,
        )
        money_status = "PASS" if resolution.ok else "FAIL"

        day_row = {
            "date": iso,
            "sessionStatus": "TRADING_DAY",
            "moneynessStatus": money_status,
            "referencePrice": resolution.reference_price,
            "referenceSource": resolution.reference_source,
            "atm": resolution.atm,
            "expiry": resolution.expiry,
            "resolvedExpiry": resolution.expiry,
            "expiryMode": resolution.expiry_mode,
            "expirySource": resolution.expiry_source,
            "expiryAnchoredOn": resolution.expiry_anchored_on,
            "availableExpiriesConsidered": resolution.available_expiries_considered,
            "strikes": {s.label: s.strike for s in resolution.ladder},
            "symbols": {
                s.label: {"CE": s.ce_symbol, "PE": s.pe_symbol,
                          "ceFound": s.ce_found, "peFound": s.pe_found}
                for s in resolution.ladder
            },
            "validationStatus": resolution.validation_status,
            "missingSymbols": resolution.missing_symbols,
            "warnings": list(resolution.warnings),
            "errors": [],
        }

        if not resolution.ok:
            code = resolution.error_code or "MONEYNESS_VALIDATION_FAILED"
            day_row.update({
                "dataQualityStatus": "NOT_RUN", "replayStatus": "SKIPPED",
                "skipReason": code, "errorMessage": resolution.error_message,
                "errors": [code] + ([resolution.error_message] if resolution.error_message else []),
                "tradesCount": 0, "diagnosticPnl": None,
            })
            days.append(day_row)
            skipped += 1
            if code in ("SYMBOL_MASTER_MISSING",):
                blocking.append(f"{iso}: {code}")
            continue

        # ── Run the one-day isolated replay with THIS date's strikes/expiry ─
        try:
            summary = await run_replay(
                index=idx, date=iso, warmup_days=warmup_days,
                out_root=str(out_dir), simulate_trades=True, fill_model="SIGNAL_CLOSE",
                strikes_override=resolution.strikes_override(),
                expiry_override=resolution.expiry_override(),
                cli_args={
                    "weekly_run_id": run_id, "index": idx, "date": iso,
                    "expiry": resolution.expiry, "atm": resolution.atm,
                    "strikes": {s.label: s.strike for s in resolution.ladder},
                    "reference_price": resolution.reference_price,
                    "reference_source": resolution.reference_source,
                },
            )
        except Exception as exc:  # noqa: BLE001 — one bad day must not kill the batch
            day_row.update({
                "dataQualityStatus": "FAIL", "replayStatus": "FAIL",
                "errorMessage": f"REPLAY_ERROR: {exc}",
                "errors": [f"REPLAY_ERROR: {exc}"],
                "tradesCount": 0, "diagnosticPnl": None,
            })
            days.append(day_row)
            failed += 1
            continue

        dq = summary.get("data_quality_status", "FAIL")
        diag_pnl = summary.get("diagnostic_headline_pnl")
        trades_n = summary.get("total_trades", 0) or 0
        # A day "passes" the diagnostic when its data quality is usable.
        replay_status = "PASS" if dq in ("OK", "DEGRADED") else "FAIL"

        day_row.update({
            "dataQualityStatus": dq,
            "replayStatus": replay_status,
            "replayRunId": summary.get("run_id"),
            "replayRunDir": summary.get("run_dir"),
            "indicatorParityStatus": summary.get("indicator_parity_status"),
            "signalParityStatus": summary.get("signal_parity_status"),
            "tradesCount": trades_n,
            "diagnosticPnl": diag_pnl,            # NOT a trusted headline P&L
        })
        days.append(day_row)

        total_trades += trades_n
        if diag_pnl is not None:
            diagnostic_pnl_total += float(diag_pnl)
        if replay_status == "PASS":
            passed += 1
        else:
            failed += 1

    report = {
        **base,
        "days": days,
        "summary": {
            "tradingDays": trading_days,
            "passedDays": passed,
            "failedDays": failed,
            "skippedDays": skipped,
            "totalTrades": total_trades,
            "diagnosticPnl": diagnostic_pnl_total,   # diagnostic sum — NOT trusted
            "blockingIssues": blocking,
        },
    }
    _write_json(out_dir / "weekly_report.json", report)
    return report
