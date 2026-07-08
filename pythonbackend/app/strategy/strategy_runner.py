"""
Strategy Runner — Pine Script parity execution engine.

Processes candles bar-by-bar with per-strike sequential processing:
    For each bar:
        For each strike (S1→S5):
            1. Short exit check
            2. Short entry check
            3. Long exit check
            4. Long entry check

This preserves Pine Script's deterministic execution order where
state transitions, counters, and P&L banking within a single bar
depend on sequential processing.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.strategy.config import StrategyConfig
from app.strategy.constants import (
    MARKET_OPEN_HOUR,
    MARKET_OPEN_MINUTE,
    INDICATOR_LENGTH,
    get_index_config,
)
from app.strategy.directional_state import DirectionalEngine
from app.strategy.entry_engine import can_enter_short, can_enter_long, is_in_session, can_long_start, can_short_start
from app.strategy.exit_engine import check_short_exit, check_long_exit
from app.strategy.data_engine import fetch_all_strikes, fetch_strike_candles, StrikeCandleSet, _is_on_grid
from app.strategy.indicators import compute_all_indicators, get_latest_snapshot, get_snapshot_at
from app.strategy.regime_engine import (
    classify_ind_reg,
    classify_indicator_regime,
    classify_price_regime,
    classify_trade_type,
)
from app.runtime import registry as runtime_registry
from app.strategy.signal_engine import proc_signal, BarData, SignalResult
from app.strategy.strike_state import StrikeState, PINE_LABEL_MAP
from app.strategy.manual_price_resolver import resolve_manual_ltp
from app.strategy.trade_state import (
    close_trade,
    create_trade,
    ensure_daily_counters,
    get_state_summary,
    record_trade_entry,
    record_trade_exit,
    update_floating_pnl,
)
from app.models.market_model import is_trading_session
from app.strategy.types import (
    ExitReason,
    IndicatorSnapshot,
    IndexType,
    OptionType,
    RegimeState,
    SignalType,
    StrikeLabel,
    StrategyState,
    TradeDirection,
    TradeSource,
    TradeState,
)
from app.strategy.alert_engine import AlertEngine
from app.strategy.broker_adapters import get_broker_adapter
from app.strategy.hashing import (
    compute_execution_hash,
    get_strategy_state_snapshot
)
from db.models import load_active_trades, load_strategy_state, save_execution_hash
from db.database import init_db

MARKET_TZ = ZoneInfo("Asia/Kolkata")
logger = logging.getLogger(__name__)

_SCOPE_SLOTS = ("s1", "s2", "s3", "s4", "s5")


def _configured_scope_labels(leg: Any) -> str:
    """Human-readable list of selected scope labels for a leg, e.g. 'S3' or 'S2,S4'."""
    return ",".join(s.upper() for s in _SCOPE_SLOTS if getattr(leg.scope, s, False)) or "NONE"


def is_label_allowed_for_direction(label_value: str, is_long: bool, config: Any) -> tuple[bool, str]:
    """Generic, label-agnostic strategy-scope gate.

    Returns (allowed, configured_scope_str). SHORT entries consult the SHORT leg
    scope only; LONG entries consult the LONG leg scope only — they never read each
    other's scope. When a leg's restrict_scope is True (the default and the meaning
    of selecting specific strikes), an entry is allowed ONLY if its label is in that
    leg's selected scope. When restrict_scope is False the leg is unrestricted by
    config and scope is not enforced (the user's explicit setting).

    This is the single source of truth used by the final pre-create guard in
    _execute_entry, so no S1..S5 label can create a trade outside its selected scope
    via ANY entry path (signal, forced/timed/ignore, backfill, or direct).
    """
    leg = config.long if is_long else config.short
    if not getattr(leg, "restrict_scope", True):
        return True, "UNRESTRICTED"
    return bool(leg.scope.is_in_scope(label_value)), _configured_scope_labels(leg)

# Ordered list of strike labels — processing order matches Pine Script
STRIKE_ORDER = [StrikeLabel.S1, StrikeLabel.S2, StrikeLabel.S3, StrikeLabel.S4, StrikeLabel.S5]

# 7s grace window around configured start time; prevents late-session ignore-logic bypass entries.
TIMED_ENTRY_WINDOW_SECONDS: int = 7

# Stale-tick WS reconnect/resubscribe watchdog (Part C). Health-only — does NOT alter
# candle/signal/exit logic; it only restores the live tick feed when it goes dead.
TICK_STALE_WARN_SEC: int = 30          # per-symbol "stale" warning threshold (matches health endpoint)
WS_RECONNECT_STALE_SEC: int = 120      # all/majority subscribed stale beyond this → reconnect
WS_RECONNECT_COOLDOWN_SEC: int = 120   # minimum gap between reconnect attempts (anti-spam)

# Phase 1 hard tick-freshness TRADING gate (fail-closed freeze, NOT engine halt).
# Distinct from the health/watchdog thresholds above: when a strike's CE/PE tick is
# older than this, the runner FREEZES trading on that strike (no live entry, no tick
# exit, no forced entry) and marks its floating MTM untrusted — but keeps the engine
# alive so the watchdog can restore the feed. Hardcoded by approval (no config field
# in Phase 1). Thresholds: warn=30s, trade-block=60s, reconnect=120s, global block on
# all-subscribed-stale.
TICK_TRADE_BLOCK_SEC: int = 60         # CE or PE tick older than this → freeze trading for that strike


def _is_within_timed_entry_window(
    now: datetime,
    start_time_str: str,
    window_seconds: int = TIMED_ENTRY_WINDOW_SECONDS,
) -> bool:
    """Return True only when *now* is at-or-after start_time_str and within
    window_seconds of it.  Used exclusively to gate the ignore_logic bypass path;
    normal signal entries are unaffected."""
    ist = now.astimezone(MARKET_TZ) if now.tzinfo else now
    clean = start_time_str.replace(":", "")
    start_h, start_m = (int(clean[:2]), int(clean[2:4])) if len(clean) >= 4 else (9, 15)
    now_secs = ist.hour * 3600 + ist.minute * 60 + ist.second
    start_secs = start_h * 3600 + start_m * 60
    return start_secs <= now_secs <= start_secs + window_seconds


def _make_mtm_default_state() -> dict[str, Any]:
    """Return a blank scoped MTM state dict for a new session."""
    return {
        "session_date": "",
        "scopes": {
            "account":  {"highest_mtm": 0.0, "active_stop": None, "halted": False, "halt_reason": None, "halt_time": None},
            "strategy": {"highest_mtm": 0.0, "active_stop": None, "halted": False, "halt_reason": None, "halt_time": None},
            "manual":   {"highest_mtm": 0.0, "active_stop": None, "halted": False, "halt_reason": None, "halt_time": None},
        },
    }


def _trailing_closed_loss_streak(trades_desc: list[dict]) -> int:
    """Count trailing consecutive CLOSED losing trades from a most-recent-first list.

    Pure function (no DB/clock) so the consecutive-loss kill switch is unit-testable.

    Rules:
      - Input must be ordered most-recent-first (entry_time DESC).
      - Only CLOSED trades carry a realized result. Active/open trades are skipped
        (their realized P&L is not yet known) — they neither extend nor reset the streak.
      - A CLOSED trade with realized_pnl < 0 extends the streak; the first
        win/breakeven CLOSED trade ends it.

    The caller is responsible for scoping `trades_desc` to the current IST trading
    day — this helper does no date filtering.
    """
    streak = 0
    for t in trades_desc:
        if (t.get("status") or "").upper() != "CLOSED":
            continue  # active/open trade — no realized P&L yet, ignore
        if (t.get("realized_pnl") or 0) < 0:
            streak += 1
        else:
            break  # most recent realized result is a win/breakeven — streak ends
    return streak


class StrategyRunner:
    """
    Main strategy execution engine with per-strike state machines.
    """

    def __init__(self, config: StrategyConfig) -> None:
        self.config = config
        self.index_name = config.index.value
        # Runtime config scope sync guard. Validated ONLY at engine start and after
        # hot reload (never per tick/candle). Entry path reads the cached boolean.
        # Optimistic default; _validate_config_scope_fingerprint() sets the truth.
        self._runtime_config_scope_valid: bool = True
        self._runtime_config_scope_reason: str = "OK"
        self.state = StrategyState(index=config.index)
        self.state.account.initial_capital = config.initial_capital
        self.state.account.current_capital = config.initial_capital
        self.directional_engine = DirectionalEngine()
        self._task: asyncio.Task[None] | None = None
        self._tick_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

        # WebSocket transport
        self._ws = None                              # FyersDataSocket instance
        self._ltp_cache: dict[str, float] = {}      # sym → latest LTP from WS
        self._ltt_cache: dict[str, int] = {}         # sym → last_traded_time (epoch seconds) from WS full-data mode
        self._vol_cache: dict[str, int] = {}         # sym → vol_traded_today from WS full-data mode; >0 proves a real market trade
        self._tick_queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=100)  # WS → asyncio bridge; bounded so latest tick wins
        self._dropped_tick_count: int = 0
        self._time_exit_latencies: list[float] = []

        # Health tracking (read-only; no behavior change)
        self._ws_last_connect_at: datetime | None = None
        self._ws_last_disconnect_at: datetime | None = None
        self._ws_last_error: str | None = None
        self._ws_subscribed_count: int = 0
        self._ws_subscribed_symbols: list[str] = []
        self._tick_last_received_at: datetime | None = None
        self._tick_received_at_cache: dict[str, datetime] = {}
        # Phase 1 tick-freshness gate: True only when the floating MTM/P&L shown to the
        # UI is backed by FRESH ticks for all strikes with active positions. Set False
        # by the tick loop whenever any position's strike is stale. Read-only display
        # flag — never gates strategy math.
        self.mtm_trusted: bool = True
        # Stale-tick reconnect/resubscribe watchdog state
        self._ws_reconnect_count: int = 0
        self._ws_last_reconnect_at: datetime | None = None
        self._ws_last_reconnect_reason: str | None = None
        self._ws_reconnecting: bool = False
        self._ws_last_reconnect_attempt_at: datetime | None = None
        # Provisional 09:15 anchor diagnostic — once-per-strike-per-session log gate
        self._prov_anchor_logged: set[StrikeLabel] = set()
        # Phase B1 — startup timing. Set at start() entry; cleared after READY_FOR_MARKET_TRUE.
        # `_log_startup_timing()` is a no-op when this is None, so post-startup events (e.g. a
        # WS reconnect that re-enters _start_ws) never spam STARTUP_TIMING lines.
        self._startup_t0: float | None = None
        # Phase B3 — split readiness. `_market_data_armed` means WS is subscribed and the
        # tick path is allowed to update caches + capture 09:15 OPEN + fire ignore-logic
        # forced entries. It is INDEPENDENT of `state.is_warming_up` / `state.is_ready_for_market`,
        # which now strictly mean "strategy warmup complete" (indicators seeded — required
        # for normal indicator-based signal entries via _process_bar's signal_ready check).
        # After hot reload, _market_data_armed flips True the moment _start_ws() succeeds —
        # well before backfill completes — so 09:15 OPEN capture and Ignore Logic timed
        # entries are not gated behind warmup.
        self._market_data_armed: bool = False
        self._index_config = get_index_config(config.index)
        self.broker_adapter = get_broker_adapter(self.config.broker, self.config)
        self.alert_engine = AlertEngine()

        # Phase 2 adapter boundary: live WS + quote calls route through this adapter.
        # WS callbacks, caches, and tick queue remain runner-owned — see fyers_adapter.py.
        from app.adapters.fyers_adapter import FyersMarketDataAdapter
        self._market_data_adapter = FyersMarketDataAdapter()

        # Phase 4 adapter boundary: the strategy Book route (strategy_routes.py) calls
        # paper_execution_adapter.square_off(), which delegates to runner.book_trade()
        # unchanged and returns OrderResult.raw (the original dict) for response parity.
        # MTM square-off still calls book_trade() directly via _mtm_squareoff_scope().
        from app.adapters.paper_adapter import PaperExecutionAdapter
        self.paper_execution_adapter = PaperExecutionAdapter()
        self.paper_execution_adapter.set_runner(self)

        # Execution-mode dispatch boundary. PAPER delegates straight through to the
        # PaperExecutionAdapter above (byte-identical); LIVE routes through the
        # readiness-gated, fail-closed guarded boundary (dormant — never sends
        # today). The runner imports ONLY this service, never a broker send adapter.
        from app.services.execution_service import ExecutionService
        self.execution_service = ExecutionService(self)

        # Per-strike state machines — the core Pine Script parity structure
        self.strikes: dict[StrikeLabel, StrikeState] = {}
        self._strike_buffers: dict[StrikeLabel, list[dict[str, Any]]] = {}
        self._bars_since_cross: dict[StrikeLabel, int] = {}

        # --- Hardening & Parity Buffers ---
        self._finalized_ohlc: dict[tuple[StrikeLabel, str], dict] = {}
        self._execution_hashes: list[dict[str, Any]] = []
        
        # Shadow Audit Memory Buffers (Daily)
        self._daily_missed_candles = 0
        self._daily_drift_events = 0
        self._daily_breaches = []

        # MTM protection runtime state (backend-owned, no UI poll required)
        # Keyed by scope: "account" | "strategy" | "manual"
        self._mtm_halted: dict[str, bool] = {"account": False, "strategy": False, "manual": False}
        self._mtm_state: dict[str, Any] = _make_mtm_default_state()
        # Server-side time-exit lifecycle lock (deliberate Pine-parity deviation,
        # acceptance-layer only). Holds {"SHORT","LONG"} once TIME_EXIT has fired
        # this session — blocks re-entry for that direction. Cleared in day_reset().
        self._time_exit_fired: set[str] = set()
        self._mtm_manual_active_cache: list[dict[str, Any]] = []
        self._mtm_manual_realized_cache: float = 0.0
        self._mtm_eval_tick: int = 0
        # PNL-B: cached per-row (trade_id -> {sl, target}) PAPER risk controls.
        # Refreshed on a ~30s tick cadence (mirrors the MTM manual cache) so the
        # tick loop never hits the DB per-trade-per-tick.
        self._row_risk_cache: dict[str, dict] = {}
        self._row_risk_eval_tick: int = 0

        for label in STRIKE_ORDER:
            self.strikes[label] = StrikeState(label=label)
            self._strike_buffers[label] = []
            self._bars_since_cross[label] = 0
            # Seed strike_price from config so _start_ws() subscribes even if backfill has < INDICATOR_LENGTH bars
            _cfg = self._get_strike_config(label)
            if _cfg and _cfg.enabled and _cfg.price > 0:
                self.strikes[label].strike_price = float(_cfg.price)

        # Telemetry trackers
        self._telemetry = {
            "fetch_ms": 0,
            "process_ms": 0,
            "drift_ms": 0,
            "retries": 0,
            "skipped_candles": 0
        }

    def reset_state(self) -> None:
        """Reset all strike states and buffers for a clean replay."""
        seeded: list[str] = []
        for label, strike in self.strikes.items():
            strike.__init__(label=label)
            self._strike_buffers[label] = []
            self._bars_since_cross[label] = None
            # Re-seed strike_price from config: __init__ reset wiped it, and _start_ws()
            # skips any strike with strike_price <= 0 (no WS subscription, no LTP).
            _cfg = self._get_strike_config(label)
            if _cfg and _cfg.enabled and _cfg.price > 0:
                strike.strike_price = float(_cfg.price)
                seeded.append(f"{label.value}={int(_cfg.price)}")

        self.state.bar_index = 0
        self.state.account.initial_capital = self.config.initial_capital
        self.state.account.current_capital = self.config.initial_capital
        logger.info(f"Runner state reset for {self.config.index.value}")
        logger.info(f"STRIKE_CONFIG_SEEDED | {' '.join(seeded) if seeded else 'none'}")

    def _log_startup_timing(self, stage: str, **extras: Any) -> None:
        """Phase B1 — single-format STARTUP_TIMING instrumentation. No-op outside the
        startup window so post-startup events (e.g. WS reconnect) never spam logs."""
        if self._startup_t0 is None:
            return
        import time as _time
        elapsed = _time.perf_counter() - self._startup_t0
        suffix = " | " + " | ".join(f"{k}={v}" for k, v in extras.items() if v is not None) if extras else ""
        logger.info(
            f"STARTUP_TIMING | index={self.config.index.value} | stage={stage} | "
            f"elapsed={elapsed:.2f}s{suffix}"
        )

    async def start(self) -> None:
        """Start the live strategy runner as a background task."""
        if self.state.engine_running:
            logger.warning("Strategy engine already running")
            return

        # Phase B1 — begin startup-timing window.
        import time as _time
        self._startup_t0 = _time.perf_counter()
        self._log_startup_timing(
            "ENGINE_START",
            mode=self.config.trading_mode,
            timeframe=self.config.timeframe_minutes,
            strikes=len([s for s in self.config.strikes if s.enabled and s.price > 0]),
        )

        # Always reset before starting to ensure determinism, especially in paper/replay
        self.reset_state()
        self.state.timeframe_minutes = self.config.timeframe_minutes

        await init_db()

        import uuid
        from db.models import get_last_engine_session, create_engine_session
        
        last_session = await get_last_engine_session(self.config.index.value)
        self.session_id = str(uuid.uuid4())
        
        if last_session and not last_session.get("ended_at"):
            logger.warning(f"LIFECYCLE RECONCILIATION: Previous session {last_session['session_id']} ended uncleanly. Classifying startup as CRASH_RECOVERY.")
            self.startup_classification = "CRASH_RECOVERY"
        else:
            self.startup_classification = "CLEAN_START"
            
        await create_engine_session(self.session_id, self.config.index.value)

        now = datetime.now(MARKET_TZ)
        date_str = now.strftime("%Y-%m-%d")

        # Rehydrate state from database
        # Rehydrate state from database and reconcile with broker
        try:
            # 0. Orphan prevention — runs BEFORE trading_mode gate so broker auth failure
            #    cannot block cleanup. executionMode is hardcoded PAPER; when real broker
            #    fill ownership exists, replace the PAPER block below with
            #    LIVE_RECONCILIATION_REQUIRED logic that blocks new entries instead of
            #    auto-cancelling.
            # LIVE-13 — base LIVE/PAPER recovery intent on the orchestrator's SELECTED
            # mode (operator intent), not the demoted config field. Effective mode is
            # PAPER until the first orchestrator tick, so SELECTED is the correct signal
            # for "should startup run LIVE reconciliation".
            try:
                from app.services.execution_orchestrator import get_selected_mode as _get_sel
                _execution_is_paper = (_get_sel() != "LIVE")
            except Exception:
                _execution_is_paper = (self.config.execution_mode != "LIVE")
            from db.models import cancel_stale_prior_day_active_trades as _cancel_stale

            if self.startup_classification == "CRASH_RECOVERY":
                if _execution_is_paper:
                    # PAPER crash-recovery: DO NOT blanket-cancel ACTIVE trades.
                    # Valid same-day ACTIVE PAPER trades must survive restart and be
                    # restored into runtime by _sync_strike_state_from_db() (below).
                    # Prior-day / stale orphans are cancelled with an explicit reason by
                    # _cancel_stale; truly-invalid same-day rows are reconciled afterward
                    # by _reconcile_paper_active_trades_on_recovery(). The previous
                    # unconditional cancel_all_active_trades() here was the root cause of
                    # valid trades being closed with exit_reason=ENGINE_CRASH_RECOVERY.
                    logger.info(
                        f"PAPER_RECOVERY: preserving same-day ACTIVE trades for restore "
                        f"({self.config.index.value}); prior-day orphans handled by stale cleanup."
                    )
                else:
                    # LIVE guard: do NOT auto-cancel without broker confirmation.
                    logger.critical(
                        f"LIVE_RECONCILIATION_REQUIRED: engine restarted after crash with "
                        f"ACTIVE trades for {self.config.index.value}. Broker position check "
                        f"required before new entries are allowed."
                    )
                    from db.models import save_operational_event as _save_op_evt
                    await _save_op_evt(
                        event_type="LIVE_RECONCILIATION_REQUIRED",
                        index_name=self.config.index.value,
                        message="CRASH_RECOVERY with ACTIVE trades and LIVE execution. Manual reconciliation required.",
                    )

            # Always: cancel SIGNAL trades that are ACTIVE from a prior trading day.
            # Catches orphans that survived a previous session's abrupt termination
            # regardless of CLEAN_START vs CRASH_RECOVERY classification.
            _stale = await _cancel_stale(self.config.index.value, date_str, self.session_id)

            # 1. Initial rehydration from execution history (trades table)
            await self._sync_strike_state_from_db()

            # 2. MANDATORY RECONCILIATION
            if self.config.trading_mode == "live":
                from app.models.fyers_model import fetch_positions, get_fyers_instance, validate_token
                from app.strategy.data_engine import build_fyers_symbol
                from db.models import save_operational_event
                
                logger.info("Starting broker reconciliation...")
                
                # Check token validity before doing anything else
                is_valid = await validate_token()
                if not is_valid:
                    await save_operational_event(
                        event_type="AUTH_FAILURE",
                        severity="CRITICAL",
                        message="Fyers token invalid or expired during reconciliation",
                        metadata={"index": self.config.index.value}
                    )
                    raise RuntimeError("Broker authentication missing or expired. Please login to Fyers.")

                fyers = get_fyers_instance()
                live_positions = await asyncio.to_thread(fetch_positions)
                
                if live_positions is None:
                    # If positions failed, check profile one last time to distinguish 403 from data error
                    profile = await asyncio.to_thread(fyers.get_profile)
                    if profile.get("s") != "ok":
                        msg = f"Broker authentication failed: {profile.get('message', 'Unknown error')}"
                        logger.error(msg)
                        await save_operational_event(
                            event_type="AUTH_FAILURE",
                            severity="CRITICAL",
                            message=msg,
                            metadata={"broker_response": profile}
                        )
                        raise RuntimeError(msg)
                    
                    logger.warning("Broker reconciliation skipped: Positions API returned error but profile is OK.")
                    live_positions = []
                
                pos_map = {p['symbol']: p for p in live_positions if p['netQty'] != 0}
                
                for label, strike in self.strikes.items():
                    ce_sym = build_fyers_symbol(self.config.index.value, strike.strike_price, "CE", self.config.expiry_yy, self.config.expiry_mm, self.config.expiry_dd)
                    pe_sym = build_fyers_symbol(self.config.index.value, strike.strike_price, "PE", self.config.expiry_yy, self.config.expiry_mm, self.config.expiry_dd)
                    
                    ce_pos = pos_map.get(ce_sym)
                    pe_pos = pos_map.get(pe_sym)
                    
                    if strike.lSig == -1: 
                        if not ce_pos or not pe_pos:
                            logger.warning(f"RECONCILIATION [{label.value}]: Engine SHORT but Broker flat. Resetting to flat.")
                            strike.lSig = 0
                            strike.ep = None
                    elif strike.lSig == 0: 
                        if ce_pos and pe_pos and ce_pos['netQty'] < 0 and pe_pos['netQty'] < 0:
                            logger.warning(f"RECONCILIATION [{label.value}]: Engine FLAT but Broker SHORT. Syncing state.")
                            strike.lSig = -1
                            ce_avg = abs(ce_pos['buyAvg'] or ce_pos['sellAvg'])
                            pe_avg = abs(pe_pos['buyAvg'] or pe_pos['sellAvg'])
                            strike.ep = ce_avg + pe_avg
                    
                    if strike.lSigLong == 2:
                         if not ce_pos and not pe_pos:
                             logger.warning(f"RECONCILIATION [{label.value}]: Engine LONG but Broker flat. Resetting to flat.")
                             strike.lSigLong = 0
                             strike.epLong = None
            else:
                # Paper Mode Reconciliation: restore valid same-day ACTIVE trades that
                # _sync_strike_state_from_db() rehydrated above; close ONLY proven-invalid
                # same-day rows with an explicit reason (never a blanket ENGINE_CRASH_RECOVERY).
                if self.startup_classification == "CRASH_RECOVERY":
                    await self._reconcile_paper_active_trades_on_recovery(date_str)
        except RuntimeError:
            # Re-raise auth/critical errors so they reach the API route
            raise
        except Exception as e:
            logger.error(f"Failed to reconcile with broker: {e}", exc_info=True)

        # LIVE-13 — restart reconciliation for the Zerodha EXECUTION account is enforced
        # WITHOUT importing the live-lifecycle layer here (strategy_runner must stay free
        # of that module — architectural invariant). Entry-blocking on restart is handled
        # by the readiness gate: scan_in_flight_live_orders() flags any in-flight / UNKNOWN
        # / recon-required live_orders, so the orchestrator keeps EFFECTIVE mode = PAPER
        # until they clear. The deeper broker-position cross-check (run_position_reconciliation)
        # runs from the app lifespan's startup_recovery_scan hook, not from here.

        self.state.engine_running = True
        self._stop_event.clear()

        # Warmup: seed indicator buffers from historical data.
        # Required in BOTH modes — ADX/DMI/VWMA need ~20 bars before producing valid values.
        # In paper mode: also replays today's bars and executes BACKFILL trades.
        # In live mode:  only seeds indicators. Trade execution is blocked during warmup
        #                because _backfill_strikes uses TradeSource.BACKFILL for today's bars,
        #                which are then filtered out by the LIVE-only API route.
        self.state.is_warming_up = True
        
        # Phase B1 — by here we've loaded config, classified startup, created engine
        # session, rehydrated state, and built per-strike runtime symbols.
        self._log_startup_timing("CONFIG_LOAD_DONE", classification=self.startup_classification)
        self._log_startup_timing(
            "SYMBOL_BUILD_DONE",
            expiry=f"{self.config.expiry_yy:02d}-{self.config.expiry_mm:02d}-{self.config.expiry_dd:02d}",
            enabled_strikes=len([s for s in self.config.strikes if s.enabled and s.price > 0]),
        )
        self._log_startup_timing("RUNNER_INIT_DONE")

        # Background the warmup and loop to avoid blocking the API response
        self._task = asyncio.create_task(self._startup_routine())
        logger.info(f"Strategy engine backgrounded for {self.config.index.value} in [{self.config.trading_mode}] mode")

    async def _startup_routine(self) -> None:
        """Background routine for warmup and loop."""
        logger.info(f"LIFECYCLE: _startup_routine started [{self.config.index.value}]")
        try:
            self._log_startup_timing("BACKFILL_START")
            logger.info(f"READINESS_STRATEGY_WARMUP_PENDING | index={self.config.index.value}")
            await self._backfill_strikes()
            self._log_startup_timing(
                "BACKFILL_DONE",
                ready_strikes=sum(1 for s in self.strikes.values() if s.is_ready),
            )
            self.state.is_warming_up = False
            logger.info(
                f"READINESS_STRATEGY_WARMUP_READY | index={self.config.index.value} | "
                f"ready_strikes={sum(1 for s in self.strikes.values() if s.is_ready)}"
            )
            _now = datetime.now(MARKET_TZ)
            if self._is_market_hours(_now):
                # Within market hours: reset stale-data clocks so the live loop doesn't
                # halt due to the gap between the last backfilled candle and engine start.
                self.state.current_time = _now
                self.state.last_data_received_at = _now
                # IMPORTANT: Re-sync after backfill — daily_reset() inside backfill wipes lSig.
                await self._sync_strike_state_from_db()
            # Runtime config scope sync validation (fail closed). Runs once at start —
            # NOT per tick/candle. On mismatch the engine still runs (observability),
            # but the entry path is fail-closed via _runtime_config_scope_valid.
            self._validate_config_scope_fingerprint()
            self.state.is_ready_for_market = True
            logger.info(f"LIFECYCLE: READY_FOR_MARKET [{self.config.index.value}]")
            self._log_startup_timing("READY_FOR_MARKET_TRUE")
            self._start_ws()
            self._tick_task = asyncio.create_task(self._tick_loop())
            logger.info(f"LIFECYCLE: warmup complete, entering _run_loop [{self.config.index.value}]")
            # Phase B1 — startup window closes here; subsequent reconnects are not logged.
            self._startup_t0 = None
            await self._run_loop()
            logger.info(f"LIFECYCLE: _run_loop exited cleanly [{self.config.index.value}]")
        except asyncio.CancelledError:
            logger.info(f"LIFECYCLE: task cancelled [{self.config.index.value}]")
            self.state.shutdown_reason = "TASK_CANCELLED"
            self.state.engine_running = False
        except Exception as e:
            reason = f"UNHANDLED_EXCEPTION: {type(e).__name__}: {e}"
            logger.error(f"LIFECYCLE: {reason} [{self.config.index.value}]", exc_info=True)
            self.state.shutdown_reason = reason
            self.state.engine_running = False

    async def stop(self, square_off: bool = True, shutdown_reason: str = "CLEAN_STOP") -> None:
        """Stop the strategy engine."""
        self._stop_event.set()
        self.state.engine_running = False

        if square_off:
            await self._square_off_all()
        else:
            # Paper mode strict reconciliation: never leave ACTIVE rows
            from db.models import cancel_all_active_trades
            await cancel_all_active_trades(self.config.index.value, "ENGINE_STOP", shutdown_reason, getattr(self, "session_id", None))

        self._stop_ws()

        if self._tick_task:
            self._tick_task.cancel()
            try:
                await self._tick_task
            except asyncio.CancelledError:
                pass
            self._tick_task = None

        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

        from db.models import close_engine_session
        if hasattr(self, "session_id"):
            await close_engine_session(self.session_id, shutdown_reason)

        await self.alert_engine.close()
        logger.info(f"Strategy engine stopped for {self.config.index.value} (Reason: {shutdown_reason})")

    async def _run_loop(self) -> None:
        """Main polling loop."""
        tf = self._index_config.timeframe_minutes

        while not self._stop_event.is_set():
            try:
                now = datetime.now(MARKET_TZ)
                
                # Align poll to the next candle close + 3 seconds safety buffer
                # Example: If tf=5, at 09:16:00, wait until 09:20:03 (4 mins 3 secs)
                minutes = now.minute
                remainder = minutes % tf
                seconds_to_next = ((tf - remainder) * 60) - now.second + 3
                
                # If we are somehow exactly on the tick, process immediately
                if seconds_to_next <= 3:
                    seconds_to_next = 0
                
                if seconds_to_next > 0:
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=seconds_to_next)
                    except asyncio.TimeoutError:
                        pass
                
                if self._stop_event.is_set():
                    break

                now = datetime.now(MARKET_TZ)

                logger.debug(f"LOOP_TICK [{self.config.index.value}] bar_index={self.state.bar_index} now={now.isoformat()}")

                # 1. Check Risk Kill Switches
                if await self._check_risk_limits():
                    reason = "RISK_LIMIT_BREACH"
                    logger.critical(f"ENGINE STOP: {reason}")
                    self.state.shutdown_reason = reason
                    self.state.engine_running = False
                    break

                # 2. Check for Stale Data
                # Use last_data_received_at (wall-clock time data arrived) NOT current_time
                # (which is the bar's open-time timestamp, always ~tf_min behind wall clock).
                # Without this distinction stale_data_halt_sec=300 fires every bar on NIFTY
                # because age = now - bar_open_time = ~603s > 300s after every 5-min bar.
                ref_time = self.state.last_data_received_at or self.state.current_time
                if ref_time:
                    age = (now - ref_time).total_seconds()
                    if age > self.config.risk.stale_data_halt_sec:
                        msg = f"RISK HALT: Data is stale ({age:.0f}s). Last received: {ref_time.isoformat()}"
                        logger.error(msg)
                        await self.alert_engine.emit_critical_halt(msg)
                        self.state.shutdown_reason = f"STALE_DATA ({age:.0f}s)"
                        self.state.engine_running = False
                        break

                # 3. Lifecycle Invariant Check
                # Only count trades that are currently active (is_active=True).
                # active_trades list accumulates both open and closed TradeState objects;
                # comparing raw len() against db_active (DB active-only count) always
                # diverges after the first trade exits → false-positive STATE DIVERGENCE halt.
                if not getattr(self, "invariant_breach", False):
                    from db.models import get_db_active_count
                    db_active = await get_db_active_count(self.config.index.value, now.strftime("%Y-%m-%d"))
                    mem_active = len([t for t in self.state.active_trades if t.is_active])
                    if db_active != mem_active:
                        self.invariant_breach = True
                        msg = f"STATE DIVERGENCE DETECTED: DB ACTIVE = {db_active}, MEMORY ACTIVE = {mem_active}"
                        logger.critical(msg)
                        from db.models import save_audit_log
                        await save_audit_log(now.isoformat(), self.config.index.value, 0, {}, {}, "", "", "", "CRITICAL_INVARIANT_BREACH", msg, {}, now.strftime("%Y-%m-%d"))
                        self.state.shutdown_reason = f"STATE_DIVERGENCE db={db_active} mem={mem_active}"
                        self.state.engine_running = False
                        break

                if self._is_market_hours(now):
                    # Exchange Timestamp Authority: Target the candle that just CLOSED.
                    # Snap to the previous tf-minute grid boundary (Fyers uses open-time as candle timestamp).
                    # E.g. tf=5, now=14:20:03 → floor(20/5)*5=20 → 14:20:00 - 5min = 14:15:00
                    tf_floor_min = (now.minute // tf) * tf
                    target_time = now.replace(minute=tf_floor_min, second=0, microsecond=0) - timedelta(minutes=tf)
                    await self._process_bar(target_time)

                    # Session-open early anchor: if the computed target fell BEFORE 09:15
                    # (e.g. 09:12 on market-open day), the _process_bar above got a
                    # CANDLE_MISS. Proactively fetch today's 09:15 open and seed day_open
                    # now so the UI OPEN/CHANGE is correct from 09:15:03 onward rather
                    # than waiting until 09:18:03 when the 09:15 candle is normally
                    # processed as a completed bar.
                    # Called AFTER _process_bar so the signal/entry loop inside it saw a
                    # consistent prior-session day_open (avoids mixed-state entries).
                    _session_open = now.replace(hour=9, minute=15, second=0, microsecond=0)
                    _today = now.date()
                    if (target_time <= _session_open <= now
                            and getattr(self, "_session_anchor_date", None) != _today):
                        await self._acquire_session_open_anchor(now)
                        self._session_anchor_date = _today
                else:
                    # Post-market reporting trigger (15:31 IST)
                    if now.hour == 15 and now.minute == 31:
                        from scripts.generate_shadow_report import generate_daily_shadow_report
                        await generate_daily_shadow_report()
                        logger.info("Daily shadow validation report generated.")

                    logger.info(
                        f"MARKET_CLOSED_GUARD | day={now.strftime('%A')} | time={now.strftime('%H:%M:%S')} IST"
                    )
                    # Sleep 1 minute if outside hours
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=60)
                    except asyncio.TimeoutError:
                        pass

            except Exception as e:
                logger.exception(f"Error in strategy runner loop: {e}")
                # Backoff on error
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=tf * 60)
                except asyncio.TimeoutError:
                    pass

        # Loop exited. Two ways out:
        #   (a) stop()/stop_runner() set _stop_event → that path OWNS full teardown
        #       (square-off, WS, tasks, session, registry). Do nothing here.
        #   (b) An internal self-halt (risk / stale-data / invariant breach) flipped
        #       engine_running=False and broke WITHOUT setting _stop_event. Those
        #       branches previously left the WS open, the tick loop running, and the
        #       runner lingering in _active_runners. Run lifecycle cleanup now.
        if not self._stop_event.is_set():
            await self._self_halt_cleanup(self.state.shutdown_reason or "SELF_HALT")

    async def _self_halt_cleanup(self, reason: str) -> None:
        """Lifecycle teardown for an INTERNAL self-halt (risk/stale/invariant).

        Runs INSIDE the runner's own _task (the _startup_routine → _run_loop task),
        so it must NEVER cancel or await self._task — that would deadlock/abort the
        cleanup mid-flight. It only:
          - sets engine_running=False (already set by the halt branch; reaffirmed)
          - sets _stop_event so _tick_loop's `while not _stop_event.is_set()` exits
          - stops the WS (idempotent _stop_ws)
          - cancels the separate _tick_task so it unwinds promptly
          - removes this runner from _active_runners via the central helper

        Does NOT square off and does NOT mutate trades — this mirrors the prior
        self-halt behavior, which never squared off. The engine session / alert
        engine are intentionally left as-is to preserve last-session observability.
        """
        self.state.engine_running = False
        self._stop_event.set()
        try:
            self._stop_ws()
        except Exception as _ws_err:
            logger.warning("SELF_HALT_CLEANUP ws stop failed (non-fatal): %s", _ws_err)
        # _tick_task is a DIFFERENT task from the current one — safe to cancel.
        if self._tick_task is not None and self._tick_task is not asyncio.current_task():
            self._tick_task.cancel()
            self._tick_task = None
        _cleanup_runner_registry(self.config.index.value, self, reason)
        logger.warning(
            "LIFECYCLE_SELF_HALT | index=%s | reason=%s | engine stopped + WS closed + registry cleaned",
            self.config.index.value, reason,
        )

    async def _process_bar(self, target_candle_time: datetime, candles_data: dict[StrikeLabel, dict] = None) -> str:
        """
        Process a single bar — the core Pine Script parity loop.
        Authorized by target_candle_time (Exchange Timestamp Authority).
        """
        import time
        start_process = time.perf_counter()
        current_time = target_candle_time # Parity with downstream logic
        
        date_str = target_candle_time.strftime("%Y-%m-%d")
        if self.state.daily.date != date_str:
            if self.state.daily.date: # Avoid reset on clean start / first bar of restart
                logger.info(f"DATE CHANGE DETECTED (Exchange Time): {self.state.daily.date} -> {date_str}. Performing daily reset.")
                self.day_reset()
            self.state.daily.date = date_str
            
        await ensure_daily_counters(self.state, date_str)

        self.state.current_time = target_candle_time
        self.state.last_data_received_at = datetime.now(MARKET_TZ)
        self.state.bar_index += 1

        logger.info(f"PROCESS_BAR [{self.config.index.value}] bar={self.state.bar_index} target={target_candle_time.isoformat()}")

        # Fetch per-strike data for this exact candle timestamp
        await self._update_strike_data(target_candle_time, candles_data)

        # --- Candle-authority snapshot: do not read tick-mutated StrikeState for signal decisions ---
        # self._finalized_ohlc is written inside _update_strike_data and is NEVER mutated by the 1s
        # tick loop, so it is the immutable candle-close source for this bar. Every await below
        # (entry/exit, audit save) yields to _tick_update(), which overwrites
        # strike.close/ce_close/pe_close with tick LTP; signal decisions must use this frozen snapshot.
        _snap_iso = target_candle_time.isoformat()
        candle_snap: dict[StrikeLabel, dict] = {}
        for _lbl in STRIKE_ORDER:
            _fin = self._finalized_ohlc.get((_lbl, _snap_iso))
            _s = self.strikes.get(_lbl)
            if _fin is not None:
                candle_snap[_lbl] = {
                    "open": _fin["open"], "high": _fin["high"], "low": _fin["low"],
                    "close": _fin["close"], "ce_close": _fin["ce_close"], "pe_close": _fin["pe_close"],
                }
            elif _s is not None:
                # CANDLE_MISS / no finalized record this bar: fall back to current strike fields
                # (preserves pre-fix behavior; introduces no new regression).
                candle_snap[_lbl] = {
                    "open": _s.open, "high": _s.high, "low": _s.low,
                    "close": _s.close, "ce_close": _s.ce_close, "pe_close": _s.pe_close,
                }

        # Phase 2A (D3): candle-close checksum for live-vs-replay log diffing — log-only.
        logger.info("CANDLE_CLOSE_CHECKSUM | ts=%s | %s", _snap_iso, " ".join(
            f"{_l.value}={hashlib.sha256(json.dumps({'ts': _snap_iso, **candle_snap[_l]}, sort_keys=True).encode()).hexdigest()[:16]}"
            for _l in STRIKE_ORDER if _l in candle_snap))

        # Session checks (driven by exchange timestamp)
        session_active = is_in_session(target_candle_time)
        long_start_ok = can_long_start(target_candle_time, self.config.long.start_time)
        short_start_ok = can_short_start(target_candle_time, self.config.short.start_time)

        # Process each strike sequentially
        for label in STRIKE_ORDER:
            strike = self.strikes[label]
            strike_cfg = self._get_strike_config(label)
            if not strike_cfg or not strike_cfg.enabled:
                continue

            # Candle-authority OHLC for this strike — never the tick-mutated StrikeState.
            _cs = candle_snap.get(label) or {
                "open": strike.open, "high": strike.high, "low": strike.low,
                "close": strike.close, "ce_close": strike.ce_close, "pe_close": strike.pe_close,
            }
            c_open, c_high, c_low = _cs["open"], _cs["high"], _cs["low"]
            c_close, c_ce_close, c_pe_close = _cs["close"], _cs["ce_close"], _cs["pe_close"]

            # Get bar data for this strike (candle-authority OHLC; tick-mutated close excluded)
            bar = self._build_bar_data(strike, label, ohlc_override=_cs)

            # Signal-specific readiness: Pine _dataReady = _ready and not na(_ema) and not na(_rsi).
            # Intentionally does NOT require VWMA — strike.is_ready is stricter (requires VWMA)
            # and is reserved for the tick/exit layer.
            signal_ready = (
                c_close > 0
                and strike.day_open is not None
                and strike.ce_day_open is not None
                and strike.pe_day_open is not None
                and strike.indicators.has_values()
                and strike.indicators.ema is not None
                and strike.indicators.rsi is not None
            )
            if not signal_ready:
                continue

            # Pine parity: useStrict resolved per-strike from straddle volume
            use_strict = self._resolve_use_strict(bar.volume)

            # Compute regime and trade type for this strike
            ce_gain = c_ce_close - (strike.ce_day_open or 0)
            pe_gain = c_pe_close - (strike.pe_day_open or 0)
            regime_str = self._calc_regime_str(c_close, strike.day_open or 0, ce_gain, pe_gain)
            mode_str = self._calc_mode_str(strike.indicators)
            t_type = self._calc_trade_type(c_close, strike.day_open or 0, ce_gain, pe_gain, mode_str, strike.indicators.chop or 0)

            # Update regime transition tracking
            if strike.current_regime != regime_str:
                strike.prev_regime = strike.current_regime
                strike.current_regime = regime_str
                logger.debug(f"REGIME TRANSITION [{label.value}]: {strike.prev_regime} -> {strike.current_regime}")

            # Generate signal
            signal = proc_signal(
                bar=bar,
                ready=signal_ready,
                enabled=strike_cfg.enabled,
                in_session=session_active,
                use_strict=use_strict,
                filter_chop=self.config.logic.filter_chop,
                chop_limit=self.config.logic.chop_threshold,
                use_old_logic=self.config.logic.use_momentum,
                use_new_logic=self.config.logic.use_trend,
                use_vwap_reversal=self.config.logic.use_vwap_rev,
                rev_min_size=self.config.logic.min_reversal_size,
                crossover_window=self.config.logic.breakdown_window,
                t_type=t_type,
                regime=regime_str,
                vwap_scope_en=self.config.logic.restrict_vwap_scope,
                vwap_scope_me=self.config.logic.vwap_scope.is_in_scope(label.value),
                bars_since_cross=strike.indicators.recursive_state.bars_since_cross if strike.indicators else None,
            )
            logger.debug(
                f"SIGNAL_SOURCE=LIVE | bar_time={current_time.isoformat()} | "
                f"strike={label.value} | buy={signal.buy} | sell={signal.sell} | "
                f"trig={signal.trig} | cross={signal.cross_event}"
            )

            if signal.cross_event:
                if strike.indicators: strike.indicators.recursive_state.bars_since_cross = 0
            else:
                prev = strike.indicators.recursive_state.bars_since_cross if strike.indicators else None
                if strike.indicators: strike.indicators.recursive_state.bars_since_cross = (prev + 1) if prev is not None else None

            
            last_rejection = "NONE"

            # --- 1. Short Exit ---
            exited_short = False
            if strike.has_short:
                exit_result, new_ll, new_sl_safe = check_short_exit(
                    lSig=strike.lSig,
                    ep=strike.ep,
                    ll=strike.ll,
                    sl_safe=strike.sl_safe,
                    bar_open=c_open,
                    bar_high=c_high,
                    bar_low=c_low,
                    bar_close=c_close,
                    ema=bar.ema,
                    vwma=bar.vwma,
                    fixed_sl=self.config.short.fixed_sl,
                    fixed_target=self.config.short.fixed_target,
                    disable_sl_en=self.config.short.smart_sl_disable,
                    disable_sl_pts=self.config.short.smart_sl_points,
                    use_tsl=self.config.short.trailing_sl.enabled,
                    tsl_trigger=self.config.short.trailing_sl.activation_points,
                    tsl_dist=self.config.short.trailing_sl.trailing_distance,
                    use_hard_exit=self.config.short.time_exit_enabled,
                    hard_exit_hour=self.config.short.time_exit_hour,
                    hard_exit_min=self.config.short.time_exit_minute,
                    current_time=current_time,
                    buy_cond=signal.buy,
                )
                strike.ll = new_ll
                strike.sl_safe = new_sl_safe
                _tsl_active = (
                    self.config.short.trailing_sl.enabled
                    and new_ll is not None
                    and strike.ep is not None
                    and (strike.ep - new_ll) >= self.config.short.trailing_sl.activation_points
                )
                strike.trailing_sl_active = _tsl_active
                for _trade in self.state.active_trades:
                    if _trade.is_active and _trade.strike_label == label and _trade.is_short:
                        if new_ll is not None:
                            _trade.lowest_low = new_ll
                        _trade.sl_safe = new_sl_safe
                        _trade.trailing_sl_active = _tsl_active
                        if _tsl_active and new_ll is not None:
                            _trade.trailing_sl_level = new_ll

                if exit_result.should_exit:
                    await self._execute_exit(label, exit_result, TradeSource.LIVE, current_time)
                    exited_short = True

            # Phase 1: freeze NEW live entries (both signal and forced) when this
            # strike's ticks are stale or the feed is all-stale. Fail-closed: a position
            # we open now must be monitorable by a live feed. Inactive in replay/backfill
            # (_market_data_armed False) so parity is preserved. Computed once per
            # strike-bar and reused for the long-entry gate below.
            _entry_frozen = self._trading_frozen_for(label, current_time)

            # --- 2. Short Entry ---
            # DIV-013: Do NOT enter short on the same bar we just exited short.
            # Matches Pine Script's barstate.isconfirmed single-pass semantics.
            if _entry_frozen and signal.sell and not strike.has_short and not strike.has_long:
                logger.warning(
                    f"ENTRY_BLOCKED_STALE_TICK | side=SHORT | strike={label.value} | "
                    f"time={current_time.strftime('%H:%M:%S')} IST"
                )
            if not exited_short and not strike.has_short and not strike.has_long and not self._mtm_halted.get("account") and not _entry_frozen:
                scope_ok = self.config.short.scope.is_in_scope(label.value) if self.config.short.restrict_scope else True
                allowed, reason = can_enter_short(
                    sell_cond=signal.sell,
                    lSig=strike.lSig,
                    lSigLong=strike.lSigLong,
                    cnt_short=strike.cnt_short,
                    short_en=self.config.short.enabled,
                    strike_en=strike_cfg.enabled,
                    max_short_trades=self.config.short.max_trades,
                    restrict_scope=self.config.short.restrict_scope,
                    scope_allowed=scope_ok,
                    in_session=session_active,
                    can_short_start=short_start_ok,
                    day_enabled=self.config.short.days.is_enabled(current_time.weekday()),
                    ignore_logic=self.config.short.ignore_logic,
                    forced_entry_used=strike.forced_entry_used,
                )
                if allowed:
                    _te_blocked, _te_reason = self._entry_blocked_by_time_exit("SHORT", current_time)
                    if _te_blocked:
                        logger.info(
                            f"{_te_reason} | side=SHORT | strike={label.value} | "
                            f"time={current_time.strftime('%H:%M:%S')} IST"
                        )
                    # Guard A: Hard validation before trade creation
                    elif not is_trading_session(current_time):
                        logger.warning(
                            f"EXECUTION_BLOCKED | reason=OUTSIDE_TRADING_SESSION | "
                            f"action=SKIP_SHORT_ENTRY | strike={label.value} | "
                            f"target={current_time.isoformat()} | "
                            f"weekday={current_time.strftime('%A')} | "
                            f"time={current_time.strftime('%H:%M:%S')} IST"
                        )
                    else:
                        _forced_before = strike.forced_entry_used
                        if reason == "short_entry_ignore_logic":
                            strike.forced_entry_used = True
                        await self._execute_entry(label, signal, TradeSource.LIVE, current_time, bar)
                        if reason == "short_entry_ignore_logic":
                            logger.info(
                                f"FORCED_ENTRY_USED | timestamp={current_time.isoformat()} | "
                                f"strike={label.value} | trade_id={strike.current_trade_id} | "
                                f"reason={reason} | "
                                f"forced_entry_used_before={_forced_before} | "
                                f"forced_entry_used_after={strike.forced_entry_used}"
                            )
                else:
                    if signal.sell: last_rejection = reason

            # --- 3. Long Exit ---
            exited_long = False
            if strike.has_long:
                exit_result, new_hh = check_long_exit(
                    lSigLong=strike.lSigLong,
                    epLong=strike.epLong,
                    hh=strike.hh,
                    bar_open=c_open,
                    bar_high=c_high,
                    bar_low=c_low,
                    bar_close=c_close,
                    ema=bar.ema,
                    vwap=bar.vwap,
                    vwma=bar.vwma,
                    long_fixed_sl=self.config.long.fixed_sl,
                    long_target=self.config.long.fixed_target,
                    use_long_tsl=self.config.long.trailing_sl.enabled,
                    tsl_long_trigger=self.config.long.trailing_sl.activation_points,
                    tsl_long_dist=self.config.long.trailing_sl.trailing_distance,
                    use_hard_exit=self.config.long.time_exit_enabled,
                    hard_exit_hour=self.config.long.time_exit_hour,
                    hard_exit_min=self.config.long.time_exit_minute,
                    current_time=current_time,
                    panic_long=signal.panic_long,
                )
                strike.hh = new_hh
                _tsl_long_active = (
                    self.config.long.trailing_sl.enabled
                    and new_hh is not None
                    and strike.epLong is not None
                    and (new_hh - strike.epLong) >= self.config.long.trailing_sl.activation_points
                )
                strike.trailing_sl_active = _tsl_long_active
                for _trade in self.state.active_trades:
                    if _trade.is_active and _trade.strike_label == label and _trade.is_long:
                        if new_hh is not None:
                            _trade.highest_high = new_hh
                        _trade.trailing_sl_active = _tsl_long_active

                if exit_result.should_exit:
                    await self._execute_exit(label, exit_result, TradeSource.LIVE, current_time)
                    exited_long = True

            # --- 4. Long Entry ---
            # DIV-013: Do NOT enter long on the same bar we just exited long.
            # Phase 1: same stale-tick freeze as short entry (reuses _entry_frozen).
            if _entry_frozen and signal.buy and not strike.has_long and strike.lSig == 0:
                logger.warning(
                    f"ENTRY_BLOCKED_STALE_TICK | side=LONG | strike={label.value} | "
                    f"time={current_time.strftime('%H:%M:%S')} IST"
                )
            if not exited_long and not strike.has_long and strike.lSig == 0 and not self._mtm_halted.get("account") and not _entry_frozen:
                scope_ok = self.config.long.scope.is_in_scope(label.value) if self.config.long.restrict_scope else True
                allowed, reason = can_enter_long(
                    close=c_close,
                    ema=bar.ema,
                    vwma=bar.vwma,
                    vwap=bar.vwap,
                    adx=strike.indicators.adx if strike.indicators else 0.0,
                    adx_threshold=self.config.long.adx_threshold,
                    t_type=t_type,
                    regime=regime_str,
                    lSig=strike.lSig,
                    lSigLong=strike.lSigLong,
                    cnt_long=strike.cnt_long,
                    long_en=self.config.long.enabled,
                    strike_en=strike_cfg.enabled,
                    max_long_trades=self.config.long.max_trades,
                    restrict_scope=self.config.long.restrict_scope,
                    scope_allowed=scope_ok,
                    use_strict_long=self.config.long.strict_entry,
                    in_session=session_active,
                    can_long_start=long_start_ok,
                    current_time=current_time,
                    day_enabled=self.config.long.days.is_enabled(current_time.weekday()),
                    ignore_logic=self.config.long.ignore_logic,
                    forced_entry_used=strike.forced_entry_used,
                )
                if allowed:
                    _te_blocked, _te_reason = self._entry_blocked_by_time_exit("LONG", current_time)
                    if _te_blocked:
                        logger.info(
                            f"{_te_reason} | side=LONG | strike={label.value} | "
                            f"time={current_time.strftime('%H:%M:%S')} IST"
                        )
                    # Guard A: Hard validation before trade creation
                    elif not is_trading_session(current_time):
                        logger.warning(
                            f"EXECUTION_BLOCKED | reason=OUTSIDE_TRADING_SESSION | "
                            f"action=SKIP_LONG_ENTRY | strike={label.value} | "
                            f"target={current_time.isoformat()} | "
                            f"weekday={current_time.strftime('%A')} | "
                            f"time={current_time.strftime('%H:%M:%S')} IST"
                        )
                    else:
                        _forced_before = strike.forced_entry_used
                        if reason == "long_entry_ignore_logic":
                            strike.forced_entry_used = True
                        await self._execute_entry(label, signal, TradeSource.LIVE, current_time, bar)
                        if reason == "long_entry_ignore_logic":
                            logger.info(
                                f"FORCED_ENTRY_USED | timestamp={current_time.isoformat()} | "
                                f"strike={label.value} | trade_id={strike.current_trade_id} | "
                                f"reason={reason} | "
                                f"forced_entry_used_before={_forced_before} | "
                                f"forced_entry_used_after={strike.forced_entry_used}"
                            )
                else:
                    last_rejection = reason

            # --- Audit Logging & Persistence ---
            from db.models import save_strike_state, save_audit_log
            
            # Record decision for audit
            decision = "FLAT"
            if strike.has_short: decision = "SHORT"
            if strike.has_long: decision = "LONG"
            
            # Save detailed audit log
            await save_audit_log(
                timestamp=current_time.isoformat(),
                index_name=self.config.index.value,
                strike_price=strike.strike_price,
                ohlc={"o": c_open, "h": c_high, "l": c_low, "c": c_close},
                indicators=strike.indicators.to_dict() if strike.indicators else {},
                regime=regime_str,
                trade_type=t_type,
                signal=signal.trig if signal else "NONE",
                decision=decision,
                rejection_reason=last_rejection,
                telemetry=self._telemetry,
                date_str=date_str
            )

            await save_strike_state(strike.strike_price, strike.to_dict(), date_str)

        # Update floating P&L for all active trades and sync to DB
        await update_floating_pnl(self.state, self._index_config.lot_size, date_str)

        # --- DIV-012: Update bars_since_cross after processing all strikes ---
        # Pine: ta.barssince(crossEvent) increments each bar without a cross, resets on cross.
        # signal.cross_event must be True when a crossover occurred this bar.
        for label in STRIKE_ORDER:
            if label not in self.strikes:
                continue
            # A cross event occurs when the sell signal fires (EMA/VWMA crossover)
            # Use the signal's sell field as proxy; proc_signal sets it on a cross.
            # For full parity, expose cross_event from SignalResult (future work).
            # For now: reset if sell fired, else increment.
            prev_bsc = self._bars_since_cross.get(label)
            if prev_bsc is None:
                self._bars_since_cross[label] = None  # Not yet initialized
            else:
                # Check if a sell signal was generated for this strike this bar
                # We approximate: if the strike just entered a short, a cross happened
                strike = self.strikes[label]
                if strike.lSig == -1 and strike.et and strike.et.isoformat()[:16] == current_time.isoformat()[:16]:
                    self._bars_since_cross[label] = 0
                else:
                    self._bars_since_cross[label] = prev_bsc + 1

        # --- 15-minute HEARTBEAT for Parity Verification ---
        if current_time.minute % 15 == 0:
            logger.info(f"PARITY_AUDIT HEARTBEAT [{current_time.strftime('%H:%M')}]:")
            for label, strike in self.strikes.items():
                pnl_pts = strike.current_pnl_points
                pos = "FLAT"
                if strike.lSig == -1: pos = "SHORT"
                elif strike.lSigLong == 2: pos = "LONG"
                
                logger.info(
                    f"  {label.value}: {pos} | Banked: {strike.banked:.2f} | Total PTS: {pnl_pts:.2f} | "
                    f"Counters: S={strike.cnt_short} B={strike.cnt_long} | EP: {strike.ep or strike.epLong or '—'}"
                )

        # --- COMPUTE DETERMINISTIC HASH (Parity Certification) ---
        snapshot = get_strategy_state_snapshot(self.state, self.strikes)
        execution_hash = compute_execution_hash(snapshot)
        
        # Persist Hash (Long-Duration Audit)
        await save_execution_hash(
            getattr(self, "session_id", "STABILIZATION_BOOT"),
            target_candle_time.isoformat(),
            execution_hash,
            snapshot if current_time.minute % 30 == 0 else None # Sparse state capture to save space
        )

        self._execution_hashes.append({
            "target_time": target_candle_time.isoformat(),
            "hash": execution_hash
        })
        
        self._telemetry["process_ms"] = int((time.perf_counter() - start_process) * 1000)
        logger.debug(f"STEP COMPLETE [{target_candle_time.isoformat()}] | Hash: {execution_hash} | Time: {self._telemetry['process_ms']}ms")
        
        return execution_hash

    def _build_bar_data(self, strike: StrikeState, label: StrikeLabel, ohlc_override: dict | None = None) -> BarData:
        """Build BarData from strike state for signal engine.

        ohlc_override (candle-authority snapshot): when supplied, o/c/h/l come from it
        instead of live StrikeState — used by _process_bar so signal decisions never read
        tick-mutated close. Omitted by the tick path, which keeps live StrikeState OHLC.
        """
        prev = strike.prev_indicators
        prev2 = strike.prev2_indicators
        ind = strike.indicators
        buf = self._strike_buffers.get(label, [])

        # Previous bar OHLC from candle buffer
        prev_o = buf[-2]["open"] if len(buf) >= 2 else 0
        prev_c = buf[-2]["close"] if len(buf) >= 2 else 0
        prev2_c = buf[-3]["close"] if len(buf) >= 3 else 0

        bar_o = ohlc_override["open"] if ohlc_override else strike.open
        bar_c = ohlc_override["close"] if ohlc_override else strike.close
        bar_h = ohlc_override["high"] if ohlc_override else strike.high
        bar_l = ohlc_override["low"] if ohlc_override else strike.low

        return BarData(
            o=bar_o,
            c=bar_c,
            h=bar_h,
            l=bar_l,
            ema=ind.ema,
            vwap=ind.vwap,
            vwma=ind.vwma,
            rsi=ind.rsi,
            di_plus=ind.plus_di,
            di_minus=ind.minus_di,
            roc=ind.roc,
            chop=ind.chop,
            volume=buf[-1].get("volume") if buf else None,
            prev_o=prev_o,
            prev_c=prev_c,
            prev_ema=prev.ema if prev else None,
            prev_vwap=prev.vwap if prev else None,
            prev_vwma=prev.vwma if prev else None,
            prev2_c=prev2_c,
            prev2_vwap=prev2.vwap if prev2 else None,
        )

    # -----------------------------------------------------------------------
    # Tick layer — 1-second LTP update + tick-authority execution controls
    # -----------------------------------------------------------------------

    def _start_ws(self) -> None:
        """
        Start FyersDataSocket and subscribe to all CE+PE symbols.
        Called from _startup_routine() after is_ready_for_market=True.
        WS callbacks fire on a background thread; they bridge to asyncio via
        loop.call_soon_threadsafe → _tick_queue → _tick_loop.

        Phase 2: WS creation routes through self._market_data_adapter.subscribe().
        Callbacks (_on_ws_message, _on_ws_error) remain runner-owned closures and are
        injected via set_callbacks() before subscribe() is called.
        """
        from app.models.fyers_model import _access_token
        from app.strategy.data_engine import build_fyers_symbol

        # Phase B1 — startup window: log WS start kickoff (no-op if not in startup).
        self._log_startup_timing("WS_START_BEGIN")

        if not _access_token:
            logger.warning("WS_START_SKIPPED | reason=no_access_token")
            return

        loop = asyncio.get_running_loop()

        def _on_ws_message(msg: dict) -> None:
            sym = msg.get("symbol")
            ltp = msg.get("ltp")
            if sym and ltp is not None:
                try:
                    ltt = int(msg.get("last_traded_time") or 0)
                    vol = int(msg.get("vol_traded_today") or 0)
                    loop.call_soon_threadsafe(
                        self._safe_enqueue,
                        {"symbol": sym, "ltp": float(ltp), "ltt": ltt, "vol": vol},
                    )
                except Exception:
                    pass  # loop may be closing; silently discard

        def _on_ws_error(err) -> None:
            # Own the error/disconnect state so health does not keep showing a clean
            # connected feed after a remote-host-lost error. Never throw from the callback.
            try:
                self._ws_last_error = str(err)
                self._ws_last_disconnect_at = datetime.now(MARKET_TZ)
            except Exception:
                pass
            logger.warning(f"WS_ERROR | {err}")

        symbols: list[str] = []
        for label in STRIKE_ORDER:
            strike = self.strikes.get(label)
            strike_cfg = self._get_strike_config(label)
            if not strike or not strike_cfg or not strike_cfg.enabled:
                continue
            if strike.strike_price <= 0:
                continue
            ce_sym = build_fyers_symbol(
                self.config.index.value, strike.strike_price, "CE",
                self.config.expiry_yy, self.config.expiry_mm, self.config.expiry_dd,
            )
            pe_sym = build_fyers_symbol(
                self.config.index.value, strike.strike_price, "PE",
                self.config.expiry_yy, self.config.expiry_mm, self.config.expiry_dd,
            )
            symbols.extend([ce_sym, pe_sym])

        if not symbols:
            logger.warning("WS_START_SKIPPED | reason=no_symbols")
            return

        # Remove stale LTP cache entries when the subscription set changes
        active_symbols = set(symbols)
        before_count = len(self._ltp_cache)
        stale_syms = [s for s in list(self._ltp_cache) if s not in active_symbols]
        for s in stale_syms:
            del self._ltp_cache[s]
        if stale_syms:
            logger.info(
                f"LTP_CACHE_CLEANUP | before={before_count} | after={len(self._ltp_cache)}"
            )

        try:
            # Phase 2: route WS creation through the adapter boundary.
            # Callbacks are runner-owned closures; they are injected here so the adapter
            # can pass them to create_ws_socket without owning them.
            self._market_data_adapter.set_callbacks(_on_ws_message, _on_ws_error)
            result = self._market_data_adapter.subscribe(symbols)
            if result.errors:
                raise RuntimeError(f"subscribe failed: {result.errors}")
            self._ws = self._market_data_adapter.ws_handle
            self._ws_last_connect_at = datetime.now(MARKET_TZ)
            self._ws_subscribed_count = len(symbols)
            self._ws_subscribed_symbols = list(symbols)
            logger.info(f"WS_STARTED | symbols={len(symbols)}")
            # Phase B3 — market-data readiness transition. Log only on False→True
            # to avoid spam if _start_ws is re-entered (no-op when already armed).
            if not self._market_data_armed:
                self._market_data_armed = True
                logger.info(
                    f"READINESS_MARKET_DATA_ARMED | index={self.config.index.value} | "
                    f"subscribed={len(symbols)} | strategy_warmup_ready={not self.state.is_warming_up}"
                )
            self._log_startup_timing("WS_SUBSCRIBE_DONE", subscribed=len(symbols))
        except Exception as e:
            logger.error(f"WS_START_ERROR | {e}", exc_info=True)
            self._ws = None
            self._log_startup_timing("WS_SUBSCRIBE_FAIL", error=type(e).__name__)

    def _stop_ws(self) -> None:
        """Close the active WebSocket connection, if any."""
        if self._ws is not None:
            self._ws_last_disconnect_at = datetime.now(MARKET_TZ)
            # Phase 2: route WS close through adapter boundary.
            self._market_data_adapter.unsubscribe([])
            self._ws = None
            logger.info("WS_STOPPED")
            # Phase B3 — market-data readiness transition. Log only on True→False.
            if self._market_data_armed:
                self._market_data_armed = False
                logger.info(
                    f"READINESS_MARKET_DATA_DISARMED | index={self.config.index.value}"
                )

    def tick_feed_status(self, now: datetime | None = None,
                         stale_threshold_sec: int = TICK_STALE_WARN_SEC) -> dict:
        """Backend-owned tick-feed health truth (read-only). Used by both the health
        endpoint and the reconnect watchdog so they cannot diverge.

        usable = WS connected AND subscribed symbols exist AND NOT all/majority stale
                 AND no unresolved WS error. Connected-socket alone never implies usable.
        """
        now = now or datetime.now(MARKET_TZ)
        subs = list(self._ws_subscribed_symbols)
        sub_count = len(subs)

        ws_connected = False
        if self._ws is not None:
            try:
                ws_connected = bool(self._ws.is_connected())
            except Exception:
                ws_connected = True  # handle exists; SDK probe failed — assume connected

        stale: list[str] = []
        worst_age: float | None = None
        never_ticked = 0
        for s in subs:
            recv = self._tick_received_at_cache.get(s)
            if recv is None:
                never_ticked += 1
                stale.append(s)
                continue
            r = recv if recv.tzinfo else recv.replace(tzinfo=MARKET_TZ)
            age = (now - r).total_seconds()
            if worst_age is None or age > worst_age:
                worst_age = age
            if age > stale_threshold_sec:
                stale.append(s)

        stale_count = len(stale)
        all_stale = sub_count > 0 and stale_count == sub_count
        majority_stale = sub_count > 0 and (stale_count * 2 >= sub_count)
        has_error = self._ws_last_error is not None

        usable = (
            ws_connected
            and sub_count > 0
            and not majority_stale
            and not has_error
        )
        return {
            "ws_connected": ws_connected,
            "subscribed_count": sub_count,
            "stale_symbols": stale,
            "stale_count": stale_count,
            "never_ticked_count": never_ticked,
            "all_stale": all_stale,
            "majority_stale": majority_stale,
            "worst_tick_age_sec": (round(worst_age, 1) if worst_age is not None else None),
            "has_error": has_error,
            "usable": usable,
        }

    # ── Phase 1 hard tick-freshness TRADING gate (fail-closed freeze) ──────────
    # Single freshness authority shared by every trade-gate consumer. Reads the
    # per-symbol arrival cache (_tick_received_at_cache) maintained by the tick loop.
    # Liveness is judged by data ARRIVAL, never by socket is_connected(). These are
    # read-only and never mutate state.
    def _tick_age(self, sym: str, now: datetime | None = None) -> float | None:
        """Seconds since the last tick for *sym*, or None if it never ticked."""
        recv = self._tick_received_at_cache.get(sym)
        if recv is None:
            return None
        now = now or datetime.now(MARKET_TZ)
        r = recv if recv.tzinfo else recv.replace(tzinfo=MARKET_TZ)
        return (now - r).total_seconds()

    def _sym_tick_fresh(self, sym: str, now: datetime | None = None) -> bool:
        """A symbol is fresh only if it ticked within TICK_TRADE_BLOCK_SEC. Never
        ticked (None) is NOT fresh — fail closed."""
        age = self._tick_age(sym, now)
        return age is not None and age <= TICK_TRADE_BLOCK_SEC

    def _strike_tick_fresh(self, label: "StrikeLabel", now: datetime | None = None) -> bool:
        """Strike is fresh only if BOTH CE and PE legs are fresh. Used to freeze
        trading per strike. Returns False if the strike/symbols are unknown."""
        from app.strategy.data_engine import build_fyers_symbol
        strike = self.strikes.get(label)
        if strike is None or strike.strike_price <= 0:
            return False
        now = now or datetime.now(MARKET_TZ)
        ce = build_fyers_symbol(self.config.index.value, strike.strike_price, "CE",
                                self.config.expiry_yy, self.config.expiry_mm, self.config.expiry_dd)
        pe = build_fyers_symbol(self.config.index.value, strike.strike_price, "PE",
                                self.config.expiry_yy, self.config.expiry_mm, self.config.expiry_dd)
        return self._sym_tick_fresh(ce, now) and self._sym_tick_fresh(pe, now)

    def _global_trading_blocked(self, now: datetime | None = None) -> bool:
        """True when ALL subscribed symbols are stale → block trading across every
        strike (decision #7). Reuses the existing health truth so the trade gate and
        health endpoint cannot diverge."""
        st = self.tick_feed_status(now, stale_threshold_sec=TICK_TRADE_BLOCK_SEC)
        return bool(st.get("all_stale"))

    def _trading_frozen_for(self, label: "StrikeLabel", now: datetime | None = None) -> bool:
        """The one predicate every Phase 1 trade gate calls: trading is frozen for a
        strike when the global feed is all-stale OR this strike's ticks are stale.
        Fail-closed: any uncertainty → frozen (no trade).

        Replay/restart/backfill safety: the gate is INACTIVE unless live market data is
        armed (WS subscribed). In replay/backfill/unit tests `_market_data_armed` is
        False, so this always returns False there — preserving deterministic replay and
        restart parity. Live signal entries are gated only when ticks are genuinely
        expected."""
        if not self._market_data_armed:
            return False
        now = now or datetime.now(MARKET_TZ)
        return self._global_trading_blocked(now) or not self._strike_tick_fresh(label, now)

    def _tick_feed_watchdog(self, now: datetime) -> None:
        """Reconnect + resubscribe when the live tick feed goes stale during market hours.

        Health-only: it does NOT alter candle construction, indicators, signals, entries,
        exits, or P&L — it only restores a dead tick feed by closing and recreating the WS
        (which resubscribes the current expected symbols via _start_ws). Conservatively
        guarded against spam (cooldown, already-reconnecting, market-open, subscriptions).
        """
        # Guards: do not reconnect when not appropriate.
        if self._ws_reconnecting:
            return
        # Phase B3 — gate on MARKET-DATA armed (WS subscribed). Strategy warmup state
        # is irrelevant here: if WS is supposed to be up but ticks went stale, we want
        # to reconnect regardless of whether indicators are seeded.
        if not self._market_data_armed:
            return
        if not self._is_market_hours(now):
            return
        if not self._ws_subscribed_symbols:
            return

        status = self.tick_feed_status(now)
        worst = status["worst_tick_age_sec"]

        # Trigger: ALL subscribed symbols stale beyond the reconnect threshold.
        # Two cases: (a) symbols ticked then went silent (worst age > threshold);
        # (b) no symbol ever ticked but we have been connected long enough.
        trigger = False
        if status["all_stale"]:
            if worst is not None and worst > WS_RECONNECT_STALE_SEC:
                trigger = True
            elif worst is None and self._ws_last_connect_at is not None:
                since_connect = (now - self._ws_last_connect_at).total_seconds()
                trigger = since_connect > WS_RECONNECT_STALE_SEC
        if not trigger:
            return

        # Cooldown: do not retry more often than WS_RECONNECT_COOLDOWN_SEC.
        last_attempt = self._ws_last_reconnect_attempt_at
        if last_attempt is not None and (now - last_attempt).total_seconds() < WS_RECONNECT_COOLDOWN_SEC:
            return

        self._ws_reconnecting = True
        self._ws_last_reconnect_attempt_at = now
        reason = (
            f"all_stale stale={status['stale_count']}/{status['subscribed_count']} "
            f"worst_tick_age_sec={worst}"
        )
        logger.warning(
            f"WS_RECONNECT_STALE_TICKS | subscribed={status['subscribed_count']} "
            f"| stale={status['stale_count']} | worst_tick_age_sec={worst} "
            f"| last_error={self._ws_last_error}"
        )
        try:
            self._stop_ws()
            self._start_ws()   # rebuilds the socket and resubscribes current expected symbols
            self._ws_reconnect_count += 1
            self._ws_last_reconnect_at = datetime.now(MARKET_TZ)
            self._ws_last_reconnect_reason = reason
            self._ws_last_error = None  # cleared on reconnect; fresh ticks confirm recovery
            logger.info(
                f"WS_RECONNECT_DONE | count={self._ws_reconnect_count} "
                f"| resubscribed={self._ws_subscribed_count}"
            )
        except Exception as e:  # noqa: BLE001 — watchdog must never crash the tick loop
            logger.error(f"WS_RECONNECT_ERROR | {e}", exc_info=True)
        finally:
            self._ws_reconnecting = False

    def _safe_enqueue(self, msg: dict) -> None:
        """
        Called on the event loop thread via loop.call_soon_threadsafe.
        If the queue is at capacity, drops the oldest tick before inserting
        the new one — latest market state always wins over stale backlog.
        """
        if self._tick_queue.full():
            try:
                self._tick_queue.get_nowait()
                self._dropped_tick_count += 1
                logger.warning(
                    f"TICK_QUEUE_DROP | queue_depth={self._tick_queue.qsize()} "
                    f"| dropped={self._dropped_tick_count}"
                )
            except asyncio.QueueEmpty:
                pass
        self._tick_queue.put_nowait(msg)

    async def _tick_loop(self) -> None:
        """
        WebSocket-driven tick loop. Reads from _tick_queue (populated by the WS
        callback thread via loop.call_soon_threadsafe). Falls back to a 1-second
        timeout so clock-driven checks (Time Exit) still fire when WS is quiet.

        Coalescing: after blocking for the first tick, drains all remaining queued
        ticks immediately (get_nowait loop), keeping only the latest LTP per symbol.
        _tick_update is called exactly once per loop iteration regardless of how many
        ticks were coalesced — avoids re-evaluating stale intermediate prices.

        Responsibilities:
          - Update strike.close / ce_close / pe_close from CE+PE LTP (synthetic tick)
          - Track intra-bar high/low (tick_high / tick_low)
          - Evaluate Fixed SL, Fixed TGT, Trailing SL, Smart SL Disable, Time Exit
            against tick prices — fires exits immediately without waiting for candle close
          - Fire exact-time forced entry when ignore_logic=True and time condition is met

        NOT allowed from tick path:
          - update_indicators_incremental()  — candle authority only
          - seed_recursive_state()           — candle authority only
          - Signal generation / regime       — candle authority only
        """
        logger.info(f"TICK_LOOP: started [{self.config.index.value}]")
        while not self._stop_event.is_set():
            try:
                # Block until a tick arrives or 1s elapses (for clock-driven Time Exit)
                got_tick = False
                try:
                    tick = await asyncio.wait_for(self._tick_queue.get(), timeout=1.0)
                    self._ltp_cache[tick["symbol"]] = tick["ltp"]
                    self._ltt_cache[tick["symbol"]] = tick.get("ltt", 0)
                    self._vol_cache[tick["symbol"]] = tick.get("vol", 0)
                    _now_tick = datetime.now(MARKET_TZ)
                    self._tick_last_received_at = _now_tick
                    self._tick_received_at_cache[tick["symbol"]] = _now_tick
                    # Fresh tick proves the feed is alive again — clear any stale WS error
                    # so health usability/warnings reflect the recovered state.
                    if self._ws_last_error is not None:
                        self._ws_last_error = None
                    got_tick = True
                except asyncio.TimeoutError:
                    pass  # no tick in 1s — existing cache used for clock-driven checks

                # Coalesce: drain all remaining queued ticks, latest LTP per symbol wins
                if got_tick:
                    coalesced = 0
                    while not self._tick_queue.empty():
                        try:
                            msg = self._tick_queue.get_nowait()
                            self._ltp_cache[msg["symbol"]] = msg["ltp"]
                            self._ltt_cache[msg["symbol"]] = msg.get("ltt", 0)
                            self._vol_cache[msg["symbol"]] = msg.get("vol", 0)
                            # Health-only: keep per-symbol received-time fresh on the coalesce
                            # drain too, else coalesced symbols look stale despite fresh ticks.
                            self._tick_received_at_cache[msg["symbol"]] = datetime.now(MARKET_TZ)
                            coalesced += 1
                        except asyncio.QueueEmpty:
                            break
                    depth = self._tick_queue.qsize()
                    if coalesced > 0:
                        logger.debug(
                            f"TICK_COALESCED | batch={coalesced + 1} | remaining={depth}"
                        )
                    if depth > 20:
                        logger.warning(f"TICK_QUEUE_DEPTH | depth={depth}")

                now = datetime.now(MARKET_TZ)
                if self._is_market_hours(now):
                    await self._tick_update(self._ltp_cache)
                    # EARLY 09:15 OPEN (Session-21) — PRIMARY: seed day_open from the
                    # 1-min 09:15 candle OPEN (CE+PE) via Fyers history, available within
                    # seconds of 09:15:00 and EQUAL to the 09:18 finalized 3-min open
                    # (proven). Correct + deterministic. Runs BEFORE broker open_price so
                    # the (erratic, non-deterministic) quote open is only a fallback.
                    await self._acquire_candle_0915_open(now)
                    # BROKER_OPTION_OPEN_0915 — FALLBACK only: displayed day_open from
                    # CE+PE broker open_price for strikes the candle open hasn't confirmed
                    # yet. No-op once acquired/confirmed.
                    await self._acquire_broker_option_open(now)
                # Stale-tick reconnect/resubscribe watchdog (health-only; never touches
                # candle/signal/exit logic). Runs every loop iteration; internally guarded
                # by market-hours, subscription, cooldown and already-reconnecting checks.
                self._tick_feed_watchdog(now)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"TICK_LOOP_ERROR [{self.config.index.value}]: {e}", exc_info=True)
        logger.info(f"TICK_LOOP: stopped [{self.config.index.value}]")

    # ──────────────────────────────────────────────────────────────────────
    # BROKER_OPTION_OPEN_0915 — displayed day_open owner (product rule)
    # ----------------------------------------------------------------------
    # Displayed OPEN = CE.open_price + PE.open_price, taken from the FYERS quote
    # payload (open_price), NOT LTP / high / low / close / 3-min candle open.
    # Acquired from 09:15:00 IST (target <= 09:15:03); owns StrikeState.day_open
    # before REST_CANDLE_0915 / FINALIZED_CANDLE_0915 (those are guarded at their
    # writers and become diagnostic-only once this source is set). No-op once a
    # strike is acquired. Read-only w.r.t. broker (quote fetch only, no orders).
    # ──────────────────────────────────────────────────────────────────────
    # EARLY 09:15 OPEN via 1-min candle (Session-21 — PRIMARY day_open source).
    # The 09:15 1-min candle OPEN == the 09:18 finalized 3-min OPEN (both are the
    # first trade at 09:15:00) — proven equal on live Fyers data. Reading it from
    # Fyers HISTORY (resolution="1") gives a CORRECT + DETERMINISTIC straddle open
    # within seconds of 09:15, instead of waiting for the 09:18 3-min boundary. It
    # is server-consolidated (identical across environments), unlike the broker
    # quote open_price (erratic/non-deterministic) or the live first tick.
    @staticmethod
    def _find_0915_open(rows) -> float | None:
        """OPEN of the 09:15:00 bar from a Fyers history result, else None."""
        if isinstance(rows, dict):
            rows = rows.get("candles") or rows.get("data") or []
        for c in (rows or []):
            try:
                if isinstance(c, dict):
                    if "09:15:00" in str(c.get("date", "")):
                        return round(float(c["open"]), 2)
                else:  # [epoch, open, high, low, close, volume]
                    ts = datetime.fromtimestamp(int(c[0]), MARKET_TZ)
                    if ts.hour == 9 and ts.minute == 15 and ts.second == 0:
                        return round(float(c[1]), 2)
            except Exception:
                continue
        return None

    async def _acquire_candle_0915_open(self, now: datetime) -> None:
        # Window: ~09:15:03 → 09:16:59 (the 1-min 09:15 bar's open is fixed at the
        # first 09:15:00 trade; we poll until Fyers serves it). Throttled to ~2s so
        # the serialized history endpoint is not saturated. Only un-confirmed strikes.
        if now.hour != 9 or now.minute < 15 or now.minute > 16:
            return
        # LIVE-13 follow-up: acquisition is DATA-DRIVEN, not clock-driven. No fixed
        # head-start delay (the old `now.second < 3` gate let the broker open_price
        # win the 09:15:00-02 race and lock the strike before the candle could be
        # tried). We poll from 09:15:00 onward and retry until Fyers serves the
        # 09:15 1-min bar; the throttle below only rate-limits the serialized
        # history endpoint between retries — it is not a delay on acquisition.
        _last = getattr(self, "_last_candle0915_attempt", None)
        if _last is not None and (now - _last).total_seconds() < 2.0:
            return
        self._last_candle0915_attempt = now

        pending = []
        for label in STRIKE_ORDER:
            s = self.strikes.get(label)
            sc = self._get_strike_config(label)
            if s is None or sc is None or not sc.enabled or s.strike_price <= 0:
                continue
            if s.day_open_confirmed:  # already owned by candle/broker/finalized
                continue
            pending.append(label)
        if not pending:
            return

        from app.models.fyers_model import fetch_symbol_history
        from app.strategy.data_engine import build_fyers_symbol
        today = now.strftime("%Y-%m-%d")
        for label in pending:
            s = self.strikes[label]
            ce_sym = build_fyers_symbol(self.config.index.value, s.strike_price, "CE",
                                        self.config.expiry_yy, self.config.expiry_mm, self.config.expiry_dd)
            pe_sym = build_fyers_symbol(self.config.index.value, s.strike_price, "PE",
                                        self.config.expiry_yy, self.config.expiry_mm, self.config.expiry_dd)
            try:
                ce_rows, pe_rows = await asyncio.gather(
                    fetch_symbol_history(ce_sym, resolution="1", range_from=today, range_to=today),
                    fetch_symbol_history(pe_sym, resolution="1", range_from=today, range_to=today),
                )
            except Exception as exc:  # noqa: BLE001 — never break the tick loop
                logger.info(f"CANDLE_0915_OPEN_PENDING | strike={label.value} | reason=FETCH_ERROR:{type(exc).__name__}")
                continue
            ce_o = self._find_0915_open(ce_rows)
            pe_o = self._find_0915_open(pe_rows)
            if ce_o is None or ce_o <= 0 or pe_o is None or pe_o <= 0:
                continue  # bar not served yet — retry next sweep
            s.ce_day_open = ce_o
            s.pe_day_open = pe_o
            s.day_open = round(ce_o + pe_o, 2)
            s.day_open_source = "REST_CANDLE_0915"
            s.day_open_confirmed = True
            s.day_open_mismatch = False
            s.day_open_timestamp = now.isoformat()
            logger.info(
                f"ANCHOR_ACQUIRED [CANDLE_0915_1MIN_OPEN] [{label.value}]: "
                f"ce={ce_o:.2f} pe={pe_o:.2f} day_open={s.day_open:.2f} "
                f"acquiredAt={now.strftime('%H:%M:%S')} confirmed=True — "
                f"finalized 09:18 candle will corroborate"
            )

    # ──────────────────────────────────────────────────────────────────────
    async def _acquire_broker_option_open(self, now: datetime) -> None:
        # Window: 09:15:00 onward only (no pre-open open_price — that is yesterday's).
        if (now.hour < 9) or (now.hour == 9 and now.minute < 15):
            return

        # Strikes still needing broker open: enabled, priced, not already broker-owned.
        pending_labels = []
        for label in STRIKE_ORDER:
            s = self.strikes.get(label)
            sc = self._get_strike_config(label)
            if s is None or sc is None or not sc.enabled or s.strike_price <= 0:
                continue
            # Never overwrite an already-confirmed anchor (LIVE_TICK_0915_CONFIRMED, a
            # corroborated broker open, or any finalized/REST candle source all set
            # confirmed=True). Also skip a broker open already set this session (confirmed or
            # not) — its confirmation is upgraded later by the finalized-candle reconciliation,
            # not by re-running this acquirer.
            if s.day_open_confirmed or s.day_open_source in (
                "BROKER_OPTION_OPEN_0915", "BROKER_OPTION_OPEN_0915_PROVISIONAL"
            ):
                continue
            pending_labels.append(label)
        if not pending_labels:
            return

        from app.strategy.data_engine import build_fyers_symbol

        sym_map = {}
        all_syms = []
        for label in pending_labels:
            s = self.strikes[label]
            ce = build_fyers_symbol(self.config.index.value, s.strike_price, "CE",
                                    self.config.expiry_yy, self.config.expiry_mm, self.config.expiry_dd)
            pe = build_fyers_symbol(self.config.index.value, s.strike_price, "PE",
                                    self.config.expiry_yy, self.config.expiry_mm, self.config.expiry_dd)
            sym_map[label] = (ce, pe)
            all_syms.extend([ce, pe])

        try:
            from app.models.fyers_model import fetch_quotes
            resp = await asyncio.to_thread(fetch_quotes, all_syms, False)
        except Exception as exc:  # noqa: BLE001 — never break the tick loop
            logger.warning(f"BROKER_OPTION_OPEN_PENDING | reason=QUOTE_FETCH_FAILED | err={exc}")
            return
        if not resp or resp.get("s") != "ok" or not resp.get("d"):
            logger.warning("BROKER_OPTION_OPEN_PENDING | reason=QUOTE_PAYLOAD_MISSING")
            # Broker quote batch failed — still attempt finalized-candle recovery for
            # any provisional pending strike that has its 09:15 candle in _finalized_ohlc.
            # This is the same recovery as the per-strike Case 1 path; we run it here
            # because the early return would otherwise skip the per-strike loop entirely.
            _today = now.date()
            for _rl in pending_labels:
                _rs = self.strikes[_rl]
                if _rs.day_open_source == "FINALIZED_CANDLE_0915_RECOVERY":
                    continue
                _rfin = self._finalized_0915_candle(_rl, _today)
                if _rfin is not None and _rfin.get("open") is not None:
                    _rs.day_open = round(float(_rfin["open"]), 2)
                    _rs.ce_day_open = _rfin.get("ce_open", _rs.ce_day_open)
                    _rs.pe_day_open = _rfin.get("pe_open", _rs.pe_day_open)
                    _rs.day_open_source = "FINALIZED_CANDLE_0915_RECOVERY"
                    _rs.day_open_confirmed = True
                    _rs.day_open_mismatch = False
                    _rs.day_open_timestamp = now.isoformat()
                    logger.warning(
                        f"BROKER_OPTION_OPEN_RECOVERY_USED | strike={_rl.value} | "
                        f"finalizedOpen={_rs.day_open:.2f} | reason=QUOTE_PAYLOAD_MISSING_RECOVERY"
                    )
            return
        qmap = {d.get("n"): (d.get("v") or {}) for d in resp["d"] if isinstance(d, dict)}

        _today = now.date()

        def _f(x):
            try:
                v = float(x)
                return v if math.isfinite(v) else None
            except (TypeError, ValueError):
                return None

        def _tt_today(v: dict) -> bool:
            # FYERS option quote `tt` behaves like a SESSION DATE-STAMP (midnight UTC
            # of the session), NOT a live last-trade epoch — so we check its DATE,
            # never an age. Absent tt cannot disprove freshness (volume guard covers it).
            tt = v.get("tt")
            if not tt:
                return True
            try:
                return datetime.fromtimestamp(int(tt), MARKET_TZ).date() == _today
            except (OSError, OverflowError, ValueError):
                return False

        for label in pending_labels:
            ce_sym, pe_sym = sym_map[label]
            strike = self.strikes[label]
            cev = qmap.get(ce_sym)
            pev = qmap.get(pe_sym)
            reason = None
            ce_o = pe_o = None
            ce_v = pe_v = 0
            if cev is None or pev is None:
                reason = "SYMBOL_MISMATCH" if (ce_sym not in qmap or pe_sym not in qmap) else "QUOTE_PAYLOAD_MISSING"
            else:
                ce_o = _f(cev.get("open_price"))
                pe_o = _f(pev.get("open_price"))
                ce_v = int(_f(cev.get("volume")) or 0)
                pe_v = int(_f(pev.get("volume")) or 0)
                if ce_o is None or ce_o <= 0:
                    reason = "CE_OPEN_MISSING"
                elif pe_o is None or pe_o <= 0:
                    reason = "PE_OPEN_MISSING"
                elif ce_v <= 0:
                    reason = "CE_VOLUME_ZERO"
                elif pe_v <= 0:
                    reason = "PE_VOLUME_ZERO"
                elif not (_tt_today(cev) and _tt_today(pev)):
                    reason = "TT_DATE_MISMATCH"

            if reason is not None:
                # Broker open not available THIS iteration — KEEP RETRYING next tick.
                # 09:15:03 is the SLA target, NOT a stop: this method runs every tick
                # loop iteration and re-attempts until the strike becomes broker-owned.
                # Throttle: log PENDING only when the reason changes per strike.
                _plog = getattr(self, "_broker_pending_logged", None)
                if _plog is None:
                    _plog = {}
                    self._broker_pending_logged = _plog
                if _plog.get(label) != reason:
                    _plog[label] = reason
                    logger.info(f"BROKER_OPTION_OPEN_PENDING | strike={label.value} | reason={reason}")

                # RARE recovery (Case 1): broker still unavailable AND a FINALIZED 09:15
                # candle now exists (≈09:18+, after minutes of retries). Recover from the
                # FINALIZED candle (never early REST), clearly labelled. Preferred over
                # leaving OPEN pending indefinitely; idempotent via the source guard.
                _fin = self._finalized_0915_candle(label, _today)
                if _fin is not None and _fin.get("open") is not None \
                        and strike.day_open_source != "FINALIZED_CANDLE_0915_RECOVERY":
                    _old_src = strike.day_open_source
                    _old_open = strike.day_open
                    strike.day_open = round(float(_fin["open"]), 2)
                    strike.ce_day_open = _fin.get("ce_open", strike.ce_day_open)
                    strike.pe_day_open = _fin.get("pe_open", strike.pe_day_open)
                    strike.day_open_source = "FINALIZED_CANDLE_0915_RECOVERY"
                    strike.day_open_confirmed = True
                    strike.day_open_mismatch = False
                    strike.day_open_timestamp = now.isoformat()
                    logger.warning(
                        f"BROKER_OPTION_OPEN_RECOVERY_USED | strike={label.value} | brokerOpen=None | "
                        f"finalizedOpen={strike.day_open:.2f} | diff=None | oldSource={_old_src} | "
                        f"newSource=FINALIZED_CANDLE_0915_RECOVERY | reason=BROKER_OPEN_UNAVAILABLE | "
                        f"oldOpen={_old_open}"
                    )
                elif strike.day_open is None:
                    # No finalized candle yet — keep pending/unreliable, do NOT set a
                    # wrong REST/finalized normal-path value. Keep retrying broker.
                    strike.day_open_source = "OPEN_PENDING_BROKER_OPTION_OPEN"
                continue

            # Broker option open sets the DISPLAYED day_open value so the UI has a number from
            # 09:15:00 (no waiting for the 09:18 candle). But broker open_price has a history
            # of being stale/divergent (subscription-snapshot corruption), so it is NOT trusted
            # as confirmed on its own — it is CORROBORATED against the finalized 09:15 straddle
            # candle. confirmed=True only when the candle is available AND matches within
            # tolerance; otherwise the value is shown but openReliable stays false (honest)
            # until the finalized-candle reconciliation in _update_strike_data upgrades it.
            _bro_open = round(ce_o + pe_o, 2)
            strike.ce_day_open = ce_o
            strike.pe_day_open = pe_o
            strike.day_open = _bro_open
            strike.day_open_mismatch = False
            strike.day_open_timestamp = now.isoformat()
            # PRIMARY AUTHORITY (Session 20 — day_open determinism fix): the Fyers
            # exchange-published open_price is the single, deterministic, cross-environment-
            # identical session open. It is validated AT ACQUISITION by the per-leg guards
            # above (open_price>0, volume>0, tt==today), so it is trusted as CONFIRMED at
            # ~09:15:00 — no longer gated on the ~09:18 finalized candle. This is what makes
            # day_open available-at-09:15 AND deterministic (two subscribers receive the same
            # exchange open, unlike independently-received first ticks).
            # The finalized 09:15 candle remains the VALIDATOR/CORRECTOR: the
            # BROKER_OPTION_OPEN_0915 branch in _update_strike_data corroborates (no-op when
            # already confirmed) or, on >1.0 divergence, corrects to
            # FINALIZED_CANDLE_0915_CORRECTED_BROKER_OPEN.
            _BROKER_CORROBORATION_TOL = 1.00
            _fin_corr = self._finalized_0915_candle(label, _today)
            if _fin_corr is not None and _fin_corr.get("open") is not None:
                _fin_open_v = float(_fin_corr["open"])
                if abs(_bro_open - _fin_open_v) <= _BROKER_CORROBORATION_TOL:
                    # Finalized candle already present AND corroborates → confirmed.
                    strike.day_open_source = "BROKER_OPTION_OPEN_0915"
                    strike.day_open_confirmed = True
                    _corr_note = f"CORROBORATED finalizedOpen={_fin_open_v:.2f} confirmed=True"
                else:
                    # Finalized candle already present AND diverges >tol → broker value is
                    # suspect. Keep it SHOWN but NOT confirmed; the finalized corrector in
                    # _update_strike_data reconciliation replaces it. (Safety: never confirm a
                    # broker open the independent finalized candle already contradicts.)
                    strike.day_open_source = "BROKER_OPTION_OPEN_0915_PROVISIONAL"
                    strike.day_open_confirmed = False
                    _corr_note = (
                        f"UNCORROBORATED finalizedOpen={_fin_open_v:.2f} "
                        f"diff>{_BROKER_CORROBORATION_TOL} confirmed=False"
                    )
            else:
                # NO finalized 09:15 candle yet — the normal ~09:15:00 case.
                # LIVE-13 follow-up (reverses Session-20 broker-primary): the broker
                # quote open_price is shown for observability ONLY and is NOT trusted as
                # confirmed during the acquisition window. The 09:15 1-min candle
                # (_acquire_candle_0915_open, which runs BEFORE this) is the single source
                # allowed to CONFIRM day_open while the window is open; it overwrites this
                # provisional value as soon as Fyers serves the bar. If the candle never
                # arrives, the EXISTING finalized-candle recovery confirms it unchanged:
                # Tier-2 live recovery (_process_bar) or _backfill_strikes reconciliation.
                strike.day_open_source = "BROKER_OPTION_OPEN_0915_PROVISIONAL"
                strike.day_open_confirmed = False
                _corr_note = (
                    "confirmed=False PROVISIONAL (display only — 09:15 1-min candle is the "
                    "confirming authority; broker open_price not promoted over a valid candle)"
                )
            logger.info(
                f"BROKER_OPTION_OPEN_ACQUIRED | strike={label.value} | k={strike.strike_price} | "
                f"ce={ce_sym} pe={pe_sym} | ceOpen={ce_o:.2f} peOpen={pe_o:.2f} "
                f"dayOpen={strike.day_open:.2f} | ceVol={ce_v} peVol={pe_v} | "
                f"ceTt={cev.get('tt')} peTt={pev.get('tt')} | ts={strike.day_open_timestamp} | {_corr_note}"
            )

    def _finalized_0915_candle(self, label, today_date) -> dict | None:
        """Read-only lookup of the FINALIZED 09:15 straddle candle for a label (today).

        Returns the candle dict (with 'open'/'ce_open'/'pe_open') from
        self._finalized_ohlc, or None if not yet present. Used only for the rare
        broker-open recovery/comparison paths — never mutates anything.
        """
        fin = getattr(self, "_finalized_ohlc", None)
        if not fin:
            return None
        _td = today_date.isoformat()
        for (_lk, _ik), _c in fin.items():
            if _lk == label and "09:15:00" in _ik and str(_ik)[:10] == _td:
                return _c
        return None

    async def _tick_update(self, ltp_map: dict[str, float]) -> None:
        """
        Single tick evaluation: update strike close/ltp fields, evaluate tick-authority
        exit and entry controls against the provided ltp_map.

        ltp_map is _ltp_cache from _tick_loop — the latest known LTP per symbol,
        accumulated from WS ticks. Using the full cache means each strike can form a
        synthetic straddle price even when CE and PE ticks arrive at different moments.

        Candle indicators (RSI, EMA, VWMA, VWAP, ADX, CHOP), regime classification,
        signal generation, and Smart Exit remain candle-authority — only updated in
        _update_strike_data() on 3-min close via _process_bar().
        """
        from app.strategy.data_engine import build_fyers_symbol
        from app.models.market_model import is_trading_session

        # Phase B3 — tick path gates on MARKET-DATA readiness (WS subscribed), NOT
        # strategy warmup. This lets the 09:15 OPEN provisional anchor + Ignore Logic
        # timed entries fire as soon as ticks flow, even while indicator backfill is
        # still completing (typical after a pre-market hot reload at 09:07–09:08).
        # Normal signal entries remain gated by `signal_ready` in _process_bar (which
        # requires seeded indicators), so they cannot fire pre-warmup.
        if not self._market_data_armed:
            return

        # --- 1. Build strike-to-symbol map (no I/O) ---
        strike_symbols: dict[StrikeLabel, tuple[str, str]] = {}

        for label in STRIKE_ORDER:
            strike = self.strikes.get(label)
            strike_cfg = self._get_strike_config(label)
            if not strike or not strike_cfg or not strike_cfg.enabled:
                continue
            if strike.strike_price <= 0:
                continue
            ce_sym = build_fyers_symbol(
                self.config.index.value, strike.strike_price, "CE",
                self.config.expiry_yy, self.config.expiry_mm, self.config.expiry_dd,
            )
            pe_sym = build_fyers_symbol(
                self.config.index.value, strike.strike_price, "PE",
                self.config.expiry_yy, self.config.expiry_mm, self.config.expiry_dd,
            )
            strike_symbols[label] = (ce_sym, pe_sym)

        if not strike_symbols:
            return

        now = datetime.now(MARKET_TZ)

        # ── IST date-roll guard (root cause of stale provisional anchor) ───────────
        # For an engine running continuously across midnight, `day_reset()` previously
        # fired ONLY when `_process_bar` saw a date change (~09:18 IST, first bar of the
        # new day). That left yesterday's `ce_session_tick_valid=True`, `ce_first_session_*`,
        # and `strike.day_open` lingering in memory between 09:15 and ~09:18 — which both
        # (a) made `strike.day_open is None` False, blocking the provisional branch entirely,
        # and (b) prevented the per-leg gate from capturing today's first valid tick into
        # `ce_first_session_ltt`, so the offset check used yesterday's epoch.
        # Pull the date-roll forward to whichever loop (tick or candle) runs first.
        today_str = now.strftime("%Y-%m-%d")
        if self.state.daily.date and self.state.daily.date != today_str:
            logger.info(
                f"TICK_DATE_ROLL | {self.state.daily.date} -> {today_str} "
                f"| triggering day_reset from tick path so provisional 09:15 anchor "
                f"can capture today's first valid CE+PE ticks"
            )
            self.day_reset()
            self.state.daily.date = today_str

        session_active = is_in_session(now)
        short_start_ok = can_short_start(now, self.config.short.start_time)
        long_start_ok = can_long_start(now, self.config.long.start_time)
        # Session-open epoch: 09:15:00 IST today — used to validate that WS ticks
        # are from the current session, not the WS subscription snapshot (which carries
        # yesterday's LTP for options that haven't yet traded in today's session).
        session_open_ts = now.replace(hour=9, minute=15, second=0, microsecond=0).timestamp()

        # Phase 1 tick-freshness gate: recompute MTM trust each tick. Starts trusted;
        # set False below if any strike holding a position is stale. Strategy math is
        # never affected — this only flags the floating P&L shown to the UI.
        self.mtm_trusted = True

        # --- 3. Per-strike: update LTP and tick-authority controls ---
        for label in STRIKE_ORDER:
            if label not in strike_symbols:
                continue

            strike = self.strikes[label]
            strike_cfg = self._get_strike_config(label)
            ce_sym, pe_sym = strike_symbols[label]

            ce_ltp = ltp_map.get(ce_sym)
            pe_ltp = ltp_map.get(pe_sym)
            if ce_ltp is None or pe_ltp is None:
                # No quote at all for a leg → cannot trade or trust MTM for this strike.
                strike.tick_stale = True
                if not strike.is_flat:
                    self.mtm_trusted = False
                if strike.tick_high is None:
                    logger.info(f"TICK_WAITING_FOR_FIRST_QUOTE | strike={label.value}")
                continue

            tick_price = ce_ltp + pe_ltp

            # Mark per-leg session validity: a leg must satisfy BOTH:
            #   (a) last_traded_time >= 09:15 IST today (existing Bug #1 guard)
            #   (b) vol_traded_today > 0 (Bug #2 guard)
            # Rationale for (b): Fyers initial subscription snapshot stamps
            # last_traded_time = 09:15:00 while still serving previous-session LTP.
            # vol_traded_today stays 0 on that snapshot because no market trade has
            # occurred yet, so it is the only reliable proof that a real tick arrived.
            ce_ltt = self._ltt_cache.get(ce_sym, 0)
            pe_ltt = self._ltt_cache.get(pe_sym, 0)
            ce_vol = self._vol_cache.get(ce_sym, 0)
            pe_vol = self._vol_cache.get(pe_sym, 0)
            if ce_ltt > 0 and ce_ltt >= session_open_ts and ce_vol > 0:
                if not strike.ce_session_tick_valid:
                    if ce_ltp > 0 and math.isfinite(ce_ltp):
                        strike.ce_first_session_ltp = ce_ltp
                        strike.ce_first_session_ltt = ce_ltt
                        strike.ce_first_session_vol = ce_vol
                        strike.ce_first_session_seen_at = now.isoformat()
                    logger.info(
                        f"CE_SESSION_TICK_VALID | strike={label.value} "
                        f"| ltp={ce_ltp:.2f} | ltt={ce_ltt} | vol={ce_vol}"
                    )
                    if not strike.pe_session_tick_valid:
                        logger.info(
                            f"ANCHOR_PENDING [LIVE_TICK_WAITING_BOTH_LEGS] [{label.value}]: "
                            f"ce_seen=True pe_seen=False"
                        )
                strike.ce_session_tick_valid = True
            if pe_ltt > 0 and pe_ltt >= session_open_ts and pe_vol > 0:
                if not strike.pe_session_tick_valid:
                    if pe_ltp > 0 and math.isfinite(pe_ltp):
                        strike.pe_first_session_ltp = pe_ltp
                        strike.pe_first_session_ltt = pe_ltt
                        strike.pe_first_session_vol = pe_vol
                        strike.pe_first_session_seen_at = now.isoformat()
                    logger.info(
                        f"PE_SESSION_TICK_VALID | strike={label.value} "
                        f"| ltp={pe_ltp:.2f} | ltt={pe_ltt} | vol={pe_vol}"
                    )
                    if not strike.ce_session_tick_valid:
                        logger.info(
                            f"ANCHOR_PENDING [LIVE_TICK_WAITING_BOTH_LEGS] [{label.value}]: "
                            f"ce_seen=False pe_seen=True"
                        )
                strike.pe_session_tick_valid = True

            # ── LIVE_TICK_0915_CONFIRMED: seed day_open from first valid session ticks ──
            # PRIMARY anchor (ranks above broker open). Per-leg capture within a bounded 60s
            # window; combined straddle anchor set + confirmed once BOTH legs have an in-window
            # tick. The finalized 09:15 candle corroborates (kept) or, only on a >10pt bad
            # print, corrects it later.
            #
            # Safety guards (mostly upstream by the per-leg session-tick validity gate above):
            #   - both CE and PE LTP > 0 and math.isfinite (line ~1477/1494)
            #   - both CE and PE ltt > 0 and ltt >= session_open_ts (line ~1475/1492 — blocks
            #     premarket/yesterday epochs; today's 09:15 IST epoch is strictly > yesterday's)
            #   - both CE and PE vol_traded_today > 0 (line ~1475/1492 — blocks broker snapshot)
            #   - strike.day_open is None — once a finalized anchor sets day_open, this branch
            #     cannot fire, so finalized authority is preserved.
            # Window relaxed 5s -> 60s and applied PER LEG (was: both legs coupled within 5s,
            # which rejected the whole strike if either leg's first trade was a few seconds
            # late). The window stays BOUNDED for two reasons: (1) it keeps the anchor close
            # to the true 09:15 open; (2) it is the guard that prevents a MID-SESSION RESTART
            # from stamping a late "first session tick" (e.g. 14:56) as the 09:15 open — such
            # a tick's ltt offset is far outside the window and is rejected.
            _TICK_TOL_S = 60
            # Session 20 (day_open determinism): the live tick is PROVISIONAL/display-only and
            # may seed a SHOWN value ONLY when no day_open exists yet. It must NOT overwrite any
            # existing day_open — including a rare BROKER_OPTION_OPEN_0915_PROVISIONAL (broker
            # open that already diverged >1.0 from the finalized candle), which the finalized
            # corrector owns. The prior `_broker_prov` overwrite path is removed: a tick can
            # never displace a broker-sourced value.
            if strike.day_open is None:
                _ce_tick_ready = strike.ce_first_session_ltp is not None and strike.ce_first_session_ltp > 0
                _pe_tick_ready = strike.pe_first_session_ltp is not None and strike.pe_first_session_ltp > 0
                _ce_off = (strike.ce_first_session_ltt - session_open_ts) if strike.ce_first_session_ltt > 0 else -1
                _pe_off = (strike.pe_first_session_ltt - session_open_ts) if strike.pe_first_session_ltt > 0 else -1
                _ce_offset_pass = 0 <= _ce_off <= _TICK_TOL_S
                _pe_offset_pass = 0 <= _pe_off <= _TICK_TOL_S

                # PER-LEG independence: set each leg's day_open as soon as that leg has a
                # valid in-window first session tick. A missing/late opposite leg must NOT
                # block the valid leg. The combined straddle anchor (below) still requires
                # both legs — a straddle open is CE+PE by definition.
                if _ce_tick_ready and _ce_offset_pass and strike.ce_day_open is None:
                    strike.ce_day_open = strike.ce_first_session_ltp
                if _pe_tick_ready and _pe_offset_pass and strike.pe_day_open is None:
                    strike.pe_day_open = strike.pe_first_session_ltp

                # Today's IST trading date — used by the diagnostic to surface yesterday-tick
                # rejections explicitly. The epoch comparison above is already correct
                # (today's session_open_ts > yesterday's epoch), this is reporting only.
                _today_ist_date = now.date()
                def _ltt_date_today(ltt_epoch: int) -> bool:
                    try:
                        return ltt_epoch > 0 and datetime.fromtimestamp(ltt_epoch, MARKET_TZ).date() == _today_ist_date
                    except (OSError, OverflowError, ValueError):
                        return False
                _ce_ltt_date_today = _ltt_date_today(strike.ce_first_session_ltt)
                _pe_ltt_date_today = _ltt_date_today(strike.pe_first_session_ltt)

                # Combined straddle anchor: both legs must have a valid in-window live tick.
                # A genuine session tick (vol>0, ltt>=09:15 IST, in-window) is a real exchange
                # trade — it is treated as CONFIRMED (day_open_confirmed=True), which:
                #   (a) makes it the trusted primary source (ranks ABOVE broker open_price), and
                #   (b) protects it from the REST/backfill/Tier1/Tier2/early anchor writers, all
                #       of which already skip when day_open_confirmed is True.
                # The finalized 09:15 candle later CORROBORATES it (kept within tolerance) and
                # only CORRECTS it on a materially divergent bad print (>10pt) — see the
                # LIVE_TICK_0915_CONFIRMED branch in _update_strike_data reconciliation.
                _accepted = (
                    strike.ce_day_open is not None and strike.pe_day_open is not None
                    and _ce_tick_ready and _pe_tick_ready
                    and _ce_offset_pass and _pe_offset_pass
                )
                if _accepted:
                    # DEMOTED (Session 20 — day_open determinism fix): the live first-session
                    # tick is PROVISIONAL/DISPLAY-ONLY and is NEVER authoritative. Each
                    # environment receives a different first tick, so a confirmed tick anchor
                    # made day_open non-deterministic across Local/Staging (proven: S3 5.3pt,
                    # S4 8.0pt divergence). The tick now only seeds a SHOWN value while the
                    # deterministic primary (BROKER_OPTION_OPEN_0915) is still pending; the
                    # broker-open acquirer (confirmed=False guard at line ~1734) overwrites it
                    # as soon as the exchange open_price is available, and REST/finalized
                    # validate/correct it. confirmed stays False so openReliable stays False
                    # until a deterministic source confirms it.
                    strike.day_open = round(strike.ce_day_open + strike.pe_day_open, 2)
                    strike.day_open_source = "LIVE_TICK_0915_PROVISIONAL"
                    strike.day_open_confirmed = False
                    strike.day_open_mismatch = False
                    strike.day_open_timestamp = max(
                        strike.ce_first_session_seen_at or "",
                        strike.pe_first_session_seen_at or "",
                    ) or now.isoformat()
                    logger.info(
                        f"ANCHOR_PROVISIONAL [LIVE_TICK_0915_PROVISIONAL] [{label.value}]: "
                        f"ce={strike.ce_day_open:.2f} pe={strike.pe_day_open:.2f} "
                        f"day_open={strike.day_open:.2f} "
                        f"ce_ltt={strike.ce_first_session_ltt} pe_ltt={strike.pe_first_session_ltt} "
                        f"ce_off={_ce_off}s pe_off={_pe_off}s tol={_TICK_TOL_S}s "
                        f"confirmed=False — display only; BROKER_OPTION_OPEN_0915 is authoritative"
                    )

                # ── One-shot decision diagnostic (Part B) ────────────────────────
                # Emits exactly once per strike per session, when there is enough evidence
                # to attribute accept/reject (both ticks ready, OR we are at least
                # _TICK_TOL_S past session open so missing-tick reasons are stable).
                if label not in self._prov_anchor_logged:
                    _sec_since_open = (now.timestamp() - session_open_ts)
                    _have_decision = (_ce_tick_ready and _pe_tick_ready) or _sec_since_open >= _TICK_TOL_S
                    if _have_decision:
                        if not _ce_tick_ready and not strike.ce_session_tick_valid:
                            _reject = "CE_TICK_MISSING"
                        elif not _pe_tick_ready and not strike.pe_session_tick_valid:
                            _reject = "PE_TICK_MISSING"
                        elif not _ce_tick_ready:
                            _reject = "CE_LTP_INVALID"
                        elif not _pe_tick_ready:
                            _reject = "PE_LTP_INVALID"
                        elif strike.ce_first_session_ltt <= 0:
                            _reject = "CE_LTT_MISSING"
                        elif strike.pe_first_session_ltt <= 0:
                            _reject = "PE_LTT_MISSING"
                        elif not _ce_ltt_date_today:
                            _reject = "CE_LTT_DATE_NOT_TODAY"
                        elif not _pe_ltt_date_today:
                            _reject = "PE_LTT_DATE_NOT_TODAY"
                        elif strike.ce_first_session_ltt < session_open_ts:
                            _reject = "CE_LTT_BEFORE_SESSION_OPEN"
                        elif strike.pe_first_session_ltt < session_open_ts:
                            _reject = "PE_LTT_BEFORE_SESSION_OPEN"
                        elif strike.ce_first_session_vol <= 0:
                            _reject = "CE_VOLUME_ZERO"
                        elif strike.pe_first_session_vol <= 0:
                            _reject = "PE_VOLUME_ZERO"
                        elif not _ce_offset_pass:
                            _reject = "CE_OFFSET_OUTSIDE_WINDOW"
                        elif not _pe_offset_pass:
                            _reject = "PE_OFFSET_OUTSIDE_WINDOW"
                        else:
                            _reject = "UNKNOWN"
                        _ce_recv = self._tick_received_at_cache.get(ce_sym)
                        _pe_recv = self._tick_received_at_cache.get(pe_sym)
                        logger.info(
                            "ANCHOR_PROVISIONAL_DECISION | "
                            f"label={label.value} strike={strike.strike_price} "
                            f"ce_sym={ce_sym} pe_sym={pe_sym} "
                            f"trading_date={_today_ist_date.isoformat()} "
                            f"session_open_ts={int(session_open_ts)} sec_since_open={_sec_since_open:.1f} "
                            f"day_open_is_none={strike.day_open is None} "
                            f"ce_ltp={ce_ltp} pe_ltp={pe_ltp} "
                            f"ce_first_ltp={strike.ce_first_session_ltp} pe_first_ltp={strike.pe_first_session_ltp} "
                            f"ce_ltt={strike.ce_first_session_ltt} pe_ltt={strike.pe_first_session_ltt} "
                            f"ce_recv_at={_ce_recv.isoformat() if _ce_recv else None} "
                            f"pe_recv_at={_pe_recv.isoformat() if _pe_recv else None} "
                            f"ce_vol={strike.ce_first_session_vol} pe_vol={strike.pe_first_session_vol} "
                            f"ce_tick_ready={_ce_tick_ready} pe_tick_ready={_pe_tick_ready} "
                            f"ce_ltt_date_today={_ce_ltt_date_today} pe_ltt_date_today={_pe_ltt_date_today} "
                            f"ce_after_open={strike.ce_first_session_ltt >= session_open_ts if strike.ce_first_session_ltt > 0 else False} "
                            f"pe_after_open={strike.pe_first_session_ltt >= session_open_ts if strike.pe_first_session_ltt > 0 else False} "
                            f"ce_off={_ce_off}s pe_off={_pe_off}s offset_window_passed={_ce_offset_pass and _pe_offset_pass} "
                            f"decision={'ACCEPTED' if _accepted else 'REJECTED'} "
                            f"reject_reason={'NONE' if _accepted else _reject}"
                        )
                        self._prov_anchor_logged.add(label)

            # Update LTP (tick authority)
            strike.ce_close = ce_ltp
            strike.pe_close = pe_ltp
            strike.close = tick_price

            # Sync current_price for active trades on this strike so MTM P&L is live at tick frequency
            for _trade in self.state.active_trades:
                if _trade.is_active and _trade.strike_label == label:
                    _trade.current_price = strike.close

            # Update intra-bar running high/low (None = no valid quote yet this bar)
            was_first_quote = strike.tick_high is None
            if strike.tick_high is None or tick_price > strike.tick_high:
                strike.tick_high = tick_price
            if strike.tick_low is None or tick_price < strike.tick_low:
                strike.tick_low = tick_price
            if was_first_quote:
                logger.info(f"TICK_FIRST_QUOTE_RECEIVED | strike={label.value} | ltp={tick_price:.2f}")

            # ── Phase 1 hard tick-freshness gate (fail-closed trading freeze) ──────
            # If this strike's CE/PE ticks are stale (older than TICK_TRADE_BLOCK_SEC)
            # or the whole feed is all-stale, FREEZE trading on this strike: no tick
            # exit (SL/TGT/trailing/time), no forced entry. The engine stays alive so
            # the watchdog can restore the feed; the display close was updated above but
            # is flagged stale for the UI. Open positions are intentionally NOT force-
            # exited on a stale price (decision #3). Strategy math is untouched.
            _frozen = self._global_trading_blocked(now) or not (
                self._sym_tick_fresh(ce_sym, now) and self._sym_tick_fresh(pe_sym, now)
            )
            strike.tick_stale = _frozen
            if _frozen:
                if not strike.is_flat:
                    self.mtm_trusted = False
                if not hasattr(self, "_tick_gate_state"):
                    self._tick_gate_state = {}
                if self._tick_gate_state.get(label) is not True:
                    self._tick_gate_state[label] = True
                    _ce_age = self._tick_age(ce_sym, now)
                    _pe_age = self._tick_age(pe_sym, now)
                    logger.warning(
                        f"TICK_GATE_BLOCK | strike={label.value} | ce_age={_ce_age} "
                        f"| pe_age={_pe_age} | block_sec={TICK_TRADE_BLOCK_SEC} "
                        f"| global_all_stale={self._global_trading_blocked(now)}"
                    )
                continue
            else:
                if getattr(self, "_tick_gate_state", {}).get(label) is True:
                    self._tick_gate_state[label] = False
                    logger.info(f"TICK_GATE_CLEAR | strike={label.value} | fresh ticks restored")

            bar = self._build_bar_data(strike, label)

            # --- Tick Exit: Short ---
            if strike.has_short:
                exit_result, new_ll, new_sl_safe = check_short_exit(
                    lSig=strike.lSig,
                    ep=strike.ep,
                    ll=strike.ll,
                    sl_safe=strike.sl_safe,
                    bar_open=strike.open,
                    bar_high=strike.tick_high or tick_price,
                    bar_low=strike.tick_low or tick_price,
                    bar_close=tick_price,
                    ema=bar.ema or 0.0,
                    vwma=bar.vwma or 0.0,
                    fixed_sl=self.config.short.fixed_sl,
                    fixed_target=self.config.short.fixed_target,
                    disable_sl_en=self.config.short.smart_sl_disable,
                    disable_sl_pts=self.config.short.smart_sl_points,
                    use_tsl=self.config.short.trailing_sl.enabled,
                    tsl_trigger=self.config.short.trailing_sl.activation_points,
                    tsl_dist=self.config.short.trailing_sl.trailing_distance,
                    use_hard_exit=self.config.short.time_exit_enabled,
                    hard_exit_hour=self.config.short.time_exit_hour,
                    hard_exit_min=self.config.short.time_exit_minute,
                    current_time=now,
                    buy_cond=False,  # signal-based exit stays candle-only
                )
                strike.ll = new_ll
                strike.sl_safe = new_sl_safe
                _tsl_active = (
                    self.config.short.trailing_sl.enabled
                    and new_ll is not None
                    and strike.ep is not None
                    and (strike.ep - new_ll) >= self.config.short.trailing_sl.activation_points
                )
                strike.trailing_sl_active = _tsl_active
                for _trade in self.state.active_trades:
                    if _trade.is_active and _trade.strike_label == label and _trade.is_short:
                        if new_ll is not None:
                            _trade.lowest_low = new_ll
                        _trade.sl_safe = new_sl_safe
                        _trade.trailing_sl_active = _tsl_active
                        if _tsl_active and new_ll is not None:
                            _trade.trailing_sl_level = new_ll
                if exit_result.should_exit:
                    if exit_result.reason == "TIME_EXIT":
                        target_exit_time = now.replace(
                            hour=self.config.short.time_exit_hour,
                            minute=self.config.short.time_exit_minute,
                            second=0,
                            microsecond=0,
                        )
                        latency_ms = max(0, int((now - target_exit_time).total_seconds() * 1000))
                        self._time_exit_latencies.append(latency_ms)
                        logger.info(
                            f"TIME_EXIT_LATENCY | side=SHORT | strike={label.value} "
                            f"| target_time={self.config.short.time_exit_hour:02d}:{self.config.short.time_exit_minute:02d} "
                            f"| latency_ms={latency_ms}"
                        )
                    logger.info(
                        f"TICK_EXIT_SHORT | strike={label.value} | reason={exit_result.reason} "
                        f"| tick={tick_price:.2f} | ep={strike.ep} | time={now.strftime('%H:%M:%S')}"
                    )
                    await self._execute_exit(label, exit_result, TradeSource.LIVE, now)
                continue  # don't also check entry this tick after exit evaluation

            # --- Tick Exit: Long ---
            if strike.has_long:
                exit_result, new_hh = check_long_exit(
                    lSigLong=strike.lSigLong,
                    epLong=strike.epLong,
                    hh=strike.hh,
                    bar_open=strike.open,
                    bar_high=strike.tick_high or tick_price,
                    bar_low=strike.tick_low or tick_price,
                    bar_close=tick_price,
                    ema=bar.ema or 0.0,
                    vwap=bar.vwap or 0.0,
                    vwma=bar.vwma or 0.0,
                    long_fixed_sl=self.config.long.fixed_sl,
                    long_target=self.config.long.fixed_target,
                    use_long_tsl=self.config.long.trailing_sl.enabled,
                    tsl_long_trigger=self.config.long.trailing_sl.activation_points,
                    tsl_long_dist=self.config.long.trailing_sl.trailing_distance,
                    use_hard_exit=self.config.long.time_exit_enabled,
                    hard_exit_hour=self.config.long.time_exit_hour,
                    hard_exit_min=self.config.long.time_exit_minute,
                    current_time=now,
                    panic_long=False,  # signal-based, stays candle-only
                )
                strike.hh = new_hh
                _tsl_long_active = (
                    self.config.long.trailing_sl.enabled
                    and new_hh is not None
                    and strike.epLong is not None
                    and (new_hh - strike.epLong) >= self.config.long.trailing_sl.activation_points
                )
                strike.trailing_sl_active = _tsl_long_active
                for _trade in self.state.active_trades:
                    if _trade.is_active and _trade.strike_label == label and _trade.is_long:
                        if new_hh is not None:
                            _trade.highest_high = new_hh
                        _trade.trailing_sl_active = _tsl_long_active
                if exit_result.should_exit:
                    if exit_result.reason == "TIME_EXIT":
                        target_exit_time = now.replace(
                            hour=self.config.long.time_exit_hour,
                            minute=self.config.long.time_exit_minute,
                            second=0,
                            microsecond=0,
                        )
                        latency_ms = max(0, int((now - target_exit_time).total_seconds() * 1000))
                        self._time_exit_latencies.append(latency_ms)
                        logger.info(
                            f"TIME_EXIT_LATENCY | side=LONG | strike={label.value} "
                            f"| target_time={self.config.long.time_exit_hour:02d}:{self.config.long.time_exit_minute:02d} "
                            f"| latency_ms={latency_ms}"
                        )
                    logger.info(
                        f"TICK_EXIT_LONG | strike={label.value} | reason={exit_result.reason} "
                        f"| tick={tick_price:.2f} | epLong={strike.epLong} | time={now.strftime('%H:%M:%S')}"
                    )
                    await self._execute_exit(label, exit_result, TradeSource.LIVE, now)
                continue  # don't also check entry this tick after exit evaluation

            # --- Tick Forced Entry (ignore_logic exact-time path) ---
            if strike.is_flat and not strike.forced_entry_used and session_active and is_trading_session(now) and not self._mtm_halted.get("account"):
                # Session integrity guard: require both CE and PE to have received a tick
                # from the current trading session before allowing any forced entry.
                # Blocks entries that would use a WS subscription snapshot (yesterday's LTP)
                # for a leg that hasn't yet traded today.
                if not strike.ce_session_tick_valid or not strike.pe_session_tick_valid:
                    logger.info(
                        f"TICK_ENTRY_BLOCKED_STALE_LEG | strike={label.value} "
                        f"| ce_valid={strike.ce_session_tick_valid} "
                        f"| pe_valid={strike.pe_session_tick_valid} "
                        f"| tick={tick_price:.2f} | time={now.strftime('%H:%M:%S')}"
                    )
                    continue

                scope_ok_short = (
                    self.config.short.scope.is_in_scope(label.value)
                    if self.config.short.restrict_scope else True
                )
                scope_ok_long = (
                    self.config.long.scope.is_in_scope(label.value)
                    if self.config.long.restrict_scope else True
                )

                # Short forced entry: reuses frozen can_enter_short() — bypasses sell_cond
                allowed_short, reason_short = can_enter_short(
                    sell_cond=False,
                    lSig=strike.lSig,
                    lSigLong=strike.lSigLong,
                    cnt_short=strike.cnt_short,
                    short_en=self.config.short.enabled,
                    strike_en=strike_cfg.enabled,
                    max_short_trades=self.config.short.max_trades,
                    restrict_scope=self.config.short.restrict_scope,
                    scope_allowed=scope_ok_short,
                    in_session=session_active,
                    can_short_start=short_start_ok,
                    day_enabled=self.config.short.days.is_enabled(now.weekday()),
                    ignore_logic=self.config.short.ignore_logic,
                    forced_entry_used=strike.forced_entry_used,
                )
                if reason_short == "short_entry_ignore_logic":
                    if not _is_within_timed_entry_window(now, self.config.short.start_time):
                        # Window expired: mark used so this fires once only, not every tick.
                        strike.forced_entry_used = True
                        logger.info(
                            f"TIMED_ENTRY_SKIPPED [SHORT] | strike={label.value} "
                            f"| reason=start_window_expired "
                            f"| now={now.strftime('%H:%M:%S')} "
                            f"| start={self.config.short.start_time} "
                            f"| window={TIMED_ENTRY_WINDOW_SECONDS}s"
                        )
                    else:
                        logger.info(
                            f"TIMED_ENTRY_ALLOWED [SHORT] | strike={label.value} "
                            f"| reason=ignore_logic_start_time "
                            f"| now={now.strftime('%H:%M:%S')} "
                            f"| start={self.config.short.start_time}"
                        )
                        strike.forced_entry_used = True
                        _te_blocked, _te_reason = self._entry_blocked_by_time_exit("SHORT", now)
                        if _te_blocked:
                            logger.info(
                                f"{_te_reason} | side=SHORT(forced) | strike={label.value} | "
                                f"now={now.strftime('%H:%M:%S')} IST"
                            )
                            continue
                        dummy = SignalResult(buy=False, sell=True, trig="FORCED_TICK")
                        forced_open_price = (
                            strike.ce_first_session_ltp + strike.pe_first_session_ltp
                            if strike.ce_first_session_ltp is not None and strike.pe_first_session_ltp is not None
                            else None
                        )
                        logger.info(
                            f"TICK_FORCED_SHORT | strike={label.value} | time={now.isoformat()} | "
                            f"entry_source=FORCED_FIRST_SESSION_TICK | "
                            f"ce_first_ltp={strike.ce_first_session_ltp} | pe_first_ltp={strike.pe_first_session_ltp} | "
                            f"ce_first_ltt={strike.ce_first_session_ltt} | pe_first_ltt={strike.pe_first_session_ltt} | "
                            f"ce_first_vol={strike.ce_first_session_vol} | pe_first_vol={strike.pe_first_session_vol} | "
                            f"ce_latest_ltp={ce_ltp:.2f} | pe_latest_ltp={pe_ltp:.2f} | "
                            f"forced_open_entry_price={forced_open_price} | "
                            f"latest_cache_entry_price={tick_price:.2f} | "
                            f"price_delta={round(forced_open_price - tick_price, 2) if forced_open_price is not None else None}"
                        )
                        await self._execute_entry(label, dummy, TradeSource.LIVE, now, bar, override_entry_price=forced_open_price, is_forced_entry=True)
                        continue

                # Long forced entry: reuses frozen can_enter_long()
                allowed_long, reason_long = can_enter_long(
                    close=tick_price,
                    ema=bar.ema or 0.0,
                    vwma=bar.vwma or 0.0,
                    vwap=bar.vwap or 0.0,
                    adx=strike.indicators.adx if strike.indicators else 0.0,
                    adx_threshold=self.config.long.adx_threshold,
                    t_type="Buy CE",  # placeholder; bypassed by ignore_logic
                    regime="WAIT",    # placeholder; bypassed by ignore_logic
                    lSig=strike.lSig,
                    lSigLong=strike.lSigLong,
                    cnt_long=strike.cnt_long,
                    long_en=self.config.long.enabled,
                    strike_en=strike_cfg.enabled,
                    max_long_trades=self.config.long.max_trades,
                    restrict_scope=self.config.long.restrict_scope,
                    scope_allowed=scope_ok_long,
                    use_strict_long=self.config.long.strict_entry,
                    in_session=session_active,
                    can_long_start=long_start_ok,
                    current_time=now,
                    day_enabled=self.config.long.days.is_enabled(now.weekday()),
                    ignore_logic=self.config.long.ignore_logic,
                    forced_entry_used=strike.forced_entry_used,
                )
                if reason_long == "long_entry_ignore_logic":
                    if not _is_within_timed_entry_window(now, self.config.long.start_time):
                        strike.forced_entry_used = True
                        logger.info(
                            f"TIMED_ENTRY_SKIPPED [LONG] | strike={label.value} "
                            f"| reason=start_window_expired "
                            f"| now={now.strftime('%H:%M:%S')} "
                            f"| start={self.config.long.start_time} "
                            f"| window={TIMED_ENTRY_WINDOW_SECONDS}s"
                        )
                    else:
                        logger.info(
                            f"TIMED_ENTRY_ALLOWED [LONG] | strike={label.value} "
                            f"| reason=ignore_logic_start_time "
                            f"| now={now.strftime('%H:%M:%S')} "
                            f"| start={self.config.long.start_time}"
                        )
                        strike.forced_entry_used = True
                        _te_blocked, _te_reason = self._entry_blocked_by_time_exit("LONG", now)
                        if _te_blocked:
                            logger.info(
                                f"{_te_reason} | side=LONG(forced) | strike={label.value} | "
                                f"now={now.strftime('%H:%M:%S')} IST"
                            )
                            continue
                        dummy = SignalResult(buy=True, sell=False, trig="FORCED_TICK")
                        forced_open_price = (
                            strike.ce_first_session_ltp + strike.pe_first_session_ltp
                            if strike.ce_first_session_ltp is not None and strike.pe_first_session_ltp is not None
                            else None
                        )
                        logger.info(
                            f"TICK_FORCED_LONG | strike={label.value} | time={now.isoformat()} | "
                            f"entry_source=FORCED_FIRST_SESSION_TICK | "
                            f"ce_first_ltp={strike.ce_first_session_ltp} | pe_first_ltp={strike.pe_first_session_ltp} | "
                            f"ce_first_ltt={strike.ce_first_session_ltt} | pe_first_ltt={strike.pe_first_session_ltt} | "
                            f"ce_first_vol={strike.ce_first_session_vol} | pe_first_vol={strike.pe_first_session_vol} | "
                            f"ce_latest_ltp={ce_ltp:.2f} | pe_latest_ltp={pe_ltp:.2f} | "
                            f"forced_open_entry_price={forced_open_price} | "
                            f"latest_cache_entry_price={tick_price:.2f} | "
                            f"price_delta={round(forced_open_price - tick_price, 2) if forced_open_price is not None else None}"
                        )
                        await self._execute_entry(label, dummy, TradeSource.LIVE, now, bar, override_entry_price=forced_open_price, is_forced_entry=True)

        # Persist tick-updated floating P&L for all active trades to DB
        date_str = now.strftime("%Y-%m-%d")
        await update_floating_pnl(self.state, self._index_config.lot_size, date_str)

        # Backend-owned MTM protection — evaluates every tick after P&L update
        if any(getattr(self.config.mtm, _s).enabled for _s in ("account", "strategy", "manual")):
            await self._evaluate_mtm()

        # PNL-B: per-row (trade-keyed) PAPER SL/TARGET evaluation — runs after the
        # floating P&L update above so it reads fresh t.floating_pnl (no recompute).
        await self._evaluate_row_risk_controls(now)

    async def _evaluate_row_risk_controls(self, now: "datetime") -> None:
        """PNL-B — per-row PAPER SL/TARGET evaluator (tick loop).

        Reads cached controls (trade_id -> {sl, target}), refreshed on a ~30s cadence.
        For each active SIGNAL trade with controls: TARGET first (floating_pnl >= target
        → ROW_TARGET_HIT) else SL (floating_pnl <= sl → ROW_SL_HIT). Uses t.floating_pnl
        directly (rupees) — NO recompute. Delegates close to close_strategy_trade_by_id().
        Does not touch MTM, account halt, entry gates, or any other trade.
        """
        # LIVE-13 — per-row SL/TARGET now works in LIVE too: close_strategy_trade_by_id
        # routes to the broker square-off (_live_squareoff_row), and that path's
        # exit-pending guard prevents duplicate exit submits between submit and fill.
        # (No early-return skip for LIVE anymore.)

        # Refresh cache on a ~30s cadence (mirror MTM manual cache).
        self._row_risk_eval_tick += 1
        if self._row_risk_eval_tick == 1 or self._row_risk_eval_tick % 30 == 0:
            try:
                from db.models import load_all_row_risk_controls
                self._row_risk_cache = await load_all_row_risk_controls()
            except Exception as exc:
                logger.warning("ROW_RISK_CACHE_REFRESH_FAILED | %s", exc)

        if not self._row_risk_cache:
            return

        # Snapshot active SIGNAL trades; close mutates active_trades so iterate a copy.
        for t in list(self.state.active_trades):
            if not getattr(t, "is_active", False):
                continue
            origin = getattr(t, "origin_type", None)
            origin_val = origin.value if hasattr(origin, "value") else str(origin)
            if origin_val != "SIGNAL":
                continue

            controls = self._row_risk_cache.get(t.trade_id)
            if not controls:
                continue

            sl = controls.get("sl")
            target = controls.get("target")
            if sl is None and target is None:
                continue

            pnl = getattr(t, "floating_pnl", None)
            if pnl is None:
                continue

            strike = self.strikes.get(t.strike_label)
            if strike is None:
                continue
            exit_price = strike.close

            # TARGET first (LOCKED DECISION 2).
            if target is not None and pnl >= target:
                logger.info(
                    f"TICK_ROW_TGT | trade_id={t.trade_id} | pnl={round(pnl, 2)} | threshold={target}"
                )
                result = await self.close_strategy_trade_by_id(
                    t.trade_id, "ROW_TARGET_HIT", exit_price, now
                )
                if result.get("status") != "success":
                    logger.warning(
                        "ROW_TGT_CLOSE_FAILED | trade_id=%s | %s",
                        t.trade_id, result.get("code"),
                    )
                else:
                    # Drop from cache so we don't re-attempt on a closed trade this cycle.
                    self._row_risk_cache.pop(t.trade_id, None)
                continue

            if sl is not None and pnl <= sl:
                logger.info(
                    f"TICK_ROW_SL | trade_id={t.trade_id} | pnl={round(pnl, 2)} | threshold={sl}"
                )
                result = await self.close_strategy_trade_by_id(
                    t.trade_id, "ROW_SL_HIT", exit_price, now
                )
                if result.get("status") != "success":
                    logger.warning(
                        "ROW_SL_CLOSE_FAILED | trade_id=%s | %s",
                        t.trade_id, result.get("code"),
                    )
                else:
                    self._row_risk_cache.pop(t.trade_id, None)

    async def _backfill_strikes(self) -> None:
        """
        Backfill per-strike candle data.
        Fetches CE+PE candle history with a 3-day warmup, builds straddle candles,
        computes indicators, then replays bar-by-bar.
        """
        now = datetime.now(MARKET_TZ)
        today_str = now.strftime('%Y-%m-%d')
        
        # 3-day warmup
        from datetime import timedelta
        start_dt = now - timedelta(days=3)
        start_dt = start_dt.replace(
            hour=MARKET_OPEN_HOUR, minute=MARKET_OPEN_MINUTE, second=0, microsecond=0
        )

        logger.info(f"Backfill: fetching per-strike data (3-day warmup) {start_dt.strftime('%Y-%m-%d %H:%M')} → {now.strftime('%Y-%m-%d %H:%M')}")
        
        use_snapshots = (self.config.trading_mode == "replay")
        strike_data = await fetch_all_strikes(self.config, start_dt, now, use_snapshots=use_snapshots)

        if not strike_data:
            logger.warning("Backfill: no strike data returned")
            return

        # For each strike, populate candle buffer and compute indicators
        for label, candle_set in strike_data.items():
            strike = self.strikes[label]
            buf = candle_set.straddle_candles

            # Fix B: filter off-grid candles before bootstrap and replay
            _tf = self._index_config.timeframe_minutes
            _filtered = [c for c in buf if _is_on_grid(c["date"], _tf)]
            _removed = len(buf) - len(_filtered)
            if _removed > 0:
                logger.warning(
                    f"OFFGRID_REPLAY_FILTER strike={label.value} "
                    f"before_count={len(buf)} after_count={len(_filtered)} removed_count={_removed}"
                )
            buf = _filtered
            candle_set.straddle_candles = _filtered

            if not buf:
                continue

            if len(buf) < INDICATOR_LENGTH:
                logger.warning(
                    f"REPLAY_DATA_MISSING | strike={label.value} | bars={len(buf)} | "
                    f"required={INDICATOR_LENGTH} | action=CLEAN_START_THIS_STRIKE"
                )
                strike.indicators = IndicatorSnapshot()
                strike.day_open = None
                continue

            # Store the full candle buffer
            self._strike_buffers[label] = buf.copy()

            # Seed day_open only from today's exact 09:15 candle.
            # The 3-day buffer starts 3 days ago — straddle[0] is NOT today's open.
            _today_anchor = next(
                (c for c in buf if today_str in c.get("date", "") and "09:15:00" in c.get("date", "")),
                None,
            )
            if _today_anchor:
                _bf_open = _today_anchor["open"]
                _bf_ce   = _today_anchor.get("ce_open", _bf_open)
                _bf_pe   = _today_anchor.get("pe_open", _bf_open)
                if strike.day_open_confirmed:
                    pass  # already confirmed by REST — backfill cannot overwrite
                else:
                    _prov_open = strike.day_open
                    _prov_source = strike.day_open_source
                    strike.day_open = _bf_open
                    strike.ce_day_open = _bf_ce
                    strike.pe_day_open = _bf_pe
                    strike.day_open_confirmed = True
                    strike.day_open_timestamp = f"{today_str}T09:15:00"
                    if _prov_source == "LIVE_TICK_0915_PROVISIONAL" and _prov_open is not None:
                        _diff = abs(_bf_open - _prov_open)
                        if _diff > 10.0:
                            strike.day_open_source = "REST_CANDLE_0915"
                            strike.day_open_mismatch = True
                            logger.warning(
                                f"ANCHOR_MISMATCH [LIVE_TICK_VS_REST] [{label.value}]: "
                                f"tick_open={_prov_open:.2f} rest_open={_bf_open:.2f} "
                                f"diff={_diff:.2f} tolerance=10.0 site=backfill — REST wins"
                            )
                        else:
                            strike.day_open_source = "REST_CONFIRMED_TICK_MATCH"
                            strike.day_open_mismatch = False
                            logger.info(
                                f"ANCHOR_CONFIRMED [PROVISIONAL_TICK_VS_REST] [{label.value}]: "
                                f"tick={_prov_open:.2f} rest={_bf_open:.2f} diff={_diff:.2f} "
                                f"site=backfill — REST canonical"
                            )
                    else:
                        strike.day_open_source = "REST_CANDLE_0915"
                        strike.day_open_mismatch = False
                        logger.info(
                            f"ANCHOR_ACQUIRED [REST_CANDLE_0915] [{label.value}]: "
                            f"ce={_bf_ce:.2f} pe={_bf_pe:.2f} day_open={_bf_open:.2f} (backfill)"
                        )
            else:
                strike.day_open = None
                strike.ce_day_open = None
                strike.pe_day_open = None
                logger.warning(
                    f"BACKFILL_ANCHOR_MISSING [{label.value}]: "
                    f"today's 09:15 candle not in buffer — Tier1/Tier2/early anchor will recover"
                )
            strike.strike_price = candle_set.strike_price

            # Populate candle buffer
            self._strike_buffers[label] = buf.copy()
            strike.strike_price = candle_set.strike_price
            
            # Use bootstrap to build the full recursive state up to the current moment
            from app.strategy.incremental_engine import bootstrap_from_series
            strike.indicators = bootstrap_from_series(
                buf,
                ema_length=self.config.visuals.ema_period,
                vwma_length=self.config.visuals.vwma_length,
            )

            # ── FORENSIC: bootstrap state snapshot ──────────────────────────────────
            if label.value == "S3":
                _frs = strike.indicators.recursive_state
                _froc = _frs.roc_buffer
                _fchop = _frs.chop_buffer
                # Within-session gap scan (skips overnight ~18-hour gaps)
                _tf_s = self._index_config.timeframe_minutes * 60
                _gaps = []
                for _fi in range(1, len(buf)):
                    try:
                        _gdt_c = datetime.fromisoformat(buf[_fi]["date"])
                        _gdt_p = datetime.fromisoformat(buf[_fi - 1]["date"])
                        _gs = (_gdt_c - _gdt_p).total_seconds()
                        if _gs > _tf_s + 30 and _gs < 16 * 3600:
                            _gaps.append(f"bar{_fi}:{buf[_fi-1]['date']}→{buf[_fi]['date']}({_gs:.0f}s)")
                    except Exception:
                        pass
                logger.critical(
                    f"FORENSIC_BOOTSTRAP [S3]: "
                    f"buf_total={len(buf)} "
                    f"buf_first={buf[0]['date']} "
                    f"buf_last={buf[-1]['date']} "
                    f"within_session_gaps={len(_gaps)} detail={_gaps[:5]} "
                    f"roc_buf_len={len(_froc)} "
                    f"roc_buf={[round(v, 2) for v in _froc]} "
                    f"chop_buf_len={len(_fchop)} "
                    f"rsi={round(strike.indicators.rsi, 4) if strike.indicators.rsi is not None else None} "
                    f"roc={round(strike.indicators.roc, 4) if strike.indicators.roc is not None else None} "
                    f"plus_di={round(strike.indicators.plus_di, 4) if strike.indicators.plus_di is not None else None} "
                    f"adx={round(strike.indicators.adx, 4) if strike.indicators.adx is not None else None}"
                )
            # ── END FORENSIC ─────────────────────────────────────────────────────────

            logger.info(
                f"Backfill [{label.value}]: {len(buf)} candles bootstrapped. "
                f"indicators={strike.indicators.has_values()} "
                f"dayOpen={'PENDING' if strike.day_open is None else f'{strike.day_open:.2f}'}"
            )

        # Now replay the full bar sequence for trade decisions
        if strike_data:
            first_set = next(iter(strike_data.values()))
            num_bars = len(first_set.straddle_candles)

            # Compute full indicator series for all strikes once
            full_indicators = {}
            for label, candle_set in strike_data.items():
                full_indicators[label] = compute_all_indicators(
                    candle_set.straddle_candles,
                    ema_length=self.config.visuals.ema_period,
                    vwma_length=self.config.visuals.vwma_length,
                )

            prev_date = None
            for bar_idx in range(num_bars):
                # Parse timestamp
                ts_str = first_set.straddle_candles[bar_idx].get("date", "")
                try:
                    bar_time = datetime.fromisoformat(ts_str)
                    if bar_time.tzinfo is None:
                        bar_time = bar_time.replace(tzinfo=MARKET_TZ)
                except (ValueError, TypeError):
                    bar_time = now

                is_today = (bar_time.date() == now.date())
                is_new_day = (prev_date is not None and bar_time.date() != prev_date)
                prev_date = bar_time.date()

                # Set each strike to bar_idx data
                for label, candle_set in strike_data.items():
                    if bar_idx >= len(candle_set.straddle_candles):
                        continue
                    candle = candle_set.straddle_candles[bar_idx]
                    strike = self.strikes[label]
                    
                    if is_new_day:
                        strike.daily_reset()
                        strike.day_open = candle["open"]
                        strike.ce_day_open = candle.get("ce_open", candle["open"])
                        strike.pe_day_open = candle.get("pe_open", candle["open"])

                    strike.open = candle["open"]
                    strike.high = candle["high"]
                    strike.low = candle["low"]
                    strike.close = candle["close"]
                    strike.ce_close = candle.get("ce_close", 0)
                    strike.pe_close = candle.get("pe_close", 0)

                    strike.pe_close = candle.get("pe_close", 0)

                    # --- INCREMENTAL BACKFILL REPLAY ---
                    from app.strategy.incremental_engine import update_indicators_incremental
                    prev_candle = candle_set.straddle_candles[bar_idx-1] if bar_idx > 0 else None
                    
                    strike.prev_indicators = strike.indicators
                    if bar_idx > 0:
                        strike.indicators = update_indicators_incremental(
                            prev=strike.indicators,
                            current_candle=candle,
                            prev_candle=prev_candle,
                            ema_length=self.config.visuals.ema_period,
                            vwma_length=self.config.visuals.vwma_length,
                        )

                    # ── FORENSIC: replay contamination trace (S3 only, key bars) ───
                    if label.value == "S3" and bar_idx in (0, 1, 14, 15, 16):
                        _rrs = strike.indicators.recursive_state
                        logger.critical(
                            f"FORENSIC_REPLAY [S3] bar_idx={bar_idx} date={candle['date']}: "
                            f"roc_buf={[round(v, 2) for v in _rrs.roc_buffer]} "
                            f"rsi={round(strike.indicators.rsi, 4) if strike.indicators.rsi is not None else None} "
                            f"roc={round(strike.indicators.roc, 4) if strike.indicators.roc is not None else None} "
                            f"close={round(candle['close'], 2)}"
                        )
                    # ── END FORENSIC ───────────────────────────────────────────────

                # Skip trade execution logic for warmup days
                if not is_today:
                    continue

                self.state.bar_index += 1
                self.state.current_time = bar_time

                # IMPORTANT: In LIVE/PAPER modes, warmup should only build indicator state.
                # Do NOT execute backfill trades for today's bars during warmup.
                if self.state.is_warming_up and self.config.trading_mode != "replay":
                    continue

                # Run the per-strike processing for this bar
                session_active = is_in_session(bar_time)
                long_start_ok = can_long_start(bar_time, self.config.long.start_time)
                short_start_ok = can_short_start(bar_time, self.config.short.start_time)
                for label in STRIKE_ORDER:
                    if label not in strike_data:
                        continue
                    strike = self.strikes[label]
                    strike_cfg = self._get_strike_config(label)
                    if not strike_cfg or not strike_cfg.enabled:
                        continue
                    bar = self._build_bar_data(strike, label)

                    # Signal-specific readiness: Pine _dataReady = _ready and not na(_ema) and not na(_rsi).
                    # Intentionally does NOT require VWMA.
                    signal_ready = (
                        strike.close > 0
                        and strike.day_open is not None
                        and strike.ce_day_open is not None
                        and strike.pe_day_open is not None
                        and strike.indicators.has_values()
                        and strike.indicators.ema is not None
                        and strike.indicators.rsi is not None
                    )
                    if not signal_ready:
                        continue

                    # Pine parity: useStrict resolved per-strike from straddle volume
                    use_strict = self._resolve_use_strict(bar.volume)
                    ce_gain = strike.ce_close - (strike.ce_day_open or 0)
                    pe_gain = strike.pe_close - (strike.pe_day_open or 0)
                    regime_str = self._calc_regime_str(strike.close, strike.day_open or 0, ce_gain, pe_gain)
                    mode_str = self._calc_mode_str(strike.indicators)
                    t_type = self._calc_trade_type(strike.close, strike.day_open or 0, ce_gain, pe_gain, mode_str, strike.indicators.chop or 0)

                    signal = proc_signal(
                        bar=bar, ready=signal_ready, enabled=True,
                        in_session=session_active, use_strict=use_strict,
                        filter_chop=self.config.logic.filter_chop,
                        chop_limit=self.config.logic.chop_threshold,
                        use_old_logic=self.config.logic.use_momentum,
                        use_new_logic=self.config.logic.use_trend,
                        use_vwap_reversal=self.config.logic.use_vwap_rev,
                        rev_min_size=self.config.logic.min_reversal_size,
                        crossover_window=self.config.logic.breakdown_window,
                        t_type=t_type, regime=regime_str,
                        vwap_scope_en=self.config.logic.restrict_vwap_scope,
                        vwap_scope_me=self.config.logic.vwap_scope.is_in_scope(label.value),
                        bars_since_cross=self._bars_since_cross.get(label),
                    )
                    logger.debug(
                        f"SIGNAL_SOURCE=BACKFILL | bar_idx={bar_idx} | "
                        f"strike={label.value} | buy={signal.buy} | sell={signal.sell} | "
                        f"trig={signal.trig} | cross={signal.cross_event}"
                    )

                    # Short exit → Short entry → Long exit → Long entry
                    # In Pine, if we are in a position, we check exit. If we exit, we don't enter on the same bar.
                    exited_short = False
                    if strike.has_short:
                        exit_result, new_ll, new_sl_safe = check_short_exit(
                            lSig=strike.lSig, ep=strike.ep, ll=strike.ll, sl_safe=strike.sl_safe,
                            bar_open=strike.open, bar_high=strike.high, bar_low=strike.low, bar_close=strike.close,
                            ema=bar.ema, vwma=bar.vwma,
                            fixed_sl=self.config.short.fixed_sl, fixed_target=self.config.short.fixed_target,
                            disable_sl_en=self.config.short.smart_sl_disable, disable_sl_pts=self.config.short.smart_sl_points,
                            use_tsl=self.config.short.trailing_sl.enabled,
                            tsl_trigger=self.config.short.trailing_sl.activation_points,
                            tsl_dist=self.config.short.trailing_sl.trailing_distance,
                            use_hard_exit=self.config.short.time_exit_enabled,
                            hard_exit_hour=self.config.short.time_exit_hour, hard_exit_min=self.config.short.time_exit_minute,
                            current_time=bar_time, buy_cond=signal.buy,
                        )
                        strike.ll = new_ll
                        strike.sl_safe = new_sl_safe
                        if exit_result.should_exit:
                            await self._execute_exit(label, exit_result, TradeSource.BACKFILL, bar_time)
                            exited_short = True

                    if not exited_short and not strike.has_short and not strike.has_long:
                        scope_ok = self.config.short.scope.is_in_scope(label.value) if self.config.short.restrict_scope else True
                        _bf_allowed, _bf_reason = can_enter_short(
                            sell_cond=signal.sell, lSig=strike.lSig, lSigLong=strike.lSigLong,
                            cnt_short=strike.cnt_short, short_en=self.config.short.enabled,
                            strike_en=strike_cfg.enabled, max_short_trades=self.config.short.max_trades,
                            restrict_scope=self.config.short.restrict_scope, scope_allowed=scope_ok,
                            in_session=session_active, can_short_start=short_start_ok,
                            day_enabled=self.config.short.days.is_enabled(bar_time.weekday()),
                            ignore_logic=self.config.short.ignore_logic,
                            forced_entry_used=strike.forced_entry_used,
                        )
                        _bf_te_blocked, _bf_te_reason = (
                            self._entry_blocked_by_time_exit("SHORT", bar_time) if _bf_allowed else (False, "")
                        )
                        if _bf_allowed and _bf_te_blocked:
                            logger.info(
                                f"{_bf_te_reason} | side=SHORT(backfill) | strike={label.value} | "
                                f"time={bar_time.strftime('%H:%M:%S')} IST"
                            )
                        elif _bf_allowed:
                            if _bf_reason == "short_entry_ignore_logic":
                                if self.config.trading_mode != "replay":
                                    # Safety gate: backfill today-bars must not fire forced entry.
                                    # Tick loop is the sole authority for ignore_logic entry at 09:15.
                                    # On a valid market day the tick loop fires with ce/pe_session_tick_valid.
                                    # On a market holiday the tick loop blocks (session_tick_valid stays False).
                                    logger.warning(
                                        f"FORCED_ENTRY_BLOCKED_PRIOR_DAY_TICK [SHORT] | strike={label.value} "
                                        f"| bar_time={bar_time.isoformat()} "
                                        f"| reason=backfill_today_bar_deferred_to_tick_loop"
                                    )
                                    continue
                                strike.forced_entry_used = True
                            await self._execute_entry(label, signal, TradeSource.BACKFILL, bar_time, bar)

                    exited_long = False
                    if strike.has_long:
                        exit_result, new_hh = check_long_exit(
                            lSigLong=strike.lSigLong, epLong=strike.epLong, hh=strike.hh,
                            bar_open=strike.open, bar_high=strike.high, bar_low=strike.low, bar_close=strike.close,
                            ema=bar.ema, vwap=bar.vwap, vwma=bar.vwma,
                            long_fixed_sl=self.config.long.fixed_sl, long_target=self.config.long.fixed_target,
                            use_long_tsl=self.config.long.trailing_sl.enabled,
                            tsl_long_trigger=self.config.long.trailing_sl.activation_points,
                            tsl_long_dist=self.config.long.trailing_sl.trailing_distance,
                            use_hard_exit=self.config.long.time_exit_enabled,
                            hard_exit_hour=self.config.long.time_exit_hour, hard_exit_min=self.config.long.time_exit_minute,
                            current_time=bar_time, panic_long=signal.panic_long,
                        )
                        strike.hh = new_hh
                        if exit_result.should_exit:
                            await self._execute_exit(label, exit_result, TradeSource.BACKFILL, bar_time)
                            exited_long = True

                    if not exited_long and not strike.has_long and strike.lSig == 0:
                        scope_ok = self.config.long.scope.is_in_scope(label.value) if self.config.long.restrict_scope else True
                        _bf_long_allowed, _bf_long_reason = can_enter_long(
                            close=strike.close, ema=bar.ema, vwma=bar.vwma, vwap=bar.vwap,
                            adx=strike.indicators.adx if strike.indicators else 0.0,
                            adx_threshold=self.config.long.adx_threshold,
                            t_type=t_type, regime=regime_str,
                            lSig=strike.lSig, lSigLong=strike.lSigLong, cnt_long=strike.cnt_long,
                            long_en=self.config.long.enabled, strike_en=strike_cfg.enabled,
                            max_long_trades=self.config.long.max_trades,
                            restrict_scope=self.config.long.restrict_scope, scope_allowed=scope_ok,
                            use_strict_long=self.config.long.strict_entry,
                            in_session=session_active, can_long_start=long_start_ok,
                            current_time=bar_time,
                            day_enabled=self.config.long.days.is_enabled(bar_time.weekday()),
                            ignore_logic=self.config.long.ignore_logic,
                            forced_entry_used=strike.forced_entry_used,
                        )
                        _bf_long_te_blocked, _bf_long_te_reason = (
                            self._entry_blocked_by_time_exit("LONG", bar_time) if _bf_long_allowed else (False, "")
                        )
                        if _bf_long_allowed and _bf_long_te_blocked:
                            logger.info(
                                f"{_bf_long_te_reason} | side=LONG(backfill) | strike={label.value} | "
                                f"time={bar_time.strftime('%H:%M:%S')} IST"
                            )
                        elif _bf_long_allowed:
                            if _bf_long_reason == "long_entry_ignore_logic":
                                if self.config.trading_mode != "replay":
                                    logger.warning(
                                        f"FORCED_ENTRY_BLOCKED_PRIOR_DAY_TICK [LONG] | strike={label.value} "
                                        f"| bar_time={bar_time.isoformat()} "
                                        f"| reason=backfill_today_bar_deferred_to_tick_loop"
                                    )
                                    continue
                                strike.forced_entry_used = True
                            await self._execute_entry(label, signal, TradeSource.BACKFILL, bar_time, bar)
        
        self.state.is_warming_up = False

        # ── FORENSIC: final state entering live trading ──────────────────────────
        _s3 = self.strikes.get(StrikeLabel.S3)
        if _s3 and _s3.indicators:
            _frs2 = _s3.indicators.recursive_state
            _buf2 = self._strike_buffers.get(StrikeLabel.S3, [])
            logger.critical(
                f"FORENSIC_BACKFILL_FINAL [S3]: "
                f"total_buf_bars={len(_buf2)} "
                f"last_buf_date={_buf2[-1]['date'] if _buf2 else 'EMPTY'} "
                f"roc_buf={[round(v, 2) for v in _frs2.roc_buffer]} "
                f"chop_buf_len={len(_frs2.chop_buffer)} "
                f"rsi={round(_s3.indicators.rsi, 4) if _s3.indicators.rsi is not None else None} "
                f"roc={round(_s3.indicators.roc, 4) if _s3.indicators.roc is not None else None} "
                f"plus_di={round(_s3.indicators.plus_di, 4) if _s3.indicators.plus_di is not None else None} "
                f"adx={round(_s3.indicators.adx, 4) if _s3.indicators.adx is not None else None} "
                f"close={round(_s3.close, 2)}"
            )
            # Last 20 closes from buffer (what ROC/CHOP windows see)
            _last20 = [round(c["close"], 2) for c in _buf2[-20:]]
            logger.critical(f"FORENSIC_LAST20_CLOSES [S3]: {_last20}")
        # ── END FORENSIC ─────────────────────────────────────────────────────────

        logger.info(
            f"Backfill complete. "
            + " | ".join(
                f"{l.value}: pnl={s.current_pnl_points:.2f} short={s.has_short} long={s.has_long}"
                for l, s in self.strikes.items()
                if s.is_ready
            )
        )

        # Persist bootstrapped state so the offline snapshot's last_session_date
        # (MAX(date) FROM strike_state) reflects this session. Without this, a
        # post-market start backfills today's candles + indicators into memory
        # only, the market-closed guard self-halts, and the offline table
        # snapshot keeps reporting the previous session's date.
        await self._persist_bootstrap_strike_state()

    async def _persist_bootstrap_strike_state(self) -> int:
        """Persist per-strike state to strike_state after a successful backfill.

        Writes ONLY for strikes whose candle buffer genuinely ends on today's
        IST date AND whose indicators are populated — the session date must
        advance because today's candle/indicator state was actually loaded,
        never by fiat. Strikes that fail the conditions are skipped and any
        existing strike_state rows are left untouched.

        Returns the number of strikes persisted.
        """
        from db.models import save_strike_state
        now = datetime.now(MARKET_TZ)
        today = now.date()
        today_str = now.strftime('%Y-%m-%d')
        saved = 0
        for label, strike in self.strikes.items():
            buf = self._strike_buffers.get(label) or []
            if not buf:
                continue  # tick-only / empty state — no candle proof, never advance
            try:
                last_bar_date = datetime.fromisoformat(buf[-1].get("date", "")).date()
            except (ValueError, TypeError):
                continue
            if last_bar_date != today:
                continue  # buffer ends on a prior session — do not advance
            if not strike.indicators or not strike.indicators.has_values():
                continue  # candles without indicator state are not a valid session load
            await save_strike_state(strike.strike_price, strike.to_dict(), today_str)
            saved += 1
        if saved:
            logger.info(
                f"BOOTSTRAP_STRIKE_STATE_PERSISTED | date={today_str} | strikes={saved}"
            )
        else:
            logger.info(
                f"BOOTSTRAP_STRIKE_STATE_SKIPPED | date={today_str} | "
                f"reason=no_strike_with_today_candles_and_indicators"
            )
        return saved

    async def _update_strike_data(self, target_candle_time: datetime, replay_data: dict[StrikeLabel, dict] = None) -> None:
        """
        Update strike state with data for target_candle_time.
        Handles both realtime (broker fetch) and replay (injected data) paths.
        """
        import time
        from app.models.fyers_model import fetch_symbol_history
        from app.strategy.data_engine import build_fyers_symbol
        from app.strategy.indicators import compute_all_indicators, get_snapshot_at
        from app.strategy.types import StrikeLabel
        
        start_fetch = time.perf_counter()
        target_iso = target_candle_time.isoformat()
        # Define `now` for the open-anchor evidence timestamps (Tier 1 / Tier 2
        # day_open_timestamp = now.isoformat()). Same time source used elsewhere.
        now = datetime.now(MARKET_TZ)

        for label in STRIKE_ORDER:
            # If in replay mode, ONLY process strikes provided in the dataset
            if replay_data and label not in replay_data:
                continue

            strike = self.strikes[label]
            strike_cfg = self._get_strike_config(label)
            if not strike_cfg or not strike_cfg.enabled:
                continue
            
            try:
                if replay_data and label in replay_data:
                    # REPLAY PATH: Use injected data
                    new_candle = replay_data[label]
                else:
                    # REALTIME PATH: Fetch from broker and use Synthetic Authority
                    from app.strategy.data_engine import fetch_strike_candles
                    
                    # Fetch single candle by requesting small window around target
                    # (data_engine handles the CE/PE symbols and alignment)
                    strike_data = await fetch_strike_candles(
                        self.config, strike_cfg.price, label, 
                        target_candle_time - timedelta(minutes=1),
                        target_candle_time,
                        use_snapshots=False
                    )
                    
                    if not strike_data or target_iso in strike_data.alignment_failures:
                        logger.error(f"SYNTHETIC_ALIGNMENT_FAILURE [{label.value}]: Missing leg for {target_iso}. FAIL CLOSED.")
                        continue # Skip will trigger Invalidation trigger below due to missing buffer append
                    
                    # ── FORENSIC: date format comparison (one-time per session) ──
                    if not getattr(self, "_forensic_date_fmt_logged", False) and strike_data and strike_data.straddle_candles:
                        _sample = strike_data.straddle_candles[-1].get("date", "MISSING")
                        logger.critical(
                            f"FORENSIC_DATE_FORMAT [{label.value}]: "
                            f"target_iso='{target_iso}' "
                            f"fyers_date='{_sample}' "
                            f"formats_match={target_iso == _sample}"
                        )
                        self._forensic_date_fmt_logged = True
                    # ── END FORENSIC ─────────────────────────────────────────────

                    new_candle = next((c for c in reversed(strike_data.straddle_candles) if c["date"] == target_iso), None)
                    if not new_candle:
                        available = [c["date"] for c in strike_data.straddle_candles[-3:]] if strike_data.straddle_candles else []
                        logger.warning(f"CANDLE_MISS [{label.value}] target={target_iso} | last_3_available={available}")
                        if "09:15:00" in target_iso and strike.day_open_source not in (
                            "BROKER_OPTION_OPEN_0915", "BROKER_OPTION_OPEN_0915_PROVISIONAL"
                        ):
                            # Clear stale backfill day_open so UI shows unreliable rather than prior-session open.
                            # Guard protects BOTH broker sources (confirmed + provisional) — a provisional
                            # broker Open is still a real displayed value and must not be cleared to "—".
                            # Tier 2 recovery (below) will set it once Fyers finalises the 09:15 bar.
                            # Guard: never clear a BROKER_OPTION_OPEN_0915 anchor (it owns displayed OPEN).
                            strike.day_open = None
                            strike.ce_day_open = None
                            strike.pe_day_open = None
                            logger.warning(f"ANCHOR_RESET [09:15 MISS] [{label.value}]: stale backfill day_open cleared")
                        continue

                    # Tier 2 anchor recovery: fires on bars AFTER the 09:15 miss (day_open is None).
                    # Scans the full Fyers response for a 09:15 candle — it appears once Fyers
                    # finalises the bar, typically within the next candle fetch (09:21:03+).
                    # No-op once day_open is set; no-op on replay path (else block only).
                    if not strike.day_open_confirmed:
                        _t2_anchor = next(
                            (c for c in strike_data.straddle_candles if "09:15:00" in c.get("date", "")),
                            None,
                        )
                        if _t2_anchor:
                            _t2_open = _t2_anchor["open"]
                            _t2_ce   = _t2_anchor.get("ce_open", _t2_open)
                            _t2_pe   = _t2_anchor.get("pe_open", _t2_open)
                            _prov_open = strike.day_open
                            _prov_source = strike.day_open_source
                            strike.day_open = _t2_open
                            strike.ce_day_open = _t2_ce
                            strike.pe_day_open = _t2_pe
                            strike.day_open_confirmed = True
                            strike.day_open_timestamp = now.isoformat()
                            if _prov_source == "LIVE_TICK_0915_PROVISIONAL" and _prov_open is not None:
                                _diff = abs(_t2_open - _prov_open)
                                if _diff > 10.0:
                                    strike.day_open_source = "REST_CANDLE_0915"
                                    strike.day_open_mismatch = True
                                    logger.warning(
                                        f"ANCHOR_MISMATCH [LIVE_TICK_VS_REST] [{label.value}]: "
                                        f"tick_open={_prov_open:.2f} rest_open={_t2_open:.2f} "
                                        f"diff={_diff:.2f} tolerance=10.0 site=Tier2 — REST wins"
                                    )
                                else:
                                    strike.day_open_source = "REST_CONFIRMED_TICK_MATCH"
                                    strike.day_open_mismatch = False
                                    logger.info(
                                        f"ANCHOR_CONFIRMED [PROVISIONAL_TICK_VS_REST] [{label.value}]: "
                                        f"tick={_prov_open:.2f} rest={_t2_open:.2f} diff={_diff:.2f} "
                                        f"site=Tier2 — REST canonical"
                                    )
                            else:
                                strike.day_open_source = "REST_CANDLE_0915"
                                strike.day_open_mismatch = False
                                logger.info(
                                    f"ANCHOR_ACQUIRED [REST_CANDLE_0915] [{label.value}]: "
                                    f"ce={_t2_ce:.2f} pe={_t2_pe:.2f} day_open={_t2_open:.2f} "
                                    f"(Tier 2 recovery from {target_iso})"
                                )

                # --- CANDLE FINALIZATION POLICY (Drift Detection) ---
                key = (label, target_iso)
                if key in self._finalized_ohlc:
                    old = self._finalized_ohlc[key]
                    if abs(old["close"] - new_candle["close"]) > 1e-6:
                        logger.critical(f"CANDLE REVISION DRIFT [{label.value}] @ {target_iso}: "
                                        f"Old={old['close']}, New={new_candle['close']}. "
                                        f"Exchange finalized data has changed after evaluation!")
                else:
                    self._finalized_ohlc[key] = new_candle

                # Update strike state
                strike.open = new_candle["open"]
                strike.high = new_candle["high"]
                strike.low = new_candle["low"]
                strike.close = new_candle["close"]
                strike.ce_close = new_candle["ce_close"]
                strike.pe_close = new_candle["pe_close"]
                strike.strike_price = strike_cfg.price

                # Reset intra-bar tick tracking so the tick loop starts fresh for
                # the NEW bar. None signals "no valid quote yet this bar" to _tick_update().
                strike.tick_high = None
                strike.tick_low = None
                
                # --- SYNTHETIC ALIGNMENT MONITORING ---
                if strike.ce_close == 0 or strike.pe_close == 0:
                    from db.models import save_operational_event
                    await save_operational_event(
                        event_type="SYNTHETIC_MISALIGNMENT",
                        index_name=self.config.index.value,
                        strike_label=label.value,
                        message=f"Missing premium leg (CE={strike.ce_close}, PE={strike.pe_close})",
                        details={"timestamp": target_iso}
                    )

                # --- SESSION ANCHOR AUTHORITY (Tiered Fallback) ---
                is_0915 = "09:15:00" in target_iso
                if is_0915:
                    _t1_open = new_candle["open"]
                    _t1_ce   = new_candle["ce_open"]
                    _t1_pe   = new_candle["pe_open"]
                    if strike.day_open_confirmed:
                        pass  # already confirmed by REST — Tier 1 cannot overwrite
                    else:
                        _prov_open = strike.day_open
                        _prov_source = strike.day_open_source
                        strike.day_open = _t1_open
                        strike.ce_day_open = _t1_ce
                        strike.pe_day_open = _t1_pe
                        strike.day_open_confirmed = True
                        strike.day_open_timestamp = now.isoformat()
                        if _prov_source == "LIVE_TICK_0915_PROVISIONAL" and _prov_open is not None:
                            _diff = abs(_t1_open - _prov_open)
                            if _diff > 10.0:
                                strike.day_open_source = "REST_CANDLE_0915"
                                strike.day_open_mismatch = True
                                logger.warning(
                                    f"ANCHOR_MISMATCH [LIVE_TICK_VS_REST] [{label.value}]: "
                                    f"tick_open={_prov_open:.2f} rest_open={_t1_open:.2f} "
                                    f"diff={_diff:.2f} tolerance=10.0 site=Tier1 — REST wins"
                                )
                            else:
                                strike.day_open_source = "REST_CONFIRMED_TICK_MATCH"
                                strike.day_open_mismatch = False
                                logger.info(
                                    f"ANCHOR_CONFIRMED [PROVISIONAL_TICK_VS_REST] [{label.value}]: "
                                    f"tick={_prov_open:.2f} rest={_t1_open:.2f} diff={_diff:.2f} "
                                    f"site=Tier1 — REST canonical"
                                )
                        else:
                            strike.day_open_source = "REST_CANDLE_0915"
                            strike.day_open_mismatch = False
                            logger.info(
                                f"ANCHOR_ACQUIRED [REST_CANDLE_0915] [{label.value}]: "
                                f"ce={_t1_ce:.2f} pe={_t1_pe:.2f} day_open={_t1_open:.2f} (Tier 1)"
                            )
                elif strike.day_open is None:
                    # If still None, we are in FAIL CLOSED state until rehydration or 09:15
                    if "09:15:00" not in target_iso and target_candle_time.hour >= 9 and target_candle_time.minute >= 16:
                        from db.models import save_operational_event
                        await save_operational_event(
                            event_type="ANCHOR_FAILURE",
                            index_name=self.config.index.value,
                            strike_label=label.value,
                            message=f"Missing 09:15 anchor @ {target_iso}",
                            details={"timestamp": target_iso}
                        )

                # --- RECURSIVE STATE INVALIDATION RULES ---
                prev_candle = strike.prev_ohlc or (self._strike_buffers[label][-1] if self._strike_buffers[label] else None)
                invalidation_trigger = None
                
                if prev_candle:
                    # Check for timestamp discontinuity (Gap detection).
                    # Threshold = 2 candle periods + 30s buffer — fires only on actual gaps,
                    # not on normal consecutive bars at the configured timeframe.
                    curr_ts = datetime.fromisoformat(target_iso)
                    prev_ts = datetime.fromisoformat(prev_candle["date"])
                    gap_threshold = (self._index_config.timeframe_minutes * 2 * 60) + 30
                    if (curr_ts - prev_ts).total_seconds() > gap_threshold:
                        # Overnight/session gap is expected: the previous bar is from
                        # a prior trading day and the exchange was closed in between.
                        # Preserve bootstrapped indicators — do NOT treat this as corruption.
                        # Only flag same-calendar-day gaps as genuine discontinuity.
                        if curr_ts.date() > prev_ts.date():
                            logger.info(
                                f"SESSION_OPEN_GAP [{label.value}]: Expected overnight gap "
                                f"({prev_ts.date()} → {curr_ts.date()}). "
                                f"Bootstrap indicators preserved."
                            )
                        else:
                            invalidation_trigger = "TIMESTAMP_DISCONTINUITY"

                # Check for broker OHLC revision (Parity lockdown requirement)
                finalized_key = (label, target_iso)
                if finalized_key in self._finalized_ohlc:
                    old_c = self._finalized_ohlc[finalized_key]
                    if abs(old_c["close"] - new_candle["close"]) > 0.01:
                        invalidation_trigger = "BROKER_OHLC_REVISION"
                        logger.critical(f"OHLC_DRIFT_DETECTED [{label.value}] @ {target_iso}: Prev={old_c['close']} New={new_candle['close']}")
                
                self._finalized_ohlc[finalized_key] = new_candle

                # --- 09:15 ANCHOR RECONCILIATION (FINALIZED CANDLE authoritative) ---
                # The first REST read of the 09:15 bar can carry a provisional/forming open
                # that Fyers later revises. day_open_confirmed=True previously froze that early
                # value, and both Tier 1/Tier 2 anchor paths are guarded by that flag, so a
                # later-finalized 09:15 candle never corrected day_open (observed 2026-05-29:
                # 23700 day_open=354.75 vs finalized 360.60; 23800 300.45 vs 327.65, both
                # wrongly flagged mismatch=false). Reconcile day_open against the FINALIZED
                # 09:15 straddle candle every bar. Idempotent: once corrected the diff is 0,
                # so it is a silent no-op (no duplicate loop, no repeated log). Realtime only.
                if not (replay_data and label in replay_data):
                    _fin_0915 = next(
                        (
                            _c for (_lk, _ik), _c in self._finalized_ohlc.items()
                            if _lk == label and "09:15:00" in _ik and _ik[:10] == target_iso[:10]
                        ),
                        None,
                    )
                    if _fin_0915 is not None and strike.day_open is not None:
                        _fin_open = _fin_0915["open"]
                        if strike.day_open_source in ("BROKER_OPTION_OPEN_0915",
                                                       "BROKER_OPTION_OPEN_0915_PROVISIONAL"):
                            # Broker open owns the displayed day_open VALUE. The finalized
                            # 09:15 candle is DIAGNOSTIC by default — log the comparison once,
                            # never silently overwrite. On match it CORROBORATES (upgrades a
                            # PROVISIONAL broker open to confirmed); on >1.0 divergence it corrects.
                            _bdiff = strike.day_open - _fin_open
                            _logged = getattr(self, "_broker_open_compare_logged", None)
                            if _logged is None:
                                _logged = set()
                                self._broker_open_compare_logged = _logged
                            if label not in _logged:
                                _logged.add(label)
                                logger.info(
                                    f"BROKER_OPTION_OPEN_COMPARE [{label.value}]: "
                                    f"brokerOpen={strike.day_open:.2f} finalizedOpen={_fin_open:.2f} "
                                    f"diff={_bdiff:.2f} source=BROKER_OPTION_OPEN_0915 action=diagnostic_only"
                                )
                            # RARE correction (Case 2): broker open materially diverges from
                            # the independent finalized candle (> 1.00) → broker value is
                            # suspect. Correct to finalized, clearly labelled. Today's audit
                            # showed exact match, so this is expected to ~never fire.
                            _BROKER_FINALIZED_CORRECTION_TOL = 1.00
                            if abs(_bdiff) > _BROKER_FINALIZED_CORRECTION_TOL:
                                _crl = getattr(self, "_broker_corrected_logged", None)
                                if _crl is None:
                                    _crl = set()
                                    self._broker_corrected_logged = _crl
                                if label not in _crl:
                                    _crl.add(label)
                                    _old_open = strike.day_open
                                    strike.day_open = _fin_open
                                    strike.ce_day_open = _fin_0915.get("ce_open", strike.ce_day_open)
                                    strike.pe_day_open = _fin_0915.get("pe_open", strike.pe_day_open)
                                    strike.day_open_source = "FINALIZED_CANDLE_0915_CORRECTED_BROKER_OPEN"
                                    strike.day_open_confirmed = True
                                    strike.day_open_mismatch = True
                                    strike.day_open_timestamp = datetime.now(MARKET_TZ).isoformat()
                                    logger.warning(
                                        f"BROKER_OPTION_OPEN_CORRECTED [{label.value}]: "
                                        f"brokerOpen={_old_open:.2f} finalizedOpen={_fin_open:.2f} "
                                        f"diff={_old_open - _fin_open:.2f} oldSource=BROKER_OPTION_OPEN_0915 "
                                        f"newSource=FINALIZED_CANDLE_0915_CORRECTED_BROKER_OPEN "
                                        f"reason=BROKER_OPEN_DIVERGENT tol={_BROKER_FINALIZED_CORRECTION_TOL}"
                                    )
                            else:
                                # Within tolerance — broker open is CORROBORATED by the
                                # independent finalized 09:15 candle. Upgrade confirmed=True
                                # (it was left confirmed=False at acquisition if no finalized
                                # candle existed yet). Idempotent: a no-op once already confirmed.
                                if not strike.day_open_confirmed:
                                    strike.day_open_confirmed = True
                                    strike.day_open_mismatch = False
                                    # Normalize PROVISIONAL → corroborated broker source.
                                    strike.day_open_source = "BROKER_OPTION_OPEN_0915"
                                    strike.day_open_timestamp = datetime.now(MARKET_TZ).isoformat()
                                    logger.info(
                                        f"BROKER_OPTION_OPEN_CORROBORATED [{label.value}]: "
                                        f"brokerOpen={strike.day_open:.2f} finalizedOpen={_fin_open:.2f} "
                                        f"diff={_bdiff:.2f} tol={_BROKER_FINALIZED_CORRECTION_TOL} confirmed=True"
                                    )
                        elif strike.day_open_source in ("FINALIZED_CANDLE_0915_RECOVERY",
                                                        "FINALIZED_CANDLE_0915_CORRECTED_BROKER_OPEN"):
                            # Already finalized-based via the rare broker recovery/correction
                            # path — keep that explicit label; do not relabel to normal finalized.
                            pass
                        # Session 20 (day_open determinism): the prior
                        # LIVE_TICK_0915_CONFIRMED branch with a ±10pt keep-tolerance is
                        # REMOVED — that tolerance is exactly what made day_open non-
                        # deterministic across environments (each env kept its own first
                        # tick within ±10pt). The live tick is no longer authoritative, so a
                        # tick-sourced value (LIVE_TICK_0915_PROVISIONAL) — or a rehydrated
                        # legacy LIVE_TICK_0915_CONFIRMED row — now falls through to the
                        # generic finalized-correction branch below and is corrected to the
                        # deterministic FINALIZED_CANDLE_0915. No ±10pt keep remains.
                        elif abs(strike.day_open - _fin_open) > 0.01:
                            _prev_open = strike.day_open
                            _prev_source = strike.day_open_source
                            strike.day_open = _fin_open
                            strike.ce_day_open = _fin_0915.get("ce_open", strike.ce_day_open)
                            strike.pe_day_open = _fin_0915.get("pe_open", strike.pe_day_open)
                            strike.day_open_source = "FINALIZED_CANDLE_0915"
                            strike.day_open_confirmed = True
                            strike.day_open_mismatch = True
                            strike.day_open_timestamp = datetime.now(MARKET_TZ).isoformat()
                            logger.warning(
                                f"ANCHOR_CORRECTED [FINALIZED_CANDLE_0915] [{label.value}]: "
                                f"prev_day_open={_prev_open:.2f} (source={_prev_source}) "
                                f"corrected={_fin_open:.2f} diff={_prev_open - _fin_open:.2f} "
                                f"— finalized 09:15 candle authoritative"
                            )
                        elif strike.day_open_source != "FINALIZED_CANDLE_0915":
                            # Exact match (diff <= tolerance): runtime day_open ALREADY equals the
                            # finalized 09:15 candle open. Numeric value is correct — normalize the
                            # evidence metadata only (observability). Idempotent via the source
                            # guard: fires once per strike/day, then skipped on later bars.
                            # Does NOT touch day_open / ce_day_open / pe_day_open / ltp / change.
                            strike.day_open_source = "FINALIZED_CANDLE_0915"
                            strike.day_open_confirmed = True
                            strike.day_open_mismatch = False
                            strike.day_open_timestamp = datetime.now(MARKET_TZ).isoformat()
                            logger.info(
                                f"ANCHOR_FINALIZED_METADATA [{label.value}]: "
                                f"day_open={strike.day_open:.2f} already equals finalized 09:15 "
                                f"candle open — source normalized to FINALIZED_CANDLE_0915"
                            )

                if invalidation_trigger:
                    logger.warning(f"RECURSIVE_STATE_INVALIDATED [{label.value}]: {invalidation_trigger}. Resetting state.")
                    strike.indicators = IndicatorSnapshot() # Reset triggers safe mode
                    
                    from db.models import save_operational_event
                    await save_operational_event(
                        event_type="RECURSIVE_RESET",
                        index_name=self.config.index.value,
                        strike_label=label.value,
                        message=f"Reset triggered by {invalidation_trigger}",
                        details={"timestamp": target_iso}
                    )
                
                # Maintain indicator buffers
                if not any(c["date"] == target_iso for c in self._strike_buffers[label]):
                    self._strike_buffers[label].append(new_candle)

                # --- INCREMENTAL RECURSIVE INDICATORS ---
                from app.strategy.incremental_engine import update_indicators_incremental
                from app.strategy.indicators import seed_recursive_state
                
                if not strike.indicators.recursive_state.rsi_avg_gain:
                    # Warmup / Seed
                    if len(self._strike_buffers[label]) >= INDICATOR_LENGTH + 1:
                        strike.indicators = seed_recursive_state(
                            self._strike_buffers[label],
                            ema_length=self.config.visuals.ema_period,
                            vwma_length=self.config.visuals.vwma_length,
                        )
                        strike.prev_indicators = strike.indicators
                        strike.prev2_indicators = strike.indicators
                else:
                    # Save history BEFORE update
                    strike.prev2_indicators = strike.prev_indicators
                    strike.prev_indicators = strike.indicators

                    # Incremental update
                    strike.indicators = update_indicators_incremental(
                        prev=strike.indicators,
                        current_candle=new_candle,
                        prev_candle=prev_candle,
                        ema_length=self.config.visuals.ema_period,
                        vwma_length=self.config.visuals.vwma_length,
                    )
                
                # Update persisted OHLC for next bar continuity
                strike.prev_ohlc = new_candle
                
                # --- UPDATE CROSSOVER COUNTERS ---
                if strike.prev_indicators and strike.prev_indicators.vwap and strike.indicators.vwap:
                    p_ema, p_vwap, p_vwma = strike.prev_indicators.ema, strike.prev_indicators.vwap, strike.prev_indicators.vwma
                    c_ema, c_vwap, c_vwma = strike.indicators.ema, strike.indicators.vwap, strike.indicators.vwma
                    
                    if p_ema is not None and p_vwap is not None and c_ema is not None and c_vwap is not None:
                        x_under_ema = (p_ema >= p_vwap) and (c_ema < c_vwap)
                        x_under_vwma = (p_vwma >= p_vwap) and (c_vwma < c_vwap)
                        
                        if x_under_ema or x_under_vwma:
                            self._bars_since_cross[label] = 0
                        elif self._bars_since_cross.get(label) is not None:
                            self._bars_since_cross[label] += 1
                
            except Exception as e:
                logger.error(f"Fatal error processing strike {label.value}: {e}", exc_info=True)

        # --- COMPUTE DETERMINISTIC HASH (Parity Certification) ---
        snapshot = get_strategy_state_snapshot(self.state, self.strikes)
        execution_hash = compute_execution_hash(snapshot)
        self._execution_hashes.append({
            "target_time": target_candle_time.isoformat(),
            "hash": execution_hash
        })
        
        self._telemetry["process_ms"] = int((time.perf_counter() - start_fetch) * 1000)
        logger.debug(f"STEP COMPLETE [{target_candle_time.isoformat()}] | Hash: {execution_hash} | Time: {self._telemetry['process_ms']}ms")
        
        return execution_hash
        # Drift: difference between candle target time and actual completion
        # For simplicity, we just log it as a diagnostic
        logger.debug(f"Telemetry: fetch_ms={self._telemetry['fetch_ms']}")

    def _validate_config_scope_fingerprint(self) -> tuple[bool, str]:
        """Prove persisted config scope == runtime config scope. FAIL CLOSED on mismatch.

        Runs ONLY at engine start and after hot_reload_config — NEVER per tick/candle/
        snapshot/MTM. Loads the saved config from disk and deep-compares the
        entry-scope fingerprint against the in-memory runtime config. Sets the cached
        boolean `_runtime_config_scope_valid` that the entry path reads (one bool read).
        Returns (valid, reason).
        """
        from app.strategy.config import StrategyConfig as _Cfg

        idx = self.config.index
        idx_str = idx.value if hasattr(idx, "value") else str(idx)
        runtime_fp = self.config.scope_fingerprint()
        try:
            saved = _Cfg.load_from_disk(idx)
            saved_fp = saved.scope_fingerprint()
        except Exception as exc:  # cannot prove sync → fail closed
            self._runtime_config_scope_valid = False
            self._runtime_config_scope_reason = "RUNTIME_CONFIG_SCOPE_MISMATCH"
            logger.error(
                f"CONFIG_SCOPE_FINGERPRINT_MISMATCH | index={idx_str} | reason=SAVED_LOAD_FAILED | "
                f"err={exc} | runtime={runtime_fp} | action=FAIL_CLOSED"
            )
            return False, "RUNTIME_CONFIG_SCOPE_MISMATCH"

        if saved_fp == runtime_fp:
            self._runtime_config_scope_valid = True
            self._runtime_config_scope_reason = "OK"
            logger.info(
                f"CONFIG_SCOPE_FINGERPRINT_OK | index={idx_str} | "
                f"short={saved_fp['short']} | long={saved_fp['long']}"
            )
            return True, "OK"

        self._runtime_config_scope_valid = False
        self._runtime_config_scope_reason = "RUNTIME_CONFIG_SCOPE_MISMATCH"
        logger.error(
            f"CONFIG_SCOPE_FINGERPRINT_MISMATCH | index={idx_str} | "
            f"saved={saved_fp} | runtime={runtime_fp} | "
            f"source={getattr(_Cfg, '_last_load_path', 'strategy_config_<index>.json')} | "
            f"action=FAIL_CLOSED"
        )
        return False, "RUNTIME_CONFIG_SCOPE_MISMATCH"

    async def _execute_entry(
        self,
        label: StrikeLabel,
        signal: SignalResult,
        source: TradeSource,
        current_time: datetime,
        bar: BarData,
        override_entry_price: float | None = None,
        is_forced_entry: bool = False,
    ) -> None:
        """Canonical entry execution logic.

        LIVE-21 — ``is_forced_entry`` (default False) is passed through to
        ExecutionService.execute_entry so the LIVE readiness gate can relax ONLY the
        day_open_ok fact for a forced 09:15 timed entry. Signal/backfill callers omit
        it → default False → behavior byte-identical. It does not alter any strike-state
        mutation, entry price, or trade metadata below."""
        # --- Hard Execution Guard ---
        # Runtime config scope sync guard (fail closed). One cached-boolean read —
        # validated only at start / hot reload, never recomputed here. Blocks ALL
        # entries (normal, ignore-logic, forced, backfill) when runtime scope drifted
        # from saved scope, so an S3-only saved scope cannot produce an S2 trade.
        if not self._runtime_config_scope_valid:
            logger.error(
                f"EXECUTION_BLOCKED | reason=RUNTIME_CONFIG_SCOPE_MISMATCH | "
                f"action=DROP_TRADE | strike={label.value} | "
                f"time={current_time.strftime('%H:%M:%S')} IST"
            )
            return

        if not is_trading_session(current_time):
            logger.error(
                f"EXECUTION_BLOCKED | reason=OUTSIDE_TRADING_SESSION | "
                f"action=DROP_TRADE | strike={label.value} | "
                f"weekday={current_time.strftime('%A')} | "
                f"time={current_time.strftime('%H:%M:%S')} IST"
            )
            return

        strike = self.strikes[label]
        is_long = signal.buy
        effective_price = override_entry_price if override_entry_price is not None else strike.close

        # ── P0 generic strategy-scope guard (final, authoritative, label-agnostic) ──
        # Last gate before ANY strike-state mutation or DB trade creation. Catches
        # every entry path (signal, forced/timed/ignore, backfill, direct) so a label
        # outside its direction's selected scope can never create a trade — even if an
        # upstream check is missed. Does not mutate state and does not create a trade.
        _scope_allowed, _configured_scope = is_label_allowed_for_direction(
            label.value, is_long, self.config
        )
        if not _scope_allowed:
            logger.warning(
                f"STRATEGY_SCOPE_BLOCKED | index={self.index_name} | strike={label.value} | "
                f"direction={'LONG' if is_long else 'SHORT'} | configuredScope={_configured_scope} | "
                f"sourcePath={getattr(source, 'value', source)} | "
                f"time={current_time.strftime('%H:%M:%S')} IST"
            )
            return

        if is_long:
            strike.lSigLong = 2
            strike.epLong = effective_price
            strike.et = current_time
            strike.trig = "BUY-V"
            strike.hh = effective_price
            strike.is_long = True
            strike.cnt_long += 1
        else:
            strike.lSig = -1
            strike.ep = effective_price
            strike.et = current_time
            strike.trig = signal.trig
            strike.is_long = False
            strike.sl_safe = False
            strike.ll = None
            strike.cnt_short += 1

        # Calculate entry metadata
        ce_gain = strike.ce_close - (strike.ce_day_open or 0)
        pe_gain = strike.pe_close - (strike.pe_day_open or 0)
        regime_str = self._calc_regime_str(strike.close, strike.day_open or 0, ce_gain, pe_gain)
        mode_str = self._calc_mode_str(strike.indicators)
        t_type = self._calc_trade_type(strike.close, strike.day_open or 0, ce_gain, pe_gain, mode_str, strike.indicators.chop or 0)

        # ── Phase 4A — PAPER strategy entry persistence behind the adapter boundary ──
        # The runner has DECIDED the entry above (signal, gates, strike-state set,
        # effective_price). The adapter only OWNS HOW the PAPER trade is created and
        # persisted (create_trade + entry_snapshot_json + record_trade_entry +
        # current_trade_id + log). Behavior is byte-identical to the previous inline
        # block — same trade_id format, same DB row shape, same API/UI contract.
        adapter_result = await self.execution_service.execute_entry(
            label=label,
            direction=TradeDirection.LONG if is_long else TradeDirection.SHORT,
            signal=signal,
            source=source,
            current_time=current_time,
            effective_price=effective_price,
            bar=bar,
            regime_str=regime_str,
            mode_str=mode_str,
            t_type=t_type,
            is_forced_entry=is_forced_entry,
        )
        if not adapter_result.accepted:
            # Same Guard-B rollback semantics as before. Reset strike state to allow
            # future attempts if the session becomes valid (or the adapter recovers).
            logger.warning(
                f"ENTRY_REJECTED_BY_ADAPTER | strike={label.value} | "
                f"code={adapter_result.error_code} | reason={adapter_result.message}"
            )
            if is_long:
                strike.lSigLong = 0
                strike.epLong = None
                strike.is_long = False
                strike.cnt_long -= 1
            else:
                strike.lSig = 0
                strike.ep = None
                strike.is_long = False
                strike.cnt_short -= 1
            return

        # ── LIVE-5E shadow dry-run (NO-SEND; disabled by default) ──────────────
        # Runs AFTER the PAPER trade is created/persisted. Never sends an order,
        # never affects this PAPER entry, never raises (helper is fully guarded;
        # outer try is belt-and-suspenders). No-op when the flag is off.
        try:
            from app.strategy.live_shadow import shadow_strategy_entry
            await shadow_strategy_entry(self, label, strike, is_long, current_time)
        except Exception as _shadow_exc:
            logger.warning(f"ZERODHA_SHADOW_DRY_RUN_FAILED | reason={_shadow_exc} | strike={label.value} | entry")

    def _entry_blocked_by_time_exit(
        self, direction: str, now: datetime
    ) -> tuple[bool, str]:
        """Server-side trade-lifecycle safety guard (deliberate Pine-parity deviation,
        acceptance-layer only — entry_engine stays pure Pine).

        Blocks a NEW entry for ``direction`` ("SHORT"/"LONG") when either:
          1. TIME_EXIT has already fired for this direction this session
             (re-entry lock), or
          2. current IST market time is at/after the configured time-exit cutoff
             (strict ``>=``; only when time exit is enabled for that direction).

        Returns (blocked, reason). reason is "" when not blocked.
        """
        direction = direction.upper()
        if direction in self._time_exit_fired:
            return True, "ENTRY_BLOCKED_AFTER_TIME_EXIT_FIRED"
        cfg = self.config.short if direction == "SHORT" else self.config.long
        if not cfg.time_exit_enabled:
            return False, ""
        ist = now.astimezone(MARKET_TZ) if now.tzinfo else now
        now_min = ist.hour * 60 + ist.minute
        cutoff_min = cfg.time_exit_hour * 60 + cfg.time_exit_minute
        if now_min >= cutoff_min:
            return True, "ENTRY_BLOCKED_AFTER_TIME_EXIT_CUTOFF"
        return False, ""

    async def _execute_exit(
        self,
        label: StrikeLabel,
        exit_result: Any,
        source: TradeSource,
        current_time: datetime
    ) -> None:
        """Canonical exit execution logic. Phase 4B: persistence routed through adapter."""
        strike = self.strikes[label]
        trade_id = strike.current_trade_id
        # Capture direction BEFORE the flat-state reset below, so a TIME_EXIT can
        # set the session re-entry lock for the correct side.
        _exit_direction = "SHORT" if strike.has_short else "LONG"
        if getattr(exit_result, "reason", None) == "TIME_EXIT":
            self._time_exit_fired.add(_exit_direction)

        # Strategy decision: I'm flat. Strike-state reset stays in the runner.
        # lSig/lSigLong mark flat state. ep/epLong are preserved so the P&L table
        # can display the original entry price for the closed row.
        if strike.has_short:
            strike.lSig = 0
        else:
            strike.lSigLong = 0
        strike.xt = current_time
        strike.sl_safe = False

        # ── Phase 4B — PAPER strategy exit persistence behind the adapter boundary ──
        # The runner has DECIDED the exit above (signal/time/structure/panic exit,
        # strike-state reset). The adapter only OWNS HOW the PAPER trade is closed:
        # close_trade + banked + exit_snapshot_json + record_trade_exit +
        # capture_drift + current_trade_id clear + EXIT_EVIDENCE log. Behavior is
        # byte-identical: same exit price source (strike.close at this instant),
        # same realized_pnl formula, same DB CLOSED row shape, same API/UI contract.
        exit_price = strike.close
        adapter_result = await self.execution_service.execute_exit(
            trade_id=trade_id,
            label=label,
            exit_price=exit_price,
            exit_time=current_time,
            exit_reason=exit_result.reason,
            source=source,
        )
        if not adapter_result.accepted:
            # Mirrors original behavior: lSig/lSigLong reset above already stands.
            # Trade-not-found / adapter-not-initialized do NOT undo the flat-state.
            logger.warning(
                f"EXIT_REJECTED_BY_ADAPTER | strike={label.value} | "
                f"trade_id={trade_id} | code={adapter_result.error_code} | "
                f"reason={adapter_result.message}"
            )

        # ── LIVE-5E shadow dry-run (NO-SEND; disabled by default) ──────────────
        # Runs AFTER the PAPER trade is closed. Never sends, never affects this
        # PAPER exit, never raises. No-op when the flag is off. Direction is read
        # from strike.is_long (set at entry, not reset on exit).
        try:
            from app.strategy.live_shadow import shadow_strategy_exit
            await shadow_strategy_exit(self, label, strike, strike.is_long, trade_id, current_time)
        except Exception as _shadow_exc:
            logger.warning(f"ZERODHA_SHADOW_DRY_RUN_FAILED | reason={_shadow_exc} | strike={label.value} | exit")

    async def _sync_strike_state_from_db(self) -> None:
        """
        Seeds daily/account P&L from today's closed DB trades on every startup.
        On CRASH_RECOVERY also restores active positions (lSig, banked, etc.) to
        ensure strike.has_short / strike.has_long match DB truth.
        """
        try:
            from db.models import load_active_trades, load_trade_history
            from zoneinfo import ZoneInfo
            from datetime import datetime

            IST = ZoneInfo("Asia/Kolkata")
            today_str = datetime.now(IST).strftime("%Y-%m-%d")

            logger.info(f"SYNCHRONIZING StrikeState from DB for {self.index_name} on {today_str}...")

            # Always: load today's trades and seed daily/account P&L (CLEAN_START + CRASH_RECOVERY).
            # _process_bar never back-fills historical realized P&L, so this is the only opportunity.
            all_db_trades = await load_trade_history(limit=500)
            today_trades = [
                t for t in all_db_trades
                if t["index_name"] == self.index_name
                and str(t["entry_time"]).startswith(today_str)
                and t["source"] == "LIVE"
            ]
            closed_today = [t for t in today_trades if t["status"] == "CLOSED"]
            total_realized = sum(t.get("realized_pnl") or 0.0 for t in closed_today)
            self.state.daily.realized_pnl = total_realized
            self.state.account.realized_pnl = total_realized
            self.state.daily.date = today_str
            self.state.daily.short_trades = sum(1 for t in today_trades if t.get("direction") == "SHORT")
            self.state.daily.long_trades = sum(1 for t in today_trades if t.get("direction") != "SHORT")
            logger.info(
                f"REHYDRATION PNL SEEDED: realized={total_realized:.2f} | "
                f"shorts={self.state.daily.short_trades} | longs={self.state.daily.long_trades}"
            )

            # Seed per-strike banked from today's closed LIVE trades (CLEAN_START + CRASH_RECOVERY).
            # For CRASH_RECOVERY this is overwritten by the per-strike rehydration block below.
            for t in closed_today:
                lbl_str = t.get("strike_label", "")
                try:
                    lbl = StrikeLabel(lbl_str)
                    s = self.strikes.get(lbl)
                    if s is not None:
                        _lot_size = self._index_config.lot_size or 25
                        s.banked += (t.get("realized_pnl") or 0.0) / ((t.get("lots") or 1) * _lot_size)
                except ValueError:
                    pass
            logger.info(
                "PER_STRIKE_BANKED_SEEDED: "
                + ", ".join(f"{lbl.value}={s.banked:.2f}" for lbl, s in self.strikes.items())
            )

            # Restore MTM halt state for today's session (both CLEAN_START + CRASH_RECOVERY)
            from db.manual_models import load_mtm_state as _load_mtm_state
            _mtm = await _load_mtm_state(self.index_name)
            self._mtm_state = _mtm
            _restored_scopes = []
            for _scope_name in ("account", "strategy", "manual"):
                _scope_state = _mtm.get("scopes", {}).get(_scope_name, {})
                if _scope_state.get("halted"):
                    self._mtm_halted[_scope_name] = True
                    _restored_scopes.append(f"{_scope_name}:{_scope_state.get('halt_reason', 'HALTED')}")
            if _restored_scopes:
                logger.warning(
                    "MTM_HALT_RESTORED | index=%s | scopes=%s", self.index_name, ", ".join(_restored_scopes)
                )

            # CLEAN_START: skip position rehydration — no active positions to restore
            if getattr(self, "startup_classification", "CLEAN_START") != "CRASH_RECOVERY":
                # DB does not expose FORCED_TICK as a top-level field; any same-direction
                # trade today with ignore_logic enabled conservatively consumes the bypass.
                for _t in today_trades:
                    _lbl_str = _t.get("strike_label", "")
                    try:
                        _lbl = StrikeLabel(_lbl_str)
                        _s = self.strikes.get(_lbl)
                        if _s is None:
                            continue
                        if _t.get("direction") == "SHORT":
                            _s.cnt_short += 1
                            if self.config.short.ignore_logic:
                                _s.forced_entry_used = True
                        else:
                            _s.cnt_long += 1
                            if self.config.long.ignore_logic:
                                _s.forced_entry_used = True
                    except ValueError:
                        pass
                logger.info(
                    "CLEAN_START_COUNTERS_SEEDED: "
                    + ", ".join(
                        f"{_lbl.value}=S{_s.cnt_short}/L{_s.cnt_long}/forced={_s.forced_entry_used}"
                        for _lbl, _s in self.strikes.items()
                    )
                )
                logger.info("CLEAN_START: position rehydration skipped.")
                return

            # 1. Load active trades for rehydration (Strict current-date filtering)
            active_trades = await load_active_trades(self.config.index.value, today_str)
            self.state.active_trades = active_trades
            
            # Map active trades by strike for easy lookup
            db_active_by_strike: dict[StrikeLabel, list[TradeState]] = {}
            for t in active_trades:
                db_active_by_strike.setdefault(t.strike_label, []).append(t)

            from db.models import load_strike_state_json
            for label, strike in self.strikes.items():
                # 0. Rehydrate metadata (day_open, recursive primitives).
                # Pass today_str: load returns None if the persisted row is from a prior day.
                strike_meta = await load_strike_state_json(strike.strike_price, today_str)
                if not strike_meta:
                    logger.info(
                        f"CRASH_RECOVERY [{label.value}]: No same-day state in DB — starting clean for {today_str}."
                    )
                if strike_meta:
                    rehydrated = StrikeState.from_dict(strike_meta)
                    # Restore forced_entry_used: prevents second forced entry after crash
                    if rehydrated.forced_entry_used:
                        strike.forced_entry_used = True
                        logger.info(
                            f"CRASH_RECOVERY [{label.value}]: forced_entry_used=True restored from DB."
                        )
                    # TIER 3 RECOVERY: Restore session anchors from DB if today
                    if rehydrated.day_open:
                        strike.day_open = rehydrated.day_open
                        strike.ce_day_open = rehydrated.ce_day_open
                        strike.pe_day_open = rehydrated.pe_day_open
                        strike.day_open_source = rehydrated.day_open_source
                        strike.day_open_timestamp = rehydrated.day_open_timestamp
                        strike.day_open_confirmed = rehydrated.day_open_confirmed
                        strike.day_open_mismatch = rehydrated.day_open_mismatch
                        logger.info(
                            f"ANCHOR_RECOVERED [TIER 3] [{label.value}]: "
                            f"day_open={strike.day_open} source={strike.day_open_source} "
                            f"confirmed={strike.day_open_confirmed}"
                        )

                    if rehydrated.indicators.recursive_state.rsi_avg_gain:
                        strike.indicators = rehydrated.indicators
                        logger.info(f"RECURSIVE_STATE_RECOVERED [{label.value}]: Indicators rehydrated from DB.")
                        # Only rebuild roc/chop buffers if they are absent from the persisted state.
                        # If they are present, use them directly — they are accurate crash-recovery state.
                        rec = strike.indicators.recursive_state
                        _roc_missing = not rec.roc_buffer
                        _chop_missing = not rec.chop_buffer
                        if _roc_missing or _chop_missing:
                            label_buf = self._strike_buffers.get(label)
                            if label_buf:
                                from app.strategy.incremental_engine import bootstrap_from_series as _bs
                                _fresh = _bs(
                                    label_buf,
                                    ema_length=self.config.visuals.ema_period,
                                    vwma_length=self.config.visuals.vwma_length,
                                )
                                if _roc_missing:
                                    strike.indicators.roc = _fresh.roc
                                    rec.roc_buffer = _fresh.recursive_state.roc_buffer
                                if _chop_missing:
                                    strike.indicators.chop = _fresh.chop
                                    rec.chop_buffer = _fresh.recursive_state.chop_buffer
                                logger.info(
                                    f"BUFFER_FALLBACK_REBUILT [{label.value}]: "
                                    f"roc_rebuilt={_roc_missing} chop_rebuilt={_chop_missing}"
                                )
                        else:
                            logger.info(
                                f"BUFFER_PRESERVED [{label.value}]: "
                                f"roc_buf={len(rec.roc_buffer)} chop_buf={len(rec.chop_buffer)} from DB."
                            )
                        
                        from db.models import save_operational_event
                        await save_operational_event(
                            event_type="CRASH_RECOVERY",
                            index_name=self.config.index.value,
                            strike_label=label.value,
                            message="Successful state rehydration from DB"
                        )

                # 1. Get all today's trades for THIS strike
                strike_label_val = label.value
                strike_trades = [t for t in today_trades if t["strike_label"] == strike_label_val]
                
                # Reset strike's daily counters before rehydrating
                strike.banked = 0.0
                strike.cnt_short = 0
                strike.cnt_long = 0
                strike.xt = None
                strike.forced_entry_used = False
                
                # Rehydrate banked, counts and last exit time from today's trades
                for t_dict in strike_trades:
                    is_closed = t_dict["status"] == "CLOSED"
                    is_short = t_dict["direction"] == "SHORT"
                    
                    if is_short:
                        strike.cnt_short += 1
                    else:
                        strike.cnt_long += 1
                        
                    if is_closed:
                        # Reconstruct points from realized_pnl
                        lots = t_dict["lots"] or 1
                        lot_size = self._index_config.lot_size or 25
                        pnl_rupees = t_dict["realized_pnl"] or 0.0
                        points = pnl_rupees / (lots * lot_size)
                        strike.banked += points
                        
                        # Last exit time
                        exit_t = None
                        if t_dict["exit_time"]:
                            try:
                                exit_t = datetime.fromisoformat(t_dict["exit_time"])
                            except Exception:
                                pass
                        if exit_t and (not strike.xt or exit_t > strike.xt):
                            strike.xt = exit_t

                # Safety fallback: infer forced_entry_used from trade counts when
                # the DB JSON row predates this field (first deploy) or is absent.
                if not strike.forced_entry_used:
                    if self.config.short.ignore_logic and strike.cnt_short > 0:
                        strike.forced_entry_used = True
                        logger.warning(
                            f"CRASH_RECOVERY [{label.value}]: forced_entry_used=True inferred "
                            f"from cnt_short={strike.cnt_short} (ignore_logic=True, no JSON field)."
                        )
                    elif self.config.long.ignore_logic and strike.cnt_long > 0:
                        strike.forced_entry_used = True
                        logger.warning(
                            f"CRASH_RECOVERY [{label.value}]: forced_entry_used=True inferred "
                            f"from cnt_long={strike.cnt_long} (ignore_logic=True, no JSON field)."
                        )

                # Now rehydrate ACTIVE trade state (lSig, ep, etc.)
                strike_active_trades = db_active_by_strike.get(label, [])

                if not strike_active_trades:
                    # If we have no active DB trade but memory thinks we do, force flat
                    if strike.lSig != 0 or strike.lSigLong != 0:
                        logger.critical(
                            f"CRITICAL_STATE_MISMATCH [{label.value}]: "
                            f"No active DB trade but lSig={strike.lSig} lSigLong={strike.lSigLong}. Forcing flat."
                        )
                        strike.lSig = 0
                        strike.lSigLong = 0
                        strike.ep = None
                        strike.epLong = None
                    continue

                # Use most recent active trade if multiple found
                db_trade = sorted(strike_active_trades, key=lambda t: t.entry_time or datetime.min.replace(tzinfo=IST), reverse=True)[0]

                if db_trade.is_short:
                    strike.lSig = -1
                    strike.lSigLong = 0
                    strike.ep = db_trade.entry_price
                    strike.et = db_trade.entry_time
                    strike.is_long = False
                    strike.sl_safe = db_trade.sl_safe
                    strike.trailing_sl_active = db_trade.trailing_sl_active
                    if db_trade.trailing_sl_active and db_trade.trailing_sl_level:
                        strike.ll = db_trade.trailing_sl_level
                    else:
                        strike.ll = db_trade.lowest_low if db_trade.lowest_low != math.inf else None
                    strike.current_trade_id = db_trade.trade_id
                else:
                    strike.lSigLong = 2
                    strike.lSig = 0
                    strike.epLong = db_trade.entry_price
                    strike.et = db_trade.entry_time
                    strike.is_long = True
                    strike.sl_safe = db_trade.sl_safe
                    strike.trailing_sl_active = db_trade.trailing_sl_active
                    strike.hh = db_trade.highest_high if db_trade.highest_high else db_trade.entry_price
                    strike.current_trade_id = db_trade.trade_id

                logger.info(
                    f"REHYDRATION [{label.value}]: ID={db_trade.trade_id} "
                    f"lSig={strike.lSig}/{strike.lSigLong} "
                    f"banked={strike.banked:.2f} S={strike.cnt_short} B={strike.cnt_long}"
                )

            total_synced = sum(1 for s in self.strikes.values() if s.lSig != 0 or s.lSigLong != 0)
            logger.info(f"REHYDRATION COMPLETE: Synced {total_synced} active positions.")
            
        except Exception as e:
            logger.error(f"_sync_strike_state_from_db failed: {e}", exc_info=True)

    async def _reconcile_paper_active_trades_on_recovery(self, _date_str: str | None = None) -> None:
        """PAPER crash-recovery reconciliation (runs AFTER position rehydration).

        Classifies each same-day ACTIVE SIGNAL trade and acts per CLAUDE.md PAPER rules:

          - VALID  (label in current config, StrikeState exists, and it is the
                    current_trade_id rehydrated for that strike): leave ACTIVE,
                    log PAPER_ACTIVE_TRADE_RESTORED. No new trade, no close.
          - INVALID (strike label not in current config / no StrikeState, or a
                    duplicate ACTIVE row for a strike that already restored a
                    different current trade): close with an explicit reason and
                    log PAPER_ACTIVE_TRADE_INVALID_ON_RECOVERY.

        Prior-day / date-mismatch orphans are already handled separately by
        cancel_stale_prior_day_active_trades (reason=CANCELLED_BY_STALE_RESTART).
        Manual/QTP (origin_type!=SIGNAL) and LIVE execution are never touched here.
        """
        try:
            from datetime import datetime
            from zoneinfo import ZoneInfo
            from db.models import load_active_trades, cancel_active_trades_by_ids

            IST = ZoneInfo("Asia/Kolkata")
            today_str = datetime.now(IST).strftime("%Y-%m-%d")

            valid_labels = {sc.label for sc in self.config.strikes}
            actives = await load_active_trades(self.config.index.value, today_str)

            restored = 0
            invalid: list[tuple[str, str]] = []   # (trade_id, reason)
            for t in actives:
                lbl = t.strike_label.value if hasattr(t.strike_label, "value") else str(t.strike_label)
                strike = self.strikes.get(t.strike_label)
                if lbl not in valid_labels or strike is None:
                    invalid.append((t.trade_id, "STRIKE_LABEL_NOT_IN_CONFIG"))
                    continue
                if strike.current_trade_id == t.trade_id:
                    restored += 1
                    logger.info(
                        f"PAPER_ACTIVE_TRADE_RESTORED | index={self.config.index.value} | "
                        f"strike={lbl} | trade_id={t.trade_id} | direction={t.direction.value} | "
                        f"entry={t.entry_price} | lSig={strike.lSig}/{strike.lSigLong}"
                    )
                else:
                    # Strike already restored a different current trade — this row is a
                    # duplicate ACTIVE for the same strike/day (impossible live state).
                    invalid.append((t.trade_id, "DUPLICATE_ACTIVE_FOR_STRIKE"))

            if invalid:
                ids = [tid for tid, _ in invalid]
                cancelled = await cancel_active_trades_by_ids(
                    self.config.index.value, ids,
                    "PAPER_ACTIVE_TRADE_INVALID_ON_RECOVERY",
                    "CANCELLED_INVALID_ON_RECOVERY",
                    self.session_id,
                )
                for tid, reason in invalid:
                    logger.warning(
                        f"PAPER_ACTIVE_TRADE_INVALID_ON_RECOVERY | index={self.config.index.value} | "
                        f"trade_id={tid} | reason={reason}"
                    )
                # Re-sync so any memory state tied to a cancelled row is dropped.
                if cancelled:
                    await self._sync_strike_state_from_db()

            logger.info(
                f"PAPER_RECOVERY_RECONCILIATION | index={self.config.index.value} | "
                f"restored={restored} | invalid={len(invalid)}"
            )
        except Exception as e:
            logger.error(f"_reconcile_paper_active_trades_on_recovery failed: {e}", exc_info=True)

    def _get_strike_config(self, label: StrikeLabel) -> Any:
        """Get the strike configuration for a label."""
        for sc in self.config.strikes:
            if sc.label == label.value:
                return sc
        return None

    def _calc_regime_str(self, close: float, day_open: float, ce_gain: float, pe_gain: float) -> str:
        """Pine's calcRegime(). Delegates to regime_engine — the single authority
        for regime rules (ARCHITECTURE.md invariant I4). Boundary adapter only:
        RegimeState enum → legacy str. Output proven byte-identical to the
        pre-Phase-2 inline implementation (tests/test_regime_single_source.py)."""
        return classify_price_regime(close, day_open, ce_gain, pe_gain).value

    def _resolve_use_strict(self, volume: float | None) -> bool:
        """
        Pine parity: useStrict = calcMode == "Strict" ? true
                                : (calcMode == "Simple" ? false
                                : (not na(volume) and volume > 0))
        """
        mode = self.config.logic.calc_mode.value.lower()
        if mode == "strict":
            return True
        if mode == "simple":
            return False
        # Auto (or legacy Manual) → volume-dependent, matching Pine's na(volume) check
        try:
            return volume is not None and math.isfinite(float(volume)) and float(volume) > 0
        except Exception:
            return False

    def _calc_mode_str(self, ind: IndicatorSnapshot) -> str:
        """Pine's getMode(). Delegates to regime_engine (invariant I4).

        Boundary adapter: preserves the runner's historical None→0 coercion —
        not-ready indicators classify as SHORT (adx 0 < 15), never WAIT. Do not
        remove the coercion: classify_indicator_regime returns WAIT on None
        inputs, which would change warmup-bar labels. Output proven byte-
        identical to the pre-Phase-2 inline implementation
        (tests/test_regime_single_source.py)."""
        coerced = IndicatorSnapshot(
            rsi=ind.rsi or 0,
            adx=ind.adx or 0,
            plus_di=ind.plus_di or 0,
            minus_di=ind.minus_di or 0,
        )
        return classify_indicator_regime(coerced).value

    def _calc_trade_type(self, close: float, day_open: float, ce_gain: float, pe_gain: float, mode: str, chop: float) -> str:
        """Pine's calcTType(). Delegates to regime_engine (invariant I4).

        Boundary adapter: maps the legacy "WAIT..." sentinel to RegimeState.WAIT
        (both yield "NoTrade"). `mode` only ever comes from _calc_mode_str, which
        never emits WAIT (see None→0 coercion above). Output proven byte-identical
        to the pre-Phase-2 inline implementation."""
        mode_state = RegimeState.WAIT if mode == "WAIT..." else RegimeState(mode)
        return classify_trade_type(
            mode_state, chop, close, day_open, ce_gain, pe_gain,
            chop_threshold=self.config.logic.chop_threshold,
        )

    async def _square_off_all(self) -> None:
        """Phase 4E — Engine-stop full square-off of all active PAPER positions.

        LIVE mode is rejected — broker position reconciliation requires place_order(),
        get_order_status(), and fill confirmation, none of which exist yet. LIVE restart
        must be reconciled manually via broker order book, not auto-closed here.

        Persistence is delegated to PaperExecutionAdapter.close_strategy_trade(), so
        engine-stop, natural exit, Book, and MTM now share one PAPER close path.
        Runner still owns: trade SELECTION (per strike, via has_short/has_long), the
        exit PRICE source (strike.close), strike-state reset (lSig/lSigLong=0, xt),
        and the brief per-strike SQUARE-OFF log. Engine-stop metadata is identical to
        prior behavior: ExitReason.SQUARE_OFF, default resolution (CLOSED), no
        snapshot, capture_drift=YES, brief SQUARE-OFF log from this method.

        Behavior preservation in the rare "trade missing from active_trades" edge case:
        the prior inline code still cleared current_trade_id and updated banked from
        strike.ep / strike.epLong. The adapter only handles the happy path (trade
        present), so on TRADE_NOT_FOUND we fall back to the prior inline banked-from-
        ep update and clear current_trade_id ourselves — preserving the exact prior
        zombie-state cleanup semantics.
        """
        if self._selected_is_live():
            # LIVE-13 — real broker square-off: place opposite-side exit legs via the
            # execution boundary; the close (realized P&L) is booked from broker fills
            # by the order poller / restart reconciliation, never via an LTP close here.
            await self._live_square_off_all()
            return

        now = datetime.now(MARKET_TZ)
        from app.strategy.types import ExitReason

        for label, strike in self.strikes.items():
            if not (strike.has_short or strike.has_long):
                continue

            # Capture direction BEFORE the strike-state reset (matches prior code's
            # check-then-mutate order so was_short remains accurate in the edge-case
            # fallback below).
            was_short = bool(strike.has_short)
            exit_price = strike.close
            trade_id = strike.current_trade_id

            # Strike-state reset (engine-stop semantics, identical to prior inline code).
            if was_short:
                strike.lSig = 0
            else:
                strike.lSigLong = 0
            strike.xt = now

            # ── Delegate PAPER close persistence to the adapter ──
            # Metadata matches prior _square_off_all behavior:
            #   exit_reason       = SQUARE_OFF (already enum-correct, no metadata change)
            #   resolution_type   = None       → trade default (CLOSED), unchanged
            #   build_snapshot    = False      → prior code never built one
            #   do_capture_drift  = True       → prior code DID call capture_drift
            #   emit_log          = False      → runner emits the SQUARE-OFF log below
            adapter_result = await self.execution_service.execute_exit(
                trade_id=trade_id,
                label=label,
                exit_price=exit_price,
                exit_time=now,
                exit_reason=ExitReason.SQUARE_OFF,
                source=None,
                resolution_type=None,
                resolved_session_id=None,
                build_snapshot=False,
                do_capture_drift=True,
                emit_log=False,
            )

            if not adapter_result.accepted:
                # Edge case (e.g. zombie current_trade_id with no matching active_trade):
                # mirror prior inline behavior — bank from strike.ep / strike.epLong and
                # clear current_trade_id so the strike is not left dangling on shutdown.
                logger.warning(
                    f"SQUARE_OFF_REJECTED_BY_ADAPTER | label={label.value} | "
                    f"trade_id={trade_id} | code={adapter_result.error_code} | "
                    f"reason={adapter_result.message} — applying prior banked fallback"
                )
                if was_short:
                    strike.banked += (strike.ep or 0) - exit_price
                else:
                    strike.banked += exit_price - (strike.epLong or 0)
                strike.current_trade_id = None

            # Brief per-strike log, identical format to prior code.
            logger.info(f"SQUARE-OFF [{label.value}]")

    def _selected_is_live(self) -> bool:
        """LIVE-16 — execution routing follows the operator's SELECTED mode (the single
        execution authority), identical to ExecutionService. Never reads
        config.execution_mode (demoted) or the effective/readiness signal — readiness is
        a gate that rejects, not a routing input. Fail-safe: any error → False (PAPER),
        so a square-off never silently routes to the broker on a state-read fault."""
        try:
            from app.services.execution_orchestrator import get_selected_mode
            return get_selected_mode() == "LIVE"
        except Exception:
            return False

    async def _live_square_off_all(self) -> None:
        """LIVE engine-stop / account-kill square-off: place opposite-side exit legs
        for EVERY open position through the execution boundary. The close is booked
        from broker fills by the order poller (live session) or restart reconciliation
        (after stop). No LTP close, no banked mutation here."""
        now = datetime.now(MARKET_TZ)
        from app.strategy.types import ExitReason
        for label, strike in self.strikes.items():
            if not (strike.has_short or strike.has_long):
                continue
            trade_id = strike.current_trade_id
            if strike.has_short:
                strike.lSig = 0
            else:
                strike.lSigLong = 0
            strike.xt = now
            result = await self.execution_service.execute_exit(
                trade_id=trade_id, label=label, exit_price=strike.close,
                exit_time=now, exit_reason=ExitReason.SQUARE_OFF, source=None,
                resolution_type=None, resolved_session_id=None,
                build_snapshot=False, do_capture_drift=False, emit_log=False,
            )
            if getattr(result, "accepted", False):
                logger.warning("LIVE_SQUAREOFF_SUBMITTED | label=%s | trade_id=%s | "
                               "exit legs placed; close booked from fills (reconciliation)",
                               label.value, trade_id)
            else:
                logger.critical("LIVE_SQUAREOFF_FAILED | label=%s | trade_id=%s | code=%s | %s "
                                "| RECONCILIATION_REQUIRED", label.value, trade_id,
                                getattr(result, "error_code", None), getattr(result, "message", None))

    async def _live_squareoff_row(self, trade_id: str, reason: str) -> dict[str, Any]:
        """LIVE per-row / single-trade square-off (SL/TGT/Book/MTM-single): place exit
        legs for one trade via the execution boundary; realized P&L booked from fills."""
        from app.strategy.types import ExitReason
        from db.models import delete_row_risk_controls
        trade = next((t for t in self.state.active_trades if t.trade_id == trade_id), None)
        if trade is None or not getattr(trade, "is_active", False):
            return {"status": "error", "code": "TRADE_NOT_FOUND",
                    "message": f"No active trade with trade_id={trade_id}."}
        # Idempotency: if exit legs are already in-flight for this trade, do NOT submit
        # again (the poller will book the close from fills). Prevents duplicate exits
        # from row-risk / MTM re-firing between exit submit and fill confirmation.
        if getattr(trade, "_live_exit_pending", False):
            return {"status": "success", "data": {
                "trade_id": trade_id, "status": "EXIT_ALREADY_PENDING",
                "note": "LIVE exit already submitted; awaiting broker fills."}}
        strike_label = trade.strike_label
        strike = self.strikes.get(strike_label)
        if strike is None:
            return {"status": "error", "code": "STRIKE_NOT_FOUND",
                    "message": f"Strike {strike_label} not found."}
        if getattr(strike, "current_trade_id", None) != trade_id:
            return {"status": "error", "code": "ROW_RISK_STRIKE_MISMATCH",
                    "message": "Strike no longer owns this trade_id. No square-off."}
        now = datetime.now(MARKET_TZ)
        if strike.has_short:
            strike.lSig = 0
        else:
            strike.lSigLong = 0
        strike.xt = now
        strike.sl_safe = False
        result = await self.execution_service.execute_exit(
            trade_id=trade_id, label=strike_label, exit_price=strike.close,
            exit_time=now, exit_reason=ExitReason.SQUARE_OFF, source=None,
            resolution_type=None, resolved_session_id=None,
            build_snapshot=False, do_capture_drift=False, emit_log=False,
        )
        if not getattr(result, "accepted", False):
            return {"status": "error",
                    "code": getattr(result, "error_code", None) or "LIVE_ROW_SQUAREOFF_FAILED",
                    "message": getattr(result, "message", None) or "LIVE row square-off send failed."}
        try:
            await delete_row_risk_controls(trade_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("ROW_RISK_CONTROLS_CLEANUP_FAILED | trade_id=%s | %s", trade_id, exc)
        logger.warning("LIVE_ROW_RISK_SQUAREOFF_SUBMITTED | trade_id=%s | label=%s | reason=%s | "
                       "exit legs placed; close booked from broker fills",
                       trade_id, strike_label.value, reason)
        return {"status": "success", "data": {
            "trade_id": trade_id, "status": "EXIT_SUBMITTED", "exit_reason": reason,
            "note": "LIVE exit legs placed; realized P&L booked from broker fills via reconciliation."}}

    def _is_market_hours(self, now: datetime) -> bool:
        if now.weekday() >= 5:  # Saturday=5, Sunday=6
            return False
        from app.models.nse_holidays import is_nse_holiday
        if is_nse_holiday(now):
            return False
        market_open = now.replace(hour=MARKET_OPEN_HOUR, minute=MARKET_OPEN_MINUTE, second=0, microsecond=0)
        market_close = now.replace(hour=15, minute=35, second=0, microsecond=0)
        return market_open <= now <= market_close

    def get_status(self) -> dict[str, Any]:
        """Get current strategy status for API."""
        summary = get_state_summary(self.state)
        summary["invariant_breach"] = getattr(self, "invariant_breach", False)
        from app.models.nse_holidays import is_nse_holiday as _is_holiday
        summary["isReadyForMarket"] = self.state.is_ready_for_market and not _is_holiday(datetime.now(MARKET_TZ))

        # ── Phase B4 — split readiness exposure (additive; old fields above unchanged) ──
        # marketDataArmed: tick path can process live ticks + 09:15 OPEN + Ignore Logic.
        # strategyWarmupReady: indicators seeded; normal signal entries safe.
        # strategyWarmingUp: backfill/seeding in progress.
        # readyForNormalSignals: requires BOTH market data armed AND warmup ready.
        # readyForIgnoreLogic: requires market-data armed AND market in session.
        #   Per-strike risk gates (active trade / MTM halt / forced_entry_used /
        #   ce/pe_session_tick_valid) are evaluated inside _tick_update at decision
        #   time — they cannot be reduced to a single global bool, so the per-strike
        #   detail is intentionally NOT collapsed here. UI shows "Eligible" / "Waiting".
        try:
            from app.models.market_model import is_market_open as _is_open
            _market_open = bool(_is_open(datetime.now(MARKET_TZ)))
        except Exception:
            _market_open = False
        summary["marketDataArmed"] = bool(self._market_data_armed)
        summary["strategyWarmingUp"] = bool(self.state.is_warming_up)
        summary["strategyWarmupReady"] = bool(self.state.is_ready_for_market)
        summary["readyForNormalSignals"] = bool(
            summary["marketDataArmed"] and summary["strategyWarmupReady"]
        )
        summary["readyForIgnoreLogic"] = bool(summary["marketDataArmed"] and _market_open)
        summary["readinessReason"] = (
            "READY_FOR_NORMAL_SIGNALS" if summary["readyForNormalSignals"]
            else "STRATEGY_WARMING_UP" if (summary["marketDataArmed"] and summary["strategyWarmingUp"])
            else "WS_NOT_ARMED" if not summary["marketDataArmed"]
            else "STRATEGY_NOT_READY"
        )
        summary["readinessNote"] = (
            "Normal signal entries require BOTH market-data armed AND strategy warmup ready. "
            "Ignore Logic / 09:15 OPEN capture only require market-data armed + session open + "
            "per-strike risk gates evaluated at tick time (not summarised here)."
        )

        # Allowed values: "PAPER" | "LIVE". Never set "LIVE" before broker fill ownership is complete.
        # config.execution_mode defaults to "PAPER"; unknown values resolve to "PAPER" in from_dict().
        summary["executionMode"] = self.config.execution_mode
        # Add per-strike state
        summary["strikes"] = {
            label.value: strike.to_dict()
            for label, strike in self.strikes.items()
        }
        return summary

    async def hot_reload_config(self, new_config: Any, reason: str) -> dict[str, Any]:
        """Phase B2 — pre-market hot reload of strategy config without engine restart.

        Preserves: engine process, _run_loop, _tick_loop, MTM state, same-day realized
        P&L (state.daily.realized_pnl / state.account.realized_pnl), session_id.
        Rebuilds: per-strike StrikeState (price + open-anchor + session-tick + first-session
        fields), runtime tick caches (_ltp/_ltt/_vol/_tick_received_at), _finalized_ohlc,
        _strike_buffers, _prov_anchor_logged.

        Sequence: defensive-recheck → apply new config → rebuild strikes → clear stale
        caches → stop old WS → start new WS (sync, before backfill) → background backfill
        for warmup. Returns immediately once WS is subscribed; backfill completes async.

        Hot-reload eligible: same index, same timeframe, strike-price/expiry changes only.
        Index or timeframe changes are rejected — caller should fall through to full
        stop/start (existing path).

        This method is the second defensive layer; the calling route also enforces the
        active-trade guards. Defense-in-depth.
        """
        from app.strategy.config import StrategyConfig as _StratCfg  # local typing only
        if not isinstance(new_config, _StratCfg):
            return {"ok": False, "code": "HOT_RELOAD_INVALID_CONFIG_TYPE",
                    "message": "new_config must be a StrategyConfig instance"}

        import time as _time
        t0 = _time.perf_counter()
        old_cfg = self.config

        # ── 1. Defensive re-check (route already enforces; second layer) ──
        active_signal = [
            t for t in self.state.active_trades
            if getattr(t, "is_active", False)
            and (t.origin_type.value if hasattr(t.origin_type, "value") else str(t.origin_type)) == "SIGNAL"
        ]
        if active_signal:
            return {"ok": False, "code": "ACTIVE_TRADES_BLOCK_HOT_RELOAD",
                    "message": f"Hot reload rejected: {len(active_signal)} active strategy trade(s).",
                    "details": {"activeStrategyTrades": len(active_signal)}}

        if new_config.index != old_cfg.index:
            return {"ok": False, "code": "INDEX_CHANGE_NOT_HOT_RELOADABLE",
                    "message": "Index change requires full restart; hot reload handles same-index strike/expiry changes only."}
        if new_config.timeframe_minutes != old_cfg.timeframe_minutes:
            return {"ok": False, "code": "TIMEFRAME_CHANGE_NOT_HOT_RELOADABLE",
                    "message": "Timeframe change requires full restart; hot reload handles same-timeframe strike/expiry changes only."}

        old_strikes = sorted([(s.label, float(s.price)) for s in old_cfg.strikes if s.enabled])
        new_strikes = sorted([(s.label, float(s.price)) for s in new_config.strikes if s.enabled])
        old_expiry = (old_cfg.expiry_yy, old_cfg.expiry_mm, old_cfg.expiry_dd)
        new_expiry = (new_config.expiry_yy, new_config.expiry_mm, new_config.expiry_dd)

        logger.warning(
            f"HOT_RELOAD_START | index={old_cfg.index.value} | reason={reason} | "
            f"old_strikes={old_strikes} | new_strikes={new_strikes} | "
            f"old_expiry={old_expiry} | new_expiry={new_expiry}"
        )

        # ── 2. Apply new config + rebuild strikes ──
        # Index unchanged so _index_config (lot_size, timeframe_minutes, etc.) stays valid.
        self.config = new_config
        for label in STRIKE_ORDER:
            # Fresh StrikeState — no carry-over of old open-anchor / session-tick / first-session
            # fields. Pre-market with no active trades, so no position state to preserve.
            self.strikes[label] = StrikeState(label=label)
            self._strike_buffers[label] = []
            self._bars_since_cross[label] = 0
            _cfg = self._get_strike_config(label)
            if _cfg and _cfg.enabled and _cfg.price > 0:
                self.strikes[label].strike_price = float(_cfg.price)

        # ── 3. Clear stale caches ──
        # WS callback closures reference self._safe_enqueue and self._tick_queue, so we keep
        # the tick queue + loop alive. Old per-symbol caches must be cleared so stale LTP/LTT
        # for old (deleted) symbols cannot be misread by anything.
        self._ltp_cache.clear()
        self._ltt_cache.clear()
        self._vol_cache.clear()
        self._tick_received_at_cache.clear()
        self._finalized_ohlc.clear()
        self._prov_anchor_logged.clear()
        self._ws_subscribed_symbols = []
        self._ws_subscribed_count = 0

        enabled_count = sum(1 for s in new_config.strikes if s.enabled and s.price > 0)
        logger.info(
            f"HOT_RELOAD_SYMBOLS_BUILT | index={new_config.index.value} | "
            f"enabled_strikes={enabled_count} | "
            f"expiry={new_config.expiry_yy:02d}-{new_config.expiry_mm:02d}-{new_config.expiry_dd:02d}"
        )

        # ── 4. Mark warmup pending (gates _tick_update) before swapping WS ──
        self.state.is_warming_up = True
        self.state.is_ready_for_market = False

        # ── 5. WS: stop old, start new (synchronous; before backfill) ──
        logger.info(f"HOT_RELOAD_WS_SUBSCRIBE_BEGIN | index={new_config.index.value}")
        try:
            self._stop_ws()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"HOT_RELOAD_WS_STOP_NONFATAL | {e}")

        try:
            self._start_ws()
            if self._ws is None:
                raise RuntimeError("_start_ws produced no WS handle (token / symbols issue)")
        except Exception as e:  # noqa: BLE001
            logger.error(
                f"HOT_RELOAD_FAILED | stage=WS_SUBSCRIBE | index={new_config.index.value} | error={e}",
                exc_info=True,
            )
            return {"ok": False, "code": "HOT_RELOAD_WS_SUBSCRIBE_FAILED",
                    "message": f"Hot reload failed at WS subscribe: {e}",
                    "details": {"engineRestarted": False, "marketDataResubscribed": False}}

        subscribed = len(self._ws_subscribed_symbols)
        logger.info(f"HOT_RELOAD_WS_SUBSCRIBE_DONE | index={new_config.index.value} | subscribed={subscribed}")

        # ── 6. Background backfill for new strikes (don't block route response) ──
        async def _hot_reload_backfill() -> None:
            try:
                logger.info(f"HOT_RELOAD_BACKFILL_START | index={new_config.index.value}")
                logger.info(f"READINESS_STRATEGY_WARMUP_PENDING | index={new_config.index.value} | reason=hot_reload")
                await self._backfill_strikes()
                ready = sum(1 for s in self.strikes.values() if s.is_ready)
                logger.info(
                    f"HOT_RELOAD_BACKFILL_DONE | index={new_config.index.value} | "
                    f"ready_strikes={ready}"
                )
                self.state.is_warming_up = False
                self.state.is_ready_for_market = True
                logger.info(
                    f"READINESS_STRATEGY_WARMUP_READY | index={new_config.index.value} | "
                    f"ready_strikes={ready} | reason=hot_reload"
                )
                logger.warning(
                    f"HOT_RELOAD_READY | index={new_config.index.value} | "
                    f"elapsed_since_start={(_time.perf_counter() - t0):.2f}s"
                )
            except Exception as e:  # noqa: BLE001
                logger.error(
                    f"HOT_RELOAD_BACKFILL_FAILED | index={new_config.index.value} | {e}",
                    exc_info=True,
                )
                # Leave is_warming_up=True so tick path stays paused; operator can intervene.

        asyncio.create_task(_hot_reload_backfill())

        # Runtime config scope sync validation (fail closed). The applied runtime
        # config must match what was persisted to disk. Runs once per hot reload —
        # NOT per tick. On mismatch: do NOT report success; entries are blocked via
        # the cached boolean (full saved-vs-runtime evidence is logged).
        _scope_ok, _scope_reason = self._validate_config_scope_fingerprint()
        if not _scope_ok:
            return {
                "ok": False,
                "code": "RUNTIME_CONFIG_SCOPE_MISMATCH",
                "message": (
                    "Hot reload applied but runtime config scope does not match the "
                    "persisted scope — entries blocked (fail closed)."
                ),
                "details": {
                    "runtimeConfigScopeValid": False,
                    "runtimeConfigScopeReason": _scope_reason,
                    "runtimeScopeFingerprint": self.config.scope_fingerprint(),
                },
            }

        return {
            "ok": True,
            "subscribed_symbols": subscribed,
            "strategy_warmup_pending": True,
            "elapsed_sec": round(_time.perf_counter() - t0, 2),
        }

    async def book_trade(self, trade_id: str) -> dict[str, Any]:
        """User-initiated PAPER square-off of an active SIGNAL trade at current backend market price.

        PAPER: closes DB trade, updates runtime state, updates StrikeState.banked.
        LIVE:  rejected — broker fill ownership required before any LIVE close path.

        Phase 4C: this method keeps the Book-specific validations (LIVE guard, is_active,
        origin_type=='SIGNAL', strike lookup, exit_price>0), the strike-state reset, the
        original PAPER_BOOK log, and the response shape. The close+persistence block
        (close_trade + banked + record_trade_exit + current_trade_id clear) is delegated
        to PaperExecutionAdapter.close_strategy_trade(...) with Book-style overrides:
        build_snapshot=False (Book never built one), do_capture_drift=False (Book never
        captured drift), emit_log=False (Book emits its own PAPER_BOOK log), and
        resolution_type=BOOKED_BY_USER so the DB row carries the Book resolution.
        Behavior is byte-identical to the prior inline implementation.
        """
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from app.strategy.types import ExitReason, TradeResolution

        if self._selected_is_live():
            # LIVE-13 — real broker book/square-off via the execution boundary; the
            # close (realized P&L) is booked from broker fills by the poller.
            return await self._live_squareoff_row(trade_id, "MANUAL_BOOK")

        trade = next((t for t in self.state.active_trades if t.trade_id == trade_id), None)
        if trade is None:
            return {
                "status": "error",
                "code": "TRADE_NOT_FOUND",
                "message": f"No active trade with trade_id={trade_id} in runtime state.",
            }

        if not trade.is_active:
            return {
                "status": "error",
                "code": "TRADE_NOT_ACTIVE",
                "message": f"Trade {trade_id} is not ACTIVE (exit_time already set).",
            }

        origin = getattr(trade, "origin_type", None)
        origin_val = origin.value if hasattr(origin, "value") else str(origin)
        if origin_val != "SIGNAL":
            return {
                "status": "error",
                "code": "NOT_SIGNAL_TRADE",
                "message": f"Trade {trade_id} has origin_type={origin_val}. Book applies to SIGNAL trades only.",
            }

        strike_label = trade.strike_label
        strike = self.strikes.get(strike_label)
        if strike is None:
            return {
                "status": "error",
                "code": "STRIKE_NOT_FOUND",
                "message": f"Strike {strike_label} not found in active runner.",
            }

        exit_price = strike.close
        if not exit_price or exit_price <= 0:
            return {
                "status": "error",
                "code": "MARKET_PRICE_UNAVAILABLE",
                "message": (
                    f"No valid market price for {strike_label.value} (close={exit_price}). "
                    "Cannot book at zero price."
                ),
            }

        lot_size = self._index_config.lot_size or 25
        now = datetime.now(ZoneInfo("Asia/Kolkata"))

        # Strike-state reset (Book-specific — Book does not go through _execute_exit).
        # Preserved in the same shape as the original inline implementation.
        if strike.has_short:
            strike.lSig = 0
        else:
            strike.lSigLong = 0
        strike.xt = now
        strike.sl_safe = False

        # ── Phase 4C — delegate PAPER close persistence to the adapter ──
        # Adapter performs: close_trade + banked + record_trade_exit + current_trade_id clear.
        # Book overrides: snapshot/drift/log toggled off (Book never did them); resolution
        # metadata flowed through so the DB row carries BOOKED_BY_USER.
        adapter_result = await self.execution_service.execute_exit(
            trade_id=trade_id,
            label=strike_label,
            exit_price=exit_price,
            exit_time=now,
            exit_reason=ExitReason.PAPER_BOOK,
            source=None,                       # unused: emit_log=False
            resolution_type=TradeResolution.BOOKED_BY_USER,
            resolved_session_id=getattr(self, "session_id", None),
            build_snapshot=False,
            do_capture_drift=False,
            emit_log=False,
        )
        if not adapter_result.accepted:
            # Defensive: every Book precondition was just validated, so this is rare.
            return {
                "status": "error",
                "code": adapter_result.error_code or "BOOK_FAILED",
                "message": adapter_result.message or "PaperExecutionAdapter.close_strategy_trade failed",
            }

        # Original PAPER_BOOK log line — preserved byte-identical.
        logger.info(
            f"PAPER_BOOK | trade_id={trade_id} | label={strike_label.value} | "
            f"exit_price={exit_price:.2f} | realized_pnl={trade.realized_pnl:.2f} | "
            f"banked={strike.banked:.2f}"
        )

        direction = trade.direction.value if hasattr(trade.direction, "value") else str(trade.direction)
        entry = trade.entry_price or 0.0
        points = round(entry - exit_price, 2) if direction == "SHORT" else round(exit_price - entry, 2)

        return {
            "status": "success",
            "data": {
                "trade_id": trade_id,
                "status": "CLOSED",
                "exit_price": round(exit_price, 2),
                "exit_time": now.isoformat(),
                "exit_reason": ExitReason.PAPER_BOOK.value,
                "resolution_type": TradeResolution.BOOKED_BY_USER.value,
                "points": points,
                "realized_pnl": round(trade.realized_pnl or 0.0, 2),
                "lots": trade.lots,
                "lot_size": lot_size,
            },
        }

    def day_reset(self) -> None:
        """Reset day-specific state."""
        for strike in self.strikes.values():
            strike.daily_reset()
        self.directional_engine.reset()
        self._time_exit_fired = set()
        self._mtm_halted = {"account": False, "strategy": False, "manual": False}
        self._mtm_state = _make_mtm_default_state()
        self._mtm_manual_active_cache = []
        self._mtm_manual_realized_cache = 0.0
        self._mtm_eval_tick = 0
        self._row_risk_cache = {}
        self._row_risk_eval_tick = 0
        self._prov_anchor_logged.clear()
        logger.info("Day reset complete")

    # ─────────────────────────────────────────────────────────────────────────
    # MTM Protection — backend-owned scoped evaluator
    # ─────────────────────────────────────────────────────────────────────────

    async def _refresh_mtm_manual_cache(self) -> None:
        """Refresh cached manual trade data from DB (~every 30 s)."""
        from db.manual_models import list_manual_trades as _list_from_db
        today = datetime.now(MARKET_TZ).strftime("%Y-%m-%d")
        try:
            active_rows, closed_rows = await _list_from_db(self.index_name)
            self._mtm_manual_active_cache = active_rows
            self._mtm_manual_realized_cache = round(sum(
                float(r.get("realized_pnl") or 0)
                for r in closed_rows
                if (r.get("entry_time") or "")[:10] == today
            ), 2)
        except Exception as exc:
            logger.warning("MTM_MANUAL_CACHE_REFRESH_FAILED | %s", exc)

    def _compute_manual_floating(self) -> float:
        """Compute floating P&L for cached active manual trades using current strike LTP."""
        floating = 0.0
        for trade in self._mtm_manual_active_cache:
            entry = float(trade["entry_price"])
            qty = int(trade["qty"])
            direction = trade["direction"]
            # MTM-FIX-1: SINGLE_LEG rows price off ce_close/pe_close, STRADDLE off
            # combined close. resolve_manual_ltp owns this branch (fail-closed → None).
            ltp = resolve_manual_ltp(self, trade)
            if ltp is not None:
                if direction == "SHORT":
                    floating += (entry - ltp) * qty
                else:
                    floating += (ltp - entry) * qty
        return round(floating, 2)

    def _check_price_reliable(self, scope: str) -> bool:
        """True if all active trades in the given scope have valid LTP."""
        if scope in ("strategy", "account"):
            for trade in self.state.active_trades:
                if not getattr(trade, "is_active", False):
                    continue
                sl = getattr(trade, "strike_label", None)
                if sl is not None:
                    strike = self.strikes.get(sl)
                    if not strike or not strike.close or strike.close <= 0:
                        return False
        if scope in ("manual", "account"):
            for trade in self._mtm_manual_active_cache:
                # MTM-FIX-1: per-trade reliability uses the same leg-aware resolver
                # as floating P&L (SINGLE_LEG → ce_close/pe_close, STRADDLE → close).
                ltp = resolve_manual_ltp(self, trade)
                if ltp is None:
                    return False
        return True

    async def _mtm_squareoff_strategy_single(self, trade_id: str, reason_label: str) -> dict[str, Any]:
        """Phase 4D — MTM-triggered PAPER square-off of one active SIGNAL strategy trade.

        Differs from book_trade() (Phase 4C, user-Book):
          - exit_reason  = ExitReason.SQUARE_OFF   (vs ExitReason.PAPER_BOOK in Book)
          - resolution_type stays at the Trade default (CLOSED) — NOT BOOKED_BY_USER,
            because MTM auto square-off is not a user click. This is an intentional
            metadata correction; today MTM inherits Book semantics by going through
            book_trade(), so historical MTM rows carry BOOKED_BY_USER — going forward
            new MTM closes will carry the correct SQUARE_OFF reason + CLOSED resolution.
          - log line = MTM_SQUAREOFF              (vs PAPER_BOOK in Book)

        Otherwise identical to Book: same LIVE guard, same TRADE_NOT_FOUND /
        TRADE_NOT_ACTIVE / NOT_SIGNAL_TRADE / STRIKE_NOT_FOUND / MARKET_PRICE_UNAVAILABLE
        validations, same exit_price source (strike.close), same strike-state reset,
        same PaperExecutionAdapter.close_strategy_trade delegation, same Book-style
        adapter toggles (no snapshot, no drift, no EXIT_EVIDENCE — MTM has its own log).
        """
        from app.strategy.types import ExitReason

        if self._selected_is_live():
            # LIVE-13 — MTM/account-kill square-off must flatten the real position:
            # place exit legs via the execution boundary; close booked from fills.
            return await self._live_squareoff_row(trade_id, reason)

        trade = next((t for t in self.state.active_trades if t.trade_id == trade_id), None)
        if trade is None:
            return {"status": "error", "code": "TRADE_NOT_FOUND",
                    "message": f"No active trade with trade_id={trade_id} in runtime state."}

        if not trade.is_active:
            return {"status": "error", "code": "TRADE_NOT_ACTIVE",
                    "message": f"Trade {trade_id} is not ACTIVE (exit_time already set)."}

        origin = getattr(trade, "origin_type", None)
        origin_val = origin.value if hasattr(origin, "value") else str(origin)
        if origin_val != "SIGNAL":
            return {"status": "error", "code": "NOT_SIGNAL_TRADE",
                    "message": f"Trade {trade_id} has origin_type={origin_val}. MTM strategy square-off applies to SIGNAL trades only."}

        strike_label = trade.strike_label
        strike = self.strikes.get(strike_label)
        if strike is None:
            return {"status": "error", "code": "STRIKE_NOT_FOUND",
                    "message": f"Strike {strike_label} not found in active runner."}

        exit_price = strike.close
        if not exit_price or exit_price <= 0:
            return {"status": "error", "code": "MARKET_PRICE_UNAVAILABLE",
                    "message": (f"No valid market price for {strike_label.value} (close={exit_price}). "
                                "Cannot MTM-square-off at zero price.")}

        now = datetime.now(MARKET_TZ)

        # Strike-state reset (MTM-specific — same shape as Book; MTM doesn't go through _execute_exit)
        if strike.has_short:
            strike.lSig = 0
        else:
            strike.lSigLong = 0
        strike.xt = now
        strike.sl_safe = False

        # ── Delegate PAPER close persistence to the adapter (Phase 4B/4C method) ──
        # MTM metadata: SQUARE_OFF reason, no resolution_type override, no snapshot,
        # no drift, no EXIT_EVIDENCE — the runner emits a dedicated MTM_SQUAREOFF log.
        adapter_result = await self.execution_service.execute_exit(
            trade_id=trade_id,
            label=strike_label,
            exit_price=exit_price,
            exit_time=now,
            exit_reason=ExitReason.SQUARE_OFF,
            source=None,
            resolution_type=None,             # default trade.resolution_type (CLOSED) — NOT BOOKED_BY_USER
            resolved_session_id=None,
            build_snapshot=False,
            do_capture_drift=False,
            emit_log=False,
        )
        if not adapter_result.accepted:
            return {
                "status": "error",
                "code": adapter_result.error_code or "MTM_SQUAREOFF_FAILED",
                "message": adapter_result.message or "PaperExecutionAdapter.close_strategy_trade failed",
            }

        lot_size = self._index_config.lot_size or 25
        logger.warning(
            f"MTM_SQUAREOFF | trade_id={trade_id} | label={strike_label.value} | "
            f"reason={reason_label} | exit_price={exit_price:.2f} | "
            f"realized_pnl={trade.realized_pnl:.2f} | banked={strike.banked:.2f}"
        )
        return {
            "status": "success",
            "data": {
                "trade_id": trade_id,
                "status": "CLOSED",
                "exit_price": round(exit_price, 2),
                "exit_time": now.isoformat(),
                "exit_reason": ExitReason.SQUARE_OFF.value,
                "realized_pnl": round(trade.realized_pnl or 0.0, 2),
                "lots": trade.lots,
                "lot_size": lot_size,
            },
        }

    async def close_strategy_trade_by_id(
        self,
        trade_id: str,
        reason: str,
        exit_price: float,
        ts: "datetime",
    ) -> dict[str, Any]:
        """PNL-B — PAPER-only per-row (trade-keyed) SL/TARGET square-off.

        Mirrors the validated structure of book_trade() / _mtm_squareoff_strategy_single():
        same LIVE guard, TRADE_NOT_FOUND / TRADE_NOT_ACTIVE / NOT_SIGNAL_TRADE /
        STRIKE_NOT_FOUND validations, same strike-state reset, and the SAME delegation to
        PaperExecutionAdapter.close_strategy_trade(...). Writes NO new close/banked code.

        Extra safety vs the other two: verifies strike.current_trade_id == trade_id BEFORE
        any mutation (ROW_RISK_STRIKE_MISMATCH). `reason` (ROW_SL_HIT / ROW_TARGET_HIT) is a
        log/telemetry label only — the adapter exit_reason stays ExitReason.SQUARE_OFF
        (no new ExitReason enum, no parity change). On success, the row controls for this
        trade_id are deleted so they cannot re-fire on a stale/closed trade.
        """
        from app.strategy.types import ExitReason
        from db.models import delete_row_risk_controls

        if self._selected_is_live():
            # LIVE-13 — real broker per-row square-off via the execution boundary; the
            # realized P&L is booked from broker fills by the poller/reconciliation.
            return await self._live_squareoff_row(trade_id, reason)

        trade = next((t for t in self.state.active_trades if t.trade_id == trade_id), None)
        if trade is None or not getattr(trade, "is_active", False):
            return {"status": "error", "code": "TRADE_NOT_FOUND",
                    "message": f"No active trade with trade_id={trade_id} in runtime state."}

        origin = getattr(trade, "origin_type", None)
        origin_val = origin.value if hasattr(origin, "value") else str(origin)
        if origin_val != "SIGNAL":
            return {"status": "error", "code": "NOT_SIGNAL_TRADE",
                    "message": f"Trade {trade_id} has origin_type={origin_val}. Row SL/TARGET applies to SIGNAL trades only."}

        strike_label = trade.strike_label
        strike = self.strikes.get(strike_label)
        if strike is None:
            return {"status": "error", "code": "STRIKE_NOT_FOUND",
                    "message": f"Strike {strike_label} not found in active runner."}

        # PNL-B extra guard: refuse to close if the strike no longer owns this trade_id.
        if getattr(strike, "current_trade_id", None) != trade_id:
            logger.warning(
                f"ROW_RISK_STRIKE_MISMATCH | trade_id={trade_id} | "
                f"strike={strike_label.value} | current_trade_id={getattr(strike, 'current_trade_id', None)} | "
                "skipping row close (no mutation)."
            )
            return {"status": "error", "code": "ROW_RISK_STRIKE_MISMATCH",
                    "message": f"Strike {strike_label.value} current_trade_id != {trade_id}. No close performed."}

        if not exit_price or exit_price <= 0:
            return {"status": "error", "code": "MARKET_PRICE_UNAVAILABLE",
                    "message": f"No valid market price for {strike_label.value} (exit_price={exit_price}). Cannot square off at zero price."}

        # Strike-state reset (same shape as Book / MTM single — does not go through _execute_exit)
        if strike.has_short:
            strike.lSig = 0
        else:
            strike.lSigLong = 0
        strike.xt = ts
        strike.sl_safe = False

        adapter_result = await self.execution_service.execute_exit(
            trade_id=trade_id,
            label=strike_label,
            exit_price=exit_price,
            exit_time=ts,
            exit_reason=ExitReason.SQUARE_OFF,
            source=None,
            resolution_type=None,
            resolved_session_id=None,
            build_snapshot=False,
            do_capture_drift=False,
            emit_log=False,
        )
        if not adapter_result.accepted:
            return {
                "status": "error",
                "code": adapter_result.error_code or "ROW_SQUAREOFF_FAILED",
                "message": adapter_result.message or "PaperExecutionAdapter.close_strategy_trade failed",
            }

        # Drop the controls so they can't re-fire / leak onto a now-closed trade_id.
        try:
            await delete_row_risk_controls(trade_id)
        except Exception as exc:
            logger.warning("ROW_RISK_CONTROLS_CLEANUP_FAILED | trade_id=%s | %s", trade_id, exc)

        lot_size = self._index_config.lot_size or 25
        logger.warning(
            f"ROW_RISK_SQUAREOFF | trade_id={trade_id} | label={strike_label.value} | "
            f"reason={reason} | exit_price={exit_price:.2f} | "
            f"realized_pnl={trade.realized_pnl:.2f} | banked={strike.banked:.2f}"
        )
        return {
            "status": "success",
            "data": {
                "trade_id": trade_id,
                "status": "CLOSED",
                "exit_reason": reason,
                "exit_price": round(exit_price, 2),
                "exit_time": ts.isoformat(),
                "realized_pnl": round(trade.realized_pnl or 0.0, 2),
                "lots": trade.lots,
                "lot_size": lot_size,
            },
        }

    async def _mtm_squareoff_scope(self, scope: str, reason: str) -> dict[str, Any]:
        """Square off active PAPER trades for the given scope.

        Returns dict: strategy_closed, strategy_failed, manual_closed, manual_skipped, is_partial.
        Callers own all scope state mutations (halt_reason, last_squareoff_status, etc.).

        Phase 4D: strategy square-off now goes through _mtm_squareoff_strategy_single,
        which uses ExitReason.SQUARE_OFF and the default CLOSED resolution. Previously
        this loop called book_trade(), which inherited Book's PAPER_BOOK reason and
        BOOKED_BY_USER resolution — misleading for an MTM-triggered close.
        """
        from db.manual_models import list_manual_trades as _list_from_db

        strategy_closed = strategy_failed = manual_closed = manual_skipped = 0

        if scope in ("account", "strategy"):
            active_ids = [
                t.trade_id
                for t in self.state.active_trades
                if getattr(t, "is_active", False)
                and (t.origin_type.value if hasattr(t.origin_type, "value") else str(t.origin_type)) == "SIGNAL"
            ]
            for trade_id in active_ids:
                result = await self._mtm_squareoff_strategy_single(trade_id, reason)
                if result.get("status") == "success":
                    strategy_closed += 1
                else:
                    strategy_failed += 1

        if scope in ("account", "manual"):
            from db.manual_models import close_manual_trade_by_id
            active_rows, _ = await _list_from_db(self.index_name)
            # MTM-FIX-1: SINGLE_LEG rows must be closed per-ID off their leg LTP;
            # STRADDLE/legacy rows keep the label+direction close path (deduped).
            seen: set[tuple[str, str]] = set()
            for trade in active_rows:
                instrument_type = (trade.get("instrument_type") or "STRADDLE").upper()

                if instrument_type == "SINGLE_LEG":
                    ltp = resolve_manual_ltp(self, trade)
                    if ltp is None:
                        manual_skipped += 1
                        logger.warning(
                            "MTM_HALT_MANUAL_SKIP | no_ltp | id=%s | label=%s | leg=%s | dir=%s",
                            trade.get("manual_trade_id"), trade["label"], trade.get("leg"), trade["direction"],
                        )
                        continue
                    now_iso = datetime.now(MARKET_TZ).isoformat()
                    status, _closed = await close_manual_trade_by_id(
                        trade["manual_trade_id"],
                        ltp,
                        now_iso,
                        f"MTM_{scope.upper()}_HALT",
                    )
                    if status == "OK":
                        manual_closed += 1
                    else:
                        manual_skipped += 1
                        logger.warning(
                            "MTM_HALT_MANUAL_SKIP | close_failed=%s | id=%s | label=%s | leg=%s",
                            status, trade.get("manual_trade_id"), trade["label"], trade.get("leg"),
                        )
                    continue

                # STRADDLE / legacy — dedup by (label, direction) and close all matching.
                pair = (trade["label"], trade["direction"])
                if pair in seen:
                    continue
                seen.add(pair)
                ltp = resolve_manual_ltp(self, trade)
                if ltp is None:
                    manual_skipped += 1
                    logger.warning(
                        "MTM_HALT_MANUAL_SKIP | no_ltp | label=%s | dir=%s", trade["label"], trade["direction"]
                    )
                    continue
                # Phase 5C: manual MTM close now delegates to the PAPER adapter,
                # which calls the same db.manual_models.close_matching_manual_trades
                # helper. close-all-matching (label+direction), exit price (strike.close),
                # and exit reason (MTM_HALT_<reason>) are preserved exactly.
                adapter_result = await self.paper_execution_adapter.close_matching_manual_trades(
                    index=self.index_name,
                    label=trade["label"],
                    direction=trade["direction"],
                    exit_price=ltp,
                    exit_reason=f"MTM_HALT_{reason}",
                )
                closed = adapter_result.raw.get("closed_trades", [])
                manual_closed += len(closed)

        is_partial = strategy_failed > 0 or manual_skipped > 0
        logger.warning(
            "MTM_HALT_SQUAREOFF | index=%s | scope=%s | reason=%s | strategy_closed=%d | strategy_failed=%d"
            " | manual_closed=%d | manual_skipped=%d | partial=%s",
            self.index_name, scope, reason, strategy_closed, strategy_failed, manual_closed, manual_skipped, is_partial,
        )
        return {
            "strategy_closed": strategy_closed,
            "strategy_failed": strategy_failed,
            "manual_closed": manual_closed,
            "manual_skipped": manual_skipped,
            "is_partial": is_partial,
        }

    async def _evaluate_mtm(self) -> None:
        """Backend-owned MTM protection — called every tick after P&L update.

        Per-scope evaluation: strategy, manual, account each independent.
        Persists state to market_data KV only on change.
        """
        from db.manual_models import save_mtm_state

        self._mtm_eval_tick += 1
        if self._mtm_eval_tick == 1 or self._mtm_eval_tick % 30 == 0:
            await self._refresh_mtm_manual_cache()

        strategy_realized = float(getattr(self.state.account, "realized_pnl", 0.0) or 0.0)
        strategy_floating = float(getattr(self.state.account, "floating_pnl", 0.0) or 0.0)
        manual_floating = self._compute_manual_floating()

        strategy_mtm = round(strategy_realized + strategy_floating, 2)
        manual_mtm = round(self._mtm_manual_realized_cache + manual_floating, 2)
        account_mtm = round(strategy_mtm + manual_mtm, 2)

        scope_mtm_values = {"strategy": strategy_mtm, "manual": manual_mtm, "account": account_mtm}

        state = self._mtm_state
        state_changed = False

        for scope_name in ("strategy", "manual", "account"):
            scope_cfg = getattr(self.config.mtm, scope_name)
            if not scope_cfg.enabled:
                continue
            if self._mtm_halted.get(scope_name):
                continue

            scope_mtm = scope_mtm_values[scope_name]
            scope_state = state["scopes"][scope_name]

            # Strategy/manual: skip evaluation when no active positions.
            # Protection applies to active exposure only; prevents re-trigger after reset.
            # Account scope evaluates regardless (day kill switch based on cumulative MTM).
            if scope_name != "account":
                if scope_name == "strategy":
                    _has_active = any(
                        getattr(t, "is_active", False)
                        and (t.origin_type.value if hasattr(t.origin_type, "value") else str(t.origin_type)) == "SIGNAL"
                        for t in self.state.active_trades
                    )
                else:  # manual
                    _has_active = bool(self._mtm_manual_active_cache)
                if not _has_active:
                    continue

            price_reliable = self._check_price_reliable(scope_name)

            # Highest MTM — only increases
            if scope_mtm > scope_state["highest_mtm"]:
                scope_state["highest_mtm"] = scope_mtm
                state_changed = True

            # Target check (hard profit-take)
            if scope_cfg.mtm_target is not None and scope_mtm >= scope_cfg.mtm_target:
                if not scope_state.get("halted"):
                    logger.warning(
                        "MTM_TARGET_HIT | scope=%s | index=%s | mtm=%.2f | target=%.2f",
                        scope_name, self.index_name, scope_mtm, scope_cfg.mtm_target,
                    )
                    scope_state["halt_reason"] = f"MTM_TARGET_HIT_{scope_name.upper()}"
                    scope_state["halt_time"] = datetime.now(MARKET_TZ).isoformat()
                    state_changed = True
                    _sq = await self._mtm_squareoff_scope(scope_name, f"TARGET_{scope_name.upper()}")
                    if scope_name == "account":
                        # Account: day kill switch — block all future entries until reset
                        scope_state["halted"] = True
                        self._mtm_halted[scope_name] = True
                        if _sq["is_partial"]:
                            scope_state["halt_reason"] = f"MTM_PARTIAL_SQUAREOFF_TARGET_{scope_name.upper()}"
                    else:
                        # Strategy/manual: position protection only — squareoff then reset,
                        # does NOT block future entries for this scope
                        scope_state["halted"] = False
                        scope_state["highest_mtm"] = 0.0
                        scope_state["active_stop"] = None
                        scope_state["last_trigger_reason"] = f"MTM_TARGET_HIT_{scope_name.upper()}"
                        scope_state["last_trigger_time"] = scope_state["halt_time"]
                        if _sq["is_partial"]:
                            _sq_err = (
                                f"strategy_failed={_sq['strategy_failed']}"
                                if scope_name == "strategy"
                                else f"manual_skipped={_sq['manual_skipped']}"
                            )
                            scope_state["last_squareoff_status"] = "PARTIAL_FAILED"
                            scope_state["last_squareoff_error"] = _sq_err
                            logger.error(
                                "MTM_SQUAREOFF_PARTIAL | scope=%s | index=%s | %s",
                                scope_name, self.index_name, _sq_err,
                            )
                        else:
                            scope_state["last_squareoff_status"] = "SUCCESS"
                            scope_state["last_squareoff_error"] = None
                continue

            # Trailing stop
            tr = scope_cfg.trail_trigger
            jmp = scope_cfg.trail_jump
            if tr is not None and tr > 0 and jmp is not None and jmp > 0:
                steps_crossed = int(math.floor(scope_state["highest_mtm"] / tr))
                new_stop = round((scope_cfg.mtm_sl or 0.0) + steps_crossed * jmp, 2)
                existing = scope_state.get("active_stop")
                active_stop = new_stop if existing is None else max(existing, new_stop)
                if scope_state.get("active_stop") != active_stop:
                    scope_state["active_stop"] = active_stop
                    state_changed = True

                if not price_reliable:
                    if scope_name == "account":
                        # Account: unreliable price with active trailing stop — block entries
                        if not scope_state.get("halted"):
                            scope_state["halted"] = True
                            scope_state["halt_reason"] = f"MTM_UNRELIABLE_ACTIVE_PRICE_{scope_name.upper()}"
                            scope_state["halt_time"] = datetime.now(MARKET_TZ).isoformat()
                            state_changed = True
                            self._mtm_halted[scope_name] = True
                            logger.warning(
                                "MTM_UNRELIABLE_PRICE_BLOCK | scope=%s | index=%s | mtm=%.2f | entries blocked",
                                scope_name, self.index_name, scope_mtm,
                            )
                    # Strategy/manual: unreliable price — skip trail evaluation this tick, retry next tick
                elif scope_mtm <= active_stop:
                    logger.warning(
                        "MTM_HALT | scope=%s | index=%s | mtm=%.2f | stop=%.2f | peak=%.2f",
                        scope_name, self.index_name, scope_mtm, active_stop, scope_state["highest_mtm"],
                    )
                    scope_state["halt_reason"] = f"MTM_STOP_HIT_{scope_name.upper()}"
                    scope_state["halt_time"] = datetime.now(MARKET_TZ).isoformat()
                    state_changed = True
                    _sq = await self._mtm_squareoff_scope(scope_name, f"TRAIL_STOP_{scope_name.upper()}")
                    if scope_name == "account":
                        # Account: day kill switch — block all future entries until reset
                        scope_state["halted"] = True
                        self._mtm_halted[scope_name] = True
                        if _sq["is_partial"]:
                            scope_state["halt_reason"] = f"MTM_PARTIAL_SQUAREOFF_TRAIL_STOP_{scope_name.upper()}"
                    else:
                        # Strategy/manual: position protection only — squareoff then reset,
                        # does NOT block future entries for this scope
                        scope_state["halted"] = False
                        scope_state["highest_mtm"] = 0.0
                        scope_state["active_stop"] = None
                        scope_state["last_trigger_reason"] = f"MTM_STOP_HIT_{scope_name.upper()}"
                        scope_state["last_trigger_time"] = scope_state["halt_time"]
                        if _sq["is_partial"]:
                            _sq_err = (
                                f"strategy_failed={_sq['strategy_failed']}"
                                if scope_name == "strategy"
                                else f"manual_skipped={_sq['manual_skipped']}"
                            )
                            scope_state["last_squareoff_status"] = "PARTIAL_FAILED"
                            scope_state["last_squareoff_error"] = _sq_err
                            logger.error(
                                "MTM_SQUAREOFF_PARTIAL | scope=%s | index=%s | %s",
                                scope_name, self.index_name, _sq_err,
                            )
                        else:
                            scope_state["last_squareoff_status"] = "SUCCESS"
                            scope_state["last_squareoff_error"] = None

        if state_changed:
            state["session_date"] = datetime.now(MARKET_TZ).strftime("%Y-%m-%d")
            await save_mtm_state(self.index_name, state)

    async def _acquire_session_open_anchor(self, now: datetime) -> None:
        """
        Best-effort early capture of today's 09:15 session-open prices.

        Sets day_open / ce_day_open / pe_day_open only.
        Does NOT update indicators, the candle buffer, bar_index, or
        last_data_received_at. Does NOT trigger entries or exits.

        Called once per trading day from _run_loop immediately after the
        first _process_bar() that targets a pre-09:15 slot (CANDLE_MISS at
        09:12 on market-open day). Calling it AFTER _process_bar ensures the
        signal/entry loop in that same _process_bar invocation uses a
        consistent prior-session day_open rather than a mixed state.
        """
        from app.strategy.data_engine import fetch_strike_candles

        session_open = now.replace(hour=9, minute=15, second=0, microsecond=0)
        session_open_iso = session_open.isoformat()

        for label in STRIKE_ORDER:
            strike = self.strikes[label]
            strike_cfg = self._get_strike_config(label)
            if not strike_cfg or not strike_cfg.enabled:
                continue
            try:
                strike_data = await fetch_strike_candles(
                    self.config,
                    strike_cfg.price,
                    label,
                    session_open - timedelta(minutes=1),
                    session_open,
                    use_snapshots=False,
                )
                if not strike_data or not strike_data.straddle_candles:
                    logger.info(
                        f"SESSION_ANCHOR_UNAVAILABLE [{label.value}]: "
                        f"no candles returned for 09:15 window."
                    )
                    continue

                anchor_candle = next(
                    (c for c in reversed(strike_data.straddle_candles)
                     if c["date"] == session_open_iso),
                    None,
                )
                if not anchor_candle:
                    available = [c["date"] for c in strike_data.straddle_candles[-3:]]
                    logger.info(
                        f"SESSION_ANCHOR_UNAVAILABLE [{label.value}]: "
                        f"09:15 candle not in response (available: {available})"
                    )
                    continue

                _early_open = anchor_candle["open"]
                _early_ce   = anchor_candle.get("ce_open", _early_open)
                _early_pe   = anchor_candle.get("pe_open", _early_open)
                if strike.day_open_confirmed:
                    pass  # already confirmed by REST — early anchor cannot overwrite
                else:
                    _prov_open = strike.day_open
                    _prov_source = strike.day_open_source
                    strike.day_open = _early_open
                    strike.ce_day_open = _early_ce
                    strike.pe_day_open = _early_pe
                    strike.day_open_confirmed = True
                    strike.day_open_timestamp = now.isoformat()
                    if _prov_source == "LIVE_TICK_0915_PROVISIONAL" and _prov_open is not None:
                        _diff = abs(_early_open - _prov_open)
                        if _diff > 10.0:
                            strike.day_open_source = "REST_CANDLE_0915"
                            strike.day_open_mismatch = True
                            logger.warning(
                                f"ANCHOR_MISMATCH [LIVE_TICK_VS_REST] [{label.value}]: "
                                f"tick_open={_prov_open:.2f} rest_open={_early_open:.2f} "
                                f"diff={_diff:.2f} tolerance=10.0 site=early — REST wins"
                            )
                        else:
                            strike.day_open_source = "REST_CONFIRMED_TICK_MATCH"
                            strike.day_open_mismatch = False
                            logger.info(
                                f"ANCHOR_CONFIRMED [PROVISIONAL_TICK_VS_REST] [{label.value}]: "
                                f"tick={_prov_open:.2f} rest={_early_open:.2f} diff={_diff:.2f} "
                                f"site=early at {now.strftime('%H:%M:%S')} — REST canonical"
                            )
                    else:
                        strike.day_open_source = "REST_CANDLE_0915"
                        strike.day_open_mismatch = False
                        logger.info(
                            f"ANCHOR_ACQUIRED [REST_CANDLE_0915] [{label.value}]: "
                            f"ce={_early_ce:.2f} pe={_early_pe:.2f} day_open={_early_open:.2f} "
                            f"captured at {now.strftime('%H:%M:%S')} (early)"
                        )
            except Exception as e:
                logger.warning(f"SESSION_ANCHOR_FETCH_ERROR [{label.value}]: {e}")

    def _calculate_slippage(self, base_price: float, is_entry: bool, is_long: bool, bar: BarData = None) -> float:
        """Calculate slippage based on the configured model."""
        cfg = self.config.slippage
        from app.strategy.types import SlippageMode
        
        slippage_amt = 0.0
        if cfg.mode == SlippageMode.FIXED:
            slippage_amt = cfg.fixed_points
        elif cfg.mode == SlippageMode.PERCENTAGE:
            slippage_amt = base_price * cfg.percentage
        elif cfg.mode == SlippageMode.VOLATILITY and bar:
            # Volatility-scaled slippage: % of candle range (H-L)
            candle_range = bar.h - bar.l
            slippage_amt = candle_range * cfg.vol_multiplier
            
        # Entry: Buy higher / Sell lower
        # Exit: Buy higher / Sell lower
        # Short Entry (Sell): price decreases
        # Short Exit (Buy): price increases
        # Long Entry (Buy): price increases
        # Long Exit (Sell): price decreases
        
        if is_entry:
            return base_price + slippage_amt if is_long else base_price - slippage_amt
        else:
            return base_price - slippage_amt if is_long else base_price + slippage_amt

    async def _check_risk_limits(self) -> bool:
        """Check if any risk kill switches have been triggered."""
        cfg = self.config.risk
        
        # 1. Max Daily Loss
        daily_pnl = sum(s.banked for s in self.strikes.values())
        if daily_pnl < -cfg.max_daily_loss:
            msg = f"RISK HALT: Daily loss {daily_pnl:.2f} exceeded limit {cfg.max_daily_loss}"
            logger.error(msg)
            await self.alert_engine.emit_critical_halt(msg)
            return True
            
        # 2. Max Consecutive Losses — scoped to the CURRENT IST trading day only.
        #    Prior-day losses must never block a new session: the streak is computed
        #    from today's CLOSED trades alone (mirrors the day-scoped daily-loss switch
        #    above, which keys on per-day `banked`). The session date is the engine's
        #    own IST trading date (`state.daily.date`, set in _process_bar), falling
        #    back to IST wall-clock before the first bar of the day has processed.
        from db.models import load_trade_history
        today_str = self.state.daily.date or datetime.now(MARKET_TZ).date().isoformat()
        today_trades = await load_trade_history(date=today_str)  # entry_time DESC
        streak = _trailing_closed_loss_streak(today_trades)
        if streak >= cfg.max_consecutive_losses:
            msg = (
                f"RISK HALT: {cfg.max_consecutive_losses} consecutive losses reached "
                f"(today={today_str}, streak={streak})"
            )
            logger.error(msg)
            try:
                await self.alert_engine.send_alert(msg, "CRITICAL")
            except Exception as _alert_err:
                logger.error(f"Alert delivery failed (non-fatal, halt still enforced): {_alert_err}")
            return True

        return False

    async def capture_drift(self, trade_id: str, event_type: str, live_price: float, live_time: datetime):
        """Capture drift between live execution and replay price."""
        from db.database import get_db_connection
        # 1. Get replay price for the same bar
        # In a real implementation, we'd fetch snapshotted candle close
        replay_price = live_price # Placeholder
        
        price_drift = live_price - replay_price
        time_drift = 0.0 # Placeholder
        
        async with get_db_connection() as db:
            await db.execute(
                "INSERT INTO drift_analysis (trade_id, timestamp, event_type, live_price, replay_price, live_time, replay_time, price_drift, time_drift_sec) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (trade_id, datetime.now().isoformat(), event_type, live_price, replay_price, live_time.isoformat(), live_time.isoformat(), price_drift, time_drift)
            )
            await db.commit()

# ---------------------------------------------------------------------------
# Runner registry — state moved to app.runtime.registry (Phase 3, invariant
# I10). The leaf registry is the single runtime-state authority; services
# import IT, never this module. The names below remain as thin delegates for
# existing forward importers (routes, scripts, tests). Lifecycle
# implementations stay here (they construct StrategyRunner) and are injected
# into the registry at import time (dependency inversion).
# ---------------------------------------------------------------------------


def _cleanup_runner_registry(index_key: str, runner: StrategyRunner, reason: str) -> None:
    """Remove a stopped / self-halted / startup-failed runner from the registry.

    Central, idempotent registry owner for internal (non-user) cleanup paths.
    Only pops if the registered runner IS this runner, so it can never clobber a
    fresh runner that has already replaced it. Does NOT square off, does NOT
    mutate trades, and does NOT call stop_runner() (no recursion / double-pop).
    The public user/API stop path remains stop_runner().
    """
    if runtime_registry.remove_if_current(index_key, runner):
        logger.info("LIFECYCLE_REGISTRY_CLEANUP | index=%s | reason=%s | removed", index_key, reason)
    # else: already removed or replaced by a newer runner — no-op (idempotent).


def get_runner(index: IndexType) -> StrategyRunner | None:
    return runtime_registry.get_runner(index)


async def _start_runner_impl(config: StrategyConfig) -> StrategyRunner:
    key = config.index.value
    existing = runtime_registry.get_runner(key)
    if existing:
        await existing.stop()
    runner = StrategyRunner(config)
    runtime_registry.register(key, runner)
    try:
        await runner.start()
    except BaseException:
        # Startup failed (e.g. auth/RuntimeError). Tear down any partially-started
        # resources and drop the bad runner from the registry so it cannot linger
        # as a phantom "running" instance. No square-off: a failed startup never
        # opened positions through this runner. Re-raise the ORIGINAL error so the
        # route response is unchanged.
        try:
            runner._stop_event.set()
            runner._stop_ws()
            if runner._tick_task is not None and runner._tick_task is not asyncio.current_task():
                runner._tick_task.cancel()
                runner._tick_task = None
            if runner._task is not None and runner._task is not asyncio.current_task():
                runner._task.cancel()
                runner._task = None
        except Exception as _ce:
            logger.warning("start_runner cleanup error (non-fatal): %s", _ce)
        _cleanup_runner_registry(key, runner, "STARTUP_FAILED")
        raise
    return runner


async def _stop_runner_impl(index: IndexType, square_off: bool = True, shutdown_reason: str = "CLEAN_STOP") -> None:
    runner = runtime_registry.pop(index)
    if runner:
        await runner.stop(square_off=square_off, shutdown_reason=shutdown_reason)


async def start_runner(config: StrategyConfig) -> StrategyRunner:
    return await _start_runner_impl(config)


async def stop_runner(index: IndexType, square_off: bool = True, shutdown_reason: str = "CLEAN_STOP") -> None:
    await _stop_runner_impl(index, square_off=square_off, shutdown_reason=shutdown_reason)


def get_all_runners() -> dict[str, StrategyRunner]:
    return runtime_registry.get_all_runners()


# Dependency inversion (Phase 3): inject the lifecycle into the leaf registry
# at import time. strategy_routes imports this module during app boot, so the
# lifecycle is always set before any service can call registry.start_runner.
runtime_registry.set_lifecycle(_start_runner_impl, _stop_runner_impl)
