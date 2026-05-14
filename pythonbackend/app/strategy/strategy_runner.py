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
import logging
import math
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.strategy.config import StrategyConfig
from app.strategy.constants import (
    MARKET_CLOSE_HOUR,
    MARKET_CLOSE_MINUTE,
    MARKET_OPEN_HOUR,
    MARKET_OPEN_MINUTE,
    INDICATOR_LENGTH,
    get_index_config,
)
from app.strategy.directional_state import DirectionalEngine
from app.strategy.entry_engine import can_enter_short, can_enter_long, is_in_session, can_long_start
from app.strategy.exit_engine import check_short_exit, check_long_exit
from app.strategy.data_engine import fetch_all_strikes, fetch_strike_candles, StrikeCandleSet
from app.strategy.indicators import compute_all_indicators, get_latest_snapshot, get_snapshot_at
from app.strategy.regime_engine import (
    classify_ind_reg,
    classify_indicator_regime,
    classify_price_regime,
    classify_trade_type,
)
from app.strategy.signal_engine import proc_signal, BarData, SignalResult
from app.strategy.strike_state import StrikeState, PINE_LABEL_MAP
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
from db.models import load_active_trades, load_strategy_state, save_execution_hash
from db.database import init_db

MARKET_TZ = ZoneInfo("Asia/Kolkata")
logger = logging.getLogger(__name__)

# Ordered list of strike labels — processing order matches Pine Script
STRIKE_ORDER = [StrikeLabel.S1, StrikeLabel.S2, StrikeLabel.S3, StrikeLabel.S4, StrikeLabel.S5]


