"""
Backtest Lab backend wiring — diagnostic one-day replay only.

POST /api/v1/backtest/replay
  Body  : index, date, warmupDays, fillModel, simulateTrades, allowDegraded
  Runs  : (1) preflight scan for the single date; (2) replay simulator iff preflight
          is recommended OR allowDegraded=true. Reuses app.replay.preflight.run_preflight
          and app.replay.replay_runner.run_replay in-process.
  Safety: read-only by construction — no DB writes, no live WS, no broker orders, no
          StrategyRunner runtime touch. `tradeSimulationTrusted` is hard-coded false
          and `headlinePnl` stays null in the response — P&L is diagnostic only.

This route does NOT support multi-day batches, charts, exports, slippage, charges,
tick exits, SL/TGT/trailing simulation, async jobs. Out of scope for Phase 5.4 wiring.
"""

from __future__ import annotations

import json
from datetime import date as _date
from pathlib import Path
from typing import Any

from fastapi import APIRouter
from fastapi.exceptions import HTTPException
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/v1/backtest", tags=["backtest-lab"])

# Replay-3: NIFTY-only diagnostic weekly batch + safe range cap.
_WEEKLY_SUPPORTED_INDICES: frozenset[str] = frozenset({"NIFTY"})
_WEEKLY_VALID_EXPIRY_MODES: frozenset[str] = frozenset(
    {"CURRENT_WEEKLY", "NEXT_WEEKLY", "MONTHLY", "CUSTOM"}
)
_WEEKLY_MAX_CALENDAR_DAYS = 10   # inclusive span cap (REPLAY-3 safety)


class ReplayRequest(BaseModel):
    """Request body for POST /api/v1/backtest/replay (diagnostic only)."""
    index: str = Field(default="NIFTY", description="NIFTY | BANKNIFTY | SENSEX")
    date: str = Field(..., description="Target replay date YYYY-MM-DD")
    warmupDays: int = Field(default=5, ge=0, le=20, description="NSE trading-day lookback")
    fillModel: str = Field(default="SIGNAL_CLOSE", description="Only SIGNAL_CLOSE supported in Phase 5.4")
    simulateTrades: bool = Field(default=True, description="Generate diagnostic trades")
    allowDegraded: bool = Field(default=False, description="If preflight is not recommended, still run replay")


class WeeklyReplayRequest(BaseModel):
    """Request body for POST /api/v1/backtest/weekly-replay (diagnostic only)."""
    index: str = Field(default="NIFTY", description="NIFTY only in this phase")
    startDate: str = Field(..., description="Start date YYYY-MM-DD (inclusive)")
    endDate: str = Field(..., description="End date YYYY-MM-DD (inclusive)")
    warmupDays: int = Field(default=5, ge=0, le=20, description="NSE trading-day lookback per day")
    expiryMode: str = Field(
        default="CURRENT_WEEKLY",
        description=(
            "CURRENT_WEEKLY | NEXT_WEEKLY | MONTHLY; resolved separately as of each replay date"
        ),
    )
    allowDegraded: bool = Field(default=False, description="Run a date even if some CE/PE symbols are missing")
    referenceSource: str = Field(default="REST_INDEX_QUOTE_HISTORY", description="Daily reference price source")
    fillModel: str = Field(default="SIGNAL_CLOSE", description="Only SIGNAL_CLOSE supported")
    strategyMode: str | None = Field(default=None, description="Cosmetic — uses saved config")


def _trade_to_camel(t: dict[str, Any]) -> dict[str, Any]:
    """Map ReplayTrade dict (snake_case fields from asdict) to camelCase for the UI."""
    return {
        "tradeId": t.get("trade_id"),
        "index": t.get("index"),
        "label": t.get("label"),
        "strike": t.get("strike"),
        "direction": t.get("direction"),
        "tradeType": t.get("trade_type"),
        "entryTime": t.get("entry_time"),
        "entrySignal": t.get("entry_signal"),
        "entryPrice": t.get("entry_price"),
        "entryPriceSource": t.get("entry_price_source"),
        "exitTime": t.get("exit_time"),
        "exitReason": t.get("exit_reason"),
        "exitPrice": t.get("exit_price"),
        "exitPriceSource": t.get("exit_price_source"),
        "points": t.get("points"),
        "lots": t.get("lots"),
        "lotSize": t.get("lot_size"),
        "grossPnl": t.get("gross_pnl"),
        "charges": t.get("charges"),
        "netPnl": t.get("net_pnl"),
        "fillModel": t.get("fill_model"),
        "status": t.get("status"),
        "trusted": t.get("trusted"),
        "notes": t.get("notes"),
    }


