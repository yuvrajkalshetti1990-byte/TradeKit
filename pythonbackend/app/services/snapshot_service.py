"""
Snapshot service — assembles the strike-table snapshot (the single data source
for the frontend strike table; Architecture Law #1).

Moved VERBATIM from routes/strategy_routes.get_table_snapshot in Phase 8
(thin routes): the route now validates + delegates; assembly logic lives here.
Response shape is pinned by tests/characterization (api contracts +
snapshot_rows) — byte-compatible with the pre-move handler.
"""

from __future__ import annotations

import logging
from typing import Any

from app.models.market_model import is_market_open
from app.runtime.registry import get_runner  # runtime-state authority (Phase 3)
from app.strategy.types import IndexType
from datetime import datetime

logger = logging.getLogger("app.routes.strategy_routes")  # keep historical logger name


async def build_table_snapshot(index: str = "NIFTY"):
    from app.strategy.regime_engine import classify_price_regime, classify_ind_reg, classify_trade_type, classify_indicator_regime
    from app.strategy.types import RegimeState
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import asyncio
    from app.services.trade_dto import build_strike_row_live, build_strike_row_last_session
    _now = datetime.now(ZoneInfo("Asia/Kolkata"))

    runner = get_runner(IndexType[index])
    if not runner or not runner.state.engine_running:
        from db.models import load_last_session_snapshot, load_market_data
        from app.strategy.regime_engine import classify_ind_reg, classify_indicator_regime
        from app.strategy.types import IndicatorSnapshot, RegimeState
        last_date, last_rows = await load_last_session_snapshot()
        _last_spot_str = await load_market_data("last_nifty_spot")
        _last_spot_date = await load_market_data("last_nifty_spot_date")
        _last_spot: float | None = float(_last_spot_str) if _last_spot_str else None
        if last_rows:
            rows = []
            for r in last_rows:
                d = r["data"]
                ind = d.get("indicators") or {}
                label = d.get("label", "?")
                ind_reg_str = "--"
                tmode_str = "--"
                ind_regime = RegimeState.WAIT
                if ind.get("rsi") is not None and ind.get("adx") is not None:
                    try:
                        snap = IndicatorSnapshot(
                            rsi=ind.get("rsi"), roc=ind.get("roc"),
                            plus_di=ind.get("plusDI"), minus_di=ind.get("minusDI"),
                            adx=ind.get("adx"), chop=ind.get("chop"),
                            ema=ind.get("ema"), vwap=ind.get("vwap"), vwma=ind.get("vwma"),
                        )
                        ind_reg_str = classify_ind_reg(snap)
                        ind_regime = classify_indicator_regime(snap)
                        tmode_str = "WAIT..." if ind_regime == RegimeState.WAIT else ind_regime.value
                    except Exception:
                        pass
                ce_close    = d.get("ceClose") or 0
                pe_close    = d.get("peClose") or 0
                ce_day_open = d.get("ceDayOpen") or 0
                pe_day_open = d.get("peDayOpen") or 0
                ltp_val     = d.get("close") or 0
                day_open_val = d.get("dayOpen") or 0
                # VALUE VISIBILITY is decoupled from RELIABILITY. Open/Change are shown
                # whenever a day_open value exists, so the column never collapses to "—"
                # after a restart with only a provisional/uncorroborated anchor.
                # openReliable still follows CONFIRMATION (honest flag); day_open_val
                # itself stays presence-based so regime/lead/T.TYPE are unchanged.
                open_reliable = bool(d.get("dayOpenConfirmed", False))
                ce_gain = round(ce_close - ce_day_open, 2) if ce_close and ce_day_open else 0
                pe_gain = round(pe_close - pe_day_open, 2) if pe_close and pe_day_open else 0
                _dom = "CE" if ce_gain >= pe_gain else "PE"
                _sig = "▲" if _dom == "CE" else "▼"
                _dir = "↑" if ltp_val > day_open_val else "↓" if ltp_val < day_open_val else ""
                lead_str = f"{_dom} {_sig} {_dir}".strip()
                regime_val  = classify_price_regime(ltp_val, day_open_val, ce_gain, pe_gain).value
                ttype_str   = classify_trade_type(ind_regime, ind.get("chop"), ltp_val, day_open_val, ce_gain, pe_gain, chop_threshold=runner.config.logic.chop_threshold if runner else 61.8)
                rows.append(build_strike_row_last_session(
                    label=label,
                    strike=r["strike_price"],
                    ltp_val=ltp_val,
                    ce_close=ce_close,
                    pe_close=pe_close,
                    ce_op=d.get("ceDayOpen"),
                    pe_op=d.get("peDayOpen"),
                    day_open_val=day_open_val,
                    open_reliable=open_reliable,
                    day_open_source=d.get("dayOpenSource"),
                    day_open_timestamp=d.get("dayOpenTimestamp"),
                    day_open_confirmed=d.get("dayOpenConfirmed", False),
                    day_open_mismatch=d.get("dayOpenMismatch", False),
                    change=round(ltp_val - day_open_val, 2) if (ltp_val and day_open_val) else None,
                    lead=lead_str,
                    regime=regime_val,
                    ind_reg=ind_reg_str,
                    t_mode=tmode_str,
                    t_type=ttype_str,
                    is_atm=label == "S3",
                    ind=ind,
                ))
            return {
                "status":            "last_session",
                "last_session_date": last_date,
                "data":              {"strikes": rows, "niftySpot": _last_spot, "lastSpotDate": _last_spot_date, "executionMode": "PAPER"},
            }
        return {
            "status": "engine_down",
            "last_snapshot_ts": None,
            "shutdownReason": runner.state.shutdown_reason if runner else None,
            "data": {"niftySpot": _last_spot, "lastSpotDate": _last_spot_date, "executionMode": "PAPER"},
        }

    rows = []
    for label, strike in runner.strikes.items():
        ind = strike.indicators
        sp = strike.strike_price

        ltp    = strike.close
        ce_ltp = strike.ce_close
        pe_ltp = strike.pe_close
        # VALUE VISIBILITY is decoupled from RELIABILITY. The Open/Change values are
        # shown whenever a day_open exists (from any source) — so the column never
        # collapses to "—" after a restart that only has a provisional/uncorroborated
        # anchor. openReliable still follows CONFIRMATION (honest flag); the day_open
        # VALUE feeding regime/T.TYPE/lead stays presence-based (unchanged).
        open_reliable = strike.day_open_confirmed
        day_open = strike.day_open if strike.day_open is not None else 0.0
        _has_open = strike.day_open is not None
        change = round(ltp - day_open, 2) if (_has_open and ltp) else None

        ce_gain = round(ce_ltp - (strike.ce_day_open or 0.0), 2)
        pe_gain = round(pe_ltp - (strike.pe_day_open or 0.0), 2)

        regime_state  = classify_price_regime(ltp, day_open, ce_gain, pe_gain)
        ind_reg_str   = classify_ind_reg(ind)
        ind_regime    = classify_indicator_regime(ind)
        # T.MODE = Pine getMode() output: "BUY CE", "BUY PE", "LONG STR", "SHORT", "WAIT..."
        tmode_str     = "WAIT..." if ind_regime == RegimeState.WAIT else ind_regime.value
        # T.TYPE = Pine calcTType() output: "Buy CE", "Buy PE", "Buy Str", "Sell Str", "NoTrade"
        ttype_str     = classify_trade_type(ind_regime, ind.chop, ltp, day_open, ce_gain, pe_gain, chop_threshold=runner.config.logic.chop_threshold)
        _dom = "CE" if ce_gain >= pe_gain else "PE"
        _sig = "▲" if _dom == "CE" else "▼"
        _dir = "↑" if ltp > day_open else "↓" if ltp < day_open else ""
        lead_str = f"{_dom} {_sig} {_dir}".strip()
        is_atm = (label.value == "S3")

        rows.append(build_strike_row_live(
            label=label.value,
            strike=sp,
            ltp=ltp,
            ce_ltp=ce_ltp,
            pe_ltp=pe_ltp,
            ce_op=strike.ce_day_open,
            pe_op=strike.pe_day_open,
            has_open=_has_open,
            day_open_raw=strike.day_open,
            open_reliable=open_reliable,
            day_open_source=strike.day_open_source,
            day_open_timestamp=strike.day_open_timestamp,
            day_open_confirmed=strike.day_open_confirmed,
            day_open_mismatch=strike.day_open_mismatch,
            change=change,
            lead=lead_str,
            regime=regime_state.value,
            ind_reg=ind_reg_str,
            t_mode=tmode_str,
            t_type=ttype_str,
            is_atm=is_atm,
            tick_stale=bool(getattr(strike, "tick_stale", False)),
            ind=ind,
        ))

    last_bar_ts = runner.state.current_time
    last_recv = runner.state.last_data_received_at
    # dataFreshSec = wall-clock age since the last bar was received, NOT bar open time.
    # Using current_time (bar open time) makes freshness always read ~tf_minutes*60
    # even when the engine is processing bars on schedule.
    data_fresh_sec = round((_now - last_recv).total_seconds()) if last_recv else None

    # Only fetch live price during market hours — no Fyers calls on weekends or after close.
    _market_open = is_market_open()

    nifty_spot: float | None = None
    nifty_change_pct: float | None = None
    banknifty_spot: float | None = None
    banknifty_change_pct: float | None = None
    vix_price: float | None = None
    vix_change_pct: float | None = None
    if _market_open:
        try:
            from app.models import fyers_model as _fm
            if _fm._access_token:
                spot = await asyncio.to_thread(_fm.fetch_nifty_price)
                if spot:
                    nifty_spot = spot.get("price")
                    nifty_change_pct = spot.get("changePercent")
                bn = await asyncio.to_thread(_fm.fetch_market_price, "NSE:NIFTYBANK-INDEX")
                if bn:
                    banknifty_spot = bn.get("price")
                    banknifty_change_pct = bn.get("changePercent")
                vix = await asyncio.to_thread(_fm.fetch_market_price, "NSE:INDIAVIX-INDEX")
                if vix:
                    vix_price = vix.get("price")
                    vix_change_pct = vix.get("changePercent")
        except Exception:
            pass
        if nifty_spot is not None:
            try:
                from datetime import date as _mdate
                from db.models import save_market_data
                await save_market_data("last_nifty_spot", str(nifty_spot))
                await save_market_data("last_nifty_spot_date", _mdate.today().isoformat())
            except Exception:
                pass

    return {
        "status": "success",
        "data": {
            "engineRunning":          runner.state.engine_running,
            # Phase 1 tick-freshness gate: False when any strike holding a position has
            # stale ticks → floating MTM/P&L shown is not tick-fresh. UI must mark it
            # untrusted/STALE. Strategy math is unaffected by this flag.
            "mtmTrusted":             bool(getattr(runner, "mtm_trusted", True)),
            "isWarmingUp":            runner.state.is_warming_up,
            "isReadyForMarket":       runner.state.is_ready_for_market,
            # Phase B4 — split readiness (additive; legacy fields above preserved)
            "marketDataArmed":        bool(getattr(runner, "_market_data_armed", False)),
            "strategyWarmingUp":      bool(runner.state.is_warming_up),
            "strategyWarmupReady":    bool(runner.state.is_ready_for_market),
            "readyForNormalSignals":  bool(
                getattr(runner, "_market_data_armed", False)
                and runner.state.is_ready_for_market
            ),
            # Runtime config scope sync guard (additive). True once start/hot-reload
            # validation proved persisted scope == runtime scope; false fails closed.
            "runtimeConfigScopeValid":  bool(getattr(runner, "_runtime_config_scope_valid", True)),
            "runtimeConfigScopeReason": str(getattr(runner, "_runtime_config_scope_reason", "OK")),
            "barIndex":               runner.state.bar_index,
            "currentTime":            last_bar_ts.isoformat() if last_bar_ts else None,
            "snapshotTs":             _now.isoformat(),
            "lastBarTs":              last_bar_ts.isoformat() if last_bar_ts else None,
            "lastDataReceivedAt":     last_recv.isoformat() if last_recv else None,
            "dataFreshSec":           data_fresh_sec,
            "shutdownReason":         runner.state.shutdown_reason,
            "niftySpot":              nifty_spot,
            "niftyChangePercent":     nifty_change_pct,
            "bankNiftySpot":          banknifty_spot,
            "bankNiftyChangePercent": banknifty_change_pct,
            "vixPrice":               vix_price,
            "vixChangePercent":       vix_change_pct,
            "marketClosed":           not _market_open,
            "strikes":                rows,
            # Backend-authoritative execution mode (default PAPER). LIVE is gate-
            # blocked everywhere; the UI badge must read this, never infer locally.
            "executionMode":          getattr(runner.config, "execution_mode", "PAPER") or "PAPER",
        },
    }
