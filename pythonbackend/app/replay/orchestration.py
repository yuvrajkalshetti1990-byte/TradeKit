"""
Orchestration parity + signal computation — Phase 5.2.

Two responsibilities, both READ-ONLY and pure:

1. build_orchestration_parity()
   Documents the live per-bar processing order (strategy_runner._process_bar) and
   compares it against what the replay reproduces. The replay reproduces the SIGNAL
   sub-sequence (regime -> mode -> trade_type -> signal -> bars_since_cross); the
   entry/exit/no-reentry steps are intentionally NOT reproduced in Phase 5.2 (no
   trade simulation), so they are reported MISSING -> overall PARTIAL.

2. compute_strike_signals()
   Replays the signal sub-sequence bar-by-bar over a strike's straddle candles +
   their indicator snapshots, mirroring _process_bar lines 633-691 and the
   _calc_regime_str / _resolve_use_strict / _calc_mode_str / _calc_trade_type helpers
   (strategy_runner.py 2938-2994). Pure: no StrategyRunner, no DB, no state mutation
   beyond local bars_since_cross / day_open tracking. Output is EXPERIMENTAL signal
   records — never trusted trades.
"""

from __future__ import annotations

import math

from app.replay.models import OrchestrationParity, OrchestrationStep, SignalRecord
from app.strategy.config import StrategyConfig
from app.strategy.signal_engine import BarData, proc_signal
from app.strategy.entry_engine import is_in_session


# --------------------------------------------------------------------------
# Pure replicas of strategy_runner._calc_* helpers (2938-2994). Logic copied
# verbatim; config values passed as parameters instead of read off self.
# --------------------------------------------------------------------------

def calc_regime_str(close: float, day_open: float, ce_gain: float, pe_gain: float) -> str:
    if close > day_open:
        return "BULLISH" if ce_gain >= pe_gain else "SHORT COV"
    elif close < day_open:
        return "BEARISH" if pe_gain > ce_gain else "DECAY"
    return "SIDEWAYS"


def resolve_use_strict(calc_mode_value: str, volume: float | None) -> bool:
    mode = calc_mode_value.lower()
    if mode == "strict":
        return True
    if mode == "simple":
        return False
    try:
        return volume is not None and math.isfinite(float(volume)) and float(volume) > 0
    except Exception:
        return False


def calc_mode_str(rsi: float | None, adx: float | None, di_p: float | None, di_m: float | None) -> str:
    rsi = rsi or 0
    adx = adx or 0
    di_p = di_p or 0
    di_m = di_m or 0
    if adx < 15:
        return "SHORT"
    if rsi > 50 and di_p > di_m:
        return "BUY CE"
    if rsi < 40 and di_m > di_p:
        return "BUY PE"
    if adx > 20 and 40 <= rsi <= 60:
        return "LONG STR"
    return "SHORT"


def calc_trade_type(
    close: float, day_open: float, ce_gain: float, pe_gain: float, mode: str, chop: float, chop_threshold: float,
) -> str:
    if chop > chop_threshold or mode == "WAIT...":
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


# --------------------------------------------------------------------------
# Orchestration parity step map
# --------------------------------------------------------------------------

def build_orchestration_parity() -> OrchestrationParity:
    """Document live _process_bar order vs replay coverage."""
    # live_order reflects the effective per-bar order in strategy_runner._process_bar:
    #   regime/mode/trade_type (lines 651-653) -> signal (662) -> bars_since_cross (687-691)
    #   -> short exit (698) -> short entry (748) -> long exit (794) -> long entry (after)
    #   no-reentry-same-bar is the `not exited_short` guard at line 748 (DIV-013).
    steps = [
        OrchestrationStep("regime", 1, 1, "MATCH", "calc_regime_str replicated"),
        OrchestrationStep("mode", 2, 2, "MATCH", "calc_mode_str replicated"),
        OrchestrationStep("trade_type", 3, 3, "MATCH", "calc_trade_type replicated"),
        OrchestrationStep("signal", 4, 4, "MATCH", "proc_signal reused (same pure function)"),
        OrchestrationStep("bars_since_cross", 5, 5, "MATCH", "cross_event -> 0 else +1 replicated"),
        OrchestrationStep("short_exit", 6, None, "MISSING", "no trade simulation in Phase 5.2"),
        OrchestrationStep("short_entry", 7, None, "MISSING", "no trade simulation in Phase 5.2"),
        OrchestrationStep("long_exit", 8, None, "MISSING", "no trade simulation in Phase 5.2"),
        OrchestrationStep("long_entry", 9, None, "MISSING", "no trade simulation in Phase 5.2"),
        OrchestrationStep("no_reentry_same_bar", 10, None, "MISSING",
                          "DIV-013 guard; depends on entry/exit steps (Phase 5.3)"),
    ]
    matched = sum(1 for s in steps if s.status == "MATCH")
    if matched == len(steps):
        status = "PASS"
    elif matched == 0:
        status = "FAIL"
    else:
        status = "PARTIAL"
    op = OrchestrationParity(steps=steps, status=status)
    op.notes.append(
        "Signal sub-sequence (regime/mode/trade_type/signal/bars_since_cross) reproduced and "
        "verified MATCH. Entry/exit/no-reentry steps are intentionally not reproduced in Phase "
        "5.2 — they require trade simulation (Phase 5.3). Overall PARTIAL by design."
    )
    return op


