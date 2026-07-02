"""SPEC-3 T2 — pure response-DTO builders for the strategy read endpoints.

Extracted verbatim from app/routes/strategy_routes.py to make the routers thin
(logic out of fat routers; SPEC-3 §6). These functions are PURE: no I/O, no DB,
no runner access, no Fyers calls — they only map already-fetched values onto the
exact API response shape.

Behaviour is contract-gated by:
  - tests/characterization/test_api_contracts.py            (narrow / no-runner)
  - tests/characterization/test_api_contracts_populated.py  (full / registered runner)
  - tests/characterization/test_snapshot_rows.py            (row values)

Field names, rounding (`_r` vs `round`), and the live-vs-last_session
differences (live wraps indicators with `_r` and carries `tickStale`;
last_session passes raw indicator values and omits `tickStale`) are preserved
exactly. Do not "clean up" those asymmetries — they are part of the pinned
contract.
"""
from __future__ import annotations

from typing import Any


def _r(v: float | None, digits: int = 4) -> float | None:
    """Round indicator value for API output (mirror of strategy_routes._r)."""
    if v is None:
        return None
    try:
        return round(float(v), digits)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# /trades — per-row DTO (source==LIVE, today)
# ---------------------------------------------------------------------------
def build_trade_dto(row: dict, is_active: bool) -> dict:
    """Map a DB trade row to the /trades response row. Verbatim extraction."""
    return {
        "tradeId": row["trade_id"],
        "index": row["index_name"],
        "strikeLabel": row["strike_label"],
        "strikePrice": row["strike_price"],
        "direction": row["direction"],
        "optionType": row["option_type"],
        "signalType": row.get("signal_type", "TREND"),
        "entryPrice": round(row["entry_price"] or 0, 2),
        "currentPrice": round(row["current_price"] or 0, 2),
        "exitPrice": round(row["exit_price"], 2) if row["exit_price"] is not None else None,
        "lots": row["lots"],
        "floatingPnl": round(row["floating_pnl"] or 0, 2),
        "realizedPnl": round(row["realized_pnl"] or 0, 2),
        "entryTime": row["entry_time"],
        "exitTime": row["exit_time"],
        "exitReason": row["exit_reason"],
        "active": is_active,
        "slSafe": bool(row["sl_safe"]),
        "trailingSLActive": bool(row["trailing_sl_active"]),
        "trailingSLLevel": round(row["trailing_sl_level"] or 0, 2),
        # BA-3: broker/data ownership metadata (additive; null on pre-BA-3 rows)
        "marketDataProvider": row.get("market_data_provider"),
        "historicalDataProvider": row.get("historical_data_provider"),
        "executionBroker": row.get("execution_broker"),
        "executionAccountId": row.get("execution_account_id"),
        "executionMode": row.get("execution_mode"),
        "executionRole": row.get("execution_role"),
    }


# ---------------------------------------------------------------------------
# /pnl — summary DTO
# ---------------------------------------------------------------------------
def empty_pnl_dto() -> dict:
    """The no-running-engine /pnl data block. Verbatim extraction."""
    return {
        "realizedPnl": 0,
        "floatingPnl": 0,
        "totalPnl": 0,
        "tradeCount": 0,
    }


def build_pnl_dto(account: Any, daily: Any, closed_count: int, active_count: int) -> dict:
    """The populated /pnl data block from account + daily state. Verbatim."""
    return {
        "realizedPnl": round(account.realized_pnl, 2),
        "floatingPnl": round(account.floating_pnl, 2),
        "totalPnl": round(account.total_pnl, 2),
        "tradeCount": closed_count,
        "activeTrades": active_count,
        "daily": {
            "date": daily.date,
            "shortTrades": daily.short_trades,
            "longTrades": daily.long_trades,
            "realizedPnl": round(daily.realized_pnl, 2),
            "floatingPnl": round(daily.floating_pnl, 2),
        },
    }


# ---------------------------------------------------------------------------
# /table-snapshot — per-strike row DTOs
#
# Two builders preserve the (pinned) asymmetry between the live and
# last_session paths: live rounds indicators via _r and carries tickStale;
# last_session passes raw indicator values and omits tickStale.
# ---------------------------------------------------------------------------
def _indicators_live(ind: Any) -> dict:
    """Indicator sub-dict for the live path (rounded via _r). `ind` is an
    IndicatorSnapshot (attribute access)."""
    return {
        "rsi":           _r(ind.rsi),
        "roc":           _r(ind.roc),
        "plusDI":        _r(ind.plus_di),
        "minusDI":       _r(ind.minus_di),
        "adx":           _r(ind.adx),
        "chop":          _r(ind.chop),
        "ema":           _r(ind.ema),
        "vwap":          _r(ind.vwap),
        "vwma":          _r(ind.vwma),
        "supertrend":    _r(ind.supertrend),
        "supertrendDir": ind.supertrend_direction,
    }


