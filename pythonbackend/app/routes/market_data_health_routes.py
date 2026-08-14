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


def _first_tick(ltp: float | None, ltt_epoch: int) -> dict[str, Any] | None:
    """First-session-tick view {ltp, at} from StrikeState fields; None when no tick yet."""
    if ltp is None:
        return None
    at: str | None = None
    if ltt_epoch:
        try:
            at = datetime.fromtimestamp(ltt_epoch, IST).isoformat()
        except Exception:
            at = None
    return {"ltp": ltp, "at": at}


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
    # engineRunning is the runner's actual engine state — NOT mere runner-object
    # existence. This mirrors /strategy/status, which sources engineRunning from
    # runner.get_status() → get_state_summary() → state.engine_running. A stopped
    # runner object lingering in the registry must report engineRunning=false.
    # WS-connected / tickFeed-usable / marketDataArmed remain separate dimensions below.
    engine_running = bool(runner is not None and runner.state.engine_running)
    warnings: list[str] = []

    # ── WS section ────────────────────────────────────────────────────────────
    # Single handshake-truth authority, fail-closed: a handle that cannot be probed
    # is not evidence of a live feed. Assuming connected here hid a dead socket
    # behind a green health response (RCA 2026-08-14).
    ws_connected = runner._ws_is_connected() if runner is not None else False

    ws_last_connect_at = runner._ws_last_connect_at if runner else None
    ws_last_disconnect_at = runner._ws_last_disconnect_at if runner else None
    ws_last_error = runner._ws_last_error if runner else None
    subscribed_symbols: list[str] = runner._ws_subscribed_symbols if runner else []

    if engine_running and not ws_connected:
        warnings.append("WS_NOT_CONNECTED")
    if engine_running and ws_last_connect_at is None and ws_last_disconnect_at is None:
        warnings.append("WS_CONNECTION_UNKNOWN")
    if engine_running and ws_last_error:
        warnings.append("WS_ERROR")

    # Backend-owned reconnect/watchdog evidence (Part C/D)
    ws_reconnect_count = getattr(runner, "_ws_reconnect_count", 0) if runner else 0
    ws_last_reconnect_at = getattr(runner, "_ws_last_reconnect_at", None) if runner else None
    ws_last_reconnect_reason = getattr(runner, "_ws_last_reconnect_reason", None) if runner else None

    # ── Fyers token status (local JWT decode — no network) ───────────────────
    # 2026-07-13 P0: an expired token kills WS token-exchange AND REST silently.
    # This block makes "login required" visible in one glance, engine or not.
    token_expiry = fm.get_token_expiry()
    token_expired = fm.is_token_expired()
    token_status = {
        "present": bool(fm._access_token),
        "expired": token_expired,          # true/false, or null when undecodable
        "expiresAt": token_expiry.isoformat() if token_expiry else None,
        # Refresh-token self-heal capability (no secret values).
        **fm.refresh_capability(),
    }
    if token_expired is True:
        warnings.append("FYERS_TOKEN_EXPIRED")

    # ── Subscriptions: expected vs subscribed ─────────────────────────────────
    cfg = None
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

    # ── Backend-owned tick-feed usability truth (do NOT trust ws.connected alone) ──
    feed = runner.tick_feed_status() if runner else None
    tick_feed_usable = bool(feed["usable"]) if feed else False
    worst_tick_age_sec = feed["worst_tick_age_sec"] if feed else None
    subscribed_stale = feed["stale_symbols"] if feed else []
    all_symbols_stale = bool(feed["all_stale"]) if feed else False

    if engine_running and feed and subscribed_stale:
        warnings.append("TICK_FEED_STALE")
    if engine_running and all_symbols_stale:
        warnings.append("ALL_SYMBOLS_STALE")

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
        _today_str = datetime.now(IST).strftime("%Y-%m-%d")
        for label, strike in runner.strikes.items():
            # LIVE-26 — persisted truth: does today's strike_state DB row already
            # hold a confirmed day_open? Read-only, best-effort (never breaks health).
            persisted: bool | None = None
            try:
                from db.models import load_strike_state_json
                _row = await load_strike_state_json(strike.strike_price, _today_str)
                persisted = bool(_row and _row.get("dayOpen") is not None
                                 and _row.get("dayOpenConfirmed"))
            except Exception:
                persisted = None
            open_anchor_per_strike.append({
                "label": label.value,
                "strike": strike.strike_price,
                "open": strike.day_open,
                "openReliable": strike.day_open_confirmed,
                "dayOpenSource": strike.day_open_source,
                "dayOpenTimestamp": strike.day_open_timestamp,
                "dayOpenConfirmed": strike.day_open_confirmed,
                "dayOpenMismatch": strike.day_open_mismatch,
                "ceFirstTick": _first_tick(strike.ce_first_session_ltp, strike.ce_first_session_ltt),
                "peFirstTick": _first_tick(strike.pe_first_session_ltp, strike.pe_first_session_ltt),
                "persisted": persisted,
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

    # Tick feed unusable during an open session is the honest "not a live feed" signal,
    # independent of whether the SDK socket claims connected.
    if engine_running and is_session_open and not is_holiday and not tick_feed_usable:
        warnings.append("TICK_FEED_UNUSABLE")

    # ── Market-open entry section (LIVE-26) ──────────────────────────────────
    # Read-only VIEW of the LIVE-25 MarketOpenEntryService state: config arming,
    # the service's own timing constants, per-strike session-tick validity, and
    # the terminal decision it recorded in runner._moe_runtime. No timing or
    # entry logic is re-implemented here — parse_start_time and the wait bound
    # are imported from the service (single owner).
    market_open_entry: dict[str, Any] | None = None
    try:
        from datetime import timedelta
        from app.strategy.market_open_entry_service import (
            MARKET_OPEN_TICK_WAIT_SEC, parse_start_time,
        )
        moe_decisions: dict[str, Any] = {}
        if runner is not None:
            _rt = getattr(runner, "_moe_runtime", None) or {}
            if _rt.get("date") == now_ist.strftime("%Y-%m-%d"):
                moe_decisions = _rt.get("decisions", {}) or {}
        sides: list[dict[str, Any]] = []
        for side_name, leg in (("SHORT", cfg.short if cfg else None),
                               ("LONG", cfg.long if cfg else None)):
            side_enabled = bool(leg is not None
                                and getattr(leg, "enabled", False)
                                and getattr(leg, "ignore_logic", False))
            start_time_str = getattr(leg, "start_time", None) if leg else None
            start_dt = parse_start_time(now_ist, start_time_str)
            deadline = (start_dt + timedelta(seconds=MARKET_OPEN_TICK_WAIT_SEC)
                        if start_dt else None)
            per_strike: list[dict[str, Any]] = []
            if side_enabled and runner is not None:
                for label, strike in runner.strikes.items():
                    decision = moe_decisions.get(f"{label.value}:{side_name}")
                    if decision:
                        state = {"ENTER": "COMPLETED", "EXPIRED": "TIMEOUT"}.get(
                            decision["outcome"], decision["outcome"])
                    elif strike.forced_entry_used:
                        state = "COMPLETED"
                        decision = {"outcome": "USED", "entryPrice": None, "at": None,
                                    "detail": "forced_entry_used=True (fired before this "
                                              "process started or restored on restart)"}
                    elif start_dt is None:
                        state = "INVALID_START_TIME"
                    elif now_ist < start_dt:
                        state = "WAITING_START"
                    elif deadline is not None and now_ist > deadline:
                        state = "TIMEOUT"  # expires loudly on the next tick
                    elif strike.ce_session_tick_valid and strike.pe_session_tick_valid:
                        state = "READY"    # executes on the next fresh tick
                    elif not strike.ce_session_tick_valid and not strike.pe_session_tick_valid:
                        state = "WAITING_CE_PE"
                    elif not strike.ce_session_tick_valid:
                        state = "WAITING_CE"
                    else:
                        state = "WAITING_PE"
                    per_strike.append({
                        "label": label.value,
                        "strike": strike.strike_price,
                        "state": state,
                        "ceFirstTick": _first_tick(strike.ce_first_session_ltp,
                                                   strike.ce_first_session_ltt),
                        "peFirstTick": _first_tick(strike.pe_first_session_ltp,
                                                   strike.pe_first_session_ltt),
                        "decision": decision,
                    })
            sides.append({
                "side": side_name,
                "enabled": side_enabled,
                "configuredStartTime": start_time_str,
                "deadline": deadline.isoformat() if deadline else None,
                "perStrike": per_strike,
            })
        market_open_entry = {
            "enabled": any(s["enabled"] for s in sides),
            "waitSec": MARKET_OPEN_TICK_WAIT_SEC,
            "sides": sides,
        }
    except Exception:
        market_open_entry = None

    # ── Overall status ────────────────────────────────────────────────────────
    if not engine_running:
        overall_status = "UNKNOWN"
    elif not ws_connected:
        overall_status = "DEGRADED"
    elif fm._history_429_exhausted_count_today > 0:
        overall_status = "BLOCKED"
    elif stale_symbols or tick_is_stale or (is_session_open and not tick_feed_usable):
        # Stale ticks (or a connected-but-unusable feed during an open session) is never "healthy".
        overall_status = "STALE"
    elif missing_symbols:
        overall_status = "DEGRADED"
    else:
        overall_status = "OK"

    from app.services import raw_capture as _raw_capture

    return {
        "status": "success",
        "data": {
            "index": idx.value,
            "engineRunning": engine_running,
            "overallStatus": overall_status,
            # Phase 2A — read-only raw-capture observability (RAW_CAPTURE flag; default off)
            "rawCapture": _raw_capture.status(),
            "marketCalendar": {
                "isSessionOpen": is_session_open,
                "isHoliday": is_holiday,
            },
            "ws": {
                "connected": ws_connected,
                "usable": tick_feed_usable,   # connected AND fresh ticks AND no unresolved error
                "lastConnectAt": _iso(ws_last_connect_at),
                "lastDisconnectAt": _iso(ws_last_disconnect_at),
                "lastError": ws_last_error,
                "subscribedCount": len(subscribed_symbols),
                "reconnectCount": ws_reconnect_count,
                "lastReconnectAt": _iso(ws_last_reconnect_at),
                "lastReconnectReason": ws_last_reconnect_reason,
                # WS-pipeline counters (cumulative per process): framesReceived is
                # incremented before any filtering, so framesReceived=0 while
                # connected means the socket delivers nothing (vs frames arriving
                # but being filtered/dropped before the tick cache).
                "framesReceived": getattr(runner, "_ws_frames_received", 0) if runner else 0,
                "framesFiltered": getattr(runner, "_ws_frames_filtered", 0) if runner else 0,
                "enqueueErrorCount": getattr(runner, "_ws_enqueue_error_count", 0) if runner else 0,
            },
            "tokenStatus": token_status,
            "tickFeed": {
                "usable": tick_feed_usable,
                "worstTickAgeSec": worst_tick_age_sec,
                "allSymbolsStale": all_symbols_stale,
                "subscribedStaleSymbols": subscribed_stale,
            },
            # Phase B4 — split readiness (read-only observability; no behavior change)
            "readiness": {
                "marketDataArmed": bool(getattr(runner, "_market_data_armed", False)) if runner else False,
                "strategyWarmingUp": bool(runner.state.is_warming_up) if runner else False,
                "strategyWarmupReady": bool(runner.state.is_ready_for_market) if runner else False,
                "readyForNormalSignals": bool(
                    runner
                    and getattr(runner, "_market_data_armed", False)
                    and runner.state.is_ready_for_market
                ),
                "readyForIgnoreLogic": bool(
                    runner
                    and getattr(runner, "_market_data_armed", False)
                    and is_session_open
                    and not is_holiday
                ),
                "marketSessionOpen": is_session_open,
                "marketHoliday": is_holiday,
                "note": (
                    "Normal signal entries require BOTH market-data armed AND strategy warmup ready. "
                    "Ignore Logic / 09:15 OPEN capture require market-data armed + session open + "
                    "per-strike tick/risk gates (evaluated at tick time, not summarised here)."
                ),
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
                "worstTickAgeSec": worst_tick_age_sec,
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
            "marketOpenEntry": market_open_entry,
            "warnings": warnings,
        },
    }