# --------------------------------------------------------------------------
# Per-bar signal replay (experimental, not trusted)
# --------------------------------------------------------------------------

def compute_strike_signals(
    *,
    config: StrategyConfig,
    label: str,
    strike_price: float,
    straddle_candles: list[dict],
    indicator_rows: list,  # list[IndicatorRow], index-aligned to straddle_candles
    target_date: str,
) -> list[SignalRecord]:
    """Replay the signal sub-sequence over the full series; return TARGET-date records.

    day_open / ce_day_open / pe_day_open reset on each new trading day (mirrors the live
    daily reset). bars_since_cross carries across the full series so it is warm by target.
    """
    lg = config.logic
    records: list[SignalRecord] = []

    day_open: float | None = None
    ce_day_open: float | None = None
    pe_day_open: float | None = None
    current_day: str | None = None
    bars_since_cross: int | None = None

    for i, candle in enumerate(straddle_candles):
        ts = str(candle.get("date", ""))
        day = ts[:10]
        row = indicator_rows[i]

        # Daily reset of day opens (mirrors live engine)
        if day != current_day:
            current_day = day
            day_open = candle.get("open")
            ce_day_open = candle.get("ce_open")
            pe_day_open = candle.get("pe_open")

        close = float(candle.get("close", 0.0))
        ce_close = float(candle.get("ce_close", 0.0))
        pe_close = float(candle.get("pe_close", 0.0))

        # signal readiness (mirrors _process_bar 633-641)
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

        prev = straddle_candles[i - 1] if i > 0 else None
        prev_row = indicator_rows[i - 1] if i > 0 else None
        prev2 = straddle_candles[i - 2] if i > 1 else None
        prev2_row = indicator_rows[i - 2] if i > 1 else None

        bar = BarData(
            o=float(candle.get("open", 0.0)), c=close,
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

        sig = proc_signal(
            bar=bar,
            ready=ready,
            enabled=True,
            in_session=is_in_session_from_iso(ts),
            use_strict=use_strict,
            filter_chop=lg.filter_chop,
            chop_limit=lg.chop_threshold,
            use_old_logic=lg.use_momentum,
            use_new_logic=lg.use_trend,
            use_vwap_reversal=lg.use_vwap_rev,
            rev_min_size=lg.min_reversal_size,
            crossover_window=lg.breakdown_window,
            t_type=t_type,
            regime=regime,
            vwap_scope_en=lg.restrict_vwap_scope,
            vwap_scope_me=lg.vwap_scope.is_in_scope(label),
            bars_since_cross=bars_since_cross,
        )

        # bars_since_cross update (mirrors _process_bar 687-691)
        if sig.cross_event:
            bars_since_cross = 0
        else:
            bars_since_cross = (bars_since_cross + 1) if bars_since_cross is not None else None

        if day == target_date:
            records.append(SignalRecord(
                timestamp=ts,
                label=label,
                strike_price=strike_price,
                regime=regime if ready else "—",
                trade_type=t_type if ready else "—",
                trig=sig.trig,
                buy=sig.buy,
                sell=sig.sell,
            ))

    return records


def is_in_session_from_iso(ts: str) -> bool:
    """is_in_session() on an ISO timestamp string."""
    from datetime import datetime
    try:
        return is_in_session(datetime.fromisoformat(ts))
    except Exception:
        return False