def _empty_summary() -> dict[str, Any]:
    return {
        "totalTrades": 0, "closedTrades": 0, "openTrades": 0,
        "wins": 0, "losses": 0,
        "totalPoints": 0.0, "grossPnl": 0.0, "netPnl": 0.0,
        "byStrike": {}, "byDirection": {},
        "tradeSimulationTrusted": False,
        "fillModel": "SIGNAL_CLOSE",
    }


def _summary_to_camel(s: dict[str, Any] | None) -> dict[str, Any]:
    if not s:
        return _empty_summary()
    return {
        "totalTrades": s.get("total_trades", 0),
        "closedTrades": s.get("closed_trades", 0),
        "openTrades": s.get("open_trades", 0),
        "wins": s.get("wins", 0),
        "losses": s.get("losses", 0),
        "totalPoints": s.get("total_points", 0.0),
        "grossPnl": s.get("gross_pnl", 0.0),
        "netPnl": s.get("net_pnl", 0.0),
        "byStrike": s.get("by_strike", {}),
        "byDirection": s.get("by_direction", {}),
        "tradeSimulationTrusted": bool(s.get("trade_simulation_trusted", False)),
        "fillModel": s.get("fill_model", "SIGNAL_CLOSE"),
    }


def _read_json(p: Path) -> Any:
    try:
        with open(p) as f:
            return json.load(f)
    except Exception:
        return None


@router.post("/replay")
async def run_backtest_replay(body: ReplayRequest) -> dict[str, Any]:
    """Diagnostic one-day replay (Phase 5.4). NOT a trusted backtest.

    Always returns `tradeSimulationTrusted=false` and `headlinePnl=null`; P&L is
    diagnostic only (see `diagnosticHeadlinePnl`). Preflight gates replay unless
    `allowDegraded=true`.
    """
    if body.fillModel != "SIGNAL_CLOSE":
        raise HTTPException(status_code=400, detail="fillModel must be SIGNAL_CLOSE (Phase 5.4)")

    # ── 1. Preflight (read-only) ─────────────────────────────────────────────
    from app.replay.preflight import run_preflight
    pf = await run_preflight(
        index=body.index, start_date=body.date, end_date=body.date,
        warmup_days=body.warmupDays,
    )
    candidates = pf.get("candidates") or []
    pf_candidate = candidates[0] if candidates else {}
    pf_block = {
        "status": pf_candidate.get("status", "FAIL"),
        "recommendedForReplay": bool(pf_candidate.get("recommended_for_replay", False)),
        "reason": pf_candidate.get("reason", "NO_DATA"),
        "isHoliday": bool(pf_candidate.get("is_holiday", False)),
        "isSessionDay": bool(pf_candidate.get("is_session_day", False)),
        "strikesLoaded": pf_candidate.get("strikes_loaded", 0),
        "warmupStatus": pf_candidate.get("warmup_status", "NOT_REQUESTED"),
        "preflightRunDir": pf.get("run_dir"),
    }

    # ── 2. Decide whether to run replay ──────────────────────────────────────
    should_run = pf_block["recommendedForReplay"] or body.allowDegraded
    blocking_holiday_or_weekend = (
        not pf_block["isSessionDay"] and not body.allowDegraded
    )
    if not body.simulateTrades or blocking_holiday_or_weekend or not should_run:
        # Preflight gate refused replay — return preflight-only result, no trades.
        return {
            "status": "preflight_failed" if not pf_block["recommendedForReplay"] else "skipped",
            "runId": None,
            "runDir": None,
            "preflight": pf_block,
            "report": {
                "dataQualityStatus": "NOT_RUN",
                "warmupStatus": pf_block["warmupStatus"],
                "indicatorParityStatus": "NOT_RUN",
                "signalParityStatus": "NOT_RUN",
                "orchestrationParityStatus": "NOT_RUN",
                "tradeSimulationStatus": "NOT_RUN",
                "tradeSimulationTrusted": False,
                "headlinePnl": None,
                "diagnosticHeadlinePnl": None,
                "fillModel": body.fillModel,
            },
            "summary": _empty_summary(),
            "trades": [],
            "limitations": _phase_5_4_limitations(),
            "message": (
                f"Preflight={pf_block['status']} ({pf_block['reason']}); "
                f"set allowDegraded=true to run replay anyway."
            ),
        }

    # ── 3. Run the replay simulator in-process ───────────────────────────────
    from app.replay.replay_runner import run_replay
    summary = await run_replay(
        index=body.index, date=body.date, warmup_days=body.warmupDays,
        cli_args={
            "source": "backtest_route",
            "index": body.index, "date": body.date, "warmup_days": body.warmupDays,
            "fill_model": body.fillModel, "simulate_trades": True,
            "allow_degraded": body.allowDegraded,
        },
        simulate_trades=True, fill_model=body.fillModel,
    )
    run_dir = Path(summary["run_dir"])
    report_json = _read_json(run_dir / "report.json") or {}
    trades_json = _read_json(run_dir / "trades.json") or []
    trade_summary_json = _read_json(run_dir / "trade_summary.json")

    # Build response. Trust fields are pulled straight from the simulator's report —
    # `trade_simulation_trusted` is enforced false and `headline_pnl` null by the simulator.
    report_block = {
        "dataQualityStatus": report_json.get("data_quality_status"),
        "warmupStatus": report_json.get("warmup_status"),
        "indicatorParityStatus": report_json.get("indicator_parity_status"),
        "signalParityStatus": report_json.get("signal_parity_status"),
        "orchestrationParityStatus": report_json.get("orchestration_parity_status"),
        "tradeSimulationStatus": report_json.get("trade_simulation_status"),
        "tradeSimulationTrusted": bool(report_json.get("trade_simulation_trusted", False)),
        "headlinePnl": report_json.get("headline_pnl"),
        "diagnosticHeadlinePnl": report_json.get("diagnostic_headline_pnl"),
        "fillModel": report_json.get("fill_model") or body.fillModel,
        "parityValidated": bool(report_json.get("parity_validated", False)),
        "parityStatus": report_json.get("parity_status"),
        "strikesLoaded": report_json.get("strikes_loaded"),
        "indicatorBarsTotal": report_json.get("indicator_bars_total"),
        "warmupBarsTotal": report_json.get("warmup_bars_total"),
    }
    return {
        "status": "success",
        "runId": summary.get("run_id"),
        "runDir": str(run_dir),
        "preflight": pf_block,
        "report": report_block,
        "summary": _summary_to_camel(trade_summary_json),
        "trades": [_trade_to_camel(t) for t in (trades_json or [])],
        "limitations": (
            (report_json.get("limitations") or _phase_5_4_limitations())
        ),
        "filesGenerated": report_json.get("files_generated", []),
    }


