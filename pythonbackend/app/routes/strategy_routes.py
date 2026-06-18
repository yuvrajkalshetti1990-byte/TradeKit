"""
Strategy API routes — control endpoints for the strategy engine.

These are ADDITIVE routes — they do NOT modify any existing endpoints.
They are mounted alongside the existing api_routes.py and auth_routes.py.
"""

from __future__ import annotations

import logging
import pytz
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.strategy.config import StrategyConfig
from app.strategy.strategy_runner import (
    get_all_runners,
    get_runner,
    start_runner,
    stop_runner,
)
from app.strategy.types import IndexType
from app.models.market_model import is_market_open

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/strategy", tags=["strategy"])


# ---------------------------------------------------------------------------
# Request/Response models
# ---------------------------------------------------------------------------

class StartRequest(BaseModel):
    index: str = "NIFTY"
    config: dict[str, Any] | None = None


class StopRequest(BaseModel):
    index: str = "NIFTY"
    squareOff: bool = True


class ConfigUpdateRequest(BaseModel):
    config: dict[str, Any]


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.get("/status")
async def strategy_status(index: str = "NIFTY") -> dict[str, Any]:
    """Get the current strategy engine status."""
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    runner = get_runner(idx)
    if runner is None:
        # Load config from disk to provide context even when stopped
        from app.strategy.config import StrategyConfig
        config = StrategyConfig.load_from_disk(idx)
        return {
            "status": "success",
            "data": {
                "engineRunning": False,
                "lastDataReceivedAt": None,
                "marketOpen": is_market_open(),
                "index": index,
                "message": "Engine not started",
                "config": config.to_dict(),
                "strikes": {},
                "executionMode": "PAPER",
                "account": {
                    "initialCapital": config.initial_capital,
                    "currentCapital": config.initial_capital,
                    "realizedPnl": 0,
                    "floatingPnl": 0,
                    "totalPnl": 0
                }
            },
        }

    status = runner.get_status()
    status["marketOpen"] = is_market_open()
    return {"status": "success", "data": status}


async def _preflight_symbols(config: StrategyConfig) -> tuple[bool, list[str]]:
    """Validate CE+PE symbols via Fyers REST before engine start.

    Returns (True, []) when all symbols are valid or Fyers is offline (can't check).
    Returns (False, [<rejected>]) when Fyers is connected and rejects symbols (-300).
    Never blocks startup when the token is missing or the quote call fails for
    a non-symbol reason (rate-limit, auth error, network).
    """
    import asyncio
    from app.models import fyers_model as _fm
    from app.strategy.data_engine import build_fyers_symbol

    if not _fm._access_token:
        return True, []

    symbols: list[str] = []
    for sc in config.strikes:
        if not sc.enabled or sc.price <= 0:
            continue
        for opt in ("CE", "PE"):
            sym = build_fyers_symbol(
                config.index.value, sc.price, opt,
                config.expiry_yy, config.expiry_mm, config.expiry_dd,
            )
            symbols.append(sym)

    if not symbols:
        return True, []

    try:
        resp = await asyncio.to_thread(_fm.fetch_quotes, symbols, False)
    except Exception as exc:
        logger.warning(f"PREFLIGHT_SYMBOL_SKIP | error={exc}")
        return True, []

    if not resp:
        return True, []

    if resp.get("s") == "error" and resp.get("code") == -300:
        rejected: list[str] = resp.get("invalid_symbols") or symbols
        logger.warning(f"PREFLIGHT_SYMBOL_FAIL | rejected={rejected}")
        return False, rejected

    return True, []


