"""
Chart label service — pure chart-label/visual-config builders.

Moved VERBATIM from routes/strategy_routes in Phase 8 (thin routes). The
/chart-data and /candle-debug handlers consume these; no HTTP concerns here.
"""

from __future__ import annotations

import logging
from typing import Any

from datetime import datetime
from zoneinfo import ZoneInfo

_IST = ZoneInfo("Asia/Kolkata")  # same zone object semantics as the route module's _IST

logger = logging.getLogger("app.routes.strategy_routes")


def _snap_to_candle_iso(dt_iso: str, tf_min: int = 3) -> str:
    """Floor a trade timestamp to its tf-minute IST candle-open boundary.

    Example: 10:27:43+05:30 on a 3-min chart → 10:27:00+05:30 (already on grid).
             11:24:53+05:30 → 11:24:00+05:30.
    Matches the candle date format used by lightweight-charts toUnixSec().
    """
    dt = datetime.fromisoformat(dt_iso)
    if dt.tzinfo is None:
        dt = _IST.localize(dt)
    else:
        dt = dt.astimezone(_IST)
    floored_min = (dt.minute // tf_min) * tf_min
    return dt.replace(minute=floored_min, second=0, microsecond=0).isoformat()


def _visuals_from_config(config: Any) -> dict[str, Any]:
    v = config.visuals
    return {
        "showEma20":             v.show_ema20,
        "showVwap":              v.show_vwap,
        "showVwma":              v.show_vwma,
        "showSupertrend":        v.show_supertrend,
        "showMomentumLabels":    v.show_momentum_labels,
        "showDirectionalLabels": v.show_directional_labels,
        "emaLength":             v.ema_period,
        "vwmaLength":            v.vwma_length,
    }


def _build_chart_labels(
    all_snaps: list,
    all_candles: list,
    tail_start_idx: int,
    show_momentum: bool,
    show_directional: bool,
) -> list[dict]:
    """
    Compute chart annotation markers from the full indicator replay.

    Directional labels: Pine-equivalent atmDirState state machine (lines 198-220
    of pinescript_row.pine). State must be advanced over ALL bars so transitions
    in the tail window are correct even when prior state was non-zero.

    Momentum labels: procSignal old_part sell condition (close < ema and rsi < 40
    and DI- > DI+ and roc < 0) and buy condition (close > ema and rsi > 40 and
    DI+ > DI- and roc > 0). showMomentum is undefined in Pine labels; this is the
    closest Pine-equivalent mapping documented in the parity report.
    """
    labels: list[dict] = []

    if not show_momentum and not show_directional:
        return labels

    n = len(all_snaps)

    if show_directional:
        # Pine var int atmDirState = 0 — persists across entire bar history
        atm_dir_state = 0
        for i, s in enumerate(all_snaps):
            di_p = s.plus_di
            di_m = s.minus_di
            rsi = s.rsi
            adx = s.adx
            if any(v is None for v in [di_p, di_m, rsi, adx]):
                continue

            # Pine ta.rising(series, 2): series[0] > series[1] > series[2]
            di_p_rising = (
                i >= 2
                and all_snaps[i - 1].plus_di is not None
                and all_snaps[i - 2].plus_di is not None
                and di_p > all_snaps[i - 1].plus_di > all_snaps[i - 2].plus_di
            )
            di_m_rising = (
                i >= 2
                and all_snaps[i - 1].minus_di is not None
                and all_snaps[i - 2].minus_di is not None
                and di_m > all_snaps[i - 1].minus_di > all_snaps[i - 2].minus_di
            )

            bull_pressure = di_p > di_m and di_p_rising
            bear_pressure = di_m > di_p and di_m_rising

            bull_building = bull_pressure and 45 <= rsi < 55 and adx >= 15
            bear_building = bear_pressure and 45 < rsi <= 55 and adx >= 15
            bull_active   = bull_pressure and rsi >= 55 and adx >= 20
            bear_active   = bear_pressure and rsi <= 45 and adx >= 20

            to_bull_build = bull_building and atm_dir_state != 1
            to_bear_build = bear_building and atm_dir_state != 2
            to_bull_act   = bull_active   and atm_dir_state != 3
            to_bear_act   = bear_active   and atm_dir_state != 4

            in_tail = i >= tail_start_idx
            ts = all_candles[i].get("date") if i < len(all_candles) else None

            if to_bull_build:
                atm_dir_state = 1
                if in_tail and ts:
                    labels.append({"time": ts, "type": "directional", "text": "BULL BUILDING",
                                   "position": "belowBar", "color": "#16a34a80", "shape": "arrowUp"})
            elif to_bear_build:
                atm_dir_state = 2
                if in_tail and ts:
                    labels.append({"time": ts, "type": "directional", "text": "BEAR BUILDING",
                                   "position": "aboveBar", "color": "#dc262680", "shape": "arrowDown"})
            elif to_bull_act:
                atm_dir_state = 3
                if in_tail and ts:
                    labels.append({"time": ts, "type": "directional", "text": "BULL ACTIVE",
                                   "position": "belowBar", "color": "#16a34a", "shape": "arrowUp"})
            elif to_bear_act:
                atm_dir_state = 4
                if in_tail and ts:
                    labels.append({"time": ts, "type": "directional", "text": "BEAR ACTIVE",
                                   "position": "aboveBar", "color": "#dc2626", "shape": "arrowDown"})

    if show_momentum:
        for i in range(tail_start_idx, n):
            s = all_snaps[i]
            ts = all_candles[i].get("date") if i < len(all_candles) else None
            if not ts:
                continue

            ema   = s.ema
            rsi   = s.rsi
            di_p  = s.plus_di
            di_m  = s.minus_di
            roc   = s.roc
            if any(v is None for v in [ema, rsi, di_p, di_m, roc]):
                continue

            c_close = all_candles[i].get("close", 0) or 0

            # Pine procSignal old_part (Simple price, momentum indicators)
            sell_cond = c_close < ema and rsi < 40 and di_m > di_p and roc < 0
            buy_cond  = c_close > ema and rsi > 40 and di_p > di_m and roc > 0

            if sell_cond:
                labels.append({"time": ts, "type": "momentum", "text": "SELL",
                               "position": "aboveBar", "color": "#ef4444", "shape": "arrowDown"})
            elif buy_cond:
                labels.append({"time": ts, "type": "momentum", "text": "BUY",
                               "position": "belowBar", "color": "#3b82f6", "shape": "arrowUp"})

    return labels


def _r(v: float | None, digits: int = 4) -> float | None:
    """Round indicator value for API output."""
    if v is None:
        return None
    try:
        return round(float(v), digits)
    except (TypeError, ValueError):
        return None
