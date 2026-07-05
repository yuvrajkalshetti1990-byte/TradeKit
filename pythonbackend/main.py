import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import CORS_ORIGINS, PORT
from app.middleware.api_auth import ApiAuthMiddleware, log_auth_mode_at_startup
from app.models import fyers_model, zerodha_model
import logging
from app.routes.api_routes import router as api_router
from app.routes.auth_routes import router as auth_router
from app.routes.strategy_routes import router as strategy_router
from app.routes.ai_analysis_routes import router as ai_analysis_router
from app.routes.manual_trade_routes import router as manual_trade_router
from app.routes.mtm_routes import router as mtm_router
from app.routes.market_data_health_routes import router as market_data_health_router
from app.routes.broker_readiness_routes import router as broker_readiness_router
from app.routes.live_readiness_routes import router as live_readiness_router
from app.routes.live_risk_routes import router as live_risk_router
from app.routes.live_capability_routes import router as live_capability_router
from app.routes.system_info_routes import router as system_info_router
from app.routes.live_execution_arm_routes import router as live_execution_arm_router
from app.routes.live_execution_mode_routes import router as live_execution_mode_router
from app.routes.broker_account_routes import router as broker_account_router
from app.routes.symbol_validate_routes import router as symbol_validate_router
from app.routes.auto_strike_routes import router as auto_strike_router
from app.routes.symbol_master_health_routes import router as symbol_master_health_router
from app.routes.market_session_routes import router as market_session_router
from app.routes.market_quotes_routes import router as market_quotes_router
from app.routes.backtest_routes import router as backtest_router
from app.routes.automation_routes import router as automation_router


from db.database import init_db
from db.manual_models import ensure_manual_trades_table
from contextlib import asynccontextmanager
from fastapi.responses import JSONResponse
from fastapi import Request

logger = logging.getLogger(__name__)

fyers_model.load_token()
# LIVE-13 — Zerodha no longer uses a legacy file token; the Broker Registry is the
# single source of truth (no zerodha-token.json to load).

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialize SQLite database on startup
    await init_db()
    await ensure_manual_trades_table()
    # LIVE-20 — daily source-of-truth reset. BEFORE any recovery scan or
    # reconciliation, archive prior-IST-session unresolved live_orders so yesterday's
    # runtime can never block today. DB-only write (reconciliation_status →
    # ARCHIVED_PRIOR_DAY); no broker call; never closes a real position (still-open
    # exposure lives in the broker book and is recovered from there). Runs on every
    # startup regardless of mode so the system converges to the broker's truth.
    try:
        from db.live_models import archive_prior_day_open_orders
        _arch = await archive_prior_day_open_orders()
        import logging
        logging.getLogger(__name__).warning(
            "LIVE_DAILY_RESET | archived_prior_day_orders=%s", _arch.get("archived_count"))
    except Exception as _exc:  # never block app startup on the daily reset
        import logging
        logging.getLogger(__name__).warning(
            "LIVE_DAILY_RESET_SKIPPED | %s", type(_exc).__name__)
    # LIVE-lifecycle startup recovery scan — DB-READ-ONLY and fail-closed by
    # default (no broker call unless LIVE_LIFECYCLE_RUNTIME_ENABLED=true). Logs
    # clean state or records in-flight live orders so a FUTURE live submit path
    # refuses to send. Never mutates broker; never enables StrategyRunner LIVE.
    try:
        from app.services.live_lifecycle_runtime import startup_recovery_scan
        await startup_recovery_scan()
    except Exception as _exc:  # never block app startup on the recovery scan
        import logging
        logging.getLogger(__name__).warning(
            "LIVE_RECOVERY_SCAN_STARTUP_SKIPPED | %s", type(_exc).__name__)
    # LIVE-13 (Finding 3) — Zerodha EXECUTION-account position reconciliation at process
    # startup. Relocated OUT of strategy_runner.py (which must not import the
    # live-lifecycle layer — structural-containment invariant) to this app-lifespan hook.
    # Read-only; runs only when the operator's SELECTED mode is LIVE. It reconciles broker
    # positions vs DB and persists a verdict; if dirty, the readiness gate
    # (scan_in_flight_live_orders) keeps new LIVE order submissions REJECTED (not
    # re-routed to PAPER — routing remains LIVE per selectedMode) until it clears.
    try:
        from app.services.execution_orchestrator import get_selected_mode
        if get_selected_mode() == "LIVE":
            from app.services.live_lifecycle_runtime import run_position_reconciliation
            _recon = await run_position_reconciliation()
            logging.getLogger(__name__).warning(
                "LIVE_STARTUP_RECON | ok=%s | blocked=%s | status=%s",
                _recon.get("ok"), _recon.get("blocked"), _recon.get("overallStatus"))
    except Exception as _exc:  # never block app startup on reconciliation
        import logging
        logging.getLogger(__name__).warning(
            "LIVE_STARTUP_RECON_SKIPPED | %s", type(_exc).__name__)
    # Auto Start + Auto Strike scheduler (PAPER-only, IST-aware, fail-closed).
    # Background asyncio task — never a browser timer. No broker mutation.
    try:
        from app.services.auto_schedule import start_scheduler
        start_scheduler()
    except Exception as _exc:  # never block app startup on the scheduler
        import logging
        logging.getLogger(__name__).warning(
            "AUTO_SCHEDULER_STARTUP_SKIPPED | %s", type(_exc).__name__)
    # LIVE-13 — runtime order-status poller. Self-gating: a no-op unless SELECTED
    # execution mode is LIVE (see live_order_poller.py — gates on get_selected_mode()).
    # Read-only against the broker (order history + tradebook GETs); advances
    # ACK→FILLED and drives the fill→trade→P&L bridge during a live session.
    # Never places/cancels/modifies an order.
    try:
        from app.services.live_order_poller import start_poller
        start_poller()
    except Exception as _exc:  # never block app startup on the poller
        import logging
        logging.getLogger(__name__).warning(
            "LIVE_ORDER_POLLER_STARTUP_SKIPPED | %s", type(_exc).__name__)
    # SCOPE 3 — runtime configuration parity snapshot. Captures git SHA, config hash,
    # strategy hash, broker account, selected mode, and runtime versions at startup.
    # Surfaced at GET /api/v1/live/diagnostics for operator verification before market open.
    try:
        from app.services.runtime_diagnostics import log_startup_diagnostics
        log_startup_diagnostics()
    except Exception as _exc:
        import logging
        logging.getLogger(__name__).warning(
            "RUNTIME_DIAGNOSTICS_STARTUP_SKIPPED | %s", type(_exc).__name__)
    yield
    # Shutdown: stop the scheduler + poller cleanly.
    try:
        from app.services.auto_schedule import stop_scheduler
        await stop_scheduler()
    except Exception:
        pass
    try:
        from app.services.live_order_poller import stop_poller
        await stop_poller()
    except Exception:
        pass