@router.post("/start")
async def strategy_start(request: StartRequest) -> dict[str, Any]:
    """Start the strategy engine for a given index."""
    try:
        idx = IndexType(request.index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {request.index}")

    config = StrategyConfig.load_from_disk(idx)
    if request.config:
        config = StrategyConfig.from_dict({**request.config, "index": request.index})

    ok, rejected = await _preflight_symbols(config)
    if not ok:
        msg = f"Invalid expiry/strike. Fyers rejected: {rejected}"
        logger.error(f"ENGINE_START_BLOCKED | {msg}")
        return {"status": "error", "message": msg}

    try:
        runner = await start_runner(config)
        logger.info(f"Strategy engine started for {request.index}")
        return {
            "status": "success",
            "data": {
                "engineRunning": True,
                "index": request.index,
                "message": f"Engine started for {request.index}",
            },
        }
    except RuntimeError as e:
        logger.error(f"Failed to start strategy: {e}")
        return {
            "status": "error",
            "message": str(e)
        }
    except Exception as e:
        logger.error(f"Unexpected error starting strategy: {e}")
        return {
            "status": "error",
            "message": "Internal server error"
        }


@router.post("/stop")
async def strategy_stop(request: StopRequest) -> dict[str, Any]:
    """Stop the strategy engine for a given index."""
    try:
        idx = IndexType(request.index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {request.index}")

    runner = get_runner(idx)
    if runner is None:
        return {
            "status": "success",
            "data": {"message": f"Engine not running for {request.index}"},
        }

    await stop_runner(idx, square_off=request.squareOff, shutdown_reason="CLEAN_STOP")
    logger.info(f"Strategy engine stopped for {request.index}")

    return {
        "status": "success",
        "data": {
            "engineRunning": False,
            "index": request.index,
            "squaredOff": request.squareOff,
            "message": f"Engine stopped for {request.index}",
        },
    }


@router.get("/config")
async def get_config(index: str = "NIFTY") -> dict[str, Any]:
    """Get the current strategy configuration."""
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    # Try loading from disk first
    config = StrategyConfig.load_from_disk(idx)
    return {"status": "success", "data": config.to_dict()}


@router.put("/config")
async def update_config(request: ConfigUpdateRequest) -> dict[str, Any]:
    """Update strategy configuration. Hot-reloads or restarts engine if running.

    Phase B1 — active-trade guard:
      * Block ANY save+restart while runner has active SIGNAL strategy trades.
      * Block index/expiry/strike changes while active manual/QTP trades exist.
      * When blocked, the config is NOT saved and the runner is NOT stopped.

    Phase B2 — pre-market hot reload:
      * If runner is running, B1 guards pass, market is NOT open, and the change is
        structural (strike prices / expiry — same index, same timeframe), call
        runner.hot_reload_config() instead of stop+start. Engine process stays alive,
        WS resubscribes to new symbols, backfill runs in background.
      * Index / timeframe changes still go through the full stop+start path.
      * When market is open, the original stop+start path is preserved unchanged.
    """
    index_str = request.config.get("index", "NIFTY")
    try:
        idx = IndexType(index_str)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index_str}")

    # ── Phase 1C: single execution-mode authority (audit P0-3) ──────────────
    # LIVE can never be enabled from Strategy Settings. The Broker Registry /
    # readiness flow is the single authority for LIVE enablement. Fail closed
    # on ANY non-PAPER executionMode (case-insensitive) BEFORE parsing — the
    # config is not constructed, not saved, and the runner is not touched.
    requested_mode = request.config.get("executionMode")
    if requested_mode is not None and str(requested_mode).strip().upper() != "PAPER":
        logger.warning(
            f"LIVE_MODE_BLOCKED_BY_BROKER_REGISTRY | index={index_str} | "
            f"requested={str(requested_mode)!r} | config NOT saved, runner NOT touched"
        )
        return {
            "status": "error",
            "code": "LIVE_MODE_BLOCKED_BY_BROKER_REGISTRY",
            "message": (
                "LIVE mode cannot be enabled from Strategy Settings. "
                "Use Broker Readiness/LIVE approval flow."
            ),
        }

    # Parse the incoming config — do NOT save yet.
    new_config = StrategyConfig.from_dict(request.config)

    runner = get_runner(idx)
    runner_running = bool(runner and runner.state.engine_running)

    if runner_running:
        # ── Active strategy SIGNAL trades (runtime state) ────────────────────
        def _is_signal_active(t: Any) -> bool:
            if not getattr(t, "is_active", False):
                return False
            origin = getattr(t, "origin_type", None)
            origin_val = origin.value if hasattr(origin, "value") else str(origin)
            return origin_val == "SIGNAL"
        active_signal = [t for t in runner.state.active_trades if _is_signal_active(t)]

        # ── Active manual/QTP trades (read-only — no DB mutation) ───────────
        active_manual_count = 0
        try:
            from db.manual_models import list_manual_trades as _list_manual
            _manual_active, _ = await _list_manual(idx.value)
            active_manual_count = len(_manual_active)
        except Exception as exc:
            logger.warning(f"CONFIG_GUARD_MANUAL_LOOKUP_FAILED | non-fatal | {exc}")

        # ── 1. Block ALL config changes when an active SIGNAL trade exists ──
        if active_signal:
            logger.warning(
                f"ACTIVE_TRADES_BLOCK_CONFIG_UPDATE | index={index_str} | "
                f"activeStrategy={len(active_signal)} | activeManual={active_manual_count} | "
                "save and restart skipped"
            )
            return {
                "status": "error",
                "code": "ACTIVE_TRADES_BLOCK_CONFIG_UPDATE",
                "message": (
                    "Cannot update strategy config while active strategy trades exist. "
                    "Close or Book active trades first."
                ),
                "details": {
                    "activeStrategyTrades": len(active_signal),
                    "activeManualTrades": active_manual_count,
                },
            }

        # ── Detect structural change vs the runner's current in-memory config ──
        # (Same definition used by B1 manual guard and B2 hot-reload eligibility.)
        current_config = runner.config
        cur_strikes = sorted([(sc.label, float(sc.price)) for sc in current_config.strikes if sc.enabled])
        cmp_new_strikes = sorted([(sc.label, float(sc.price)) for sc in new_config.strikes if sc.enabled])
        index_changed = (new_config.index != current_config.index)
        expiry_changed = (
            (new_config.expiry_yy, new_config.expiry_mm, new_config.expiry_dd) !=
            (current_config.expiry_yy, current_config.expiry_mm, current_config.expiry_dd)
        )
        strikes_changed = (cur_strikes != cmp_new_strikes)
        timeframe_changed = (new_config.timeframe_minutes != current_config.timeframe_minutes)
        structural_change = index_changed or expiry_changed or strikes_changed

        # ── 2. Block structural (index/expiry/strikes) changes when active manual/QTP exists ──
        if active_manual_count > 0 and structural_change:
            logger.warning(
                f"ACTIVE_MANUAL_BLOCKS_STRUCTURAL_CHANGE | index={index_str} | "
                f"activeManual={active_manual_count} | index/expiry/strikes changed"
            )
            return {
                "status": "error",
                "code": "ACTIVE_MANUAL_BLOCKS_STRUCTURAL_CHANGE",
                "message": (
                    "Cannot change index, expiry, or strikes while active manual/QTP trades exist. "
                    "Close manual/QTP trades first."
                ),
                "details": {
                    "activeStrategyTrades": 0,
                    "activeManualTrades": active_manual_count,
                },
            }

        # ── 3. Phase B2 — pre-market hot reload (no full engine restart) ────
        # Conditions: structural change + market NOT open + same index + same timeframe.
        # Index / timeframe changes still go through the full stop+start path below.
        market_open_now = False
        try:
            market_open_now = bool(is_market_open(datetime.now(pytz.timezone("Asia/Kolkata"))))
        except Exception:
            market_open_now = False
        if structural_change and not market_open_now and not index_changed and not timeframe_changed:
            # Save BEFORE hot reload so the persisted config matches the runtime config.
            new_config.save_to_disk()
            ok, rejected = await _preflight_symbols(new_config)
            if not ok:
                msg = f"Config saved but hot reload blocked: Fyers rejected symbols: {rejected}"
                logger.error(f"HOT_RELOAD_PREFLIGHT_BLOCKED | {msg}")
                return {"status": "error", "code": "HOT_RELOAD_PREFLIGHT_FAILED", "message": msg}

            hr = await runner.hot_reload_config(new_config, reason="CONFIG_UPDATE_PREMARKET")
            if hr.get("ok"):
                logger.info(
                    f"HOT_RELOAD_APPLIED | index={index_str} | subscribed={hr.get('subscribed_symbols')} | "
                    f"elapsed={hr.get('elapsed_sec')}s"
                )
                return {
                    "status": "success",
                    "message": "Strategy config hot-reloaded without engine restart",
                    "data": {
                        "hotReloadApplied": True,
                        "engineRestarted": False,
                        "marketDataResubscribed": True,
                        "strategyWarmupPending": bool(hr.get("strategy_warmup_pending", True)),
                        "subscribedSymbols": hr.get("subscribed_symbols", 0),
                        "elapsedSec": hr.get("elapsed_sec"),
                        "config": new_config.to_dict(),
                    },
                }
            # Hot reload failed — return structured error; do NOT silently fall back to stop/start.
            logger.error(
                f"HOT_RELOAD_FAILED | index={index_str} | code={hr.get('code')} | "
                f"message={hr.get('message')}"
            )
            return {
                "status": "error",
                "code": hr.get("code", "HOT_RELOAD_FAILED"),
                "message": hr.get("message", "Hot reload failed"),
                "details": {
                    "hotReloadApplied": False,
                    "engineRestarted": False,
                    **(hr.get("details") or {}),
                },
            }

        # ── 4. Fall through: existing save + stop+start path (preserves prior behavior) ──
        # Hit when market is open, or change is non-structural, or index/timeframe changed.
        new_config.save_to_disk()
        ok, rejected = await _preflight_symbols(new_config)
        if not ok:
            msg = f"Config saved but engine restart blocked: Fyers rejected symbols: {rejected}"
            logger.error(f"CONFIG_RESTART_BLOCKED | {msg}")
            return {"status": "error", "message": msg}

        await stop_runner(idx, square_off=False)
        await start_runner(new_config)
        logger.info(f"Strategy engine restarted with new config for {index_str}")
        return {
            "status": "success",
            "data": {
                "message": f"Config updated and engine restarted for {index_str}",
                "config": new_config.to_dict(),
                "hotReloadApplied": False,
                "engineRestarted": True,
            },
        }

    # Runner not running — preserve original behavior (save, no restart).
    new_config.save_to_disk()
    return {
        "status": "success",
        "data": {
            "message": f"Config updated for {index_str} (engine not running)",
            "config": new_config.to_dict(),
        },
    }


# ── LIVE request flow (control-plane only; NO order placement) ───────────────
# POST /api/v1/strategy/request-live — the ONLY route that may transition the
# runner to LIVE, and only when the readiness gate passes AT REQUEST TIME. It
# places NO order, calls NO broker API, and (because the capability backstop is
# False) ALWAYS returns blocked in production today. The legacy PUT /config and
# PUT /broker/routing LIVE rejections remain unchanged.
REQUEST_LIVE_CONFIRMATION_TEXT = "I UNDERSTAND REAL ORDERS WILL BE PLACED"


class RequestLiveBody(BaseModel):
    index: str = "NIFTY"
    requestedMode: str
    confirmationText: str
    uiLiveApproved: bool = False
    clientEvidenceId: str | None = None


@router.post("/request-live")
async def request_live(body: RequestLiveBody) -> dict[str, Any]:
    """Gated LIVE-mode request. Re-runs readiness fresh; fail-closed; audited.
    Never places/cancels/modifies an order; never calls a broker mutation API."""

    def _audit(result: str, blockers: list[str]) -> None:
        from zoneinfo import ZoneInfo
        logger.warning(
            "LIVE_REQUEST_ATTEMPT | ts=%s | index=%s | requestedMode=%s | result=%s | "
            "uiApproved=%s | evidenceId=%s | blockers=%s",
            datetime.now(ZoneInfo("Asia/Kolkata")).isoformat(), body.index,
            body.requestedMode, result, body.uiLiveApproved, body.clientEvidenceId,
            blockers,
        )

    # (1) only LIVE is meaningful on this route
    if (body.requestedMode or "").strip().upper() != "LIVE":
        _audit("REJECTED_BAD_MODE", [])
        return {"status": "error", "code": "BAD_REQUESTED_MODE",
                "message": "request-live accepts requestedMode='LIVE' only."}

    # (2) exact confirmation phrase
    if body.confirmationText != REQUEST_LIVE_CONFIRMATION_TEXT:
        _audit("REJECTED_BAD_PHRASE", [])
        return {"status": "error", "code": "BAD_CONFIRMATION",
                "message": "Confirmation phrase mismatch."}

    # (3) explicit UI approval flag
    if not body.uiLiveApproved:
        _audit("REJECTED_NO_APPROVAL", [])
        return {"status": "error", "code": "UI_LIVE_NOT_APPROVED",
                "message": "uiLiveApproved must be true."}

    # (4) re-run the readiness gate FRESH at request time
    from app.services.live_readiness import evaluate_live_readiness
    verdict = await evaluate_live_readiness(ui_live_approved=body.uiLiveApproved)

    if not verdict.get("strategyRunnerLiveAllowed"):
        _audit("BLOCKED", list(verdict.get("blockers", [])))
        return {"status": "blocked", "code": "LIVE_NOT_READY",
                "message": "StrategyRunner LIVE is not ready.",
                "blockers": verdict.get("blockers", []),
                "warnings": verdict.get("warnings", []),
                "evidence": verdict.get("evidence", {})}

    # (5) readiness passed (only possible when the capability backstop is True —
    # never in production today). Transition mode through the single backend-owned
    # setter. NO order is placed here; execution still re-gates per-signal.
    try:
        idx = IndexType(body.index)
    except Exception:
        _audit("REJECTED_BAD_INDEX", [])
        return {"status": "error", "code": "BAD_INDEX", "message": f"Unknown index {body.index!r}."}
    runner = get_runner(idx)
    if runner is not None:
        runner.config.execution_mode = "LIVE"  # backend-owned transition; no broker call
    _audit("APPROVED", [])
    return {"status": "success", "mode": "LIVE",
            "message": "LIVE mode approved by readiness gate (no order placed)."}


@router.get("/trades")
async def get_trades(
    index: str = "NIFTY",
    active: bool | None = None,
) -> dict[str, Any]:
    """Get trade history."""
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    runner = get_runner(idx)
    if runner is None:
        return {"status": "success", "data": {"trades": []}}

    trades = []
    
    # We are moving away from in-memory arrays as the source of truth for the API.
    # The database will be queried directly for both ACTIVE and CLOSED trades.
    from db.models import load_trade_history
    db_trades = await load_trade_history()
    
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today_str = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")

    active_count = 0
    closed_count = 0

    for row in db_trades:
        # Check index match
        if row["index_name"] != idx.value:
            continue
            
        # Enforce LIVE filtering
        if row.get("source") != "LIVE":
            continue
            
        # Enforce TODAY filtering (must match entry_time or exit_time)
        entry_t = row.get("entry_time", "")
        if not entry_t.startswith(today_str):
            continue
            
        # Include both ACTIVE and CLOSED trades from DB
        is_active = (row["status"] == "ACTIVE")
        if is_active:
            active_count += 1
        else:
            closed_count += 1

        trades.append({
            "tradeId": row["trade_id"],
            "index": row["index_name"],
            "strikeLabel": row["strike_label"],
            "strikePrice": row["strike_price"],
            "direction": row["direction"],
            "optionType": row["option_type"],
            "signalType": row.get("signal_type", "TREND"),
            "entryPrice": round(row["entry_price"] or 0, 2),
            "currentPrice": round(row["current_price"] or 0, 2),
            "exitPrice": round(row["exit_price"], 2) if row["exit_price"] is not None else None,
            "lots": row["lots"],
            "floatingPnl": round(row["floating_pnl"] or 0, 2),
            "realizedPnl": round(row["realized_pnl"] or 0, 2),
            "entryTime": row["entry_time"],
            "exitTime": row["exit_time"],
            "exitReason": row["exit_reason"],
            "active": is_active,
            "slSafe": bool(row["sl_safe"]),
            "trailingSLActive": bool(row["trailing_sl_active"]),
            "trailingSLLevel": round(row["trailing_sl_level"] or 0, 2),
            # BA-3: broker/data ownership metadata (additive; null on pre-BA-3 rows)
            "marketDataProvider": row.get("market_data_provider"),
            "historicalDataProvider": row.get("historical_data_provider"),
            "executionBroker": row.get("execution_broker"),
            "executionAccountId": row.get("execution_account_id"),
            "executionMode": row.get("execution_mode"),
            "executionRole": row.get("execution_role"),
        })

    import logging
    logger = logging.getLogger(__name__)
    memory_active = len([t for t in runner.state.active_trades if t.is_active])
    logger.info(f"API /trades | DB Active: {active_count} | Memory Active: {memory_active} | DB Closed: {closed_count} | Response Total: {len(trades)}")

    return {"status": "success", "data": {"trades": trades}}


@router.get("/pnl")
async def get_pnl(index: str = "NIFTY") -> dict[str, Any]:
    """Get P&L summary."""
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    runner = get_runner(idx)
    if runner is None:
        return {
            "status": "success",
            "data": {
                "realizedPnl": 0,
                "floatingPnl": 0,
                "totalPnl": 0,
                "tradeCount": 0,
            },
        }

    return {
        "status": "success",
        "data": {
            "realizedPnl": round(runner.state.account.realized_pnl, 2),
            "floatingPnl": round(runner.state.account.floating_pnl, 2),
            "totalPnl": round(runner.state.account.total_pnl, 2),
            "tradeCount": len(runner.state.closed_trades),
            "activeTrades": len([t for t in runner.state.active_trades if t.is_active]),
            "daily": {
                "date": runner.state.daily.date,
                "shortTrades": runner.state.daily.short_trades,
                "longTrades": runner.state.daily.long_trades,
                "realizedPnl": round(runner.state.daily.realized_pnl, 2),
                "floatingPnl": round(runner.state.daily.floating_pnl, 2),
            },
        },
    }

class TimeframeRequest(BaseModel):
    index: str = "NIFTY"
    timeframe: int = 5

@router.post("/config/timeframe")
async def update_timeframe(request: TimeframeRequest) -> dict[str, Any]:
    """Update timeframe for an index safely."""
    try:
        idx = IndexType(request.index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {request.index}")

    runner = get_runner(idx)
    if not runner:
        raise HTTPException(status_code=400, detail="Engine not running")

    # Safety lock: Reject if active trades exist on any strike
    for label, strike in runner.strikes.items():
        if not strike.is_flat:
            raise HTTPException(
                status_code=400, 
                detail="Cannot switch timeframe while positions are active. Please close open trades first."
            )

    # Re-initialize safely
    config = runner.config
    config.timeframe_minutes = request.timeframe
    
    # Restart the runner to trigger warmup correctly
    await stop_runner(idx, square_off=False)
    await start_runner(config)
    
    return {
        "status": "success",
        "message": f"Timeframe changed to {request.timeframe}m. Engine restarted."
    }

class BookTradeRequest(BaseModel):
    index: str = "NIFTY"


@router.post("/trades/{trade_id}/book")
async def book_strategy_trade(trade_id: str, request: BookTradeRequest) -> dict[str, Any]:
    """User-initiated PAPER square-off of an active SIGNAL strategy trade at current backend market price."""
    try:
        idx = IndexType(request.index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {request.index}")

    runner = get_runner(idx)
    if runner is None:
        raise HTTPException(status_code=404, detail="Engine not running — cannot book trade.")

    # Phase 4: route PAPER Book through the execution adapter. square_off() delegates
    # to runner.book_trade() unchanged and preserves the original dict in OrderResult.raw.
    # We return result.raw so the API response stays byte-identical to the prior path.
    adapter_result = await runner.paper_execution_adapter.square_off(trade_id)
    result = adapter_result.raw

    if not result:
        # Defensive: adapter not initialized (set_runner never called). Never happens
        # for a live runner — book_trade() always populates raw. Surface as 500.
        raise HTTPException(
            status_code=500,
            detail=adapter_result.message or "Book execution adapter not initialized",
        )

    if result["status"] == "error":
        code = result.get("code", "BOOK_ERROR")
        if code == "LIVE_BOOK_REQUIRES_BROKER_EXECUTION":
            raise HTTPException(status_code=422, detail=result["message"])
        if code == "TRADE_NOT_FOUND":
            raise HTTPException(status_code=404, detail=result["message"])
        raise HTTPException(status_code=400, detail=result["message"])

    return result


# ---------------------------------------------------------------------------
# PNL-B: per-row (trade-keyed) PAPER-only SL/TARGET risk controls endpoints.
# Hard reject for unknown / non-SIGNAL / non-ACTIVE (CLOSED) trade_id.
# Units = RUPEES (compared directly to trade.floating_pnl by the tick loop).
# No broker calls. No LIVE enablement.
# ---------------------------------------------------------------------------

class RowRiskControlsRequest(BaseModel):
    sl: float | None = None
    target: float | None = None


async def _load_trade_row(trade_id: str) -> dict | None:
    """Fetch a single trades row by trade_id (or None)."""
    from db.database import get_db_connection
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT trade_id, origin_type, status FROM trades WHERE trade_id = ?",
            (trade_id,),
        ) as cursor:
            row = await cursor.fetchone()
    return dict(row) if row else None


async def _require_active_signal_trade(trade_id: str) -> dict:
    """Hard-reject guard: trade must exist, be origin_type SIGNAL and status ACTIVE.
    Raises HTTPException otherwise. Returns the trade row dict."""
    trade = await _load_trade_row(trade_id)
    if trade is None:
        raise HTTPException(status_code=404, detail=f"Trade not found: {trade_id}")
    if trade.get("origin_type") != "SIGNAL":
        raise HTTPException(
            status_code=400,
            detail="Row risk controls are only allowed on SIGNAL strategy trades.",
        )
    if trade.get("status") != "ACTIVE":
        raise HTTPException(
            status_code=400,
            detail="Row risk controls are only allowed on ACTIVE trades.",
        )
    return trade


def _validate_risk_value(value: float | None, *, field: str, positive_only: bool) -> float | None:
    """Reject NaN/Infinity/non-numeric. For target, reject <= 0. None passes through."""
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"{field} must be a number.")
    import math
    if not math.isfinite(v):
        raise HTTPException(status_code=400, detail=f"{field} must be finite.")
    if positive_only and v <= 0:
        raise HTTPException(status_code=400, detail=f"{field} must be greater than 0.")
    return v


@router.get("/trades/{trade_id}/risk-controls")
async def get_trade_risk_controls(trade_id: str) -> dict[str, Any]:
    """Return stored PAPER row SL/TARGET for an ACTIVE SIGNAL trade."""
    from db.models import get_row_risk_controls
    await _require_active_signal_trade(trade_id)
    controls = await get_row_risk_controls(trade_id)
    if controls is None:
        return {"tradeId": trade_id, "sl": None, "target": None, "updatedAt": None}
    return {
        "tradeId": trade_id,
        "sl": controls["sl"],
        "target": controls["target"],
        "updatedAt": controls["updated_at"],
    }


@router.put("/trades/{trade_id}/risk-controls")
async def put_trade_risk_controls(trade_id: str, request: RowRiskControlsRequest) -> dict[str, Any]:
    """Set/replace PAPER row SL/TARGET for an ACTIVE SIGNAL trade. Values in RUPEES."""
    from db.models import upsert_row_risk_controls
    await _require_active_signal_trade(trade_id)
    sl = _validate_risk_value(request.sl, field="sl", positive_only=False)
    target = _validate_risk_value(request.target, field="target", positive_only=True)
    result = await upsert_row_risk_controls(trade_id, sl, target)
    return {
        "tradeId": trade_id,
        "sl": result["sl"],
        "target": result["target"],
        "updatedAt": result["updated_at"],
    }


@router.delete("/trades/{trade_id}/risk-controls")
async def delete_trade_risk_controls(trade_id: str) -> dict[str, Any]:
    """Clear PAPER row SL/TARGET for an ACTIVE SIGNAL trade."""
    from db.models import delete_row_risk_controls
    await _require_active_signal_trade(trade_id)
    await delete_row_risk_controls(trade_id)
    return {"tradeId": trade_id, "sl": None, "target": None, "updatedAt": None}


@router.get("/history")
async def strategy_history(index: str = "NIFTY", strike_price: float = None) -> dict[str, Any]:
    """Get the trade history ledger."""
    from db.models import load_trade_history
    history = await load_trade_history(strike_price)
    return {
        "status": "success",
        "data": history
    }


@router.get("/runners")
async def list_runners() -> dict[str, Any]:
    """List all active strategy runners."""
    runners = get_all_runners()
    return {
        "status": "success",
        "data": {
            "runners": [
                {
                    "index": key,
                    "running": runner.state.engine_running,
                    "barIndex": runner.state.bar_index,
                    "regime": runner.state.regime.value,
                    "activeTrades": len(
                        [t for t in runner.state.active_trades if t.is_active]
                    ),
                }
                for key, runner in runners.items()
            ],
        },
    }


@router.get("/performance")
async def get_performance(index: str = "NIFTY") -> dict[str, Any]:
    """Get advanced performance analytics for a strategy."""
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    runner = get_runner(idx)
    if runner is None:
        return {"status": "success", "data": {}}

    from app.strategy.stats_engine import calculate_strategy_metrics
    from db.models import load_trade_history
    
    # Load historical trades from DB for this index
    trades = await load_trade_history() # For simplicity, loading all for now
    
    # Filter by index
    trades = [t for t in trades if t["index_name"] == index]
    
    metrics = calculate_strategy_metrics(trades, runner.config.initial_capital)
    
    return {
        "status": "success",
        "data": metrics
    }

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _trade_to_dict(trade: Any) -> dict[str, Any]:
    return {
        "tradeId": trade.trade_id,
        "index": trade.index.value if hasattr(trade.index, "value") else trade.index,
        "strikeLabel": trade.strike_label.value if hasattr(trade.strike_label, "value") else trade.strike_label,
        "strikePrice": trade.strike_price,
        "direction": trade.direction.value if hasattr(trade.direction, "value") else trade.direction,
        "optionType": trade.option_type.value if hasattr(trade.option_type, "value") else trade.option_type,
        "signalType": trade.signal_type.value if hasattr(trade, "signal_type") and hasattr(trade.signal_type, "value") else getattr(trade, "signal_type", "base"),
        "entryPrice": round(trade.entry_price, 2),
        "currentPrice": round(trade.current_price, 2),
        "lots": trade.lots,
        "floatingPnl": round(trade.floating_pnl, 2),
        "realizedPnl": round(trade.realized_pnl, 2),
        "entryTime": trade.entry_time.isoformat() if hasattr(trade.entry_time, "isoformat") else trade.entry_time,
        "exitTime": trade.exit_time.isoformat() if hasattr(trade.exit_time, "isoformat") else trade.exit_time,
        "exitReason": trade.exit_reason.value if hasattr(trade.exit_reason, "value") else trade.exit_reason,
        "active": trade.is_active,
        "slSafe": trade.sl_safe,
        "trailingSLActive": trade.trailing_sl_active,
        "trailingSLLevel": round(trade.trailing_sl_level, 2),
    }
@router.get("/validation-summary")
async def get_validation_summary(index: str = "NIFTY") -> dict[str, Any]:
    """Get operational validation metrics for the dashboard."""
    from app.strategy.validation_engine import get_validation_metrics
    try:
        data = await get_validation_metrics(index)
        return {
            "status": "success",
            "data": data
        }
    except Exception as e:
        logger.exception(f"Error fetching validation metrics: {e}")
        return {
            "status": "error",
            "message": str(e)
        }


@router.get("/table-snapshot")
async def get_table_snapshot(index: str = "NIFTY"):
    from app.strategy.regime_engine import classify_price_regime, classify_ind_reg, classify_trade_type, classify_indicator_regime
    from app.strategy.types import RegimeState
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import asyncio
    _now = datetime.now(ZoneInfo("Asia/Kolkata"))

    runner = get_runner(IndexType[index])
    if not runner or not runner.state.engine_running:
        from db.models import load_last_session_snapshot, load_market_data
        from app.strategy.regime_engine import classify_ind_reg, classify_indicator_regime
        from app.strategy.types import IndicatorSnapshot, RegimeState
        last_date, last_rows = await load_last_session_snapshot()
        _last_spot_str = await load_market_data("last_nifty_spot")
        _last_spot_date = await load_market_data("last_nifty_spot_date")
        _last_spot: float | None = float(_last_spot_str) if _last_spot_str else None
        if last_rows:
            rows = []
            for r in last_rows:
                d = r["data"]
                ind = d.get("indicators") or {}
                label = d.get("label", "?")
                ind_reg_str = "--"
                tmode_str = "--"
                ind_regime = RegimeState.WAIT
                if ind.get("rsi") is not None and ind.get("adx") is not None:
                    try:
                        snap = IndicatorSnapshot(
                            rsi=ind.get("rsi"), roc=ind.get("roc"),
                            plus_di=ind.get("plusDI"), minus_di=ind.get("minusDI"),
                            adx=ind.get("adx"), chop=ind.get("chop"),
                            ema=ind.get("ema"), vwap=ind.get("vwap"), vwma=ind.get("vwma"),
                        )
                        ind_reg_str = classify_ind_reg(snap)
                        ind_regime = classify_indicator_regime(snap)
                        tmode_str = "WAIT..." if ind_regime == RegimeState.WAIT else ind_regime.value
                    except Exception:
                        pass
                ce_close    = d.get("ceClose") or 0
                pe_close    = d.get("peClose") or 0
                ce_day_open = d.get("ceDayOpen") or 0
                pe_day_open = d.get("peDayOpen") or 0
                ltp_val     = d.get("close") or 0
                day_open_val = d.get("dayOpen") or 0
                # VALUE VISIBILITY is decoupled from RELIABILITY. Open/Change are shown
                # whenever a day_open value exists, so the column never collapses to "—"
                # after a restart with only a provisional/uncorroborated anchor.
                # openReliable still follows CONFIRMATION (honest flag); day_open_val
                # itself stays presence-based so regime/lead/T.TYPE are unchanged.
                open_reliable = bool(d.get("dayOpenConfirmed", False))
                ce_gain = round(ce_close - ce_day_open, 2) if ce_close and ce_day_open else 0
                pe_gain = round(pe_close - pe_day_open, 2) if pe_close and pe_day_open else 0
                _dom = "CE" if ce_gain >= pe_gain else "PE"
                _sig = "▲" if _dom == "CE" else "▼"
                _dir = "↑" if ltp_val > day_open_val else "↓" if ltp_val < day_open_val else ""
                lead_str = f"{_dom} {_sig} {_dir}".strip()
                regime_val  = classify_price_regime(ltp_val, day_open_val, ce_gain, pe_gain).value
                ttype_str   = classify_trade_type(ind_regime, ind.get("chop"), ltp_val, day_open_val, ce_gain, pe_gain, chop_threshold=runner.config.logic.chop_threshold if runner else 61.8)
                rows.append({
                    "label":        label,
                    "strike":       r["strike_price"],
                    "ltp":          _r(ltp_val),
                    "ce":           _r(ce_close),
                    "pe":           _r(pe_close),
                    "open":             _r(day_open_val) if day_open_val else None,
                    "openReliable":     open_reliable,
                    "dayOpenSource":    d.get("dayOpenSource"),
                    "dayOpenTimestamp": d.get("dayOpenTimestamp"),
                    "dayOpenConfirmed": d.get("dayOpenConfirmed", False),
                    "dayOpenMismatch":  d.get("dayOpenMismatch", False),
                    "change":           round(ltp_val - day_open_val, 2) if (ltp_val and day_open_val) else None,
                    "lead":    lead_str,
                    "regime":  regime_val,
                    "indReg":  ind_reg_str,
                    "tMode":   tmode_str,
                    "tType":   ttype_str,
                    "isATM":   label == "S3",
                    "indicators": {
                        "rsi":           ind.get("rsi"),
                        "roc":           ind.get("roc"),
                        "plusDI":        ind.get("plusDI"),
                        "minusDI":       ind.get("minusDI"),
                        "adx":           ind.get("adx"),
                        "chop":          ind.get("chop"),
                        "ema":           ind.get("ema"),
                        "vwap":          ind.get("vwap"),
                        "vwma":          ind.get("vwma"),
                        "supertrend":    ind.get("supertrend"),
                        "supertrendDir": ind.get("supertrendDir"),
                    },
                })
            return {
                "status":            "last_session",
                "last_session_date": last_date,
                "data":              {"strikes": rows, "niftySpot": _last_spot, "lastSpotDate": _last_spot_date, "executionMode": "PAPER"},
            }
        return {
            "status": "engine_down",
            "last_snapshot_ts": None,
            "shutdownReason": runner.state.shutdown_reason if runner else None,
            "data": {"niftySpot": _last_spot, "lastSpotDate": _last_spot_date, "executionMode": "PAPER"},
        }

    rows = []
    for label, strike in runner.strikes.items():
        ind = strike.indicators
        sp = strike.strike_price

        ltp    = strike.close
        ce_ltp = strike.ce_close
        pe_ltp = strike.pe_close
        # VALUE VISIBILITY is decoupled from RELIABILITY. The Open/Change values are
        # shown whenever a day_open exists (from any source) — so the column never
        # collapses to "—" after a restart that only has a provisional/uncorroborated
        # anchor. openReliable still follows CONFIRMATION (honest flag); the day_open
        # VALUE feeding regime/T.TYPE/lead stays presence-based (unchanged).
        open_reliable = strike.day_open_confirmed
        day_open = strike.day_open if strike.day_open is not None else 0.0
        _has_open = strike.day_open is not None
        change = round(ltp - day_open, 2) if (_has_open and ltp) else None

        ce_gain = round(ce_ltp - (strike.ce_day_open or 0.0), 2)
        pe_gain = round(pe_ltp - (strike.pe_day_open or 0.0), 2)

        regime_state  = classify_price_regime(ltp, day_open, ce_gain, pe_gain)
        ind_reg_str   = classify_ind_reg(ind)
        ind_regime    = classify_indicator_regime(ind)
        # T.MODE = Pine getMode() output: "BUY CE", "BUY PE", "LONG STR", "SHORT", "WAIT..."
        tmode_str     = "WAIT..." if ind_regime == RegimeState.WAIT else ind_regime.value
        # T.TYPE = Pine calcTType() output: "Buy CE", "Buy PE", "Buy Str", "Sell Str", "NoTrade"
        ttype_str     = classify_trade_type(ind_regime, ind.chop, ltp, day_open, ce_gain, pe_gain, chop_threshold=runner.config.logic.chop_threshold)
        _dom = "CE" if ce_gain >= pe_gain else "PE"
        _sig = "▲" if _dom == "CE" else "▼"
        _dir = "↑" if ltp > day_open else "↓" if ltp < day_open else ""
        lead_str = f"{_dom} {_sig} {_dir}".strip()
        is_atm = (label.value == "S3")

        rows.append({
            "label":        label.value,
            "strike":       sp,
            "ltp":          _r(ltp),
            "ce":           _r(ce_ltp),
            "pe":           _r(pe_ltp),
            "open":              _r(strike.day_open) if _has_open else None,
            "openReliable":      open_reliable,
            "dayOpenSource":     strike.day_open_source,
            "dayOpenTimestamp":  strike.day_open_timestamp,
            "dayOpenConfirmed":  strike.day_open_confirmed,
            "dayOpenMismatch":   strike.day_open_mismatch,
            "change":            change,
            "lead":     lead_str,
            "regime":   regime_state.value,
            "indReg":   ind_reg_str,
            "tMode":    tmode_str,
            "tType":    ttype_str,
            "isATM":    is_atm,
            # Phase 1 tick-freshness gate: True when this strike's CE/PE ticks are stale
            # (older than the trade-block threshold) → LTP/P&L below are NOT trusted and
            # the UI should render a pending/STALE state instead of the numeric value.
            "tickStale":         bool(getattr(strike, "tick_stale", False)),
            "indicators": {
                "rsi":           _r(ind.rsi),
                "roc":           _r(ind.roc),
                "plusDI":        _r(ind.plus_di),
                "minusDI":       _r(ind.minus_di),
                "adx":           _r(ind.adx),
                "chop":          _r(ind.chop),
                "ema":           _r(ind.ema),
                "vwap":          _r(ind.vwap),
                "vwma":          _r(ind.vwma),
                "supertrend":    _r(ind.supertrend),
                "supertrendDir": ind.supertrend_direction,
            },
        })

    last_bar_ts = runner.state.current_time
    last_recv = runner.state.last_data_received_at
    # dataFreshSec = wall-clock age since the last bar was received, NOT bar open time.
    # Using current_time (bar open time) makes freshness always read ~tf_minutes*60
    # even when the engine is processing bars on schedule.
    data_fresh_sec = round((_now - last_recv).total_seconds()) if last_recv else None

    # Only fetch live price during market hours — no Fyers calls on weekends or after close.
    _market_open = is_market_open()

    nifty_spot: float | None = None
    nifty_change_pct: float | None = None
    banknifty_spot: float | None = None
    banknifty_change_pct: float | None = None
    vix_price: float | None = None
    vix_change_pct: float | None = None
    if _market_open:
        try:
            from app.models import fyers_model as _fm
            if _fm._access_token:
                spot = await asyncio.to_thread(_fm.fetch_nifty_price)
                if spot:
                    nifty_spot = spot.get("price")
                    nifty_change_pct = spot.get("changePercent")
                bn = await asyncio.to_thread(_fm.fetch_market_price, "NSE:NIFTYBANK-INDEX")
                if bn:
                    banknifty_spot = bn.get("price")
                    banknifty_change_pct = bn.get("changePercent")
                vix = await asyncio.to_thread(_fm.fetch_market_price, "NSE:INDIAVIX-INDEX")
                if vix:
                    vix_price = vix.get("price")
                    vix_change_pct = vix.get("changePercent")
        except Exception:
            pass
        if nifty_spot is not None:
            try:
                from datetime import date as _mdate
                from db.models import save_market_data
                await save_market_data("last_nifty_spot", str(nifty_spot))
                await save_market_data("last_nifty_spot_date", _mdate.today().isoformat())
            except Exception:
                pass

    return {
        "status": "success",
        "data": {
            "engineRunning":          runner.state.engine_running,
            # Phase 1 tick-freshness gate: False when any strike holding a position has
            # stale ticks → floating MTM/P&L shown is not tick-fresh. UI must mark it
            # untrusted/STALE. Strategy math is unaffected by this flag.
            "mtmTrusted":             bool(getattr(runner, "mtm_trusted", True)),
            "isWarmingUp":            runner.state.is_warming_up,
            "isReadyForMarket":       runner.state.is_ready_for_market,
            # Phase B4 — split readiness (additive; legacy fields above preserved)
            "marketDataArmed":        bool(getattr(runner, "_market_data_armed", False)),
            "strategyWarmingUp":      bool(runner.state.is_warming_up),
            "strategyWarmupReady":    bool(runner.state.is_ready_for_market),
            "readyForNormalSignals":  bool(
                getattr(runner, "_market_data_armed", False)
                and runner.state.is_ready_for_market
            ),
            # Runtime config scope sync guard (additive). True once start/hot-reload
            # validation proved persisted scope == runtime scope; false fails closed.
            "runtimeConfigScopeValid":  bool(getattr(runner, "_runtime_config_scope_valid", True)),
            "runtimeConfigScopeReason": str(getattr(runner, "_runtime_config_scope_reason", "OK")),
            "barIndex":               runner.state.bar_index,
            "currentTime":            last_bar_ts.isoformat() if last_bar_ts else None,
            "snapshotTs":             _now.isoformat(),
            "lastBarTs":              last_bar_ts.isoformat() if last_bar_ts else None,
            "lastDataReceivedAt":     last_recv.isoformat() if last_recv else None,
            "dataFreshSec":           data_fresh_sec,
            "shutdownReason":         runner.state.shutdown_reason,
            "niftySpot":              nifty_spot,
            "niftyChangePercent":     nifty_change_pct,
            "bankNiftySpot":          banknifty_spot,
            "bankNiftyChangePercent": banknifty_change_pct,
            "vixPrice":               vix_price,
            "vixChangePercent":       vix_change_pct,
            "marketClosed":           not _market_open,
            "strikes":                rows,
            # Backend-authoritative execution mode (default PAPER). LIVE is gate-
            # blocked everywhere; the UI badge must read this, never infer locally.
            "executionMode":          getattr(runner.config, "execution_mode", "PAPER") or "PAPER",
        },
    }


@router.get("/parity-diff")
async def parity_diff(index: str = "NIFTY", bars: int = 10) -> dict[str, Any]:
    """
    Bar-by-bar parity diff engine.

    Returns the last N bars of engine state for each strike:
      timestamp | pine_expected | python_value | delta | source_ref

    For: regime, tMode, tType, vwap, vwma, supertrend, lSig, signals.
    Used to verify parity against Pine Script ground truth.
    """
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    from app.strategy.parity_diff import get_parity_diff
    try:
        result = await get_parity_diff(idx, bars)
        return {"status": "success", "data": result}
    except Exception as e:
        logger.exception(f"Parity diff error: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/candle-debug")
async def candle_debug(
    index: str = "NIFTY",
    label: str = "S3",
    bars: int = 20,
    from_ts: str | None = None,
    to_ts: str | None = None,
) -> dict[str, Any]:
    """
    Dump the raw candle buffer and indicator input windows for a single strike.

    Query params:
      from_ts  — IST timestamp lower bound, inclusive: "2026-05-15 14:00:00"
      to_ts    — IST timestamp upper bound, inclusive: "2026-05-15 15:00:00"
                 When both are provided, `bars` is ignored and the exact range is returned.

    Returns per candle:
      date, open, high, low, close (synthetic), ce_open, ce_close, pe_open, pe_close,
      is_live (True if this bar == current engine processing time — may be partial)

    Also returns:
      gap_flags, duplicate_flags, last_candle_is_live,
      roc_buffer, chop_buffer, rsi_state, dmi_state
    """
    from datetime import datetime

    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    runner = get_runner(idx)
    if runner is None:
        raise HTTPException(status_code=404, detail="Engine not running")

    from app.strategy.types import StrikeLabel
    try:
        lbl = StrikeLabel(label)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid label: {label}. Valid: S1-S5")

    buf = runner._strike_buffers.get(lbl, [])
    strike = runner.strikes.get(lbl)
    current_iso = runner.state.current_time.isoformat() if runner.state.current_time else None

    # --- timestamp-range filter (exact boundaries) ---
    if from_ts or to_ts:
        from zoneinfo import ZoneInfo
        IST = ZoneInfo("Asia/Kolkata")
        try:
            dt_from = datetime.fromisoformat(from_ts).replace(tzinfo=IST) if from_ts else None
            dt_to   = datetime.fromisoformat(to_ts).replace(tzinfo=IST)   if to_ts   else None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid timestamp: {exc}")

        def _in_range(c: dict) -> bool:
            raw = c.get("date", "")
            try:
                dt = datetime.fromisoformat(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=IST)
            except Exception:
                return False
            if dt_from and dt < dt_from:
                return False
            if dt_to   and dt > dt_to:
                return False
            return True

        tail = [c for c in buf if _in_range(c)]
    else:
        tail = buf[-bars:] if len(buf) >= bars else buf[:]

    # --- per-candle output — synthetic + CE + PE + closedness ---
    candles_out = [
        {
            "date":     c.get("date"),
            # synthetic straddle
            "open":     _r(c.get("open")),
            "high":     _r(c.get("high")),
            "low":      _r(c.get("low")),
            "close":    _r(c.get("close")),
            # CE leg
            "ce_open":  _r(c.get("ce_open")),
            "ce_close": _r(c.get("ce_close")),
            # PE leg
            "pe_open":  _r(c.get("pe_open")),
            "pe_close": _r(c.get("pe_close")),
            # closedness: True = this bar is the current engine tick (may be partial/live)
            "is_live":  (c.get("date") == current_iso),
        }
        for c in tail
    ]

    # --- gap / duplicate detection across the FULL buffer ---
    tf_sec = runner.config.timeframe_minutes * 60
    gap_flags: list[dict] = []
    seen_dates: dict[str, int] = {}
    duplicate_flags: list[str] = []

    for i, c in enumerate(buf):
        d = c.get("date", "")
        seen_dates[d] = seen_dates.get(d, 0) + 1
        if i > 0:
            prev_d = buf[i - 1].get("date", "")
            try:
                dt_curr = datetime.fromisoformat(d)
                dt_prev = datetime.fromisoformat(prev_d)
                gap_s = (dt_curr - dt_prev).total_seconds()
                if abs(gap_s - tf_sec) > 30:
                    gap_flags.append({
                        "bar_index": i,
                        "prev_date": prev_d,
                        "curr_date": d,
                        "gap_seconds": gap_s,
                        "expected_seconds": tf_sec,
                    })
            except Exception:
                pass

    duplicate_flags = [d for d, cnt in seen_dates.items() if cnt > 1]

    # --- last candle vs current_time ---
    last_candle_is_live: bool | None = None
    if buf and current_iso:
        last_candle_is_live = (buf[-1].get("date") == current_iso)

    # --- indicator windows ---
    roc_buffer: list[float | None] = []
    chop_buffer: list[dict] = []
    rsi_state: dict = {}
    dmi_state: dict = {}

    if strike and strike.indicators:
        rs = strike.indicators.recursive_state
        roc_buffer = [_r(v) for v in rs.roc_buffer]
        chop_buffer = [
            {"high": _r(h), "low": _r(l), "tr": _r(tr)}
            for h, l, tr in rs.chop_buffer
        ]
        rsi_state = {
            "avg_gain":   _r(rs.rsi_avg_gain),
            "avg_loss":   _r(rs.rsi_avg_loss),
            "current_rsi": _r(strike.indicators.rsi),
        }
        dmi_state = {
            "adx_tr_rma":    _r(rs.adx_tr_rma),
            "adx_plus_rma":  _r(rs.adx_plus_rma),
            "adx_minus_rma": _r(rs.adx_minus_rma),
            "plus_di":       _r(strike.indicators.plus_di),
            "minus_di":      _r(strike.indicators.minus_di),
            "adx":           _r(strike.indicators.adx),
        }

    return {
        "status": "success",
        "data": {
            "index":               index,
            "label":               label,
            "total_buffer_bars":   len(buf),
            "bars_returned":       len(candles_out),
            "tf_minutes":          runner.config.timeframe_minutes,
            "current_time":        runner.state.current_time.isoformat() if runner.state.current_time else None,
            "last_candle_is_live": last_candle_is_live,
            "gap_count":           len(gap_flags),
            "duplicate_count":     len(duplicate_flags),
            "candles":             candles_out,
            "gap_flags":           gap_flags,
            "duplicate_flags":     duplicate_flags,
            "roc_buffer":          roc_buffer,
            "chop_buffer":         chop_buffer,
            "rsi_state":           rsi_state,
            "dmi_state":           dmi_state,
        },
    }


@router.get("/chart-data")
async def chart_data(
    index: str = "NIFTY",
    label: str = "S3",
    bars: int = 125,
) -> dict[str, Any]:
    """
    Per-bar straddle candle + indicator series for chart rendering.

    Read-only — does not mutate live strategy state, write DB, or alter runner buffers.
    Returns the last `bars` candles with a per-candle indicator snapshot computed by
    replaying the full buffer through the same incremental engine used by the live runner.
    """
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    runner = get_runner(idx)
    if runner is None:
        raise HTTPException(status_code=404, detail="Engine not running")

    from app.strategy.types import StrikeLabel
    try:
        lbl = StrikeLabel(label)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid label: {label}. Valid: S1-S5")

    buf = runner._strike_buffers.get(lbl, [])
    visuals = _visuals_from_config(runner.config)
    strike_cfg = next((s for s in runner.config.strikes if s.label == lbl.value), None)
    strike_price = strike_cfg.price if strike_cfg and strike_cfg.price > 0 else None

    if not buf:
        return {
            "status": "success",
            "data": {
                "index": index,
                "label": label,
                "strikePrice": strike_price,
                "timeframeMins": runner.config.timeframe_minutes,
                "totalBars": 0,
                "candles": [],
                "indicators": [],
                "labels": [],
                "tradeMarkers": [],
                "visuals": visuals,
            },
        }

    from app.strategy.incremental_engine import replay_indicator_series
    ema_length = runner.config.visuals.ema_period
    vwma_length = runner.config.visuals.vwma_length
    all_snaps = replay_indicator_series(buf, ema_length=ema_length, vwma_length=vwma_length)

    tail_start_idx = max(0, len(all_snaps) - bars)
    tail_candles = buf[-bars:] if len(buf) > bars else buf[:]
    tail_snaps = all_snaps[-bars:] if len(all_snaps) > bars else all_snaps[:]

    labels_out = _build_chart_labels(
        all_snaps=all_snaps,
        all_candles=buf,
        tail_start_idx=tail_start_idx,
        show_momentum=runner.config.visuals.show_momentum_labels,
        show_directional=runner.config.visuals.show_directional_labels,
    )

    candles_out = [
        {
            "timestamp": c.get("date"),
            "open":   _r(c.get("open")),
            "high":   _r(c.get("high")),
            "low":    _r(c.get("low")),
            "close":  _r(c.get("close")),
            "volume": c.get("volume", c.get("total_volume", 0)),
        }
        for c in tail_candles
    ]

    indicators_out = [
        {
            "timestamp":     tail_candles[i].get("date"),
            "ema":           _r(s.ema),
            "vwap":          _r(s.vwap),
            "vwma":          _r(s.vwma),
            "supertrend":    _r(s.supertrend),
            "supertrendDir": s.supertrend_direction,
            "rsi":           _r(s.rsi),
            "roc":           _r(s.roc),
            "plusDI":        _r(s.plus_di),
            "minusDI":       _r(s.minus_di),
            "adx":           _r(s.adx),
            "chop":          _r(s.chop),
        }
        for i, s in enumerate(tail_snaps)
    ]

    # --- EXECUTED TRADE MARKERS ---
    # Query same-day strategy (origin_type=SIGNAL) trades for this index + label.
    # QTP/MANUAL trades are excluded by the origin_type filter.
    # Only closed exits get an exit marker; active trades get entry marker only.
    trade_date = runner.state.daily.date or datetime.now(_IST).strftime("%Y-%m-%d")
    tf_min = runner.config.timeframe_minutes
    lot_size: int = getattr(runner._index_config, "lot_size", 1)
    trade_markers_out: list[dict] = []
    try:
        import json as _json
        from db.database import get_db_connection
        async with get_db_connection() as _db:
            async with _db.execute(
                "SELECT trade_id, direction, entry_time, entry_price, "
                "exit_time, exit_price, exit_reason, "
                "lots, lot_size, realized_pnl, signal_type, prev_regime, "
                "execution_score, source, strike_price, status, "
                "entry_snapshot_json, exit_snapshot_json "
                "FROM trades "
                "WHERE index_name = ? AND strike_label = ? AND origin_type = ? AND date = ? "
                "ORDER BY entry_time ASC",
                (index, label, "SIGNAL", trade_date),
            ) as _cur:
                _db_trades = [dict(r) for r in await _cur.fetchall()]

        def _parse_snap(raw: str | None) -> dict | None:
            if not raw:
                return None
            try:
                return _json.loads(raw)
            except Exception:
                return None

        for t in _db_trades:
            direction = t["direction"]
            _entry_snap = _parse_snap(t.get("entry_snapshot_json"))
            _exit_snap  = _parse_snap(t.get("exit_snapshot_json"))

            if t["entry_time"] and t["entry_price"] is not None:
                if _entry_snap:
                    _cond_summary = (
                        f"{direction} entry — signal={_entry_snap.get('signalType','?')} "
                        f"trig={_entry_snap.get('trig','?')} "
                        f"regime={_entry_snap.get('prevRegime','?')} "
                        f"tMode={_entry_snap.get('tMode','?')} "
                        f"tType={_entry_snap.get('tType','?')}."
                    )
                    _conditions = [
                        {"name": "In trading session",  "passed": _entry_snap.get("gates", {}).get("inSession", True),    "source": "execution_guard"},
                        {"name": f"Signal ({_entry_snap.get('trig','?')})", "passed": _entry_snap.get("gates", {}).get("signalSell", False) or _entry_snap.get("gates", {}).get("signalBuy", False), "source": "signal_engine"},
                    ]
                else:
                    _parts: list[str] = []
                    if t.get("signal_type") and t["signal_type"] not in (None, "NONE"):
                        _parts.append(f"signal_type={t['signal_type']}")
                    if t.get("prev_regime"):
                        _parts.append(f"prev_regime={t['prev_regime']}")
                    _cond_summary = (". ".join(_parts) + ". " if _parts else "") + "Full condition snapshot not stored for this trade."
                    _conditions = []

                trade_markers_out.append({
                    "time":      _snap_to_candle_iso(t["entry_time"], tf_min),
                    "type":      "SHORT_ENTRY" if direction == "SHORT" else "LONG_ENTRY",
                    "text":      "Sell" if direction == "SHORT" else "Buy",
                    "price":     t["entry_price"],
                    "direction": direction,
                    "reason":    None,
                    "tradeId":   t["trade_id"],
                    "details": {
                        "event":            "ENTRY",
                        "side":             direction,
                        "label":            label,
                        "strike":           t.get("strike_price"),
                        "entryTime":        t["entry_time"],
                        "entryPrice":       t["entry_price"],
                        "signalType":       t.get("signal_type"),
                        "prevRegime":       t.get("prev_regime"),
                        "lots":             t.get("lots"),
                        "lotSize":          t.get("lot_size") or lot_size,
                        "source":           t.get("source"),
                        "executionScore":   t.get("execution_score"),
                        "conditionSummary": _cond_summary,
                        "conditions":       _conditions,
                        "snapshot":         _entry_snap,
                    },
                })

            if t["exit_time"] and t["exit_price"] is not None:
                _ep = t["entry_price"] or 0.0
                _xp = t["exit_price"]
                _pts = round(_ep - _xp, 2) if direction == "SHORT" else round(_xp - _ep, 2)
                _er = t.get("exit_reason") or "unknown"

                if _exit_snap:
                    _exit_cond_summary = (
                        f"{direction} exit — reason={_exit_snap.get('exitReason', _er)} "
                        f"points={_exit_snap.get('points', _pts):+.2f}."
                    )
                    _exit_conditions = [
                        {"name": f"Exit reason: {_exit_snap.get('exitReason', _er)}", "passed": True, "source": "exit_engine"},
                    ]
                else:
                    _exit_cond_summary = f"Exited by backend exit_reason={_er}. Full condition snapshot not stored for this trade."
                    _exit_conditions = []

                trade_markers_out.append({
                    "time":      _snap_to_candle_iso(t["exit_time"], tf_min),
                    "type":      "SHORT_EXIT" if direction == "SHORT" else "LONG_EXIT",
                    "text":      "Exit",
                    "price":     _xp,
                    "direction": direction,
                    "reason":    _er,
                    "tradeId":   t["trade_id"],
                    "details": {
                        "event":            "EXIT",
                        "side":             direction,
                        "label":            label,
                        "strike":           t.get("strike_price"),
                        "exitTime":         t["exit_time"],
                        "exitPrice":        _xp,
                        "exitReason":       _er,
                        "realizedPnl":      t.get("realized_pnl"),
                        "points":           _pts,
                        "conditionSummary": _exit_cond_summary,
                        "conditions":       _exit_conditions,
                        "snapshot":         _exit_snap,
                    },
                })

    except Exception as _e:
        logger.warning(f"trade_markers query failed (non-fatal): {_e}")

    return {
        "status": "success",
        "data": {
            "index": index,
            "label": label,
            "strikePrice": strike_price,
            "timeframeMins": runner.config.timeframe_minutes,
            "totalBars": len(tail_candles),
            "candles": candles_out,
            "indicators": indicators_out,
            "labels": labels_out,
            "tradeMarkers": trade_markers_out,
            "visuals": visuals,
        },
    }


_IST = pytz.timezone("Asia/Kolkata")


def _snap_to_candle_iso(dt_iso: str, tf_min: int = 3) -> str:
    """Floor a trade timestamp to its tf-minute IST candle-open boundary.

    Example: 10:27:43+05:30 on a 3-min chart → 10:27:00+05:30 (already on grid).
             11:24:53+05:30 → 11:24:00+05:30.
    Matches the candle date format used by lightweight-charts toUnixSec().
    """
    dt = datetime.fromisoformat(dt_iso)
    if dt.tzinfo is None:
        dt = _IST.localize(dt)
    else:
        dt = dt.astimezone(_IST)
    floored_min = (dt.minute // tf_min) * tf_min
    return dt.replace(minute=floored_min, second=0, microsecond=0).isoformat()


def _visuals_from_config(config: Any) -> dict[str, Any]:
    v = config.visuals
    return {
        "showEma20":             v.show_ema20,
        "showVwap":              v.show_vwap,
        "showVwma":              v.show_vwma,
        "showSupertrend":        v.show_supertrend,
        "showMomentumLabels":    v.show_momentum_labels,
        "showDirectionalLabels": v.show_directional_labels,
        "emaLength":             v.ema_period,
        "vwmaLength":            v.vwma_length,
    }


def _build_chart_labels(
    all_snaps: list,
    all_candles: list,
    tail_start_idx: int,
    show_momentum: bool,
    show_directional: bool,
) -> list[dict]:
    """
    Compute chart annotation markers from the full indicator replay.

    Directional labels: Pine-equivalent atmDirState state machine (lines 198-220
    of pinescript_row.pine). State must be advanced over ALL bars so transitions
    in the tail window are correct even when prior state was non-zero.

    Momentum labels: procSignal old_part sell condition (close < ema and rsi < 40
    and DI- > DI+ and roc < 0) and buy condition (close > ema and rsi > 40 and
    DI+ > DI- and roc > 0). showMomentum is undefined in Pine labels; this is the
    closest Pine-equivalent mapping documented in the parity report.
    """
    labels: list[dict] = []

    if not show_momentum and not show_directional:
        return labels

    n = len(all_snaps)

    if show_directional:
        # Pine var int atmDirState = 0 — persists across entire bar history
        atm_dir_state = 0
        for i, s in enumerate(all_snaps):
            di_p = s.plus_di
            di_m = s.minus_di
            rsi = s.rsi
            adx = s.adx
            if any(v is None for v in [di_p, di_m, rsi, adx]):
                continue

            # Pine ta.rising(series, 2): series[0] > series[1] > series[2]
            di_p_rising = (
                i >= 2
                and all_snaps[i - 1].plus_di is not None
                and all_snaps[i - 2].plus_di is not None
                and di_p > all_snaps[i - 1].plus_di > all_snaps[i - 2].plus_di
            )
            di_m_rising = (
                i >= 2
                and all_snaps[i - 1].minus_di is not None
                and all_snaps[i - 2].minus_di is not None
                and di_m > all_snaps[i - 1].minus_di > all_snaps[i - 2].minus_di
            )

            bull_pressure = di_p > di_m and di_p_rising
            bear_pressure = di_m > di_p and di_m_rising

            bull_building = bull_pressure and 45 <= rsi < 55 and adx >= 15
            bear_building = bear_pressure and 45 < rsi <= 55 and adx >= 15
            bull_active   = bull_pressure and rsi >= 55 and adx >= 20
            bear_active   = bear_pressure and rsi <= 45 and adx >= 20

            to_bull_build = bull_building and atm_dir_state != 1
            to_bear_build = bear_building and atm_dir_state != 2
            to_bull_act   = bull_active   and atm_dir_state != 3
            to_bear_act   = bear_active   and atm_dir_state != 4

            in_tail = i >= tail_start_idx
            ts = all_candles[i].get("date") if i < len(all_candles) else None

            if to_bull_build:
                atm_dir_state = 1
                if in_tail and ts:
                    labels.append({"time": ts, "type": "directional", "text": "BULL BUILDING",
                                   "position": "belowBar", "color": "#16a34a80", "shape": "arrowUp"})
            elif to_bear_build:
                atm_dir_state = 2
                if in_tail and ts:
                    labels.append({"time": ts, "type": "directional", "text": "BEAR BUILDING",
                                   "position": "aboveBar", "color": "#dc262680", "shape": "arrowDown"})
            elif to_bull_act:
                atm_dir_state = 3
                if in_tail and ts:
                    labels.append({"time": ts, "type": "directional", "text": "BULL ACTIVE",
                                   "position": "belowBar", "color": "#16a34a", "shape": "arrowUp"})
            elif to_bear_act:
                atm_dir_state = 4
                if in_tail and ts:
                    labels.append({"time": ts, "type": "directional", "text": "BEAR ACTIVE",
                                   "position": "aboveBar", "color": "#dc2626", "shape": "arrowDown"})

    if show_momentum:
        for i in range(tail_start_idx, n):
            s = all_snaps[i]
            ts = all_candles[i].get("date") if i < len(all_candles) else None
            if not ts:
                continue

            ema   = s.ema
            rsi   = s.rsi
            di_p  = s.plus_di
            di_m  = s.minus_di
            roc   = s.roc
            if any(v is None for v in [ema, rsi, di_p, di_m, roc]):
                continue

            c_close = all_candles[i].get("close", 0) or 0

            # Pine procSignal old_part (Simple price, momentum indicators)
            sell_cond = c_close < ema and rsi < 40 and di_m > di_p and roc < 0
            buy_cond  = c_close > ema and rsi > 40 and di_p > di_m and roc > 0

            if sell_cond:
                labels.append({"time": ts, "type": "momentum", "text": "SELL",
                               "position": "aboveBar", "color": "#ef4444", "shape": "arrowDown"})
            elif buy_cond:
                labels.append({"time": ts, "type": "momentum", "text": "BUY",
                               "position": "belowBar", "color": "#3b82f6", "shape": "arrowUp"})

    return labels


def _r(v: float | None, digits: int = 4) -> float | None:
    """Round indicator value for API output."""
    if v is None:
        return None
    try:
        return round(float(v), digits)
    except (TypeError, ValueError):
        return None
