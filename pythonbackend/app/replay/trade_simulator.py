"""
Trade simulator — Phase 5.4 (diagnostic, isolated, NOT trusted).

Generates replay trades for one target day by mirroring the live per-bar
orchestration order (regime -> mode -> trade_type -> proc_signal -> short exit ->
short entry -> long exit -> long entry), reusing the SAME pure engines the live
runner uses (signal_engine.proc_signal, entry_engine.can_enter_*, exit_engine.
check_*_exit). Pure: no StrategyRunner, no DB, no broker, no websocket, no state
mutation beyond local per-strike bookkeeping.

Fill model — SIGNAL_CLOSE only (Phase 5.4):
  entry_price = signal candle close
  exit_price  = signal / time-exit candle close

Honesty constraints (candle OHLC cannot model intra-bar tick fills):
  - Fixed SL / Fixed Target / Trailing SL are DISABLED (tick-authority) — excluded.
    Only candle-authority exits remain: SIGNAL_EXIT, TIME_EXIT (and, for longs,
    STRUCTURE_BREAK / PANIC_EXIT which are candle-close based).
  - No slippage. charges = 0 (placeholder field for later).
  - trusted = False on every trade; this is NOT realistic execution.

Trades are generated for the TARGET date only; warmup bars warm bars_since_cross /
indicators but never open positions.
"""

from __future__ import annotations

from datetime import datetime

from app.replay.models import ReplayTrade, TradeSummary
from app.replay.orchestration import (
    calc_mode_str,
    calc_regime_str,
    calc_trade_type,
    resolve_use_strict,
)
from app.strategy.config import StrategyConfig, resolve_lots, resolve_max_trades
from app.strategy.entry_engine import (
    can_enter_long,
    can_enter_short,
    can_long_start,
    can_short_start,
    is_in_session,
)
from app.strategy.exit_engine import check_long_exit, check_short_exit
from app.strategy.signal_engine import BarData, proc_signal

FILL_MODEL = "SIGNAL_CLOSE"

# Exits excluded because candle OHLC cannot honestly model an intra-bar tick fill.
SIMULATOR_LIMITATIONS = [
    "Fill model = SIGNAL_CLOSE: entry/exit priced at the finalized candle close, not a "
    "broker/tick fill. NOT realistic execution.",
    "Tick-authority exits EXCLUDED: Fixed SL, Fixed Target, Trailing SL, Smart-SL-disable "
    "are disabled (cannot be modelled honestly from candle OHLC without tick data).",
    "Candle-authority exits INCLUDED: SIGNAL_EXIT, TIME_EXIT (short); STRUCTURE_BREAK, "
    "TIME_EXIT, PANIC_EXIT (long).",
    "Forced/timed (ignore_logic) entry uses the CANDLE-path gate at start_time; the live "
    "tick-path exact-second forced entry and its 7s window are NOT modelled.",
    "No slippage modelled. charges = 0 (placeholder field for later).",
    "End-of-day open positions are only auto-closed if config time-exit fired; otherwise "
    "left status=OPEN (no synthetic EOD close).",
    "trade_simulation_trusted = False. Diagnostic P&L only — pending TradingView cross-validation.",
]


def _bar_data(candles: list[dict], rows: list, i: int) -> BarData:
    """Build BarData identically to orchestration.compute_strike_signals."""
    candle = candles[i]
    row = rows[i]
    prev = candles[i - 1] if i > 0 else None
    prev_row = rows[i - 1] if i > 0 else None
    prev2 = candles[i - 2] if i > 1 else None
    prev2_row = rows[i - 2] if i > 1 else None
    return BarData(
        o=float(candle.get("open", 0.0)), c=float(candle.get("close", 0.0)),
        h=float(candle.get("high", 0.0)), l=float(candle.get("low", 0.0)),
        ema=row.ema, vwap=row.vwap, vwma=row.vwma, rsi=row.rsi,
        di_plus=row.plus_di, di_minus=row.minus_di, roc=row.roc, chop=row.chop,
        volume=candle.get("volume"),
        prev_o=float(prev.get("open", 0.0)) if prev else 0.0,
        prev_c=float(prev.get("close", 0.0)) if prev else 0.0,
        prev_ema=prev_row.ema if prev_row else None,
        prev_vwap=prev_row.vwap if prev_row else None,
        prev_vwma=prev_row.vwma if prev_row else None,
        prev2_c=float(prev2.get("close", 0.0)) if prev2 else 0.0,
        prev2_vwap=prev2_row.vwap if prev2_row else None,
    )


