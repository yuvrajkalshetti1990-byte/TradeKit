# ── SSL cert patch (macOS) ────────────────────────────────────────────────────
# Python 3.12 on macOS ships without system CA certs at the expected path,
# causing FYERS WebSocket to fail with CERTIFICATE_VERIFY_FAILED.
# We set SSL_CERT_FILE to the certifi bundle BEFORE any SSL connections open.
import os as _os
try:
    import certifi as _certifi
    _os.environ.setdefault("SSL_CERT_FILE", _certifi.where())
    _os.environ.setdefault("REQUESTS_CA_BUNDLE", _certifi.where())
except ImportError:
    pass  # certifi not installed — fall back to system defaults
# ─────────────────────────────────────────────────────────────────────────────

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
from app.routes.live_reconciliation_routes import router as live_reconciliation_router
from app.routes.live_risk_routes import router as live_risk_router
from app.routes.live_capability_routes import router as live_capability_router
from app.routes.system_info_routes import router as system_info_router
from app.routes.live_execution_arm_routes import router as live_execution_arm_router
# BRANCH-ONLY (c6-single-leg-live-validation) — supervised single-leg validation API.
from app.routes.c6_validation_routes import router as c6_validation_router
from app.routes.live_execution_mode_routes import router as live_execution_mode_router
from app.routes.broker_account_routes import router as broker_account_router
from app.routes.symbol_validate_routes import router as symbol_validate_router
from app.routes.auto_strike_routes import router as auto_strike_router
from app.routes.symbol_master_health_routes import router as symbol_master_health_router
from app.routes.market_session_routes import router as market_session_router
from app.routes.market_quotes_routes import router as market_quotes_router
from app.routes.backtest_routes import router as backtest_router
from app.routes.automation_routes import router as automation_router
from app.routes.ai_intel_routes import router as ai_intel_router
from app.routes.opening_move_routes import router as opening_move_router


from db.database import init_db
from db.manual_models import ensure_manual_trades_table
from contextlib import asynccontextmanager
from fastapi.responses import JSONResponse
from fastapi import Request
import inspect
from typing import Any, Callable

import datetime as _dt
from zoneinfo import ZoneInfo as _ZoneInfo

# ── Logging (2026-07-14 P0 — production was debug-blind) ─────────────────────
# Before this, no logging config existed: the root logger defaulted to WARNING and
# emitted bare messages with NO timestamp. Every INFO diagnostic the engine relies on
# was silently discarded in production — including MARKET_OPEN_ENTRY_DECISION, the ONE
# line LIVE-25 built to answer "why didn't the market-open entry fire", plus WS_STARTED
# and TICK_FIRST_QUOTE_RECEIVED. The 2026-07-14 incident had to be reconstructed from
# the database because of this. Level is env-tunable; default INFO with IST timestamps.
class _ISTFormatter(logging.Formatter):
    """Timestamps in IST — the only clock that matters for an NSE session."""

    converter = staticmethod(
        lambda ts: _dt.datetime.fromtimestamp(
            ts, _ZoneInfo("Asia/Kolkata")).timetuple()
    )