@router.post("/weekly-replay")
async def run_backtest_weekly_replay(body: WeeklyReplayRequest) -> dict[str, Any]:
    """Diagnostic weekly / date-range replay (Replay-3). NOT a trusted backtest.

    Each trading day resolves its OWN moneyness ladder (ATM + S1-S5) and expiry.
    Weekends/holidays are skipped (not failed). Always returns
    tradeSimulationTrusted=false and headlinePnl=null — P&L is diagnostic only.
    NIFTY only; SENSEX/BSE is out of scope this phase.
    """
    idx = (body.index or "").strip().upper()

    # ── Validation (fail fast, before any work) ──────────────────────────────
    if idx not in _WEEKLY_SUPPORTED_INDICES:
        return {
            "status": "error",
            "errorCode": "REPLAY_INDEX_NOT_SUPPORTED_IN_PHASE",
            "message": f"{idx} is out of scope for this replay phase (NIFTY/NSE only).",
        }
    if body.fillModel != "SIGNAL_CLOSE":
        raise HTTPException(status_code=400, detail="fillModel must be SIGNAL_CLOSE")
    expiry_mode = (body.expiryMode or "").strip().upper()
    if expiry_mode not in _WEEKLY_VALID_EXPIRY_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported expiryMode '{body.expiryMode}' "
                   f"(valid: {sorted(_WEEKLY_VALID_EXPIRY_MODES)})",
        )
    try:
        start_d = _date.fromisoformat(body.startDate.strip())
        end_d = _date.fromisoformat(body.endDate.strip())
    except ValueError:
        raise HTTPException(status_code=400, detail="startDate/endDate must be YYYY-MM-DD")
    if start_d > end_d:
        raise HTTPException(status_code=400, detail="startDate must be <= endDate")
    span_days = (end_d - start_d).days + 1
    if span_days > _WEEKLY_MAX_CALENDAR_DAYS:
        raise HTTPException(
            status_code=400,
            detail=f"Date range too large: {span_days} calendar days "
                   f"(max {_WEEKLY_MAX_CALENDAR_DAYS}).",
        )

    # ── Run the batch in-process (read-only) ─────────────────────────────────
    from app.replay.weekly_replay import run_weekly_diagnostic_replay
    report = await run_weekly_diagnostic_replay(
        index=idx,
        start_date=start_d.isoformat(),
        end_date=end_d.isoformat(),
        expiry_mode=expiry_mode,
        reference_source=(body.referenceSource or "REST_INDEX_QUOTE_HISTORY"),
        allow_degraded=body.allowDegraded,
        warmup_days=body.warmupDays,
    )

    # The batch can also short-circuit with REPLAY_INDEX_NOT_SUPPORTED_IN_PHASE.
    if report.get("errorCode"):
        return {
            "status": "error",
            "errorCode": report["errorCode"],
            "message": report.get("errorMessage", ""),
            "data": {"runId": report.get("runId"), "outputDir": report.get("runDir")},
        }

    return {
        "status": "success",
        "data": {
            "runId": report.get("runId"),
            "mode": report.get("mode", "DIAGNOSTIC_WEEKLY"),
            "index": report.get("index"),
            "startDate": report.get("startDate"),
            "endDate": report.get("endDate"),
            "expiryMode": report.get("expiryMode"),
            "referenceSource": report.get("referenceSource"),
            "allowDegraded": report.get("allowDegraded"),
            "warmupDays": report.get("warmupDays"),
            "tradeSimulationTrusted": False,   # never trusted — enforced here too
            "headlinePnl": None,               # never a trusted headline
            "outputDir": report.get("runDir"),
            "summary": report.get("summary", {}),
            "days": report.get("days", []),
            "limitations": _phase_5_4_limitations(),
        },
    }