def simulate_strike_trades(
    *,
    config: StrategyConfig,
    label: str,
    strike_price: float,
    straddle_candles: list[dict],   # FULL series (warmup + target), index-aligned to rows
    indicator_rows: list,           # list[IndicatorRow]
    target_date: str,
    lot_size: int,
    fill_model: str = FILL_MODEL,
) -> list[ReplayTrade]:
    """Replay the trade lifecycle over the target day; return ReplayTrade list."""
    lg = config.logic
    short_cfg, long_cfg = config.short, config.long
    trades: list[ReplayTrade] = []

    # Per-day signal anchors + carried signal state
    day_open: float | None = None
    ce_day_open: float | None = None
    pe_day_open: float | None = None
    current_day: str | None = None
    bars_since_cross: int | None = None

    # Isolated position state (reset each trading day, mirroring live daily_reset)
    lSig = 0            # -1 short, 0 flat
    lSigLong = 0        # 2 long, 0 flat
    ep: float | None = None
    epLong: float | None = None
    cnt_short = 0
    cnt_long = 0
    forced_entry_used = False
    active: ReplayTrade | None = None
    seq = 0

    def _close(trade: ReplayTrade, exit_price: float, exit_time: str, reason: str) -> None:
        is_short = trade.direction == "SHORT"
        pts = (trade.entry_price - exit_price) if is_short else (exit_price - trade.entry_price)
        gross = pts * trade.lots * lot_size
        trade.exit_time = exit_time
        trade.exit_reason = reason
        trade.exit_price = round(exit_price, 2)
        trade.exit_price_source = fill_model
        trade.points = round(pts, 2)
        trade.gross_pnl = round(gross, 2)
        trade.charges = 0.0
        trade.net_pnl = round(gross - trade.charges, 2)
        trade.status = "CLOSED"

    for i, candle in enumerate(straddle_candles):
        ts = str(candle.get("date", ""))
        day = ts[:10]
        row = indicator_rows[i]

        if day != current_day:
            current_day = day
            day_open = candle.get("open")
            ce_day_open = candle.get("ce_open")
            pe_day_open = candle.get("pe_open")
            # Daily reset of position state (live engine daily_reset). Any open trade
            # from a prior day is left as-is (warmup days never open trades anyway).
            lSig = lSigLong = 0
            ep = epLong = None
            cnt_short = cnt_long = 0
            forced_entry_used = False
            active = None

        close = float(candle.get("close", 0.0))
        ce_close = float(candle.get("ce_close", 0.0))
        pe_close = float(candle.get("pe_close", 0.0))

        ready = (
            close > 0
            and day_open is not None
            and ce_day_open is not None
            and pe_day_open is not None
            and row.ema is not None
            and row.rsi is not None
        )

        ce_gain = ce_close - (ce_day_open or 0)
        pe_gain = pe_close - (pe_day_open or 0)
        regime = calc_regime_str(close, day_open or 0, ce_gain, pe_gain)
        mode = calc_mode_str(row.rsi, row.adx, row.plus_di, row.minus_di)
        t_type = calc_trade_type(close, day_open or 0, ce_gain, pe_gain, mode, row.chop or 0, lg.chop_threshold)
        use_strict = resolve_use_strict(lg.calc_mode.value, candle.get("volume"))

        try:
            dt = datetime.fromisoformat(ts)
        except Exception:
            continue
        in_session = is_in_session(dt)

        bar = _bar_data(straddle_candles, indicator_rows, i)
        sig = proc_signal(
            bar=bar, ready=ready, enabled=True, in_session=in_session, use_strict=use_strict,
            filter_chop=lg.filter_chop, chop_limit=lg.chop_threshold,
            use_old_logic=lg.use_momentum, use_new_logic=lg.use_trend,
            use_vwap_reversal=lg.use_vwap_rev, rev_min_size=lg.min_reversal_size,
            crossover_window=lg.breakdown_window, t_type=t_type, regime=regime,
            vwap_scope_en=lg.restrict_vwap_scope, vwap_scope_me=lg.vwap_scope.is_in_scope(label),
            bars_since_cross=bars_since_cross,
        )

        if sig.cross_event:
            bars_since_cross = 0
        else:
            bars_since_cross = (bars_since_cross + 1) if bars_since_cross is not None else None

        # Trade lifecycle: target date + ready only
        if day != target_date or not ready:
            continue

        short_start_ok = can_short_start(dt, short_cfg.start_time)
        long_start_ok = can_long_start(dt, long_cfg.start_time)

        # 1. Short exit (candle-authority only: SIGNAL_EXIT / TIME_EXIT)
        exited_short = False
        if lSig == -1 and active is not None:
            exit_result, _, _ = check_short_exit(
                lSig=lSig, ep=ep, ll=None, sl_safe=False,
                bar_open=float(candle.get("open", 0.0)), bar_high=float(candle.get("high", 0.0)),
                bar_low=float(candle.get("low", 0.0)), bar_close=close,
                ema=row.ema or 0.0, vwma=row.vwma or 0.0,
                fixed_sl=0.0, fixed_target=0.0, disable_sl_en=False, disable_sl_pts=0.0,
                use_tsl=False, tsl_trigger=0.0, tsl_dist=0.0,
                use_hard_exit=short_cfg.time_exit_enabled,
                hard_exit_hour=short_cfg.time_exit_hour, hard_exit_min=short_cfg.time_exit_minute,
                current_time=dt, buy_cond=sig.buy,
            )
            if exit_result.should_exit:
                # Opening Trade Mode: a CE/PE opening trade settles at its leg's
                # candle close (embeds exist in every synthetic candle); STR keeps
                # the combined close byte-identical. Fallback to combined if the
                # embed is missing (legacy fixture), documented in the impl plan.
                _exit_px = close
                if active.option_type == "CE" and ce_close > 0:
                    _exit_px = ce_close
                elif active.option_type == "PE" and pe_close > 0:
                    _exit_px = pe_close
                _close(active, _exit_px, ts, exit_result.reason)
                lSig = 0
                ep = None
                active = None
                exited_short = True

        # 2. Short entry (no re-entry on the bar we just exited — DIV-013)
        if not exited_short and lSig == 0 and lSigLong == 0:
            scope_ok = short_cfg.scope.is_in_scope(label) if short_cfg.restrict_scope else True
            allowed, reason = can_enter_short(
                sell_cond=sig.sell, lSig=lSig, lSigLong=lSigLong, cnt_short=cnt_short,
                short_en=short_cfg.enabled, strike_en=True,
                max_short_trades=resolve_max_trades(config, label, False),
                restrict_scope=short_cfg.restrict_scope, scope_allowed=scope_ok,
                in_session=in_session, can_short_start=short_start_ok,
                day_enabled=short_cfg.days.is_enabled(dt.weekday()),
                ignore_logic=short_cfg.ignore_logic, forced_entry_used=forced_entry_used,
            )
            if allowed:
                if reason == "short_entry_ignore_logic":
                    forced_entry_used = True
                # Opening Trade Mode (ignore_logic opening entry only): the TRADE may
                # be CE/PE priced from the candle's leg embeds; the decision anchor
                # ep stays on the combined series (audit v2.1 §9 Option A — mirrors
                # live). Missing leg embed → fail-closed skip; latch stays consumed
                # (mirrors live LEG_PRICE_UNAVAILABLE semantics).
                _ot = "STR"
                _entry_px = close
                if reason == "short_entry_ignore_logic":
                    from app.strategy.config import opening_option_type
                    _ot = opening_option_type(short_cfg.opening_trade_mode).value
                    if _ot == "CE":
                        _entry_px = ce_close
                    elif _ot == "PE":
                        _entry_px = pe_close
                    if _ot != "STR" and _entry_px <= 0:
                        continue
                lSig = -1
                ep = close
                cnt_short += 1
                seq += 1
                active = ReplayTrade(
                    trade_id=f"REPLAY_{config.index.value}_{label}_SHORT_{seq:03d}",
                    index=config.index.value, label=label, strike=strike_price,
                    direction="SHORT", trade_type=t_type, entry_time=ts,
                    entry_signal=(sig.trig if reason != "short_entry_ignore_logic" else "IGNORE_LOGIC"),
                    entry_price=round(_entry_px, 2), entry_price_source=fill_model,
                    lots=resolve_lots(config, label, False), lot_size=lot_size, fill_model=fill_model,
                    status="OPEN", trusted=False, option_type=_ot,
                )
                trades.append(active)

        # 3. Long exit (candle-authority: STRUCTURE_BREAK / TIME_EXIT / PANIC_EXIT)
        exited_long = False
        if lSigLong == 2 and active is not None:
            exit_result, _ = check_long_exit(
                lSigLong=lSigLong, epLong=epLong, hh=None,
                bar_open=float(candle.get("open", 0.0)), bar_high=float(candle.get("high", 0.0)),
                bar_low=float(candle.get("low", 0.0)), bar_close=close,
                ema=row.ema or 0.0, vwap=row.vwap or 0.0, vwma=row.vwma or 0.0,
                long_fixed_sl=0.0, long_target=0.0, use_long_tsl=False,
                tsl_long_trigger=0.0, tsl_long_dist=0.0,
                use_hard_exit=long_cfg.time_exit_enabled,
                hard_exit_hour=long_cfg.time_exit_hour, hard_exit_min=long_cfg.time_exit_minute,
                current_time=dt, panic_long=sig.panic_long,
            )
            if exit_result.should_exit:
                # Opening Trade Mode: leg-aware settlement (see short-exit note above).
                _exit_px = close
                if active.option_type == "CE" and ce_close > 0:
                    _exit_px = ce_close
                elif active.option_type == "PE" and pe_close > 0:
                    _exit_px = pe_close
                _close(active, _exit_px, ts, exit_result.reason)
                lSigLong = 0
                epLong = None
                active = None
                exited_long = True

        # 4. Long entry
        if not exited_long and lSigLong == 0 and lSig == 0:
            scope_ok = long_cfg.scope.is_in_scope(label) if long_cfg.restrict_scope else True
            allowed, reason = can_enter_long(
                close=close, ema=row.ema or 0.0, vwma=row.vwma or 0.0, vwap=row.vwap or 0.0,
                adx=row.adx or 0.0, adx_threshold=long_cfg.adx_threshold, t_type=t_type, regime=regime,
                lSig=lSig, lSigLong=lSigLong, cnt_long=cnt_long, long_en=long_cfg.enabled,
                strike_en=True, max_long_trades=resolve_max_trades(config, label, True),
                restrict_scope=long_cfg.restrict_scope, scope_allowed=scope_ok,
                use_strict_long=long_cfg.strict_entry, in_session=in_session,
                can_long_start=long_start_ok, current_time=dt,
                day_enabled=long_cfg.days.is_enabled(dt.weekday()),
                ignore_logic=long_cfg.ignore_logic, forced_entry_used=forced_entry_used,
            )
            if allowed:
                if reason == "long_entry_ignore_logic":
                    forced_entry_used = True
                # Opening Trade Mode: see the short-entry note above (Option A).
                _ot = "STR"
                _entry_px = close
                if reason == "long_entry_ignore_logic":
                    from app.strategy.config import opening_option_type
                    _ot = opening_option_type(long_cfg.opening_trade_mode).value
                    if _ot == "CE":
                        _entry_px = ce_close
                    elif _ot == "PE":
                        _entry_px = pe_close
                    if _ot != "STR" and _entry_px <= 0:
                        continue
                lSigLong = 2
                epLong = close
                cnt_long += 1
                seq += 1
                active = ReplayTrade(
                    trade_id=f"REPLAY_{config.index.value}_{label}_LONG_{seq:03d}",
                    index=config.index.value, label=label, strike=strike_price,
                    direction="LONG", trade_type=t_type, entry_time=ts,
                    entry_signal=(sig.trig if reason != "long_entry_ignore_logic" else "IGNORE_LOGIC"),
                    entry_price=round(_entry_px, 2), entry_price_source=fill_model,
                    lots=resolve_lots(config, label, True), lot_size=lot_size, fill_model=fill_model,
                    status="OPEN", trusted=False, option_type=_ot,
                )
                trades.append(active)

    # End-of-series: any trade still OPEN had no config time-exit fire → leave open with note.
    for t in trades:
        if t.status == "OPEN":
            t.notes = "End-of-day open: config time-exit did not fire and no synthetic EOD close applied."
    return trades