def _indicators_last_session(ind: dict) -> dict:
    """Indicator sub-dict for the last_session path (raw values). `ind` is a
    plain dict from the persisted snapshot."""
    return {
        "rsi":           ind.get("rsi"),
        "roc":           ind.get("roc"),
        "plusDI":        ind.get("plusDI"),
        "minusDI":       ind.get("minusDI"),
        "adx":           ind.get("adx"),
        "chop":          ind.get("chop"),
        "ema":           ind.get("ema"),
        "vwap":          ind.get("vwap"),
        "vwma":          ind.get("vwma"),
        "supertrend":    ind.get("supertrend"),
        "supertrendDir": ind.get("supertrendDir"),
    }


def build_strike_row_live(
    *,
    label: str,
    strike: float,
    ltp: float,
    ce_ltp: float,
    pe_ltp: float,
    ce_op: float | None,
    pe_op: float | None,
    has_open: bool,
    day_open_raw: float | None,
    open_reliable: bool,
    day_open_source: Any,
    day_open_timestamp: Any,
    day_open_confirmed: bool,
    day_open_mismatch: bool,
    change: float | None,
    lead: str,
    regime: str,
    ind_reg: str,
    t_mode: str,
    t_type: str,
    is_atm: bool,
    tick_stale: bool,
    ind: Any,
) -> dict:
    """Live per-strike table-snapshot row. Verbatim extraction."""
    return {
        "label":        label,
        "strike":       strike,
        "ltp":          _r(ltp),
        "ce":           _r(ce_ltp),
        "pe":           _r(pe_ltp),
        # LIVE-15 Task 1 — per-leg 09:15 day-open (ce_day_open/pe_day_open); None → UI "--"
        "ceOp":         _r(ce_op) if ce_op is not None else None,
        "peOp":         _r(pe_op) if pe_op is not None else None,
        "open":              _r(day_open_raw) if has_open else None,
        "openReliable":      open_reliable,
        "dayOpenSource":     day_open_source,
        "dayOpenTimestamp":  day_open_timestamp,
        "dayOpenConfirmed":  day_open_confirmed,
        "dayOpenMismatch":   day_open_mismatch,
        "change":            change,
        "lead":     lead,
        "regime":   regime,
        "indReg":   ind_reg,
        "tMode":    t_mode,
        "tType":    t_type,
        "isATM":    is_atm,
        # Phase 1 tick-freshness gate: True when this strike's CE/PE ticks are stale
        # (older than the trade-block threshold) → LTP/P&L below are NOT trusted and
        # the UI should render a pending/STALE state instead of the numeric value.
        "tickStale":         tick_stale,
        "indicators": _indicators_live(ind),
    }


def build_strike_row_last_session(
    *,
    label: str,
    strike: float,
    ltp_val: float,
    ce_close: float,
    pe_close: float,
    ce_op: float | None,
    pe_op: float | None,
    day_open_val: float,
    open_reliable: bool,
    day_open_source: Any,
    day_open_timestamp: Any,
    day_open_confirmed: bool,
    day_open_mismatch: bool,
    change: float | None,
    lead: str,
    regime: str,
    ind_reg: str,
    t_mode: str,
    t_type: str,
    is_atm: bool,
    ind: dict,
) -> dict:
    """last_session per-strike table-snapshot row. Verbatim extraction."""
    return {
        "label":        label,
        "strike":       strike,
        "ltp":          _r(ltp_val),
        "ce":           _r(ce_close),
        "pe":           _r(pe_close),
        # LIVE-15 Task 1 — per-leg 09:15 day-open (ce_day_open/pe_day_open); None → UI "--"
        "ceOp":         _r(ce_op) if ce_op is not None else None,
        "peOp":         _r(pe_op) if pe_op is not None else None,
        "open":             _r(day_open_val) if day_open_val else None,
        "openReliable":     open_reliable,
        "dayOpenSource":    day_open_source,
        "dayOpenTimestamp": day_open_timestamp,
        "dayOpenConfirmed": day_open_confirmed,
        "dayOpenMismatch":  day_open_mismatch,
        "change":           change,
        "lead":    lead,
        "regime":  regime,
        "indReg":  ind_reg,
        "tMode":   t_mode,
        "tType":   t_type,
        "isATM":   is_atm,
        "indicators": _indicators_last_session(ind),
    }
