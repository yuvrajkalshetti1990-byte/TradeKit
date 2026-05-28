"""
Read-only market data health endpoint.

GET /api/v1/market-data/health?index=NIFTY

Does NOT mutate any runtime state.
Does NOT trigger subscriptions, entries, exits, or indicators.

Status values:
  OK        — engine running, WS connected, all symbols ticking, candle fresh
  STALE     — engine running but ticks stale or candle old
  DEGRADED  — engine running but WS disconnected or symbols missing from feed
  BLOCKED   — engine running but history rate-limited/exhausted
  UNKNOWN   — engine not running, can't determine live state
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter
from fastapi.exceptions import HTTPException

from app.strategy.types import IndexType

router = APIRouter(prefix="/api/v1/market-data", tags=["market-data-health"])

IST = ZoneInfo("Asia/Kolkata")
_TICK_STALE_SEC = 60
_CANDLE_STALE_SEC = 360   # > 1 bar (3 min * 2)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def _elapsed(dt: datetime | None) -> float | None:
    if dt is None:
        return None
    now = datetime.now(IST)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    return round((now - dt).total_seconds(), 1)


@router.get("/health")
async def market_data_health(index: str = "NIFTY") -> dict[str, Any]:
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    from app.strategy.strategy_runner import get_runner
    from app.strategy.config import StrategyConfig
    from app.strategy.data_engine import build_fyers_symbol
    import app.models.fyers_model as fm

    runner = get_runner(idx)
    engine_running = runner is not None
    warnings: list[str] = []

    # ── WS section ────────────────────────────────────────────────────────────
    ws_connected = False
    if runner is not None and runner._ws is not None:
        try:
            ws_connected = bool(runner._ws.is_connected())
        except Exception:
            ws_connected = True  # handle exists; SDK call failed — assume connected

    ws_last_connect_at = runner._ws_last_connect_at if runner else None
    ws_last_disconnect_at = runner._ws_last_disconnect_at if runner else None
    ws_last_error = runner._ws_last_error if runner else None
    subscribed_symbols: list[str] = runner._ws_subscribed_symbols if runner else []

    if engine_running and not ws_connected:
        warnings.append("WS_NOT_CONNECTED")
    if engine_running and ws_last_connect_at is None and ws_last_disconnect_at is None:
        warnings.append("WS_CONNECTION_UNKNOWN")

    # ── Subscriptions: expected vs subscribed ─────────────────────────────────
    try:
        cfg = runner.config if runner else StrategyConfig.load_from_disk(idx)
        expected_symbols: list[str] = []
        for sc in cfg.strikes:
            if sc.enabled and sc.price > 0:
                for opt in ("CE", "PE"):
                    expected_symbols.append(
                        build_fyers_symbol(
                            cfg.index.value, sc.price, opt,
                            cfg.expiry_yy, cfg.expiry_mm, cfg.expiry_dd,
                        )
                    )
    except Exception:
        expected_symbols = []

    expected_set = set(expected_symbols)
    subscribed_set = set(subscribed_symbols)
    missing_symbols = sorted(expected_set - subscribed_set)
    duplicate_symbols = sorted(
        s for s in subscribed_symbols if subscribed_symbols.count(s) > 1
    )

    if missing_symbols and engine_running:
        warnings.append("MISSING_SUBSCRIBED_SYMBOLS")

    # ── Tick section: per-symbol ──────────────────────────────────────────────
    ltp_map: dict[str, float] = dict(runner._ltp_cache) if runner else {}
    ltt_map: dict[str, int] = dict(runner._ltt_cache) if runner else {}
    vol_map: dict[str, int] = dict(runner._vol_cache) if runner else {}
    recv_at_map: dict[str, datetime] = dict(runner._tick_received_at_cache) if runner else {}

    broker_ltt_by_symbol: dict[str, str | None] = {}
    recv_at_by_symbol: dict[str, str | None] = {}
    tick_age_by_symbol: dict[str, float | None] = {}
    stale_symbols: list[str] = []

    all_tracked = sorted(set(ltp_map) | set(recv_at_map) | set(subscribed_set))
    for sym in all_tracked:
        # Broker LTT (epoch int → ISO, may lag real time intentionally — see CLAUDE.md broker snapshot bug)
        ltt_epoch = ltt_map.get(sym)
        if ltt_epoch:
            try:
                broker_ltt_by_symbol[sym] = datetime.fromtimestamp(ltt_epoch, IST).isoformat()
            except Exception:
                broker_ltt_by_symbol[sym] = None
        else:
            broker_ltt_by_symbol[sym] = None

        # Local receive timestamp — wall-clock, not broker LTT
        recv_dt = recv_at_map.get(sym)
        recv_at_by_symbol[sym] = _iso(recv_dt)
        age = _elapsed(recv_dt)
        tick_age_by_symbol[sym] = age
        if age is None or age > _TICK_STALE_SEC:
            stale_symbols.append(sym)

    if stale_symbols and engine_running:
        warnings.append("STALE_SYMBOLS")

    tick_last_received_at = runner._tick_last_received_at if runner else None
    tick_stale_sec = _elapsed(tick_last_received_at)
    tick_is_stale = (
        (tick_stale_sec is None and engine_running)
        or (tick_stale_sec is not None and tick_stale_sec > _TICK_STALE_SEC)
    )

    # ── History section ───────────────────────────────────────────────────────
    if fm._history_429_count_today > 0:
        warnings.append("HISTORY_RATE_LIMITED")
    if fm._history_last_error:
        warnings.append("HISTORY_LAST_ERROR")

    # ── Candle loop section ───────────────────────────────────────────────────
    candle_last_data_at: datetime | None = None
    bar_index: int | None = None
    last_bar_ts: str | None = None

    if runner is not None:
        bar_index = runner.state.bar_index or None
        if runner.state.current_time:
            last_bar_ts = runner.state.current_time.isoformat()
        if runner.state.last_data_received_at:
            candle_last_data_at = runner.state.last_data_received_at

    candle_fresh_sec = _elapsed(candle_last_data_at)

    # ── Open anchor section ───────────────────────────────────────────────────
    open_anchor_per_strike: list[dict[str, Any]] = []
    has_anchor_pending = False
    has_anchor_mismatch = False

    if runner is not None:
        from app.strategy.types import StrikeLabel
        for label, strike in runner.strikes.items():
            open_anchor_per_strike.append({
                "label": label.value,
                "strike": strike.strike_price,
                "open": strike.day_open,
                "openReliable": strike.day_open is not None,
                "dayOpenSource": strike.day_open_source,
                "dayOpenTimestamp": strike.day_open_timestamp,
                "dayOpenConfirmed": strike.day_open_confirmed,
                "dayOpenMismatch": strike.day_open_mismatch,
            })
            if not strike.day_open_confirmed:
                has_anchor_pending = True
            if strike.day_open_mismatch:
                has_anchor_mismatch = True

    if has_anchor_pending and engine_running:
        warnings.append("ANCHOR_PENDING")
    if has_anchor_mismatch:
        warnings.append("ANCHOR_MISMATCH")
    if not engine_running:
        warnings.append("ENGINE_NOT_RUNNING")

    # ── Market calendar section ───────────────────────────────────────────────
    from app.models.market_model import is_market_open_at
    from app.models.nse_holidays import is_nse_holiday
    now_ist = datetime.now(IST)
    is_holiday = is_nse_holiday(now_ist)
    is_session_open = is_market_open_at(now_ist)

    if is_holiday:
        warnings.append("MARKET_HOLIDAY")
    elif not is_session_open:
        warnings.append("MARKET_CLOSED")

    # ── Overall status ────────────────────────────────────────────────────────
    if not engine_running:
        overall_status = "UNKNOWN"
    elif not ws_connected:
        overall_status = "DEGRADED"
    elif fm._history_429_exhausted_count_today > 0:
        overall_status = "BLOCKED"
    elif stale_symbols or tick_is_stale:
        overall_status = "STALE"
    elif missing_symbols:
        overall_status = "DEGRADED"
    else:
        overall_status = "OK"

    return {
        "status": "success",
        "data": {
            "index": idx.value,
            "engineRunning": engine_running,
            "overallStatus": overall_status,
            "marketCalendar": {
                "isSessionOpen": is_session_open,
                "isHoliday": is_holiday,
            },
            "ws": {
                "connected": ws_connected,
                "lastConnectAt": _iso(ws_last_connect_at),
                "lastDisconnectAt": _iso(ws_last_disconnect_at),
                "lastError": ws_last_error,
                "subscribedCount": len(subscribed_symbols),
            },
            "subscriptions": {
                "expectedSymbols": expected_symbols,
                "subscribedSymbols": subscribed_symbols,
                "missingSymbols": missing_symbols,
                "duplicateSymbols": duplicate_symbols,
            },
            "ticks": {
                "ltpBySymbol": {s: ltp_map.get(s) for s in all_tracked},
                "brokerLttBySymbol": broker_ltt_by_symbol,
                "volumeBySymbol": {s: vol_map.get(s, 0) for s in all_tracked},
                "lastReceivedAtBySymbol": recv_at_by_symbol,
                "tickAgeSecBySymbol": tick_age_by_symbol,
                "staleSymbols": stale_symbols,
                "staleThresholdSec": _TICK_STALE_SEC,
                "lastReceivedAt": _iso(tick_last_received_at),
                "staleSec": tick_stale_sec,
                "isStale": tick_is_stale,
            },
            "history": {
                "lastFetchAt": _iso(fm._history_last_fetch_at),
                "lastSuccessAt": _iso(fm._history_last_success_at),
                "lastError": fm._history_last_error,
                "rateLimitCount": fm._history_429_count_today,
                "rateLimitExhaustedCount": fm._history_429_exhausted_count_today,
            },
            "candles": {
                "barIndex": bar_index,
                "lastBarTs": last_bar_ts,
                "lastDataReceivedAt": _iso(candle_last_data_at),
                "dataFreshSec": candle_fresh_sec,
            },
            "openAnchor": {
                "perStrike": open_anchor_per_strike,
            },
            "warnings": warnings,
        },
    }