class StrategyRunner:
    """
    Main strategy execution engine with per-strike state machines.
    """

    def __init__(self, config: StrategyConfig) -> None:
        self.config = config
        self.index_name = config.index.value
        self.state = StrategyState(index=config.index)
        self.state.account.initial_capital = config.initial_capital
        self.state.account.current_capital = config.initial_capital
        self.directional_engine = DirectionalEngine()
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._index_config = get_index_config(config.index)
        self.broker_adapter = get_broker_adapter(self.config.broker, self.config)
        self.alert_engine = AlertEngine()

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

        for label in STRIKE_ORDER:
            self.strikes[label] = StrikeState(label=label)
            self._strike_buffers[label] = []
            self._bars_since_cross[label] = 0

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
        for label, strike in self.strikes.items():
            strike.__init__(label=label)
            self._strike_buffers[label] = []
            self._bars_since_cross[label] = None
        
        self.state.bar_index = 0
        self.state.account.initial_capital = self.config.initial_capital
        self.state.account.current_capital = self.config.initial_capital
        logger.info(f"Runner state reset for {self.config.index.value}")

    async def start(self) -> None:
        """Start the live strategy runner as a background task."""
        if self.state.engine_running:
            logger.warning("Strategy engine already running")
            return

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
                    ce_sym = build_fyers_symbol(self.config.index.value, strike.strike_price, "CE")
                    pe_sym = build_fyers_symbol(self.config.index.value, strike.strike_price, "PE")
                    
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
                # Paper Mode Reconciliation: Cleanup orphaned trades on crash recovery
                if self.startup_classification == "CRASH_RECOVERY":
                    from db.models import cancel_all_active_trades
                    # Use a distinct exit reason for recovery-time cleanup
                    await cancel_all_active_trades(
                        self.config.index.value, 
                        "ENGINE_CRASH_RECOVERY", 
                        "CRASH_RECOVERY", 
                        self.session_id
                    )
                    # Re-sync memory state after cleanup
                    await self._sync_strike_state_from_db()
        except RuntimeError:
            # Re-raise auth/critical errors so they reach the API route
            raise
        except Exception as e:
            logger.error(f"Failed to reconcile with broker: {e}", exc_info=True)



        self.state.engine_running = True
        self._stop_event.clear()

        # Warmup: seed indicator buffers from historical data.
        # Required in BOTH modes — ADX/DMI/VWMA need ~20 bars before producing valid values.
        # In paper mode: also replays today's bars and executes BACKFILL trades.
        # In live mode:  only seeds indicators. Trade execution is blocked during warmup
        #                because _backfill_strikes uses TradeSource.BACKFILL for today's bars,
        #                which are then filtered out by the LIVE-only API route.
        self.state.is_warming_up = True
        
        # Background the warmup and loop to avoid blocking the API response
        self._task = asyncio.create_task(self._startup_routine())
        logger.info(f"Strategy engine backgrounded for {self.config.index.value} in [{self.config.trading_mode}] mode")

    async def _startup_routine(self) -> None:
        """Background routine for warmup and loop."""
        try:
            await self._backfill_strikes()
            self.state.is_warming_up = False
            # IMPORTANT: Re-sync after backfill — daily_reset() inside backfill wipes lSig.
            await self._sync_strike_state_from_db()
            await self._run_loop()
        except Exception as e:
            logger.error(f"Error in strategy background routine: {e}", exc_info=True)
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

                # 1. Check Risk Kill Switches
                if await self._check_risk_limits():
                    logger.critical("Stopping strategy due to risk limit breach.")
                    self.state.engine_running = False
                    break

                # 2. Check for Stale Data
                if self.state.current_time:
                    age = (now - self.state.current_time).total_seconds()
                    if age > self.config.risk.stale_data_halt_sec:
                        msg = f"RISK HALT: Data is stale ({age:.0f}s old). Last update: {self.state.current_time}"
                        logger.error(msg)
                        await self.alert_engine.emit_critical_halt(msg)
                        self.state.engine_running = False
                        break

                # 3. Lifecycle Invariant Check
                if not getattr(self, "invariant_breach", False):
                    from db.models import get_db_active_count
                    db_active = await get_db_active_count(self.config.index.value, now.strftime("%Y-%m-%d"))
                    mem_active = len(self.state.active_trades)
                    if db_active != mem_active:
                        self.invariant_breach = True
                        msg = f"STATE DIVERGENCE DETECTED: DB ACTIVE = {db_active}, MEMORY ACTIVE = {mem_active}"
                        logger.critical(msg)
                        from db.models import save_audit_log
                        await save_audit_log(now.isoformat(), self.config.index.value, 0, {}, {}, "", "", "", "CRITICAL_INVARIANT_BREACH", msg, {}, now.strftime("%Y-%m-%d"))
                        self.state.engine_running = False
                        break

                if self._is_market_hours(now):
                    # Check for ATM migration before processing the bar
                    await self._check_atm_migration(now)
                    # Exchange Timestamp Authority: Target the candle that just CLOSED.
                    target_time = (now - timedelta(minutes=1)).replace(second=0, microsecond=0)
                    await self._process_bar(target_time)
                else:
                    # Post-market reporting trigger (15:31 IST)
                    if now.hour == 15 and now.minute == 31:
                        from scripts.generate_shadow_report import generate_daily_shadow_report
                        await generate_daily_shadow_report()
                        logger.info("Daily shadow validation report generated.")

                    logger.debug("Outside market hours, waiting...")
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
        self.state.bar_index += 1

        # Fetch per-strike data for this exact candle timestamp
        await self._update_strike_data(target_candle_time, candles_data)

        # Session checks (driven by exchange timestamp)
        session_active = is_in_session(target_candle_time)
        long_start_ok = can_long_start(target_candle_time, self.config.long.start_time)

        # Determine strict mode
        use_strict = self.config.logic.calc_mode.value != "Simple"

        # Process each strike sequentially
        for label in STRIKE_ORDER:
            strike = self.strikes[label]
            strike_cfg = self._get_strike_config(label)
            if not strike_cfg or not strike_cfg.enabled:
                continue

            # Get bar data for this strike
            bar = self._build_bar_data(strike, label)
            if not strike.is_ready:
                continue

            # Compute regime and trade type for this strike
            ce_gain = strike.ce_close - (strike.ce_day_open or 0)
            pe_gain = strike.pe_close - (strike.pe_day_open or 0)
            regime_str = self._calc_regime_str(strike.close, strike.day_open or 0, ce_gain, pe_gain)
            mode_str = self._calc_mode_str(strike.indicators)
            t_type = self._calc_trade_type(strike.close, strike.day_open or 0, ce_gain, pe_gain, mode_str, strike.indicators.chop or 0)

            # Update regime transition tracking
            if strike.current_regime != regime_str:
                strike.prev_regime = strike.current_regime
                strike.current_regime = regime_str
                logger.debug(f"REGIME TRANSITION [{label.value}]: {strike.prev_regime} -> {strike.current_regime}")

            # Generate signal
            signal = proc_signal(
                bar=bar,
                ready=strike.is_ready,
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
                    bar_open=strike.open,
                    bar_high=strike.high,
                    bar_low=strike.low,
                    bar_close=strike.close,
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

                if exit_result.should_exit:
                    await self._execute_exit(label, exit_result, TradeSource.LIVE, current_time)
                    exited_short = True

            # --- 2. Short Entry ---
            # DIV-013: Do NOT enter short on the same bar we just exited short.
            # Matches Pine Script's barstate.isconfirmed single-pass semantics.
            if not exited_short and not strike.has_short and not strike.has_long:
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
                )
                if allowed:
                    await self._execute_entry(label, signal, TradeSource.LIVE, current_time, bar)
                else:
                    if signal.sell: last_rejection = reason

            # --- 3. Long Exit ---
            exited_long = False
            if strike.has_long:
                exit_result, new_hh = check_long_exit(
                    lSigLong=strike.lSigLong,
                    epLong=strike.epLong,
                    hh=strike.hh,
                    bar_open=strike.open,
                    bar_high=strike.high,
                    bar_low=strike.low,
                    bar_close=strike.close,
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

                if exit_result.should_exit:
                    await self._execute_exit(label, exit_result, TradeSource.LIVE, current_time)
                    exited_long = True

            # --- 4. Long Entry ---
            # DIV-013: Do NOT enter long on the same bar we just exited long.
            if not exited_long and not strike.has_long and strike.lSig == 0:
                scope_ok = self.config.long.scope.is_in_scope(label.value) if self.config.long.restrict_scope else True
                allowed, reason = can_enter_long(
                    close=strike.close,
                    ema=bar.ema,
                    vwma=bar.vwma,
                    vwap=bar.vwap,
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
                )
                if allowed:
                    await self._execute_entry(label, signal, TradeSource.LIVE, current_time, bar)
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
                ohlc={"o": strike.open, "h": strike.high, "l": strike.low, "c": strike.close},
                indicators=strike.indicators.to_dict() if strike.indicators else {},
                regime=regime_str,
                trade_type=t_type,
                signal=signal.trig if signal else "NONE",
                decision=decision,
                rejection_reason=last_rejection,
                telemetry=self._telemetry,
                date_str=date_str
            )

            await save_strike_state(strike.strike_price, strike.to_dict())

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

    def _build_bar_data(self, strike: StrikeState, label: StrikeLabel) -> BarData:
        """Build BarData from strike state for signal engine."""
        prev = strike.prev_indicators
        prev2 = strike.prev2_indicators
        ind = strike.indicators
        buf = self._strike_buffers.get(label, [])

        # Previous bar OHLC from candle buffer
        prev_o = buf[-2]["open"] if len(buf) >= 2 else 0
        prev_c = buf[-2]["close"] if len(buf) >= 2 else 0
        prev2_c = buf[-3]["close"] if len(buf) >= 3 else 0

        return BarData(
            o=strike.open,
            c=strike.close,
            h=strike.high,
            l=strike.low,
            ema=ind.ema,
            vwap=ind.vwap,
            vwma=ind.vwma,
            rsi=ind.rsi,
            di_plus=ind.plus_di,
            di_minus=ind.minus_di,
            roc=ind.roc,
            chop=ind.chop,
            prev_o=prev_o,
            prev_c=prev_c,
            prev_ema=prev.ema if prev else None,
            prev_vwap=prev.vwap if prev else None,
            prev_vwma=prev.vwma if prev else None,
            prev2_c=prev2_c,
            prev2_vwap=prev2.vwap if prev2 else None,
        )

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

            if not buf:
                continue

            # Store the full candle buffer
            self._strike_buffers[label] = buf.copy()

            # Set day opens
            strike.day_open = candle_set.str_day_open
            strike.ce_day_open = candle_set.ce_day_open
            strike.pe_day_open = candle_set.pe_day_open
            strike.strike_price = candle_set.strike_price

            # Populate candle buffer
            self._strike_buffers[label] = buf.copy()
            strike.strike_price = candle_set.strike_price
            
            # Use bootstrap to build the full recursive state up to the current moment
            from app.strategy.incremental_engine import bootstrap_from_series
            strike.indicators = bootstrap_from_series(buf)
            
            # Restore latest baselines (Already correctly populated by fetch_all_strikes)
            strike.day_open = candle_set.str_day_open
            strike.ce_day_open = candle_set.ce_day_open
            strike.pe_day_open = candle_set.pe_day_open

            logger.info(
                f"Backfill [{label.value}]: {len(buf)} candles bootstrapped. "
                f"indicators={strike.indicators.has_values()} "
                f"dayOpen={strike.day_open:.2f}"
            )

        # Now replay the full bar sequence for trade decisions
        if strike_data:
            first_set = next(iter(strike_data.values()))
            num_bars = len(first_set.straddle_candles)

            # Compute full indicator series for all strikes once
            full_indicators = {}
            for label, candle_set in strike_data.items():
                full_indicators[label] = compute_all_indicators(candle_set.straddle_candles)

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
                            prev_candle=prev_candle
                        )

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
                use_strict = self.config.logic.calc_mode.value != "Simple"

                for label in STRIKE_ORDER:
                    if label not in strike_data:
                        continue
                    strike = self.strikes[label]
                    strike_cfg = self._get_strike_config(label)
                    if not strike_cfg or not strike_cfg.enabled:
                        continue
                    if not strike.is_ready:
                        continue

                    bar = self._build_bar_data(strike, label)
                    ce_gain = strike.ce_close - (strike.ce_day_open or 0)
                    pe_gain = strike.pe_close - (strike.pe_day_open or 0)
                    regime_str = self._calc_regime_str(strike.close, strike.day_open or 0, ce_gain, pe_gain)
                    mode_str = self._calc_mode_str(strike.indicators)
                    t_type = self._calc_trade_type(strike.close, strike.day_open or 0, ce_gain, pe_gain, mode_str, strike.indicators.chop or 0)

                    signal = proc_signal(
                        bar=bar, ready=strike.is_ready, enabled=True,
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
                        allowed, _ = can_enter_short(
                            sell_cond=signal.sell, lSig=strike.lSig, lSigLong=strike.lSigLong,
                            cnt_short=strike.cnt_short, short_en=self.config.short.enabled,
                            strike_en=True, max_short_trades=self.config.short.max_trades,
                            restrict_scope=self.config.short.restrict_scope, scope_allowed=scope_ok,
                        )
                        if allowed:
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
                        allowed, _ = can_enter_long(
                            close=strike.close, ema=bar.ema, vwma=bar.vwma, vwap=bar.vwap,
                            t_type=t_type, regime=regime_str,
                            lSig=strike.lSig, lSigLong=strike.lSigLong, cnt_long=strike.cnt_long,
                            long_en=self.config.long.enabled, strike_en=True,
                            max_long_trades=self.config.long.max_trades,
                            restrict_scope=self.config.long.restrict_scope, scope_allowed=scope_ok,
                            use_strict_long=self.config.long.strict_entry,
                            in_session=session_active, can_long_start=long_start_ok,
                            current_time=bar_time,
                        )
                        if allowed:
                            await self._execute_entry(label, signal, TradeSource.BACKFILL, bar_time, bar)
        
        self.state.is_warming_up = False
        logger.info(
            f"Backfill complete. "
            + " | ".join(
                f"{l.value}: pnl={s.current_pnl_points:.2f} short={s.has_short} long={s.has_long}"
                for l, s in self.strikes.items()
                if s.is_ready
            )
        )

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
                    
                    new_candle = next((c for c in reversed(strike_data.straddle_candles) if c["date"] == target_iso), None)
                    if not new_candle:
                        continue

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
                    # Tier 1: Exact exchange anchor
                    strike.day_open = new_candle["open"]
                    strike.ce_day_open = new_candle["ce_open"]
                    strike.pe_day_open = new_candle["pe_open"]
                    logger.info(f"ANCHOR_ACQUIRED [TIER 1] [{label.value}]: 09:15 open captured.")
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
                    # Check for timestamp discontinuity (Gap detection)
                    curr_ts = datetime.fromisoformat(target_iso)
                    prev_ts = datetime.fromisoformat(prev_candle["date"])
                    if (curr_ts - prev_ts).total_seconds() > 60:
                        invalidation_trigger = "TIMESTAMP_DISCONTINUITY"

                # Check for broker OHLC revision (Parity lockdown requirement)
                finalized_key = (label, target_iso)
                if finalized_key in self._finalized_ohlc:
                    old_c = self._finalized_ohlc[finalized_key]
                    if abs(old_c["close"] - new_candle["close"]) > 0.01:
                        invalidation_trigger = "BROKER_OHLC_REVISION"
                        logger.critical(f"OHLC_DRIFT_DETECTED [{label.value}] @ {target_iso}: Prev={old_c['close']} New={new_candle['close']}")
                
                self._finalized_ohlc[finalized_key] = new_candle
                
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
                        strike.indicators = seed_recursive_state(self._strike_buffers[label])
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
                        prev_candle=prev_candle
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

    async def _execute_entry(
        self, 
        label: StrikeLabel, 
        signal: SignalResult, 
        source: TradeSource, 
        current_time: datetime,
        bar: BarData
    ) -> None:
        """Canonical entry execution logic."""
        strike = self.strikes[label]
        is_long = signal.buy
        
        if is_long:
            strike.lSigLong = 2
            strike.epLong = strike.close
            strike.et = current_time
            strike.trig = "BUY-V"
            strike.hh = strike.close
            strike.is_long = True
            strike.cnt_long += 1
        else:
            strike.lSig = -1
            strike.ep = strike.close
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

        # Persistence
        from app.strategy.trade_state import record_trade_entry
        
        # Map trigger to SignalType
        stype = SignalType.TREND
        if signal.trig == "VWAP.REV":
            stype = SignalType.VWAP_REV
        elif signal.buy:
            stype = SignalType.MOMENTUM # Buy signals currently don't have separate types in proc_signal

        trade = create_trade(
            index=self.config.index,
            strike_label=label.value,
            strike_price=self._get_strike_config(label).price,
            option_type=OptionType.STR,
            direction=TradeDirection.LONG if is_long else TradeDirection.SHORT,
            signal_type=stype,
            entry_price=strike.close,
            entry_time=current_time,
            lots=self.config.long.lots if is_long else self.config.short.lots,
            prev_regime=regime_str,
            execution_score=getattr(strike, "current_execution_score", 100.0),
            session_id=getattr(self, "session_id", None)
        )
        trade.source = source
        trade.is_replay = (source != TradeSource.LIVE)
        
        await record_trade_entry(self.state, trade, current_time.strftime("%Y-%m-%d"))
        strike.current_trade_id = trade.trade_id
        
        # PARITY EVIDENCE COLLECTION
        logger.info(
            f"[{source.value}] ENTRY_EVIDENCE: {trade.trade_id} | Strike: {label.value} | Price: {strike.close} | "
            f"Time: {current_time.strftime('%H:%M:%S')} | Trigger: {signal.trig} | "
            f"Indicators: EMA={bar.ema:.2f} VWMA={bar.vwma:.2f} ADX={bar.adx if hasattr(bar, 'adx') else '—'}"
        )

    async def _execute_exit(
        self, 
        label: StrikeLabel, 
        exit_result: Any, 
        source: TradeSource, 
        current_time: datetime
    ) -> None:
        """Canonical exit execution logic."""
        strike = self.strikes[label]
        trade_id = strike.current_trade_id
        
        # Update strike state
        if strike.has_short:
            strike.lSig = 0
            strike.ep = 0.0
        else:
            strike.lSigLong = 0
            strike.epLong = 0.0
        strike.xt = current_time
        strike.sl_safe = False
        
        # Persistence
        from app.strategy.trade_state import close_trade, record_trade_exit
        trade = next((t for t in self.state.active_trades if t.trade_id == trade_id), None)
        if trade:
            close_trade(trade, strike.close, current_time, exit_result.reason, self._index_config.lot_size)
            await record_trade_exit(self.state, trade, current_time.strftime("%Y-%m-%d"), session_id=getattr(self, "session_id", None))
            await self.capture_drift(trade_id, "EXIT", strike.close, current_time)
            strike.current_trade_id = None
            
            # PARITY EVIDENCE COLLECTION
            logger.info(
                f"[{source.value}] EXIT_EVIDENCE: {trade_id} | Strike: {label.value} | Price: {strike.close} | "
                f"Time: {current_time.strftime('%H:%M:%S')} | Reason: {exit_result.reason} | "
                f"Banked: {strike.banked:.2f}"
            )
        else:
            logger.warning(f"[{source.value}] EXIT failed: trade_id {trade_id} not found in active_trades")

    async def _sync_strike_state_from_db(self) -> None:
        """
        Rehydrate memory state from the database. Only runs on CRASH_RECOVERY.
        This ensures strike.has_short / strike.has_long always match DB truth,
        preventing duplicate entries after a restart.
        """
        if getattr(self, "startup_classification", "CLEAN_START") != "CRASH_RECOVERY":
            logger.info("CLEAN_START: Skipping trade rehydration.")
            return

        try:
            from db.models import load_active_trades, load_trade_history
            from zoneinfo import ZoneInfo
            from datetime import datetime
            
            IST = ZoneInfo("Asia/Kolkata")
            today_str = datetime.now(IST).strftime("%Y-%m-%d")
            
            logger.info(f"SYNCHRONIZING StrikeState from DB for {self.index_name} on {today_str}...")

            # 1. Load active trades for rehydration (Strict current-date filtering)
            active_trades = await load_active_trades(self.config.index.value, today_str)
            self.state.active_trades = active_trades
            
            # 2. Load today's trade history to reconstruct banked P&L and counters
            all_db_trades = await load_trade_history(limit=500)
            today_trades = [
                t for t in all_db_trades 
                if t["index_name"] == self.index_name 
                and str(t["entry_time"]).startswith(today_str)
                and t["source"] == "LIVE"
            ]
            
            # Map active trades by strike for easy lookup
            db_active_by_strike: dict[StrikeLabel, list[TradeState]] = {}
            for t in active_trades:
                db_active_by_strike.setdefault(t.strike_label, []).append(t)

            from db.models import load_strike_state_json
            for label, strike in self.strikes.items():
                # 0. Rehydrate metadata (day_open, recursive primitives)
                strike_meta = await load_strike_state_json(strike.strike_price)
                if strike_meta:
                    rehydrated = StrikeState.from_dict(strike_meta)
                    # TIER 3 RECOVERY: Restore session anchors from DB if today
                    if rehydrated.day_open:
                        strike.day_open = rehydrated.day_open
                        strike.ce_day_open = rehydrated.ce_day_open
                        strike.pe_day_open = rehydrated.pe_day_open
                        logger.info(f"ANCHOR_RECOVERED [TIER 3] [{label.value}]: day_open={strike.day_open}")
                    
                    if rehydrated.indicators.recursive_state.rsi_avg_gain:
                        strike.indicators = rehydrated.indicators
                        logger.info(f"RECURSIVE_STATE_RECOVERED [{label.value}]: Indicators rehydrated from DB.")
                        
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

    def _get_strike_config(self, label: StrikeLabel) -> Any:
        """Get the strike configuration for a label."""
        for sc in self.config.strikes:
            if sc.label == label.value:
                return sc
        return None

    def _calc_regime_str(self, close: float, day_open: float, ce_gain: float, pe_gain: float) -> str:
        """Pine's calcRegime(). Matches ternary order exactly."""
        if close > day_open:
            # Pine: if _strDir == "UP" and _dom == "CE" (where _dom is ce >= pe)
            return "BULLISH" if ce_gain >= pe_gain else "SHORT COV"
        elif close < day_open:
            # Pine: if _strDir == "DOWN" and _dom == "PE" (where _dom is ce < pe)
            # This means if ce_gain >= pe_gain, it's NOT BEARISH, it's DECAY
            return "BEARISH" if pe_gain > ce_gain else "DECAY"
        return "SIDEWAYS"

    def _calc_mode_str(self, ind: IndicatorSnapshot) -> str:
        """Pine's getMode()."""
        rsi = ind.rsi or 0
        adx = ind.adx or 0
        di_p = ind.plus_di or 0
        di_m = ind.minus_di or 0
        if adx < 15:
            return "SHORT"
        if rsi > 50 and di_p > di_m:
            return "BUY CE"
        if rsi < 40 and di_m > di_p:
            return "BUY PE"
        if adx > 20 and 40 <= rsi <= 60:
            return "LONG STR"
        return "SHORT"

    def _calc_trade_type(self, close: float, day_open: float, ce_gain: float, pe_gain: float, mode: str, chop: float) -> str:
        """Pine's calcTType()."""
        if chop > 61.8 or mode == "WAIT...":
            return "NoTrade"
        if mode == "SHORT" and close < day_open:
            return "Sell Str"
        if mode in ("BUY CE", "LONG STR", "BUY PE"):
            if ce_gain >= pe_gain:
                return "Buy CE"
            elif pe_gain > ce_gain:
                return "Buy PE"
            return "Buy Str"
        return "NoTrade"

    async def _square_off_all(self) -> None:
        """Square off all active positions."""
        now = datetime.now(MARKET_TZ)
        date_str = now.strftime("%Y-%m-%d")
        from app.strategy.types import ExitReason
        from app.strategy.trade_state import close_trade, record_trade_exit

        for label, strike in self.strikes.items():
            if strike.has_short or strike.has_long:
                exit_price = strike.close
                # Calculate P&L points
                if strike.has_short:
                    strike.banked += (strike.ep or 0) - exit_price
                    strike.lSig = 0
                else:
                    strike.banked += exit_price - (strike.epLong or 0)
                    strike.lSigLong = 0
                
                strike.xt = now
                
                # Record exit
                trade = next((t for t in self.state.active_trades if t.trade_id == strike.current_trade_id), None)
                if trade:
                    close_trade(trade, exit_price, now, ExitReason.SQUARE_OFF, self._index_config.lot_size)
                    await record_trade_exit(self.state, trade, date_str, session_id=getattr(self, "session_id", None))
                    await self.capture_drift(trade.trade_id, "EXIT", exit_price, now)
                
                strike.current_trade_id = None
                logger.info(f"SQUARE-OFF [{label.value}]")

    def _is_market_hours(self, now: datetime) -> bool:
        market_open = now.replace(hour=MARKET_OPEN_HOUR, minute=MARKET_OPEN_MINUTE, second=0, microsecond=0)
        market_close = now.replace(hour=MARKET_CLOSE_HOUR, minute=MARKET_CLOSE_MINUTE, second=0, microsecond=0)
        return market_open <= now <= market_close

    def get_status(self) -> dict[str, Any]:
        """Get current strategy status for API."""
        summary = get_state_summary(self.state)
        summary["invariant_breach"] = getattr(self, "invariant_breach", False)
        # Add per-strike state
        summary["strikes"] = {
            label.value: strike.to_dict()
            for label, strike in self.strikes.items()
        }
        return summary

    def day_reset(self) -> None:
        """Reset day-specific state."""
        for strike in self.strikes.values():
            strike.daily_reset()
        self.directional_engine.reset()
        logger.info("Day reset complete")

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
            
        # 2. Max Consecutive Losses
        from db.models import load_trade_history
        recent_trades = await load_trade_history(limit=cfg.max_consecutive_losses)
        if len(recent_trades) >= cfg.max_consecutive_losses:
            if all((t.get('realized_pnl') or 0) < 0 for t in recent_trades):
                msg = f"RISK HALT: {cfg.max_consecutive_losses} consecutive losses reached"
                logger.error(msg)
                await self.alert_engine.send_alert(msg, "CRITICAL")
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
# Module-level singleton for the running engine
# ---------------------------------------------------------------------------

_active_runners: dict[str, StrategyRunner] = {}


def get_runner(index: IndexType) -> StrategyRunner | None:
    return _active_runners.get(index.value)


async def start_runner(config: StrategyConfig) -> StrategyRunner:
    key = config.index.value
    existing = _active_runners.get(key)
    if existing:
        await existing.stop()
    runner = StrategyRunner(config)
    _active_runners[key] = runner
    await runner.start()
    return runner


async def stop_runner(index: IndexType, square_off: bool = True, shutdown_reason: str = "CLEAN_STOP") -> None:
    runner = _active_runners.pop(index.value, None)
    if runner:
        await runner.stop(square_off=square_off, shutdown_reason=shutdown_reason)


def get_all_runners() -> dict[str, StrategyRunner]:
    return dict(_active_runners)