def _phase_5_4_limitations() -> list[str]:
    return [
        "Phase 5.4 diagnostic replay only. trade_simulation_trusted=false; "
        "headline_pnl=null.",
        "Fill model SIGNAL_CLOSE: entry/exit priced at the finalized candle close, "
        "not a broker/tick fill.",
        "Tick-authority exits EXCLUDED: Fixed SL, Fixed Target, Trailing SL, "
        "Smart-SL-disable disabled.",
        "Forced/timed (ignore_logic) entry uses candle-path gate only; tick-path "
        "exact-second forced entry not modelled.",
        "No slippage modelled. charges=0 (placeholder).",
        "End-of-day open positions only auto-closed if config time-exit fired.",
        "TradingView visual cross-validation remains user-owned.",
    ]


# ── Daily Market-Open Straddle Report ───────────────────────────────────────
# Read-only ledger of the 09:15 ATM short-straddle actuals joined with the AI
# Decision Engine's factor snapshot (NIFTY only). Rows are generated by the
# auto_schedule 09:20/15:45 hooks (or the CLI) — this endpoint never triggers a
# Fyers fetch; it only serves persisted rows.
@router.get("/straddle-report")
async def straddle_report(
    index: str = "NIFTY", date: str | None = None, limit: int = 30
) -> dict[str, Any]:
    from db.straddle_report_models import get_straddle_report, get_straddle_reports

    index_name = str(index).upper()
    if date:
        row = await get_straddle_report(date, index_name)
        rows = [row] if row else []
    else:
        rows = await get_straddle_reports(index_name, limit=max(1, min(limit, 365)))
    return {"status": "success", "index": index_name, "rows": rows}


@router.post("/straddle-report/generate")
async def straddle_report_generate(date: str | None = None) -> dict[str, Any]:
    """Generate (or regenerate) the straddle-report rows for a trading date.

    Manual counterpart to the 09:20 scheduler hook. Exists because the scheduled
    run depends on Fyers `history` being available at that minute, and it is not
    always: on 2026-08-03 the API returned {'s': 'no_data'} for every symbol from
    ~09:15 until 10:42, so the day produced no rows. The scheduler now retries on
    its own, but this gives an immediate, operator-triggered path — and covers
    backfilling an older date the retry window has already closed on.

    Read-only against the broker (Fyers history + option chain) and an UPSERT into
    daily_straddle_reports, so re-running is safe and idempotent. Touches no
    strategy state, places no orders, and cannot affect execution.

    `date` is YYYY-MM-DD and defaults to today (IST — the trading date the
    scheduler would use). Returns which indices were written vs skipped; skipped
    almost always means Fyers had no intraday data for that symbol/date.
    """
    from datetime import date as _date, datetime as _dt, timedelta as _td

    from app.services.straddle_report_service import generate_and_persist

    if date:
        try:
            target = _dt.strptime(date, "%Y-%m-%d").date()
        except ValueError:
            return {"status": "error",
                    "message": f"Invalid date {date!r} — expected YYYY-MM-DD."}
    else:
        # IST trading date, not the server's local date: a UTC-hosted backend would
        # otherwise resolve "today" to the previous day for the first 5.5 hours.
        target = (_dt.utcnow() + _td(hours=5, minutes=30)).date()

    if target > (_dt.utcnow() + _td(hours=5, minutes=30)).date():
        return {"status": "error", "message": "Cannot generate a report for a future date."}

    summary = await generate_and_persist(target)
    written = summary.get("written") or []
    skipped = summary.get("skipped") or []
    return {
        "status": "success" if written else "empty",
        "date": summary.get("date", target.strftime("%Y-%m-%d")),
        "written": written,
        "skipped": skipped,
        "message": (
            f"Wrote {len(written)} report(s): {', '.join(written)}."
            + (f" Skipped (no Fyers data): {', '.join(skipped)}." if skipped else "")
            if written else
            f"No data available from Fyers for {target}. Skipped: {', '.join(skipped) or 'all'}."
        ),
    }
