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
import json
import logging
import math
import time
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
from app.strategy.regime_engine import (
    classify_ind_reg,
    classify_indicator_regime,
    classify_price_regime,
    classify_trade_type,
)
from app.runtime import registry as runtime_registry
from app.strategy.day_open_service import DayOpenService
from app.strategy.recovery_service import RecoveryService
from app.strategy.bar_processor import BarProcessor
from app.strategy.entry_coordinator import EntryCoordinator
from app.strategy.exit_coordinator import ExitCoordinator
from app.strategy.tick_processor import TickProcessor, ws_handshake_confirmed
from app.strategy.runner_policy import (  # noqa: F401  (re-exports; moved in Phase 7)
    TICK_STALE_WARN_SEC, WS_RECONNECT_STALE_SEC,
    WS_RECONNECT_COOLDOWN_SEC, TICK_TRADE_BLOCK_SEC,
    _configured_scope_labels, is_label_allowed_for_direction,
)
from app.strategy.mtm_supervisor import MtmSupervisor, _make_mtm_default_state  # noqa: F401  (re-export: mtm_routes imports _make_mtm_default_state from here)
from app.strategy.signal_engine import BarData, SignalResult
from app.strategy.strike_state import StrikeState
from app.strategy.trade_state import (
    close_trade,
    create_trade,
    ensure_daily_counters,
    get_state_summary,
    record_trade_entry,
    record_trade_exit,
    update_floating_pnl,
)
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
from db.database import init_db

MARKET_TZ = ZoneInfo("Asia/Kolkata")
logger = logging.getLogger(__name__)






# Ordered list of strike labels — processing order matches Pine Script
from app.strategy.types import STRIKE_ORDER  # moved to types.py in Phase 5 (shared with DayOpenService)

# 7s grace window around configured start time; prevents late-session ignore-logic bypass entries.

# Stale-tick WS reconnect/resubscribe watchdog (Part C). Health-only — does NOT alter
# candle/signal/exit logic; it only restores the live tick feed when it goes dead.

# Phase 1 hard tick-freshness TRADING gate (fail-closed freeze, NOT engine halt).
# Distinct from the health/watchdog thresholds above: when a strike's CE/PE tick is
# older than this, the runner FREEZES trading on that strike (no live entry, no tick
# exit, no forced entry) and marks its floating MTM untrusted — but keeps the engine
# alive so the watchdog can restore the feed. Hardcoded by approval (no config field
# in Phase 1). Thresholds: warn=30s, trade-block=60s, reconnect=120s, global block on
# all-subscribed-stale.






def _scope_trades_to_execution_mode(trades: list[dict], mode: str) -> list[dict]:
    """Keep only trades belonging to ``mode`` ("LIVE" / "PAPER").

    The consecutive-loss kill switch must not mix execution modes: PAPER losses have no
    money behind them and must never halt LIVE trading, and a LIVE losing run must not be
    masked or extended by paper activity. Production 2026-08-27: two PAPER trades sat at
    the top of the day's list and carried the streak to 6 against a limit of 5, halting
    the engine seconds after every start.

    Pure function (no DB/clock) so it is unit-testable alongside
    ``_trailing_closed_loss_streak``.

    Fail-conservative on unknowns — a row with no ``execution_mode`` (legacy) and an
    unreadable current mode both COUNT toward the streak. For a risk kill switch the safe
    direction is halting sooner, never later."""
    m = (mode or "").strip().upper()
    if not m:
        return list(trades)
    return [t for t in trades
            if str(t.get("execution_mode") or m).strip().upper() == m]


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