def _configure_logging() -> None:
    import sys as _sys

    level = _os.getenv("LOG_LEVEL", "INFO").upper()
    handler = logging.StreamHandler(_sys.stdout)
    handler.setFormatter(_ISTFormatter(
        "%(asctime)s IST | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(getattr(logging, level, logging.INFO))
    # Uvicorn's access log is pure noise at 1 req/s polling — keep it at WARNING so it
    # never buries the engine diagnostics this config exists to preserve.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


_configure_logging()

logger = logging.getLogger(__name__)

fyers_model.load_token()
# LIVE-13 — Zerodha no longer uses a legacy file token; the Broker Registry is the
# single source of truth (no zerodha-token.json to load).


async def _startup_step(name: str, fn: Callable[[], Any]) -> Any:
    """Run one lifespan startup step. Never blocks app boot: on failure, logs
    `{name}_SKIPPED | {ExcType}` (same greppable event names as before) plus the
    full traceback, and returns None. Each step's own gate stays fail-closed."""
    try:
        result = fn()
        if inspect.isawaitable(result):
            result = await result
        return result
    except Exception as exc:
        logger.warning("%s_SKIPPED | %s", name, type(exc).__name__, exc_info=True)
        return None


async def _ai_schema_step() -> None:
    # AI Market Intelligence Engine (PR-1 / M0) — advisory-only subsystem.
    # Creates the 8 additive `ai_*` tables; zero ALTER TABLE on existing tables.
    # Deliberately applied HERE and not from db/database.py::init_db like
    # apply_live_schema: db/database.py is FROZEN per project governance. Wrapped
    # in _startup_step so a failed AI schema logs and boots anyway — the advisory
    # engine must never block trading startup (design §12).
    from db.ai_models import ensure_ai_tables
    await ensure_ai_tables()


async def _straddle_report_schema_step() -> None:
    # Daily Market-Open Straddle Report — advisory-only analytics subsystem.
    # Creates the additive `daily_straddle_reports` table; zero ALTER TABLE on
    # existing tables. Applied HERE (not from the FROZEN db/database.py::init_db),
    # mirroring _ai_schema_step. Wrapped in _startup_step so a failed schema logs
    # and boots anyway — analytics must never block trading startup.
    from db.straddle_report_models import ensure_straddle_report_tables
    await ensure_straddle_report_tables()


async def _opening_move_schema_step() -> None:
    # Opening Move Strike — advisory-only pre-open prediction subsystem.
    # Creates the two additive `opening_move_*` tables; zero ALTER TABLE on
    # existing tables. Applied HERE (not from the FROZEN db/database.py::init_db),
    # mirroring _ai_schema_step. Wrapped in _startup_step so a failed schema logs
    # and boots anyway — advisory analytics must never block trading startup.
    from db.opening_move_models import ensure_opening_move_tables
    await ensure_opening_move_tables()


async def _daily_reset_step() -> None:
    # LIVE-20 — daily source-of-truth reset. BEFORE any recovery scan or
    # reconciliation, archive prior-IST-session unresolved live_orders so yesterday's
    # runtime can never block today. DB-only write (reconciliation_status →
    # ARCHIVED_PRIOR_DAY); no broker call; never closes a real position (still-open
    # exposure lives in the broker book and is recovered from there). Runs on every
    # startup regardless of mode so the system converges to the broker's truth.
    from db.live_models import archive_prior_day_open_orders
    arch = await archive_prior_day_open_orders()
    logger.warning("LIVE_DAILY_RESET | archived_prior_day_orders=%s", arch.get("archived_count"))


async def _recovery_scan_step() -> None:
    # LIVE-lifecycle startup recovery scan — DB-READ-ONLY and fail-closed by
    # default (no broker call unless LIVE_LIFECYCLE_RUNTIME_ENABLED=true). Logs
    # clean state or records in-flight live orders so a FUTURE live submit path
    # refuses to send. Never mutates broker; never enables StrategyRunner LIVE.
    from app.services.live_lifecycle_runtime import startup_recovery_scan
    await startup_recovery_scan()


async def _live_startup_recon_step() -> None:
    # LIVE-13 (Finding 3) — Zerodha EXECUTION-account position reconciliation at process
    # startup. Relocated OUT of strategy_runner.py (which must not import the
    # live-lifecycle layer — structural-containment invariant) to this app-lifespan hook.
    # Read-only; runs only when the operator's SELECTED mode is LIVE. It reconciles broker
    # positions vs DB and persists a verdict; if dirty, the readiness gate
    # (scan_in_flight_live_orders) keeps new LIVE order submissions REJECTED (not
    # re-routed to PAPER — routing remains LIVE per selectedMode) until it clears.
    from app.services.execution_orchestrator import get_selected_mode
    if get_selected_mode() == "LIVE":
        from app.services.live_lifecycle_runtime import run_position_reconciliation
        recon = await run_position_reconciliation()
        logger.warning(
            "LIVE_STARTUP_RECON | ok=%s | blocked=%s | status=%s",
            recon.get("ok"), recon.get("blocked"), recon.get("overallStatus"))


def _scheduler_step() -> None:
    # Auto Start + Auto Strike scheduler (PAPER-only, IST-aware, fail-closed).
    # Background asyncio task — never a browser timer. No broker mutation.
    from app.services.auto_schedule import start_scheduler
    start_scheduler()


def _order_poller_step() -> None:
    # LIVE-13 — runtime order-status poller. Self-gating: a no-op unless SELECTED
    # execution mode is LIVE (see live_order_poller.py — gates on get_selected_mode()).
    # Read-only against the broker (order history + tradebook GETs); advances
    # ACK→FILLED and drives the fill→trade→P&L bridge during a live session.
    # Never places/cancels/modifies an order.
    from app.services.live_order_poller import start_poller
    start_poller()


def _ai_scheduler_step() -> None:
    # AI Market Intelligence Engine (PR-6 / M1) — advisory-only post-close job
    # (Stage E evaluation -> Phase 0 context-pack build). Started LAST among the
    # scheduler/poller steps and wrapped in _startup_step: a failure here must
    # never delay or block trading startup (design §9 — "the AI can never block
    # trading startup"). Sibling of auto_schedule.py, never a modification of it.
    from app.ai_intel.scheduler import start_scheduler as start_ai_scheduler
    start_ai_scheduler()


def _opening_move_scheduler_step() -> None:
    # Opening Move Strike — advisory-only pre-open scheduler (predict before
    # 09:13, capture 1m/3m/5m actuals after open). Third sibling scheduler —
    # never a modification of auto_schedule.py or ai_intel/scheduler.py.
    # Wrapped in _startup_step: a failure here must never block trading startup.
    from app.services.opening_move_scheduler import start_scheduler as start_om_scheduler
    start_om_scheduler()


def _diagnostics_step() -> None:
    # SCOPE 3 — runtime configuration parity snapshot. Captures git SHA, config hash,
    # strategy hash, broker account, selected mode, and runtime versions at startup.
    # Surfaced at GET /api/v1/live/diagnostics for operator verification before market open.
    from app.services.runtime_diagnostics import log_startup_diagnostics
    log_startup_diagnostics()


def _symbol_master_freshness_step() -> None:
    # SM-AUTO — self-healing Symbol Master: if the active master outlived its weekly
    # contracts (weekly roll passed → expiry resolution degrades to monthly-only),
    # refresh it in the background via the existing refresh pipeline and hot-reload
    # the cache. Guarded (never while an engine runs), throttled, fail-closed —
    # boot never blocks on the download.
    import asyncio as _asyncio
    from app.services.symbol_master_autorefresh import maybe_auto_refresh
    _asyncio.get_running_loop().create_task(maybe_auto_refresh("STARTUP"))


async def _token_refresh_step() -> None:
    from app.models import fyers_model as fm
    if fm.is_token_expired() is True:
        refreshed = await fm.ensure_fresh_token()
        if not refreshed:
            logger.warning(
                f"FYERS_TOKEN_AUTO_REFRESH | expired token could not be refreshed "
                f"({fm._refresh_last_error}) — manual Fyers login required"
            )


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialize SQLite database on startup (NOT wrapped: a failed DB init must
    # block boot — unchanged behavior).
    await init_db()
    await ensure_manual_trades_table()
    await _startup_step("AI_SCHEMA_STARTUP", _ai_schema_step)
    await _startup_step("STRADDLE_REPORT_SCHEMA_STARTUP", _straddle_report_schema_step)
    await _startup_step("OPENING_MOVE_SCHEMA_STARTUP", _opening_move_schema_step)
    # Token auto-refresh FIRST: everything below (reconciliation, recovery,
    # scheduler) talks to the broker, and both 2026-07-10/07-13 market opens
    # died on an expired token. With a stored refresh_token + FYERS_PIN this
    # mints a fresh access token at boot; without them it logs and moves on.
    await _startup_step("FYERS_TOKEN_AUTO_REFRESH", _token_refresh_step)
    # Fail-open for boot, fail-closed for trading — order is load-bearing:
    # daily reset MUST precede the recovery scan and reconciliation.
    await _startup_step("LIVE_DAILY_RESET", _daily_reset_step)
    await _startup_step("LIVE_RECOVERY_SCAN_STARTUP", _recovery_scan_step)
    await _startup_step("LIVE_STARTUP_RECON", _live_startup_recon_step)
    await _startup_step("AUTO_SCHEDULER_STARTUP", _scheduler_step)
    await _startup_step("LIVE_ORDER_POLLER_STARTUP", _order_poller_step)
    await _startup_step("RUNTIME_DIAGNOSTICS_STARTUP", _diagnostics_step)
    await _startup_step("SYMBOL_MASTER_FRESHNESS", _symbol_master_freshness_step)
    await _startup_step("AI_SCHEDULER_STARTUP", _ai_scheduler_step)
    await _startup_step("OPENING_MOVE_SCHEDULER_STARTUP", _opening_move_scheduler_step)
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
    try:
        from app.ai_intel.scheduler import stop_scheduler as stop_ai_scheduler
        await stop_ai_scheduler()
    except Exception:
        pass
    try:
        from app.services.opening_move_scheduler import stop_scheduler as stop_om_scheduler
        await stop_om_scheduler()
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

# Mount order is preserved exactly — route resolution order can matter for
# overlapping paths. Add new routers at the end unless overlap requires otherwise.
ROUTERS: list[tuple[Any, dict[str, Any]]] = [
    (auth_router, {"prefix": "/auth"}),
    (api_router, {"prefix": "/api/v1"}),
    (strategy_router, {}),
    (ai_analysis_router, {"prefix": "/api/v1/ai-analysis", "tags": ["AI Analysis"]}),
    (manual_trade_router, {}),
    (mtm_router, {}),
    (market_data_health_router, {}),
    (broker_readiness_router, {}),
    (live_readiness_router, {}),
    (live_reconciliation_router, {}),
    (live_risk_router, {}),
    (live_capability_router, {}),
    (system_info_router, {}),
    (live_execution_arm_router, {}),
    (c6_validation_router, {}),
    (live_execution_mode_router, {}),
    (broker_account_router, {}),
    (symbol_validate_router, {}),
    (auto_strike_router, {}),
    (symbol_master_health_router, {}),
    (market_session_router, {}),
    (market_quotes_router, {}),
    (backtest_router, {}),
    (automation_router, {}),
    (ai_intel_router, {}),
    (opening_move_router, {}),
]
for _router, _kwargs in ROUTERS:
    app.include_router(_router, **_kwargs)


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

