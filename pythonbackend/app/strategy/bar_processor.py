"""
BarProcessor — Candle authority: per-bar processing (indicators, regime, signal generation),
strike data updates, warmup backfill/replay, bootstrap persistence. Execution
controls (SL/TGT/trailing/forced entry) are FORBIDDEN here (authority split).

Architecture modernization Phase 7 (ARCHITECTURE.md invariant I7).
Extraction contract (behavior-preserving): method bodies moved VERBATIM from
StrategyRunner with only the mechanical ``self.`` -> ``self._r.`` substitution
(incl. getattr/setattr/hasattr). ALL state stays on the runner/StrikeState.
The runner keeps thin delegates so every existing caller, test, and
monkeypatch target is unchanged. Logger name kept as
app.strategy.strategy_runner so log lines are byte-identical.
NO logic, ordering, timing, or condition changes are permitted in this file
without the full parity battery (replay cert + restart parity).
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta
from typing import Any

from app.models.market_model import is_trading_session
from app.strategy.constants import INDICATOR_LENGTH, MARKET_OPEN_HOUR, MARKET_OPEN_MINUTE
from app.strategy.data_engine import fetch_all_strikes, _is_on_grid
from app.strategy.entry_engine import can_enter_short, can_enter_long, is_in_session, can_long_start, can_short_start
from app.strategy.exit_engine import check_short_exit, check_long_exit
from app.strategy.hashing import compute_execution_hash, get_strategy_state_snapshot
from app.strategy.leg_pricing import resolve_risk_ohlc
from app.strategy.signal_engine import proc_signal, BarData
from app.strategy.strike_state import StrikeState
from app.strategy.trade_state import ensure_daily_counters, update_floating_pnl
from app.strategy.types import STRIKE_ORDER, IndicatorSnapshot, TradeSource
from app.strategy.utils import MARKET_TZ
from db.models import save_execution_hash

from app.strategy.data_engine import fetch_strike_candles
from app.strategy.indicators import compute_all_indicators
from app.strategy.types import StrikeLabel
from app.strategy.config import resolve_max_trades

logger = logging.getLogger("app.strategy.strategy_runner")


class BarProcessor:
    """Stateless logic owner over a StrategyRunner (``self._r``)."""

    def __init__(self, runner: Any) -> None:
        self._r = runner

    async def _process_bar(self, target_candle_time: datetime, candles_data: dict[StrikeLabel, dict] = None) -> str:
        """
        Process a single bar — the core Pine Script parity loop.
        Authorized by target_candle_time (Exchange Timestamp Authority).
        """
        import time
        start_process = time.perf_counter()
        current_time = target_candle_time # Parity with downstream logic
        
        date_str = target_candle_time.strftime("%Y-%m-%d")
        if self._r.state.daily.date != date_str:
            if self._r.state.daily.date: # Avoid reset on clean start / first bar of restart
                logger.info(f"DATE CHANGE DETECTED (Exchange Time): {self._r.state.daily.date} -> {date_str}. Performing daily reset.")
                self._r.day_reset()
            self._r.state.daily.date = date_str
            
        await ensure_daily_counters(self._r.state, date_str)

        self._r.state.current_time = target_candle_time
        self._r.state.last_data_received_at = datetime.now(MARKET_TZ)
        self._r.state.bar_index += 1

        logger.info(f"PROCESS_BAR [{self._r.config.index.value}] bar={self._r.state.bar_index} target={target_candle_time.isoformat()}")

        # Fetch per-strike data for this exact candle timestamp
        await self._r._update_strike_data(target_candle_time, candles_data)

        # --- Candle-authority snapshot: do not read tick-mutated StrikeState for signal decisions ---
        # self._r._finalized_ohlc is written inside _update_strike_data and is NEVER mutated by the 1s
        # tick loop, so it is the immutable candle-close source for this bar. Every await below
        # (entry/exit, audit save) yields to _tick_update(), which overwrites
        # strike.close/ce_close/pe_close with tick LTP; signal decisions must use this frozen snapshot.
        _snap_iso = target_candle_time.isoformat()
        candle_snap: dict[StrikeLabel, dict] = {}
        for _lbl in STRIKE_ORDER:
            _fin = self._r._finalized_ohlc.get((_lbl, _snap_iso))
            _s = self._r.strikes.get(_lbl)
            if _fin is not None:
                candle_snap[_lbl] = {
                    "open": _fin["open"], "high": _fin["high"], "low": _fin["low"],
                    "close": _fin["close"], "ce_close": _fin["ce_close"], "pe_close": _fin["pe_close"],
                    # Fix B — leg extremes travel with the candle-authority snapshot so
                    # the candle exit path never mixes a leg ep with combined H/L.
                    "ce_high": _fin.get("ce_high", 0.0), "ce_low": _fin.get("ce_low", 0.0),
                    "pe_high": _fin.get("pe_high", 0.0), "pe_low": _fin.get("pe_low", 0.0),
                }
            elif _s is not None:
                # CANDLE_MISS / no finalized record this bar: fall back to current strike fields
                # (preserves pre-fix behavior; introduces no new regression).
                candle_snap[_lbl] = {
                    "open": _s.open, "high": _s.high, "low": _s.low,
                    "close": _s.close, "ce_close": _s.ce_close, "pe_close": _s.pe_close,
                    "ce_high": _s.ce_high, "ce_low": _s.ce_low,
                    "pe_high": _s.pe_high, "pe_low": _s.pe_low,
                }

        # Phase 2A (D3): candle-close checksum for live-vs-replay log diffing — log-only.
        # Fix B: pinned to the ORIGINAL six OHLC keys. candle_snap now also carries the
        # per-leg extremes, and spreading the whole dict would silently change every
        # checksum and break diffing against pre-Fix-B logs. The explicit key list also
        # makes the checksum immune to any future additive key.
        _CHECKSUM_KEYS = ("open", "high", "low", "close", "ce_close", "pe_close")
        logger.info("CANDLE_CLOSE_CHECKSUM | ts=%s | %s", _snap_iso, " ".join(
            f"{_l.value}={hashlib.sha256(json.dumps({'ts': _snap_iso, **{_k: candle_snap[_l][_k] for _k in _CHECKSUM_KEYS}}, sort_keys=True).encode()).hexdigest()[:16]}"
            for _l in STRIKE_ORDER if _l in candle_snap))

        # Session checks (driven by exchange timestamp)
        session_active = is_in_session(target_candle_time)
        long_start_ok = can_long_start(target_candle_time, self._r.config.long.start_time)
        short_start_ok = can_short_start(target_candle_time, self._r.config.short.start_time)

        # Process each strike sequentially
        for label in STRIKE_ORDER:
            strike = self._r.strikes[label]
            strike_cfg = self._r._get_strike_config(label)
            if not strike_cfg or not strike_cfg.enabled:
                continue

            # Candle-authority OHLC for this strike — never the tick-mutated StrikeState.
            _cs = candle_snap.get(label) or {
                "open": strike.open, "high": strike.high, "low": strike.low,
                "close": strike.close, "ce_close": strike.ce_close, "pe_close": strike.pe_close,
                "ce_high": strike.ce_high, "ce_low": strike.ce_low,
                "pe_high": strike.pe_high, "pe_low": strike.pe_low,
            }
            c_open, c_high, c_low = _cs["open"], _cs["high"], _cs["low"]
            c_close, c_ce_close, c_pe_close = _cs["close"], _cs["ce_close"], _cs["pe_close"]

            # ── Fix B: risk series for THIS strike's open position ───────────────
            # Fixed SL / target / TSL measure the instrument actually held. STR (and
            # every flat strike) resolves to the combined series — byte-identical.
            # Structure break / panic / smart-guard / signal exits below keep using
            # c_close (combined) regardless.
            _risk_close, _risk_high, _risk_low = resolve_risk_ohlc(
                strike.active_option_type,
                combined=(c_close, c_high, c_low),
                ce=(c_ce_close, _cs.get("ce_high", 0.0), _cs.get("ce_low", 0.0)),
                pe=(c_pe_close, _cs.get("pe_high", 0.0), _cs.get("pe_low", 0.0)),
            )

            # Get bar data for this strike (candle-authority OHLC; tick-mutated close excluded)
            bar = self._r._build_bar_data(strike, label, ohlc_override=_cs)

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
            use_strict = self._r._resolve_use_strict(bar.volume)

            # Compute regime and trade type for this strike
            ce_gain = c_ce_close - (strike.ce_day_open or 0)
            pe_gain = c_pe_close - (strike.pe_day_open or 0)
            regime_str = self._r._calc_regime_str(c_close, strike.day_open or 0, ce_gain, pe_gain)
            mode_str = self._r._calc_mode_str(strike.indicators)
            t_type = self._r._calc_trade_type(c_close, strike.day_open or 0, ce_gain, pe_gain, mode_str, strike.indicators.chop or 0)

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
                filter_chop=self._r.config.logic.filter_chop,
                chop_limit=self._r.config.logic.chop_threshold,
                use_old_logic=self._r.config.logic.use_momentum,
                use_new_logic=self._r.config.logic.use_trend,
                use_vwap_reversal=self._r.config.logic.use_vwap_rev,
                rev_min_size=self._r.config.logic.min_reversal_size,
                crossover_window=self._r.config.logic.breakdown_window,
                t_type=t_type,
                regime=regime_str,
                vwap_scope_en=self._r.config.logic.restrict_vwap_scope,
                vwap_scope_me=self._r.config.logic.vwap_scope.is_in_scope(label.value),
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

            # A position opened STRICTLY INSIDE this bar must not be risk-checked
            # against this bar's extremes — they include price action that predates it.
            # 2026-09-07 S3: the 09:15 bar's high (188.55) WAS its open, printed at
            # 09:15:00.000; the forced entry opened at 09:15:00.660308 with ep=157.95 and
            # a 20-pt stop at 177.95. At the 09:18:03 pass check_short_exit saw
            # bar_high >= stop and fired FIXED_SL against a print from 660ms before the
            # trade existed. The straddle never traded through 177.95 after the entry,
            # which is exactly why the 1 Hz tick loop — which owns risk for that bar —
            # correctly never fired.
            #
            # STRICTLY '>' is the whole design: candle-path, replay and backfill entries
            # are stamped at EXACTLY the bar timestamp, so this is never true for them and
            # the guard is dead code off the tick path. Only a tick-path (market-open
            # forced) entry carries sub-second precision and trips it. Replay cert and
            # restart parity must therefore be byte-identical.
            #
            # Converse of the DIV-013 precedent below: don't enter on the bar we just
            # exited; don't exit on the bar we just entered mid-flight.
            # strike.et is the single entry-time field — entry_coordinator writes it on
            # BOTH the long and short branches, and a strike holds one position at a time.
            #
            # The tzinfo check is fail-open insurance, not logic: current_time is always
            # MARKET_TZ-aware, and this is the FIRST direct et-vs-current_time comparison
            # in this file (line ~530 compares isoformat strings instead). Every et in
            # practice is aware — entry_coordinator copies current_time, and rehydration
            # parses an offset-bearing ISO string — but a naive value from some future or
            # legacy writer would raise here and halt the bar loop for EVERY strike. On a
            # naive et we fall through to the exact pre-guard behavior instead.
            _entered_mid_bar = (
                strike.et is not None
                and strike.et.tzinfo is not None
                and strike.et > current_time
            )

            # Mirror image of the guard above, closing the other half of DIV-013.
            # DIV-013 ("don't enter on the bar we just exited") is implemented by the
            # `exited_short` / `exited_long` flags, which only ever see exits taken by
            # THIS candle pass. A tick-path exit inside the same bar leaves both flags
            # False, so the bar's own signal re-enters a strike that already traded
            # inside that bar — and the new trade is stamped at the BAR timestamp, so it
            # lands in the book before the tick entry it followed.
            #
            # Production 2026-09-10, S2 (NIFTY 23400): market-open forced entry at
            # 09:15:01.309 (ep=241.5) -> tick FIXED_SL at 09:15:18 (261.5). At 09:18:07
            # the candle pass over the 09:15 bar found the strike flat, `exited_short`
            # False, and opened a second SHORT at the bar close 250.7 stamped
            # 2026-09-10T09:15:00 — two S2 entries one second apart in the P&L table.
            #
            # STRICTLY '>' for the same reason as _entered_mid_bar: candle-path, replay
            # and backfill exits stamp strike.xt at EXACTLY the bar timestamp, so this is
            # never true for them (they are already covered by exited_short/exited_long)
            # and the guard is dead code off the tick path. Replay cert and restart
            # parity must therefore be byte-identical. It covers exactly one bar — the
            # next bar's current_time is past xt and entries resume normally.
            # tzinfo check is the same fail-open insurance as above.
            _exited_mid_bar = (
                strike.xt is not None
                and strike.xt.tzinfo is not None
                and strike.xt > current_time
            )

            # --- 1. Short Exit ---
            exited_short = False
            if strike.has_short and not _entered_mid_bar:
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
                    fixed_sl=self._r.config.short.fixed_sl,
                    fixed_target=self._r.config.short.fixed_target,
                    disable_sl_en=self._r.config.short.smart_sl_disable,
                    disable_sl_pts=self._r.config.short.smart_sl_points,
                    use_tsl=self._r.config.short.trailing_sl.enabled,
                    tsl_trigger=self._r.config.short.trailing_sl.activation_points,
                    tsl_dist=self._r.config.short.trailing_sl.trailing_distance,
                    use_hard_exit=self._r.config.short.time_exit_enabled,
                    hard_exit_hour=self._r.config.short.time_exit_hour,
                    hard_exit_min=self._r.config.short.time_exit_minute,
                    current_time=current_time,
                    buy_cond=signal.buy,
                    risk_close=_risk_close, risk_high=_risk_high, risk_low=_risk_low,
                )
                strike.ll = new_ll
                strike.sl_safe = new_sl_safe
                _tsl_active = (
                    self._r.config.short.trailing_sl.enabled
                    and new_ll is not None
                    and strike.ep is not None
                    and (strike.ep - new_ll) >= self._r.config.short.trailing_sl.activation_points
                )
                strike.trailing_sl_active = _tsl_active
                for _trade in self._r.state.active_trades:
                    if _trade.is_active and _trade.strike_label == label and _trade.is_short:
                        if new_ll is not None:
                            _trade.lowest_low = new_ll
                        _trade.sl_safe = new_sl_safe
                        _trade.trailing_sl_active = _tsl_active
                        if _tsl_active and new_ll is not None:
                            _trade.trailing_sl_level = new_ll

                if exit_result.should_exit:
                    await self._r._execute_exit(label, exit_result, TradeSource.LIVE, current_time)
                    exited_short = True

            # Phase 1: freeze NEW live entries (both signal and forced) when this
            # strike's ticks are stale or the feed is all-stale. Fail-closed: a position
            # we open now must be monitorable by a live feed. Inactive in replay/backfill
            # (_market_data_armed False) so parity is preserved. Computed once per
            # strike-bar and reused for the long-entry gate below.
            _entry_frozen = self._r._trading_frozen_for(label, current_time)

            # --- 2. Short Entry ---
            # DIV-013: Do NOT enter short on the same bar we just exited short.
            # Matches Pine Script's barstate.isconfirmed single-pass semantics.
            if _entry_frozen and signal.sell and not strike.has_short and not strike.has_long:
                logger.warning(
                    f"ENTRY_BLOCKED_STALE_TICK | side=SHORT | strike={label.value} | "
                    f"time={current_time.strftime('%H:%M:%S')} IST"
                )
            if not exited_short and not _exited_mid_bar and not strike.has_short and not strike.has_long and not self._r._mtm_halted.get("account") and not _entry_frozen:
                scope_ok = self._r.config.short.scope.is_in_scope(label.value) if self._r.config.short.restrict_scope else True
                allowed, reason = can_enter_short(
                    sell_cond=signal.sell,
                    lSig=strike.lSig,
                    lSigLong=strike.lSigLong,
                    cnt_short=strike.cnt_short,
                    short_en=self._r.config.short.enabled,
                    strike_en=strike_cfg.enabled,
                    max_short_trades=resolve_max_trades(self._r.config, label, False),
                    restrict_scope=self._r.config.short.restrict_scope,
                    scope_allowed=scope_ok,
                    in_session=session_active,
                    can_short_start=short_start_ok,
                    day_enabled=self._r.config.short.days.is_enabled(current_time.weekday()),
                    ignore_logic=self._r.config.short.ignore_logic,
                    forced_entry_used=strike.forced_entry_used,
                )
                if allowed:
                    _te_blocked, _te_reason = self._r._entry_blocked_by_time_exit("SHORT", current_time)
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
                        # A3 per-dispatch isolation: call / log / continue. A failure
                        # dispatching THIS entry must not abort the remaining strikes on
                        # this bar. _execute_entry is atomic-or-rolled-back (the strike is
                        # reset to flat before the exception surfaces), so nothing partial
                        # is left for later dispatches. Happy path unchanged (the success
                        # log runs in the else-branch exactly as before).
                        # Opening Trade Mode: leg override applies ONLY to the
                        # ignore-logic opening entry (consumed via forced_entry_used).
                        _opening_mode = (
                            self._r.config.short.opening_trade_mode
                            if reason == "short_entry_ignore_logic" else None
                        )
                        try:
                            await self._r._execute_entry(label, signal, TradeSource.LIVE, current_time, bar, opening_mode=_opening_mode)
                        except Exception as _disp_exc:
                            logger.error(
                                f"ENTRY_DISPATCH_FAILED | side=SHORT | strike={label.value} | "
                                f"time={current_time.strftime('%H:%M:%S')} IST | "
                                f"{type(_disp_exc).__name__}: {_disp_exc}"
                            )
                        else:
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
            # Same mid-bar entry guard as the short exit above (see comment there).
            exited_long = False
            if strike.has_long and not _entered_mid_bar:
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
                    long_fixed_sl=self._r.config.long.fixed_sl,
                    long_target=self._r.config.long.fixed_target,
                    use_long_tsl=self._r.config.long.trailing_sl.enabled,
                    tsl_long_trigger=self._r.config.long.trailing_sl.activation_points,
                    tsl_long_dist=self._r.config.long.trailing_sl.trailing_distance,
                    use_hard_exit=self._r.config.long.time_exit_enabled,
                    hard_exit_hour=self._r.config.long.time_exit_hour,
                    hard_exit_min=self._r.config.long.time_exit_minute,
                    current_time=current_time,
                    panic_long=signal.panic_long,
                    risk_close=_risk_close, risk_high=_risk_high, risk_low=_risk_low,
                )
                strike.hh = new_hh
                _tsl_long_active = (
                    self._r.config.long.trailing_sl.enabled
                    and new_hh is not None
                    and strike.epLong is not None
                    and (new_hh - strike.epLong) >= self._r.config.long.trailing_sl.activation_points
                )
                strike.trailing_sl_active = _tsl_long_active
                for _trade in self._r.state.active_trades:
                    if _trade.is_active and _trade.strike_label == label and _trade.is_long:
                        if new_hh is not None:
                            _trade.highest_high = new_hh
                        _trade.trailing_sl_active = _tsl_long_active

                if exit_result.should_exit:
                    await self._r._execute_exit(label, exit_result, TradeSource.LIVE, current_time)
                    exited_long = True

            # --- 4. Long Entry ---
            # DIV-013: Do NOT enter long on the same bar we just exited long.
            # Phase 1: same stale-tick freeze as short entry (reuses _entry_frozen).
            if _entry_frozen and signal.buy and not strike.has_long and strike.lSig == 0:
                logger.warning(
                    f"ENTRY_BLOCKED_STALE_TICK | side=LONG | strike={label.value} | "
                    f"time={current_time.strftime('%H:%M:%S')} IST"
                )
            if not exited_long and not _exited_mid_bar and not strike.has_long and strike.lSig == 0 and not self._r._mtm_halted.get("account") and not _entry_frozen:
                scope_ok = self._r.config.long.scope.is_in_scope(label.value) if self._r.config.long.restrict_scope else True
                allowed, reason = can_enter_long(
                    close=c_close,
                    ema=bar.ema,
                    vwma=bar.vwma,
                    vwap=bar.vwap,
                    adx=strike.indicators.adx if strike.indicators else 0.0,
                    adx_threshold=self._r.config.long.adx_threshold,
                    t_type=t_type,
                    regime=regime_str,
                    lSig=strike.lSig,
                    lSigLong=strike.lSigLong,
                    cnt_long=strike.cnt_long,
                    long_en=self._r.config.long.enabled,
                    strike_en=strike_cfg.enabled,
                    max_long_trades=resolve_max_trades(self._r.config, label, True),
                    restrict_scope=self._r.config.long.restrict_scope,
                    scope_allowed=scope_ok,
                    use_strict_long=self._r.config.long.strict_entry,
                    in_session=session_active,
                    can_long_start=long_start_ok,
                    current_time=current_time,
                    day_enabled=self._r.config.long.days.is_enabled(current_time.weekday()),
                    ignore_logic=self._r.config.long.ignore_logic,
                    forced_entry_used=strike.forced_entry_used,
                )
                if allowed:
                    _te_blocked, _te_reason = self._r._entry_blocked_by_time_exit("LONG", current_time)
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
                        # A3 per-dispatch isolation: call / log / continue (see the SHORT
                        # site above). _execute_entry is atomic-or-rolled-back; a failure
                        # here does not abort the remaining strikes. Happy path unchanged.
                        # Opening Trade Mode: leg override for the ignore-logic opening entry only.
                        _opening_mode = (
                            self._r.config.long.opening_trade_mode
                            if reason == "long_entry_ignore_logic" else None
                        )
                        try:
                            await self._r._execute_entry(label, signal, TradeSource.LIVE, current_time, bar, opening_mode=_opening_mode)
                        except Exception as _disp_exc:
                            logger.error(
                                f"ENTRY_DISPATCH_FAILED | side=LONG | strike={label.value} | "
                                f"time={current_time.strftime('%H:%M:%S')} IST | "
                                f"{type(_disp_exc).__name__}: {_disp_exc}"
                            )
                        else:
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
                index_name=self._r.config.index.value,
                strike_price=strike.strike_price,
                ohlc={"o": c_open, "h": c_high, "l": c_low, "c": c_close},
                indicators=strike.indicators.to_dict() if strike.indicators else {},
                regime=regime_str,
                trade_type=t_type,
                signal=signal.trig if signal else "NONE",
                decision=decision,
                rejection_reason=last_rejection,
                telemetry=self._r._telemetry,
                date_str=date_str
            )

            await save_strike_state(strike.strike_price, strike.to_dict(), date_str)

        # Update floating P&L for all active trades and sync to DB
        await update_floating_pnl(self._r.state, self._r._index_config.lot_size, date_str)

        # --- DIV-012: Update bars_since_cross after processing all strikes ---
        # Pine: ta.barssince(crossEvent) increments each bar without a cross, resets on cross.
        # signal.cross_event must be True when a crossover occurred this bar.
        for label in STRIKE_ORDER:
            if label not in self._r.strikes:
                continue
            # A cross event occurs when the sell signal fires (EMA/VWMA crossover)
            # Use the signal's sell field as proxy; proc_signal sets it on a cross.
            # For full parity, expose cross_event from SignalResult (future work).
            # For now: reset if sell fired, else increment.
            prev_bsc = self._r._bars_since_cross.get(label)
            if prev_bsc is None:
                self._r._bars_since_cross[label] = None  # Not yet initialized
            else:
                # Check if a sell signal was generated for this strike this bar
                # We approximate: if the strike just entered a short, a cross happened
                strike = self._r.strikes[label]
                if strike.lSig == -1 and strike.et and strike.et.isoformat()[:16] == current_time.isoformat()[:16]:
                    self._r._bars_since_cross[label] = 0
                else:
                    self._r._bars_since_cross[label] = prev_bsc + 1

        # --- 15-minute HEARTBEAT for Parity Verification ---
        if current_time.minute % 15 == 0:
            logger.info(f"PARITY_AUDIT HEARTBEAT [{current_time.strftime('%H:%M')}]:")
            for label, strike in self._r.strikes.items():
                pnl_pts = strike.current_pnl_points
                pos = "FLAT"
                if strike.lSig == -1: pos = "SHORT"
                elif strike.lSigLong == 2: pos = "LONG"
                
                logger.info(
                    f"  {label.value}: {pos} | Banked: {strike.banked:.2f} | Total PTS: {pnl_pts:.2f} | "
                    f"Counters: S={strike.cnt_short} B={strike.cnt_long} | EP: {strike.ep or strike.epLong or '—'}"
                )

        # --- COMPUTE DETERMINISTIC HASH (Parity Certification) ---
        snapshot = get_strategy_state_snapshot(self._r.state, self._r.strikes)
        execution_hash = compute_execution_hash(snapshot)
        
        # Persist Hash (Long-Duration Audit)
        await save_execution_hash(
            getattr(self._r, "session_id", "STABILIZATION_BOOT"),
            target_candle_time.isoformat(),
            execution_hash,
            snapshot if current_time.minute % 30 == 0 else None # Sparse state capture to save space
        )

        self._r._execution_hashes.append({
            "target_time": target_candle_time.isoformat(),
            "hash": execution_hash
        })
        
        self._r._telemetry["process_ms"] = int((time.perf_counter() - start_process) * 1000)
        logger.debug(f"STEP COMPLETE [{target_candle_time.isoformat()}] | Hash: {execution_hash} | Time: {self._r._telemetry['process_ms']}ms")
        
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
        buf = self._r._strike_buffers.get(label, [])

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

            strike = self._r.strikes[label]
            strike_cfg = self._r._get_strike_config(label)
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
                        self._r.config, strike_cfg.price, label, 
                        target_candle_time - timedelta(minutes=1),
                        target_candle_time,
                        use_snapshots=False
                    )
                    
                    if not strike_data or target_iso in strike_data.alignment_failures:
                        logger.error(f"SYNTHETIC_ALIGNMENT_FAILURE [{label.value}]: Missing leg for {target_iso}. FAIL CLOSED.")
                        continue # Skip will trigger Invalidation trigger below due to missing buffer append
                    
                    # ── FORENSIC: date format comparison (one-time per session) ──
                    if not getattr(self._r, "_forensic_date_fmt_logged", False) and strike_data and strike_data.straddle_candles:
                        _sample = strike_data.straddle_candles[-1].get("date", "MISSING")
                        logger.critical(
                            f"FORENSIC_DATE_FORMAT [{label.value}]: "
                            f"target_iso='{target_iso}' "
                            f"fyers_date='{_sample}' "
                            f"formats_match={target_iso == _sample}"
                        )
                        self._r._forensic_date_fmt_logged = True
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
                if key in self._r._finalized_ohlc:
                    old = self._r._finalized_ohlc[key]
                    if abs(old["close"] - new_candle["close"]) > 1e-6:
                        logger.critical(f"CANDLE REVISION DRIFT [{label.value}] @ {target_iso}: "
                                        f"Old={old['close']}, New={new_candle['close']}. "
                                        f"Exchange finalized data has changed after evaluation!")
                else:
                    self._r._finalized_ohlc[key] = new_candle

                # Update strike state
                strike.open = new_candle["open"]
                strike.high = new_candle["high"]
                strike.low = new_candle["low"]
                strike.close = new_candle["close"]
                strike.ce_close = new_candle["ce_close"]
                strike.pe_close = new_candle["pe_close"]
                # Fix B — per-leg bar extremes for single-leg risk controls. .get()
                # with a 0.0 default: candles rebuilt from pre-Fix-B DB snapshots
                # carry no leg H/L, and resolve_risk_ohlc() falls back to the
                # combined series when a leg price is non-positive.
                strike.ce_high = new_candle.get("ce_high", 0.0)
                strike.ce_low = new_candle.get("ce_low", 0.0)
                strike.pe_high = new_candle.get("pe_high", 0.0)
                strike.pe_low = new_candle.get("pe_low", 0.0)
                strike.strike_price = strike_cfg.price

                # Reset intra-bar tick tracking so the tick loop starts fresh for
                # the NEW bar. None signals "no valid quote yet this bar" to _tick_update().
                strike.tick_high = None
                strike.tick_low = None
                strike.ce_tick_high = None
                strike.ce_tick_low = None
                strike.pe_tick_high = None
                strike.pe_tick_low = None
                
                # --- SYNTHETIC ALIGNMENT MONITORING ---
                if strike.ce_close == 0 or strike.pe_close == 0:
                    from db.models import save_operational_event
                    await save_operational_event(
                        event_type="SYNTHETIC_MISALIGNMENT",
                        index_name=self._r.config.index.value,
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
                            index_name=self._r.config.index.value,
                            strike_label=label.value,
                            message=f"Missing 09:15 anchor @ {target_iso}",
                            details={"timestamp": target_iso}
                        )

                # --- RECURSIVE STATE INVALIDATION RULES ---
                prev_candle = strike.prev_ohlc or (self._r._strike_buffers[label][-1] if self._r._strike_buffers[label] else None)
                invalidation_trigger = None
                
                if prev_candle:
                    # Check for timestamp discontinuity (Gap detection).
                    # Threshold = 2 candle periods + 30s buffer — fires only on actual gaps,
                    # not on normal consecutive bars at the configured timeframe.
                    curr_ts = datetime.fromisoformat(target_iso)
                    prev_ts = datetime.fromisoformat(prev_candle["date"])
                    gap_threshold = (self._r._index_config.timeframe_minutes * 2 * 60) + 30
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
                if finalized_key in self._r._finalized_ohlc:
                    old_c = self._r._finalized_ohlc[finalized_key]
                    if abs(old_c["close"] - new_candle["close"]) > 0.01:
                        invalidation_trigger = "BROKER_OHLC_REVISION"
                        logger.critical(f"OHLC_DRIFT_DETECTED [{label.value}] @ {target_iso}: Prev={old_c['close']} New={new_candle['close']}")
                
                self._r._finalized_ohlc[finalized_key] = new_candle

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
                            _c for (_lk, _ik), _c in self._r._finalized_ohlc.items()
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
                            _logged = getattr(self._r, "_broker_open_compare_logged", None)
                            if _logged is None:
                                _logged = set()
                                self._r._broker_open_compare_logged = _logged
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
                                _crl = getattr(self._r, "_broker_corrected_logged", None)
                                if _crl is None:
                                    _crl = set()
                                    self._r._broker_corrected_logged = _crl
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
                        index_name=self._r.config.index.value,
                        strike_label=label.value,
                        message=f"Reset triggered by {invalidation_trigger}",
                        details={"timestamp": target_iso}
                    )
                
                # Maintain indicator buffers
                if not any(c["date"] == target_iso for c in self._r._strike_buffers[label]):
                    self._r._strike_buffers[label].append(new_candle)

                # --- INCREMENTAL RECURSIVE INDICATORS ---
                from app.strategy.incremental_engine import update_indicators_incremental
                from app.strategy.indicators import seed_recursive_state
                
                if not strike.indicators.recursive_state.rsi_avg_gain:
                    # Warmup / Seed
                    if len(self._r._strike_buffers[label]) >= INDICATOR_LENGTH + 1:
                        strike.indicators = seed_recursive_state(
                            self._r._strike_buffers[label],
                            ema_length=self._r.config.visuals.ema_period,
                            vwma_length=self._r.config.visuals.vwma_length,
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
                        ema_length=self._r.config.visuals.ema_period,
                        vwma_length=self._r.config.visuals.vwma_length,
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
                            self._r._bars_since_cross[label] = 0
                        elif self._r._bars_since_cross.get(label) is not None:
                            self._r._bars_since_cross[label] += 1
                
            except Exception as e:
                logger.error(f"Fatal error processing strike {label.value}: {e}", exc_info=True)

        # --- COMPUTE DETERMINISTIC HASH (Parity Certification) ---
        snapshot = get_strategy_state_snapshot(self._r.state, self._r.strikes)
        execution_hash = compute_execution_hash(snapshot)
        self._r._execution_hashes.append({
            "target_time": target_candle_time.isoformat(),
            "hash": execution_hash
        })
        
        self._r._telemetry["process_ms"] = int((time.perf_counter() - start_fetch) * 1000)
        logger.debug(f"STEP COMPLETE [{target_candle_time.isoformat()}] | Hash: {execution_hash} | Time: {self._r._telemetry['process_ms']}ms")
        
        return execution_hash
        # Drift: difference between candle target time and actual completion
        # For simplicity, we just log it as a diagnostic
        logger.debug(f"Telemetry: fetch_ms={self._r._telemetry['fetch_ms']}")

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
        
        use_snapshots = (self._r.config.trading_mode == "replay")
        strike_data = await fetch_all_strikes(self._r.config, start_dt, now, use_snapshots=use_snapshots)

        if not strike_data:
            logger.warning("Backfill: no strike data returned")
            return

        # For each strike, populate candle buffer and compute indicators
        for label, candle_set in strike_data.items():
            strike = self._r.strikes[label]
            buf = candle_set.straddle_candles

            # Fix B: filter off-grid candles before bootstrap and replay
            _tf = self._r._index_config.timeframe_minutes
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
            self._r._strike_buffers[label] = buf.copy()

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
            self._r._strike_buffers[label] = buf.copy()
            strike.strike_price = candle_set.strike_price
            
            # Use bootstrap to build the full recursive state up to the current moment
            from app.strategy.incremental_engine import bootstrap_from_series
            strike.indicators = bootstrap_from_series(
                buf,
                ema_length=self._r.config.visuals.ema_period,
                vwma_length=self._r.config.visuals.vwma_length,
            )

            # ── FORENSIC: bootstrap state snapshot ──────────────────────────────────
            if label.value == "S3":
                _frs = strike.indicators.recursive_state
                _froc = _frs.roc_buffer
                _fchop = _frs.chop_buffer
                # Within-session gap scan (skips overnight ~18-hour gaps)
                _tf_s = self._r._index_config.timeframe_minutes * 60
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
                    ema_length=self._r.config.visuals.ema_period,
                    vwma_length=self._r.config.visuals.vwma_length,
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
                    strike = self._r.strikes[label]
                    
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
                            ema_length=self._r.config.visuals.ema_period,
                            vwma_length=self._r.config.visuals.vwma_length,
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

                self._r.state.bar_index += 1
                self._r.state.current_time = bar_time

                # IMPORTANT: In LIVE/PAPER modes, warmup should only build indicator state.
                # Do NOT execute backfill trades for today's bars during warmup.
                if self._r.state.is_warming_up and self._r.config.trading_mode != "replay":
                    continue

                # Run the per-strike processing for this bar
                session_active = is_in_session(bar_time)
                long_start_ok = can_long_start(bar_time, self._r.config.long.start_time)
                short_start_ok = can_short_start(bar_time, self._r.config.short.start_time)
                for label in STRIKE_ORDER:
                    if label not in strike_data:
                        continue
                    strike = self._r.strikes[label]
                    strike_cfg = self._r._get_strike_config(label)
                    if not strike_cfg or not strike_cfg.enabled:
                        continue
                    bar = self._r._build_bar_data(strike, label)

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
                    use_strict = self._r._resolve_use_strict(bar.volume)
                    ce_gain = strike.ce_close - (strike.ce_day_open or 0)
                    pe_gain = strike.pe_close - (strike.pe_day_open or 0)
                    regime_str = self._r._calc_regime_str(strike.close, strike.day_open or 0, ce_gain, pe_gain)
                    mode_str = self._r._calc_mode_str(strike.indicators)
                    t_type = self._r._calc_trade_type(strike.close, strike.day_open or 0, ce_gain, pe_gain, mode_str, strike.indicators.chop or 0)

                    signal = proc_signal(
                        bar=bar, ready=signal_ready, enabled=True,
                        in_session=session_active, use_strict=use_strict,
                        filter_chop=self._r.config.logic.filter_chop,
                        chop_limit=self._r.config.logic.chop_threshold,
                        use_old_logic=self._r.config.logic.use_momentum,
                        use_new_logic=self._r.config.logic.use_trend,
                        use_vwap_reversal=self._r.config.logic.use_vwap_rev,
                        rev_min_size=self._r.config.logic.min_reversal_size,
                        crossover_window=self._r.config.logic.breakdown_window,
                        t_type=t_type, regime=regime_str,
                        vwap_scope_en=self._r.config.logic.restrict_vwap_scope,
                        vwap_scope_me=self._r.config.logic.vwap_scope.is_in_scope(label.value),
                        bars_since_cross=self._r._bars_since_cross.get(label),
                    )
                    logger.debug(
                        f"SIGNAL_SOURCE=BACKFILL | bar_idx={bar_idx} | "
                        f"strike={label.value} | buy={signal.buy} | sell={signal.sell} | "
                        f"trig={signal.trig} | cross={signal.cross_event}"
                    )

                    # Short exit → Short entry → Long exit → Long entry
                    # In Pine, if we are in a position, we check exit. If we exit, we don't enter on the same bar.
                    exited_short = False
                    # Fix B — replay/backfill risk series, resolved exactly like the
                    # live candle path. STR (every golden scenario) -> combined.
                    _bf_risk = resolve_risk_ohlc(
                        strike.active_option_type,
                        combined=(strike.close, strike.high, strike.low),
                        ce=(strike.ce_close, strike.ce_high, strike.ce_low),
                        pe=(strike.pe_close, strike.pe_high, strike.pe_low),
                    )
                    if strike.has_short:
                        exit_result, new_ll, new_sl_safe = check_short_exit(
                            lSig=strike.lSig, ep=strike.ep, ll=strike.ll, sl_safe=strike.sl_safe,
                            bar_open=strike.open, bar_high=strike.high, bar_low=strike.low, bar_close=strike.close,
                            ema=bar.ema, vwma=bar.vwma,
                            fixed_sl=self._r.config.short.fixed_sl, fixed_target=self._r.config.short.fixed_target,
                            disable_sl_en=self._r.config.short.smart_sl_disable, disable_sl_pts=self._r.config.short.smart_sl_points,
                            use_tsl=self._r.config.short.trailing_sl.enabled,
                            tsl_trigger=self._r.config.short.trailing_sl.activation_points,
                            tsl_dist=self._r.config.short.trailing_sl.trailing_distance,
                            use_hard_exit=self._r.config.short.time_exit_enabled,
                            hard_exit_hour=self._r.config.short.time_exit_hour, hard_exit_min=self._r.config.short.time_exit_minute,
                            current_time=bar_time, buy_cond=signal.buy,
                            risk_close=_bf_risk[0], risk_high=_bf_risk[1], risk_low=_bf_risk[2],
                        )
                        strike.ll = new_ll
                        strike.sl_safe = new_sl_safe
                        if exit_result.should_exit:
                            await self._r._execute_exit(label, exit_result, TradeSource.BACKFILL, bar_time)
                            exited_short = True

                    if not exited_short and not strike.has_short and not strike.has_long:
                        scope_ok = self._r.config.short.scope.is_in_scope(label.value) if self._r.config.short.restrict_scope else True
                        _bf_allowed, _bf_reason = can_enter_short(
                            sell_cond=signal.sell, lSig=strike.lSig, lSigLong=strike.lSigLong,
                            cnt_short=strike.cnt_short, short_en=self._r.config.short.enabled,
                            strike_en=strike_cfg.enabled, max_short_trades=resolve_max_trades(self._r.config, label, False),
                            restrict_scope=self._r.config.short.restrict_scope, scope_allowed=scope_ok,
                            in_session=session_active, can_short_start=short_start_ok,
                            day_enabled=self._r.config.short.days.is_enabled(bar_time.weekday()),
                            ignore_logic=self._r.config.short.ignore_logic,
                            forced_entry_used=strike.forced_entry_used,
                        )
                        _bf_te_blocked, _bf_te_reason = (
                            self._r._entry_blocked_by_time_exit("SHORT", bar_time) if _bf_allowed else (False, "")
                        )
                        if _bf_allowed and _bf_te_blocked:
                            logger.info(
                                f"{_bf_te_reason} | side=SHORT(backfill) | strike={label.value} | "
                                f"time={bar_time.strftime('%H:%M:%S')} IST"
                            )
                        elif _bf_allowed:
                            if _bf_reason == "short_entry_ignore_logic":
                                if self._r.config.trading_mode != "replay":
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
                            # Opening Trade Mode: replay-only path (non-replay deferred above).
                            _bf_opening_mode = (
                                self._r.config.short.opening_trade_mode
                                if _bf_reason == "short_entry_ignore_logic" else None
                            )
                            await self._r._execute_entry(label, signal, TradeSource.BACKFILL, bar_time, bar, opening_mode=_bf_opening_mode)

                    exited_long = False
                    if strike.has_long:
                        exit_result, new_hh = check_long_exit(
                            lSigLong=strike.lSigLong, epLong=strike.epLong, hh=strike.hh,
                            bar_open=strike.open, bar_high=strike.high, bar_low=strike.low, bar_close=strike.close,
                            ema=bar.ema, vwap=bar.vwap, vwma=bar.vwma,
                            long_fixed_sl=self._r.config.long.fixed_sl, long_target=self._r.config.long.fixed_target,
                            use_long_tsl=self._r.config.long.trailing_sl.enabled,
                            tsl_long_trigger=self._r.config.long.trailing_sl.activation_points,
                            tsl_long_dist=self._r.config.long.trailing_sl.trailing_distance,
                            use_hard_exit=self._r.config.long.time_exit_enabled,
                            hard_exit_hour=self._r.config.long.time_exit_hour, hard_exit_min=self._r.config.long.time_exit_minute,
                            current_time=bar_time, panic_long=signal.panic_long,
                            risk_close=_bf_risk[0], risk_high=_bf_risk[1], risk_low=_bf_risk[2],
                        )
                        strike.hh = new_hh
                        if exit_result.should_exit:
                            await self._r._execute_exit(label, exit_result, TradeSource.BACKFILL, bar_time)
                            exited_long = True

                    if not exited_long and not strike.has_long and strike.lSig == 0:
                        scope_ok = self._r.config.long.scope.is_in_scope(label.value) if self._r.config.long.restrict_scope else True
                        _bf_long_allowed, _bf_long_reason = can_enter_long(
                            close=strike.close, ema=bar.ema, vwma=bar.vwma, vwap=bar.vwap,
                            adx=strike.indicators.adx if strike.indicators else 0.0,
                            adx_threshold=self._r.config.long.adx_threshold,
                            t_type=t_type, regime=regime_str,
                            lSig=strike.lSig, lSigLong=strike.lSigLong, cnt_long=strike.cnt_long,
                            long_en=self._r.config.long.enabled, strike_en=strike_cfg.enabled,
                            max_long_trades=resolve_max_trades(self._r.config, label, True),
                            restrict_scope=self._r.config.long.restrict_scope, scope_allowed=scope_ok,
                            use_strict_long=self._r.config.long.strict_entry,
                            in_session=session_active, can_long_start=long_start_ok,
                            current_time=bar_time,
                            day_enabled=self._r.config.long.days.is_enabled(bar_time.weekday()),
                            ignore_logic=self._r.config.long.ignore_logic,
                            forced_entry_used=strike.forced_entry_used,
                        )
                        _bf_long_te_blocked, _bf_long_te_reason = (
                            self._r._entry_blocked_by_time_exit("LONG", bar_time) if _bf_long_allowed else (False, "")
                        )
                        if _bf_long_allowed and _bf_long_te_blocked:
                            logger.info(
                                f"{_bf_long_te_reason} | side=LONG(backfill) | strike={label.value} | "
                                f"time={bar_time.strftime('%H:%M:%S')} IST"
                            )
                        elif _bf_long_allowed:
                            if _bf_long_reason == "long_entry_ignore_logic":
                                if self._r.config.trading_mode != "replay":
                                    logger.warning(
                                        f"FORCED_ENTRY_BLOCKED_PRIOR_DAY_TICK [LONG] | strike={label.value} "
                                        f"| bar_time={bar_time.isoformat()} "
                                        f"| reason=backfill_today_bar_deferred_to_tick_loop"
                                    )
                                    continue
                                strike.forced_entry_used = True
                            _bf_long_opening_mode = (
                                self._r.config.long.opening_trade_mode
                                if _bf_long_reason == "long_entry_ignore_logic" else None
                            )
                            await self._r._execute_entry(label, signal, TradeSource.BACKFILL, bar_time, bar, opening_mode=_bf_long_opening_mode)

        self._r.state.is_warming_up = False

        # ── FORENSIC: final state entering live trading ──────────────────────────
        _s3 = self._r.strikes.get(StrikeLabel.S3)
        if _s3 and _s3.indicators:
            _frs2 = _s3.indicators.recursive_state
            _buf2 = self._r._strike_buffers.get(StrikeLabel.S3, [])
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
                for l, s in self._r.strikes.items()
                if s.is_ready
            )
        )

        # Persist bootstrapped state so the offline snapshot's last_session_date
        # (MAX(date) FROM strike_state) reflects this session. Without this, a
        # post-market start backfills today's candles + indicators into memory
        # only, the market-closed guard self-halts, and the offline table
        # snapshot keeps reporting the previous session's date.
        await self._r._persist_bootstrap_strike_state()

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
        for label, strike in self._r.strikes.items():
            buf = self._r._strike_buffers.get(label) or []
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