app = FastAPI(title="Trading Platform Python Backend", lifespan=lifespan)

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.exception(f"Unhandled exception: {exc}")
    return JSONResponse(
        status_code=500,
        content={"status": "error", "message": "Internal Server Error", "detail": str(exc)},
    )

# API-key auth (Phase 1B). MUST be added BEFORE CORSMiddleware: Starlette
# makes the LAST add_middleware call the OUTERMOST layer, and CORS must wrap
# auth so 401 responses still carry CORS headers (otherwise the browser shows
# an opaque CORS failure instead of the real auth error).
app.add_middleware(ApiAuthMiddleware)
log_auth_mode_at_startup()

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router, prefix="/auth")
app.include_router(api_router, prefix="/api/v1")
app.include_router(strategy_router)
app.include_router(ai_analysis_router, prefix="/api/v1/ai-analysis", tags=["AI Analysis"])
app.include_router(manual_trade_router)
app.include_router(mtm_router)
app.include_router(market_data_health_router)
app.include_router(broker_readiness_router)
app.include_router(live_readiness_router)
app.include_router(live_risk_router)
app.include_router(live_capability_router)
app.include_router(system_info_router)
app.include_router(live_execution_arm_router)
app.include_router(live_execution_mode_router)
app.include_router(broker_account_router)
app.include_router(symbol_validate_router)
app.include_router(auto_strike_router)
app.include_router(symbol_master_health_router)
app.include_router(market_session_router)
app.include_router(market_quotes_router)
app.include_router(backtest_router)
app.include_router(automation_router)


@app.get("/")
async def health_check():
    # HDFC Sky removed (2026-06-11) — Fyers/Zerodha are the only brokers.
    # LIVE-13 — Zerodha connectivity is sourced from the Broker Registry (single source
    # of truth); the legacy file token was removed. Fyers keeps its own module token.
    from app.services.broker_registry import zerodha_connected as _zerodha_connected
    fyers_connected = fyers_model._access_token is not None
    try:
        zerodha_conn = _zerodha_connected()
    except Exception:
        zerodha_conn = False
    connected = fyers_connected or zerodha_conn
    broker = "Fyers" if fyers_connected else ("Zerodha" if zerodha_conn else None)

    return {
        "message": "Python backend running",
        "status": "active",
        "broker": broker if connected else None,
        "connected": connected,
        "fyersConnected": fyers_connected,
        "zerodhaConnected": zerodha_conn,
    }



if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=int(PORT))