def compute_bar_target(now: datetime, tf: int) -> datetime | None:
    """Candle that just CLOSED, or None if it precedes today's session open.

    Pre-open targets (09:12 for tf=3 at the 09:15:03 wake) name a bar NSE never
    printed; processing one runs the exit engine on the PRIOR SESSION's OHLC.
    """
    target = now.replace(minute=(now.minute // tf) * tf, second=0, microsecond=0) - timedelta(minutes=tf)
    session_open = now.replace(
        hour=MARKET_OPEN_HOUR, minute=MARKET_OPEN_MINUTE, second=0, microsecond=0
    )
    return None if target < session_open else target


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
        # WS-pipeline observability counters (read-only telemetry; cumulative per
        # process, never reset on reconnect so a silent pipeline death stays visible).
        # frames_received counts every raw WS callback BEFORE any filtering;
        # frames_filtered counts frames dropped by the symbol/ltp guard;
        # enqueue_error_count counts call_soon_threadsafe failures — previously a
        # silent discard, which left the 2026-07-10 zero-tick incident with no evidence.
        self._ws_frames_received: int = 0
        self._ws_frames_filtered: int = 0
        self._ws_enqueue_error_count: int = 0
        self._ws_enqueue_error_last_log_mono: float = 0.0
        # One TOKEN_EXPIRED operational event per session date (the CRITICAL log
        # line still fires on every watchdog reconnect attempt).
        self._token_expired_event_date: str | None = None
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

            # 2. CRASH-RECOVERY RECONCILIATION (C6 Phase 2 — Chain A retired)
            #
            # The legacy Fyers broker-position block that used to live here is GONE.
            # It was structurally incapable of doing its job and is not coming back:
            #
            #   * WRONG BROKER. It read positions from the MARKET-DATA broker, but every
            #     live order is placed through the EXECUTION broker adapter. No strategy
            #     order is ever placed at the data broker, so its position book could
            #     never contain a strategy position: the symbol->position map was empty
            #     for every strategy symbol on every start, and the "Engine SHORT but
            #     Broker flat -> reset to flat" branch fired against an empty book for
            #     STRADDLES too, not just single legs.
            #   * NO PERSISTED VERDICT. It gated nothing; the LIVE submit gate never saw it.
            #   * PHANTOM ADOPTION. Its flat->SHORT branch wrote lSig/ep with no trade_id,
            #     no trades row and no active_trades entry, and summed ce_avg + pe_avg into
            #     `ep` — which post-Fix B IS the risk anchor, so a single-leg position could
            #     never be represented (docs/BLOCKER_SINGLE_LEG_LIVE_RECONCILIATION.md).
            #   * IT SHADOWED THIS PATH. Being the `if` of `trading_mode == "live"` (whose
            #     shipped value IS "live" — it is the DATA mode, orthogonal to executionMode),
            #     it made the PAPER crash-recovery reconciler below unreachable in production.
            #
            # LIVE broker reconciliation is now owned SOLELY by Chain B, on the Zerodha
            # EXECUTION account: main.py::_live_startup_recon_step -> run_position_reconciliation
            # -> reconcile_live_state -> live_reconciliation_state -> is_new_live_submit_blocked.
            # It runs at process startup when SELECTED mode is LIVE, reconciles against
            # live_orders + broker_fills, and persists a verdict that actually gates submits.
            # Do NOT re-add broker-position reads here: strategy_runner must stay free of the
            # live-lifecycle layer (structural-containment invariant, see the note below).
            #
            # Restore valid same-day ACTIVE trades that _sync_strike_state_from_db()
            # rehydrated above; close ONLY proven-invalid same-day rows with an explicit
            # reason (never a blanket ENGINE_CRASH_RECOVERY). Mode-agnostic: a crash leaves
            # the same runtime/DB divergence whatever the execution mode, and the LIVE
            # broker truth is reconciled by Chain B, not here.
            if self.startup_classification == "CRASH_RECOVERY":
                await self._reconcile_paper_active_trades_on_recovery(date_str)
        except RuntimeError:
            # Re-raise auth/critical errors so they reach the API route
            raise
        except Exception as e:
            logger.error(f"Failed to reconcile crash-recovery state: {e}", exc_info=True)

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
            # WS-PARALLEL WARMUP: start the WS + tick loop BEFORE the backfill so live
            # CE/PE prices are available in ~2s instead of waiting ~27s for the 3-day
            # indicator backfill. During warmup the tick loop updates ONLY the live-price
            # fields (close/ce_close/pe_close) via the TickProcessor warmup gate — it does
            # NOT write session-tick / tick-high-low state and evaluates NO entry/exit, so
            # the late daily_reset inside the backfill cannot race it and no trading runs
            # before indicators are ready. strike_price is seeded from config in start()
            # before this routine, so the WS subscribes correctly even pre-backfill.
            #
            # Fail-safe: a WS start failure must NEVER skip the indicator backfill. Wrap it
            # so any error is logged and warmup still proceeds; the reconnect watchdog
            # heals the WS independently (concurrent WS/backfill isolation).
            try:
                self._start_ws()
                self._tick_task = asyncio.create_task(self._tick_loop())
            except Exception as _ws_exc:  # noqa: BLE001 — WS must not block warmup
                logger.warning(
                    "WS_PARALLEL_START_FAILED | %s — continuing to backfill; reconnect "
                    "watchdog will heal the WS", type(_ws_exc).__name__)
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
            # WS + tick loop already started at the top (WS-parallel warmup). Full
            # tick-authority processing (session-tick, exits, forced entry) activates now
            # that is_ready_for_market is True — the TickProcessor warmup gate opens.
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
                # 2026-07-14 P0 — market-hours scoped. Outside the session the feed
                # legitimately stops, so an unscoped staleness check self-halted the
                # engine every cycle after 15:30; the orchestrator auto-restarted it and
                # it halted again (59 halts / 61 autostarts on 2026-07-14). Each unclean
                # end classified the NEXT boot as CRASH_RECOVERY, which is what pinned
                # the reconciliation state into RECONCILIATION_REQUIRED and rehydrated the
                # phantom short behind the 14:30 exit. Stale data DURING the session is
                # still a real risk condition and still halts.
                ref_time = self.state.last_data_received_at or self.state.current_time
                if ref_time and self._is_market_hours(now):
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
                    target_time = compute_bar_target(now, tf)
                    if target_time is None:
                        logger.info("PRE_OPEN_BAR_SKIPPED | now=%s | tf=%d", now.isoformat(), tf)
                    else:
                        await self._process_bar(target_time)

                    # Session-open early anchor: on the first market-hours wake the
                    # computed target falls BEFORE 09:15 (e.g. 09:12 on tf=3), so no bar
                    # is processed at all — the anchor is the only work done on that wake.
                    # Proactively fetch today's 09:15 open and seed day_open now so the UI
                    # OPEN/CHANGE is correct from 09:15:03 onward rather than waiting until
                    # 09:18:03 when the 09:15 candle is normally processed as a completed bar.
                    _session_open = now.replace(hour=9, minute=15, second=0, microsecond=0)
                    _today = now.date()
                    if ((target_time is None or target_time <= _session_open) and _session_open <= now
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
        """Delegates to BarProcessor (Phase 7)."""
        return await BarProcessor(self)._process_bar(target_candle_time, candles_data)

    def _build_bar_data(self, strike: StrikeState, label: StrikeLabel, ohlc_override: dict | None = None) -> BarData:
        """Delegates to BarProcessor (Phase 7)."""
        return BarProcessor(self)._build_bar_data(strike, label, ohlc_override)

    # -----------------------------------------------------------------------
    # Tick layer — 1-second LTP update + tick-authority execution controls
    # -----------------------------------------------------------------------

    def _start_ws(self) -> None:
        """
        Start FyersDataSocket and subscribe to all CE+PE symbols.
        Called from _startup_routine() BEFORE the backfill (WS-parallel warmup) so live
        prices are available immediately; the TickProcessor warmup gate keeps all
        tick-authority trading/state writes off until is_ready_for_market=True.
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

        # 2026-07-13 P0: an expired token makes the Fyers WS token-exchange fail
        # with -99 INSIDE the SDK — our error callback never fires and last_error
        # stays None, so both 07-10 and 07-13 market opens died silently. Detect
        # it locally (JWT exp) and surface it loudly. Flow is unchanged: we still
        # attempt the subscribe so the reconnect watchdog keeps its retry cadence
        # and heals the moment a fresh token arrives.
        from app.models.fyers_model import get_token_expiry, is_token_expired
        if is_token_expired() is True:
            _exp = get_token_expiry()
            _exp_s = _exp.isoformat() if _exp else "unknown"
            self._ws_last_error = f"FYERS_TOKEN_EXPIRED exp={_exp_s} — login required"
            logger.critical(
                f"WS_TOKEN_EXPIRED | exp={_exp_s} | index={self.config.index.value} "
                f"| ticks CANNOT flow until Fyers login is completed"
            )
            _today = datetime.now(MARKET_TZ).strftime("%Y-%m-%d")
            if self._token_expired_event_date != _today:
                self._token_expired_event_date = _today
                try:
                    from db.models import save_operational_event
                    asyncio.get_running_loop().create_task(save_operational_event(
                        event_type="TOKEN_EXPIRED",
                        index_name=self.config.index.value,
                        message=f"Fyers token expired at {_exp_s}; WS/REST dead until login",
                        details={"severity": "CRITICAL"},
                    ))
                except Exception:
                    pass  # surfacing must never break WS startup
            # Self-heal (refresh-token flow): with a stored refresh_token +
            # FYERS_PIN this mints a new access token and restarts the WS.
            # Best-effort and cooldown-guarded; the loud surfacing above stays
            # the operator signal when refresh is unavailable.
            try:
                asyncio.get_running_loop().create_task(
                    self._auto_refresh_token_and_restart_ws()
                )
            except Exception:
                pass

        loop = asyncio.get_running_loop()

        def _on_ws_message(msg: dict) -> None:
            # Runs on the WS SDK thread; int increments are GIL-atomic — no locks here.
            self._ws_frames_received += 1
            sym = msg.get("symbol")
            ltp = msg.get("ltp")
            if not sym or ltp is None:
                self._ws_frames_filtered += 1
                return
            try:
                ltt = int(msg.get("last_traded_time") or 0)
                vol = int(msg.get("vol_traded_today") or 0)
                loop.call_soon_threadsafe(
                    self._safe_enqueue,
                    {"symbol": sym, "ltp": float(ltp), "ltt": ltt, "vol": vol},
                )
            except Exception as e:
                # Loop may be closing — but never discard silently: count every
                # drop and warn at most once per 60s so a dead bridge is visible
                # in logs and /market-data/health instead of reading as "no ticks".
                self._ws_enqueue_error_count += 1
                _now_mono = time.monotonic()
                if _now_mono - self._ws_enqueue_error_last_log_mono >= 60.0:
                    self._ws_enqueue_error_last_log_mono = _now_mono
                    logger.warning(
                        f"WS_ENQUEUE_DROPPED | count={self._ws_enqueue_error_count} "
                        f"| sym={sym} | err={type(e).__name__}: {e}"
                    )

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
            # The Fyers SDK's connect() calls on_open() unconditionally after a 2s
            # sleep — it never checks the handshake — so subscribe() returns clean
            # against a socket that got a 502/503. Report what actually happened;
            # a dead feed must never log as a live one (RCA 2026-08-14).
            if self._ws_is_connected():
                logger.info(f"WS_STARTED | symbols={len(symbols)}")
            else:
                logger.warning(
                    f"WS_START_UNCONFIRMED | symbols={len(symbols)} "
                    f"| handshake not confirmed — no frames will arrive until it opens "
                    f"| last_error={self._ws_last_error}"
                )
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

    def _ws_is_connected(self) -> bool:
        """True only when the WS handshake actually opened (fail-closed).

        Thin accessor over the shared authority so callers holding a runner
        (health route, logging below) do not each re-implement the probe.
        """
        return ws_handshake_confirmed(self._ws)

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

    async def _auto_refresh_token_and_restart_ws(self) -> None:
        """
        Self-heal for the expired-token P0 (2026-07-13): mint a new access
        token via the stored refresh_token + FYERS_PIN, then restart the WS so
        ticks flow without any operator action. Scheduled by _start_ws only
        when the token is provably expired; refresh_access_token's cooldown
        prevents hammering, and a failed refresh leaves the loud
        WS_TOKEN_EXPIRED surfacing as the operator signal.
        """
        try:
            from app.models import fyers_model as fm
            if not await fm.ensure_fresh_token():
                logger.warning(
                    f"TOKEN_AUTO_REFRESH_UNAVAILABLE | {fm._refresh_last_error}"
                )
                return
            if fm.is_token_expired() is True:
                return  # refresh claimed success but token still stale — do not loop
            logger.info("TOKEN_AUTO_REFRESH_WS_RESTART | restarting WS with fresh token")
            self._stop_ws()
            self._ws_last_error = None
            self._start_ws()
        except Exception as e:
            logger.warning(f"TOKEN_AUTO_REFRESH_FAILED | {type(e).__name__}: {e}")

    def tick_feed_status(self, now: datetime | None = None,
                         stale_threshold_sec: int = TICK_STALE_WARN_SEC) -> dict:
        """Delegates to TickProcessor (Phase 7)."""
        return TickProcessor(self).tick_feed_status(now, stale_threshold_sec)

    # ── Phase 1 hard tick-freshness TRADING gate (fail-closed freeze) ──────────
    # Single freshness authority shared by every trade-gate consumer. Reads the
    # per-symbol arrival cache (_tick_received_at_cache) maintained by the tick loop.
    # Liveness is judged by data ARRIVAL, never by socket is_connected(). These are
    # read-only and never mutate state.
    def _tick_age(self, sym: str, now: datetime | None = None) -> float | None:
        """Delegates to TickProcessor (Phase 7)."""
        return TickProcessor(self)._tick_age(sym, now)

    def _sym_tick_fresh(self, sym: str, now: datetime | None = None) -> bool:
        """Delegates to TickProcessor (Phase 7)."""
        return TickProcessor(self)._sym_tick_fresh(sym, now)

    def _strike_tick_fresh(self, label: "StrikeLabel", now: datetime | None = None) -> bool:
        """Delegates to TickProcessor (Phase 7)."""
        return TickProcessor(self)._strike_tick_fresh(label, now)

    def _global_trading_blocked(self, now: datetime | None = None) -> bool:
        """Delegates to TickProcessor (Phase 7)."""
        return TickProcessor(self)._global_trading_blocked(now)

    def _trading_frozen_for(self, label: "StrikeLabel", now: datetime | None = None) -> bool:
        """Delegates to TickProcessor (Phase 7)."""
        return TickProcessor(self)._trading_frozen_for(label, now)

    def _tick_feed_watchdog(self, now: datetime) -> None:
        """Delegates to TickProcessor (Phase 7)."""
        return TickProcessor(self)._tick_feed_watchdog(now)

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
        """Delegates to TickProcessor (Phase 7)."""
        return await TickProcessor(self)._tick_loop()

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
        """Delegates to DayOpenService (Phase 5)."""
        return DayOpenService._find_0915_open(rows)

    async def _acquire_candle_0915_open(self, now: datetime) -> None:
        """Delegates to DayOpenService (Phase 5) — sole day-open owner."""
        await DayOpenService(self)._acquire_candle_0915_open(now)

    # ──────────────────────────────────────────────────────────────────────
    async def _acquire_broker_option_open(self, now: datetime) -> None:
        """Delegates to DayOpenService (Phase 5)."""
        await DayOpenService(self)._acquire_broker_option_open(now)

    def _finalized_0915_candle(self, label, today_date) -> dict | None:
        """Delegates to DayOpenService (Phase 5)."""
        return DayOpenService(self)._finalized_0915_candle(label, today_date)

    async def _tick_update(self, ltp_map: dict[str, float]) -> None:
        """Delegates to TickProcessor (Phase 7)."""
        return await TickProcessor(self)._tick_update(ltp_map)

    async def _evaluate_row_risk_controls(self, now: "datetime") -> None:
        """Delegates to TickProcessor (Phase 7)."""
        return await TickProcessor(self)._evaluate_row_risk_controls(now)

    async def _backfill_strikes(self) -> None:
        """Delegates to BarProcessor (Phase 7)."""
        return await BarProcessor(self)._backfill_strikes()

    async def _persist_bootstrap_strike_state(self) -> int:
        """Delegates to BarProcessor (Phase 7)."""
        return await BarProcessor(self)._persist_bootstrap_strike_state()

    async def _update_strike_data(self, target_candle_time: datetime, replay_data: dict[StrikeLabel, dict] = None) -> None:
        """Delegates to BarProcessor (Phase 7)."""
        return await BarProcessor(self)._update_strike_data(target_candle_time, replay_data)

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
        opening_mode: str | None = None,
        opening_trade_price: float | None = None,
    ) -> None:
        """Delegates to EntryCoordinator (Phase 7)."""
        return await EntryCoordinator(self)._execute_entry(label, signal, source, current_time, bar, override_entry_price, is_forced_entry, opening_mode, opening_trade_price)

    def _entry_blocked_by_time_exit(
        self, direction: str, now: datetime
    ) -> tuple[bool, str]:
        """Delegates to EntryCoordinator (Phase 7)."""
        return EntryCoordinator(self)._entry_blocked_by_time_exit(direction, now)

    async def _execute_exit(
        self,
        label: StrikeLabel,
        exit_result: Any,
        source: TradeSource,
        current_time: datetime
    ) -> None:
        """Delegates to ExitCoordinator (Phase 7)."""
        return await ExitCoordinator(self)._execute_exit(label, exit_result, source, current_time)

    async def _sync_strike_state_from_db(self) -> None:
        """Delegates to RecoveryService (Phase 6) — sole recovery owner."""
        await RecoveryService(self)._sync_strike_state_from_db()

    async def resolve_orphaned_runtime_trades(self, trade_ids: set[str]) -> bool:
        """Runtime-state convergence for trades the reconciliation truth-recovery layer
        has ALREADY marked ORPHANED in the DB (broker confirms flat). This method owns
        ONLY the in-memory side (per the recon-convergence contract — execution_truth_
        recovery stays DB-only): it moves each matching trade active→closed and flattens
        its strike (lSig/lSigLong→0, current_trade_id cleared, xt/sl_safe reset) so the
        strike is free for a NEW entry.

        No P&L is computed — a MANUAL broker close is not a strategy exit, so banked /
        realized_pnl are untouched. PAPER / manual-QTP state is never touched (this only
        scans this runner's strategy active_trades). Returns True on success; False on ANY
        failure so the operator recon flow can FAIL CLOSED and keep the block. Never
        raises."""
        if not trade_ids:
            return True
        try:
            from app.strategy.types import TradeResolution
            now = datetime.now(MARKET_TZ)
            state = self.state
            resolved: list[str] = []
            for trade in list(state.active_trades):
                if trade.trade_id not in trade_ids:
                    continue
                trade.resolution_type = TradeResolution.CANCELLED_BY_RECOVERY
                trade.resolved_session_id = getattr(self, "session_id", None)
                state.active_trades = [t for t in state.active_trades
                                       if t.trade_id != trade.trade_id]
                state.closed_trades.append(trade)
                strike = self.strikes.get(trade.strike_label)
                if strike is not None:
                    strike.lSig = 0
                    strike.lSigLong = 0
                    if getattr(strike, "current_trade_id", None) == trade.trade_id:
                        strike.current_trade_id = None
                    strike.xt = now
                    strike.sl_safe = False
                resolved.append(trade.trade_id)
            logger.warning("RECON_RUNTIME_ORPHAN_SYNCED | resolved=%s | requested=%s",
                           resolved, sorted(trade_ids))
            return True
        except Exception as exc:  # noqa: BLE001 — caller fails closed on False
            logger.error("RECON_RUNTIME_ORPHAN_SYNC_FAILED | %s: %s",
                         type(exc).__name__, exc)
            return False

    async def _reconcile_paper_active_trades_on_recovery(self, _date_str: str | None = None) -> None:
        """Delegates to RecoveryService (Phase 6)."""
        await RecoveryService(self)._reconcile_paper_active_trades_on_recovery(_date_str)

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
        """Delegates to ExitCoordinator (Phase 7)."""
        return await ExitCoordinator(self)._square_off_all()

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
        """Delegates to ExitCoordinator (Phase 7)."""
        return await ExitCoordinator(self)._live_square_off_all()

    async def _live_squareoff_row(self, trade_id: str, reason: str) -> dict[str, Any]:
        """Delegates to ExitCoordinator (Phase 7)."""
        return await ExitCoordinator(self)._live_squareoff_row(trade_id, reason)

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

        # ── 3b. Re-seed per-strike session state from today's DB trades ──
        # Step 2 above replaced every StrikeState with a fresh object, zeroing
        # cnt_short / cnt_long / banked / forced_entry_used. Without this re-seed the
        # max-trades limit restarts from zero on every config save (2026-08-11: S2/S4
        # with shortMaxTrades=2 took a 3rd trade). Runs BEFORE the WS swap so no tick or
        # bar can act on zeroed counters. Keyed by strike price — this reload may have
        # re-pointed the labels.
        from app.strategy.recovery_service import RecoveryService as _RecoveryService
        await _RecoveryService(self).reseed_strike_session_state(reason=f"HOT_RELOAD:{reason}")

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

        # Opening Trade Mode: CE/PE opening trades book at their leg's price;
        # STR trades keep strike.close byte-identical (resolve_exit_price default).
        from app.strategy.leg_pricing import resolve_exit_price
        exit_price = resolve_exit_price(strike, trade, strike.close)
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
        """Delegates to MtmSupervisor (Phase 4) — logic lives there, state here."""
        await MtmSupervisor(self)._refresh_mtm_manual_cache()

    def _compute_manual_floating(self) -> float:
        """Delegates to MtmSupervisor (Phase 4)."""
        return MtmSupervisor(self)._compute_manual_floating()

    def _check_price_reliable(self, scope: str) -> bool:
        """Delegates to MtmSupervisor (Phase 4)."""
        return MtmSupervisor(self)._check_price_reliable(scope)

    async def _mtm_squareoff_strategy_single(self, trade_id: str, reason_label: str) -> dict[str, Any]:
        """Delegates to MtmSupervisor (Phase 4)."""
        return await MtmSupervisor(self)._mtm_squareoff_strategy_single(trade_id, reason_label)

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

    async def _mtm_squareoff_scope(self, scope: str, reason: str, **kwargs: Any) -> dict[str, Any]:
        """Delegates to MtmSupervisor (Phase 4); **kwargs carries the labelling overrides."""
        return await MtmSupervisor(self)._mtm_squareoff_scope(scope, reason, **kwargs)

    async def _evaluate_mtm(self) -> None:
        """Delegates to MtmSupervisor (Phase 4) — sole owner of MTM evaluation."""
        await MtmSupervisor(self)._evaluate_mtm()

    async def _acquire_session_open_anchor(self, now: datetime) -> None:
        """Delegates to DayOpenService (Phase 5)."""
        await DayOpenService(self)._acquire_session_open_anchor(now)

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
        #    Scope to the SELECTED execution mode: PAPER losses must never halt LIVE
        #    trading, nor vice versa (2026-08-27 — two PAPER trades pushed the LIVE
        #    streak to 6/5 and halted the engine seconds after every start).
        try:
            from app.services.execution_orchestrator import get_selected_mode
            _sel_mode = str(get_selected_mode()).strip().upper()
        except Exception:  # noqa: BLE001 — unreadable mode → do not filter (halt sooner)
            _sel_mode = ""
        today_trades = _scope_trades_to_execution_mode(today_trades, _sel_mode)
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
    # 2026-07-21 P0 (issue #106) — serialize the whole read-existing/stop/
    # create/register/start sequence per index. Without this lock, two
    # concurrent start_runner() callers (e.g. auto_schedule.py's pre-market
    # job racing the token-triggered auto-start) can each stop the same
    # "existing" runner, each construct + register + start their OWN new
    # StrategyRunner, and the loser's registration is silently overwritten —
    # leaving its fully-started runner (own WS, own tick loop, own fresh
    # StrikeState objects) as an orphan invisible to get_runner()/stop_runner().
    async with runtime_registry.get_lock(key):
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
    # 2026-07-21 P0 (issue #106) — same per-index lock as start, so a stop can
    # never interleave with a concurrent start's stop-old/create-new/register
    # sequence for the same index.
    async with runtime_registry.get_lock(index):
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