def build_trade_summary(
    *, index: str, date: str, trades: list[ReplayTrade], fill_model: str = FILL_MODEL,
) -> TradeSummary:
    """Aggregate diagnostic trade stats. Only CLOSED trades contribute to P&L/wins."""
    summary = TradeSummary(index=index, date=date, fill_model=fill_model,
                           limitations=list(SIMULATOR_LIMITATIONS))
    closed = [t for t in trades if t.status == "CLOSED"]
    open_t = [t for t in trades if t.status != "CLOSED"]
    summary.total_trades = len(trades)
    summary.open_trades = len(open_t)
    summary.closed_trades = len(closed)
    summary.wins = sum(1 for t in closed if (t.net_pnl or 0.0) > 0)
    summary.losses = sum(1 for t in closed if (t.net_pnl or 0.0) < 0)
    summary.gross_pnl = round(sum(t.gross_pnl or 0.0 for t in closed), 2)
    summary.net_pnl = round(sum(t.net_pnl or 0.0 for t in closed), 2)
    summary.total_points = round(sum(t.points or 0.0 for t in closed), 2)

    by_strike: dict[str, dict] = {}
    for t in trades:
        b = by_strike.setdefault(t.label, {"trades": 0, "closed": 0, "net_pnl": 0.0, "points": 0.0})
        b["trades"] += 1
        if t.status == "CLOSED":
            b["closed"] += 1
            b["net_pnl"] = round(b["net_pnl"] + (t.net_pnl or 0.0), 2)
            b["points"] = round(b["points"] + (t.points or 0.0), 2)
    summary.by_strike = by_strike

    by_dir: dict[str, dict] = {}
    for t in trades:
        b = by_dir.setdefault(t.direction, {"trades": 0, "closed": 0, "net_pnl": 0.0, "points": 0.0})
        b["trades"] += 1
        if t.status == "CLOSED":
            b["closed"] += 1
            b["net_pnl"] = round(b["net_pnl"] + (t.net_pnl or 0.0), 2)
            b["points"] = round(b["points"] + (t.points or 0.0), 2)
    summary.by_direction = by_dir
    return summary
