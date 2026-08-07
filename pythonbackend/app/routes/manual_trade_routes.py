"""
Manual PAPER trade routes — fully isolated from the auto strategy engine.

- No broker orders.
- DB-persisted (manual_trades table) — survives backend restart.
- No calls to entry_engine, exit_engine, or strategy_runner state.
- No writes to strategy trades table.
- No updates to StrikeState.banked.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.adapters.paper_adapter import PaperExecutionAdapter
from app.strategy.constants import get_index_config
from app.strategy.strategy_runner import get_runner
from app.strategy.types import IndexType, StrikeLabel

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/manual-trades", tags=["manual-trades"])

# Runner-independent PAPER adapter for the manual-trade close path. The manual
# adapter methods are DB-owned and do NOT touch self._runner, so this instance is
# safe to use even when no runner exists (e.g. LIMIT exit with the engine stopped).
_paper_adapter = PaperExecutionAdapter()

_VALID_LABELS = {sl.value for sl in StrikeLabel}
_VALID_DIRECTIONS = {"LONG", "SHORT"}
_VALID_SOURCES = {"QTP", "ROW"}
_VALID_PRICE_MODES = {"MARKET", "LIMIT", "TRIGGER"}
_VALID_INSTRUMENT_TYPES = {"STRADDLE", "SINGLE_LEG"}
_VALID_LEGS = {"CE", "PE"}


class ManualEntryRequest(BaseModel):
    index: str = "NIFTY"
    label: str
    direction: str
    source: str = "QTP"
    price_mode: str = "MARKET"
    price: float | None = None
    market_protection: bool = False
    lots: int | None = None
    # Instrument identity (QTP-2) — additive. Omitting these keeps the exact
    # legacy STRADDLE (combined CE+PE premium) behavior.
    instrument_type: str = "STRADDLE"
    leg: str | None = None
    symbol: str | None = None


class ManualExitRequest(BaseModel):
    index: str = "NIFTY"
    label: str
    direction: str
    source: str = "QTP"
    price_mode: str = "MARKET"
    price: float | None = None
    market_protection: bool = False
    # Additive (QTP-2). Single-leg exit must go through manual_trade_id (QTP-3);
    # a SINGLE_LEG label+direction exit without an id is rejected.
    instrument_type: str = "STRADDLE"
    # Additive (QTP-3). When provided, closes exactly that one row by id
    # (STRADDLE or SINGLE_LEG). When omitted, legacy label+direction close runs
    # (STRADDLE/legacy rows only — SINGLE_LEG rows are excluded by the DB helper).
    manual_trade_id: str | None = None


def _validate_request(
    index: str, label: str, direction: str, source: str, price_mode: str
) -> tuple[IndexType, str, str, str, str]:
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    label_str = label.upper()
    if label_str not in _VALID_LABELS:
        raise HTTPException(status_code=400, detail=f"Invalid label: {label}. Must be S1–S5.")

    direction_upper = direction.upper()
    if direction_upper not in _VALID_DIRECTIONS:
        raise HTTPException(status_code=400, detail="direction must be LONG or SHORT")

    source_upper = source.upper()
    if source_upper not in _VALID_SOURCES:
        raise HTTPException(status_code=400, detail="source must be QTP or ROW")

    pm = price_mode.upper()
    if pm not in _VALID_PRICE_MODES:
        raise HTTPException(status_code=400, detail="price_mode must be MARKET, LIMIT, or TRIGGER")

    if pm == "TRIGGER":
        raise HTTPException(status_code=400, detail="Trigger price PAPER simulation not implemented yet.")

    return idx, label_str, direction_upper, source_upper, pm


def _is_market_session() -> bool:
    """True only during Mon–Fri 09:15–15:30 IST."""
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    if now.weekday() >= 5:
        return False
    market_open = now.replace(hour=9, minute=15, second=0, microsecond=0)
    market_close = now.replace(hour=15, minute=30, second=0, microsecond=0)
    return market_open <= now <= market_close


def _get_current_ltp(runner: Any, label_str: str) -> float | None:
    """Return current straddle LTP for label from runner strike state. None if unavailable."""
    try:
        sl = StrikeLabel(label_str)
        strike = runner.strikes.get(sl)
        if strike is not None and strike.close and strike.close > 0:
            return float(strike.close)
    except (ValueError, AttributeError):
        pass
    return None


def _get_strike_price(runner: Any, label_str: str) -> float:
    try:
        sl = StrikeLabel(label_str)
        strike = runner.strikes.get(sl)
        if strike is not None:
            return float(strike.strike_price)
    except (ValueError, AttributeError):
        pass
    return 0.0


def _get_leg_ltp(runner: Any, label_str: str, leg: str) -> float | None:
    """Return the single-leg LTP for the strike: CE → strike.ce_close, PE → strike.pe_close.
    None if the strike is missing or the leg price is not yet available (<= 0).
    NEVER returns the combined strike.close — single-leg trades must price off the leg.
    """
    try:
        sl = StrikeLabel(label_str)
        strike = runner.strikes.get(sl)
        if strike is None:
            return None
        leg_price = strike.ce_close if leg == "CE" else strike.pe_close
        if leg_price and leg_price > 0:
            return float(leg_price)
    except (ValueError, AttributeError):
        pass
    return None


def _build_leg_symbol(runner: Any, label_str: str, leg: str) -> str | None:
    """Resolve the exact Fyers CE/PE symbol for the strike from runner config.
    Single source: build_fyers_symbol() — the same builder the WS subscription uses.
    """
    try:
        sl = StrikeLabel(label_str)
        strike = runner.strikes.get(sl)
        if strike is None or not strike.strike_price:
            return None
        from app.strategy.data_engine import build_fyers_symbol
        cfg = runner.config
        return build_fyers_symbol(
            cfg.index.value,
            strike.strike_price,
            leg,
            cfg.expiry_yy,
            cfg.expiry_mm,
            cfg.expiry_dd,
        )
    except (ValueError, AttributeError):
        return None


def _resolve_trade_current_price(runner: Any, trade: dict[str, Any]) -> float | None:
    """Single price resolver for a manual trade's current/exit price (QTP-3).

    STRADDLE (or legacy/missing instrument_type) → combined strike.close.
    SINGLE_LEG CE → strike.ce_close.   SINGLE_LEG PE → strike.pe_close.

    Returns None (fail-closed) if the strike is missing, the leg is invalid, or
    the relevant price is missing/<=0. NEVER falls back to the combined price
    for a SINGLE_LEG trade.
    """
    label_str = trade.get("label")
    if not label_str:
        return None
    instrument_type = (trade.get("instrument_type") or "STRADDLE").upper()

    if instrument_type == "SINGLE_LEG":
        leg = (trade.get("leg") or "").upper()
        if leg not in _VALID_LEGS:
            return None
        return _get_leg_ltp(runner, label_str, leg)

    # STRADDLE / legacy
    return _get_current_ltp(runner, label_str)


@router.post("/entry")
async def create_manual_entry(request: ManualEntryRequest) -> dict[str, Any]:
    """Create a PAPER manual trade entry. No broker order is placed. Persisted to DB."""
    idx, label_str, direction, source, price_mode = _validate_request(
        request.index, request.label, request.direction, request.source, request.price_mode
    )

    if not _is_market_session():
        raise HTTPException(
            status_code=400,
            detail="Manual PAPER entries are allowed only during market hours (Mon–Fri 09:15–15:30 IST).",
        )

    # Emergency Stop is the account-wide entry brake: it freezes NEW entries across
    # strategy, forced and manual/QTP paths, in PAPER and LIVE alike. Fail-closed on a
    # state-read fault, matching ExecutionService._emergency_stopped(). Exits and
    # square-off are NOT gated here — an engaged stop must never trap an open position.
    try:
        from app.services.execution_orchestrator import is_emergency_stopped
        _estop = is_emergency_stopped()
    except Exception:
        _estop = True
    if _estop:
        raise HTTPException(
            status_code=400,
            detail="EMERGENCY_STOP — new entries are frozen (PAPER and LIVE). "
                   "Open positions can still be exited. "
                   "Disengage Emergency Stop from the engine panel to resume entries.",
        )

    from db.manual_models import load_mtm_state
    mtm_state = await load_mtm_state(idx.value)
    _scopes = mtm_state.get("scopes", {})
    _acct_halted = _scopes.get("account", {}).get("halted", False)
    if _acct_halted:
        _reason = _scopes.get("account", {}).get("halt_reason") or "MTM_HALT"
        raise HTTPException(
            status_code=400,
            detail=f"ACCOUNT_MTM_HALTED — all entries blocked for the day. "
                   f"Reason: {_reason}. "
                   f"Reset via POST /api/v1/mtm/reset?scope=account.",
        )

    runner = get_runner(idx)
    if runner is None or not runner.state.engine_running:
        raise HTTPException(
            status_code=400,
            detail="Engine not running — cannot create manual trade. Start the engine first.",
        )

    # Phase 1 tick-freshness gate: block manual/QTP PAPER entries when the selected
    # strike's CE/PE ticks are stale (or the whole feed is all-stale). Same freshness
    # authority as strategy entries — never fill a manual trade on a stale price.
    # Inactive when live data is not armed (warmup/replay) so it never false-blocks.
    _sel_label = next((lbl for lbl in runner.strikes if lbl.value == label_str), None)
    if _sel_label is not None and runner._trading_frozen_for(_sel_label):
        raise HTTPException(
            status_code=409,
            detail=f"TICK_STALE — live tick feed for {label_str} is stale; manual/QTP "
                   f"entry is blocked until fresh ticks return.",
        )

    # --- Instrument identity (QTP-2) ---------------------------------------
    # STRADDLE = legacy combined CE+PE premium model (unchanged).
    # SINGLE_LEG = CE-only or PE-only trade priced off the leg LTP.
    instrument_type = (request.instrument_type or "STRADDLE").upper()
    if instrument_type not in _VALID_INSTRUMENT_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"INVALID_INSTRUMENT_TYPE — must be STRADDLE or SINGLE_LEG (got {request.instrument_type}).",
        )

    leg: str | None = None
    symbol: str | None = None

    if instrument_type == "STRADDLE":
        # Legacy behavior, unchanged. leg/symbol must not be set.
        if request.leg:
            raise HTTPException(
                status_code=400,
                detail="INVALID_LEG — leg must be omitted for STRADDLE.",
            )
        if price_mode == "MARKET":
            entry_price = _get_current_ltp(runner, label_str)
            if entry_price is None:
                raise HTTPException(
                    status_code=400,
                    detail=f"No LTP available for {label_str}. Engine may still be warming up.",
                )
            price_source = "STRADDLE_COMBINED"
        else:  # LIMIT
            if request.price is None or request.price <= 0:
                raise HTTPException(status_code=400, detail="price must be > 0 for LIMIT mode")
            entry_price = request.price
            price_source = "LIMIT"
    else:  # SINGLE_LEG
        if not request.leg:
            raise HTTPException(
                status_code=400,
                detail="LEG_REQUIRED_FOR_SINGLE_LEG — leg (CE or PE) is required for SINGLE_LEG.",
            )
        leg = request.leg.upper()
        if leg not in _VALID_LEGS:
            raise HTTPException(
                status_code=400,
                detail=f"INVALID_LEG — leg must be CE or PE (got {request.leg}).",
            )

        # Resolve the exact broker symbol from runtime strike state/config.
        symbol = _build_leg_symbol(runner, label_str, leg)
        if not symbol:
            raise HTTPException(
                status_code=400,
                detail=f"SINGLE_LEG_PRICE_UNAVAILABLE — cannot resolve {leg} symbol for {label_str} "
                       f"(strike state missing or strike price not seeded).",
            )

        # If the client supplied a symbol, it must match the runtime symbol exactly.
        if request.symbol and request.symbol.upper() != symbol.upper():
            raise HTTPException(
                status_code=400,
                detail=f"SINGLE_LEG_SYMBOL_MISMATCH — provided symbol {request.symbol} "
                       f"does not match runtime {leg} symbol {symbol} for {label_str}.",
            )

        if price_mode == "MARKET":
            entry_price = _get_leg_ltp(runner, label_str, leg)
            if entry_price is None or entry_price <= 0:
                raise HTTPException(
                    status_code=400,
                    detail=f"SINGLE_LEG_PRICE_UNAVAILABLE — no {leg} LTP for {label_str}. "
                           f"Engine may still be warming up.",
                )
            price_source = "CE_LTP" if leg == "CE" else "PE_LTP"
        else:  # LIMIT
            if request.price is None or request.price <= 0:
                raise HTTPException(status_code=400, detail="price must be > 0 for LIMIT mode")
            entry_price = request.price
            price_source = "LIMIT"

    strike_price = _get_strike_price(runner, label_str)
    if request.lots is not None:
        if request.lots <= 0:
            raise HTTPException(status_code=400, detail="lots must be a positive integer")
        lots = request.lots
    else:
        lots = runner.config.long.lots if direction == "LONG" else runner.config.short.lots
    idx_cfg = get_index_config(idx)
    lot_size = idx_cfg.lot_size
    qty = lots * lot_size

    # Persistence + manual_trade_id generation + DB insert are owned by the
    # PaperExecutionAdapter (Phase 5A). The route keeps validation, price
    # selection, the account-MTM halt check, and the response contract.
    adapter_result = await runner.paper_execution_adapter.open_manual_trade(
        index=idx.value,
        label=label_str,
        strike_price=strike_price,
        direction=direction,
        source=source,
        price_mode=price_mode,
        entry_price=entry_price,
        lots=lots,
        lot_size=lot_size,
        qty=qty,
        market_protection=request.market_protection,
        instrument_type=instrument_type,
        leg=leg,
        symbol=symbol,
        price_source=price_source,
    )
    if not adapter_result.accepted:
        raise HTTPException(
            status_code=400,
            detail=adapter_result.message or "Manual PAPER entry rejected.",
        )
    trade = adapter_result.raw

    logger.info(
        "MANUAL_ENTRY | %s | %s | label=%s | inst=%s | leg=%s | price_mode=%s | src=%s | entry=%.2f | qty=%d | source=%s",
        idx.value, direction, label_str, instrument_type, leg or "-",
        price_mode, price_source, entry_price, qty, source,
    )

    return {"status": "success", "data": trade}


@router.post("/exit")
async def exit_manual_trade(request: ManualExitRequest) -> dict[str, Any]:
    """Close ACTIVE PAPER manual trades. Two paths (QTP-3):

    - manual_trade_id provided → close exactly that one row (STRADDLE or SINGLE_LEG),
      priced off its own leg for MARKET exits.
    - manual_trade_id omitted → legacy label+direction close (STRADDLE/legacy rows
      only; SINGLE_LEG rows are never closed this way).
    """
    idx, label_str, direction, source, price_mode = _validate_request(
        request.index, request.label, request.direction, request.source, request.price_mode
    )
    runner = get_runner(idx)
    engine_running = runner is not None and runner.state.engine_running

    # --- ID-based exit (QTP-3) — closes exactly one row -------------------
    if request.manual_trade_id is not None:
        tid = request.manual_trade_id.strip()
        if not tid:
            raise HTTPException(status_code=400, detail="INVALID_MANUAL_TRADE_ID — manual_trade_id is empty.")

        from db.manual_models import get_manual_trade
        trade_row = await get_manual_trade(tid)
        if trade_row is None:
            raise HTTPException(status_code=404, detail=f"MANUAL_TRADE_NOT_FOUND — no manual trade with id {tid}.")
        if trade_row.get("status") != "ACTIVE":
            raise HTTPException(status_code=400, detail=f"MANUAL_TRADE_NOT_ACTIVE — manual trade {tid} is already closed.")

        row_direction = trade_row["direction"]
        if price_mode == "MARKET":
            exit_price: float | None = None
            if engine_running:
                exit_price = _resolve_trade_current_price(runner, trade_row)
            if exit_price is None or exit_price <= 0:
                _leg = trade_row.get("leg") or "-"
                raise HTTPException(
                    status_code=400,
                    detail=f"SINGLE_LEG_PRICE_UNAVAILABLE — no live price for {trade_row.get('label')} "
                           f"(inst={trade_row.get('instrument_type')}, leg={_leg}). Engine must be running for MARKET exit.",
                )
        else:  # LIMIT
            if request.price is None or request.price <= 0:
                raise HTTPException(status_code=400, detail="price must be > 0 for LIMIT mode")
            exit_price = request.price

        exit_reason = "MANUAL_LX" if row_direction == "LONG" else "MANUAL_SX"

        adapter_result = await _paper_adapter.close_manual_trade_by_id(
            manual_trade_id=tid,
            exit_price=exit_price,
            exit_reason=exit_reason,
        )
        if not adapter_result.accepted:
            # NOT_FOUND/NOT_ACTIVE here would be a race; map to 404.
            raise HTTPException(status_code=404, detail=adapter_result.message or "Manual trade could not be closed.")
        closed = adapter_result.raw.get("closed_trades", [])

        logger.info(
            "MANUAL_EXIT_BY_ID | %s | id=%s | inst=%s | leg=%s | dir=%s | exit=%.2f | source=%s",
            idx.value, tid, trade_row.get("instrument_type"), trade_row.get("leg") or "-",
            row_direction, exit_price, source,
        )
        return {"status": "success", "data": {"closed_trades": closed}}

    # --- Legacy label+direction exit — STRADDLE/legacy rows only ----------
    # A SINGLE_LEG request without an id is rejected: single-leg rows must be
    # closed by manual_trade_id so we never close the wrong leg/row.
    if (request.instrument_type or "STRADDLE").upper() == "SINGLE_LEG":
        raise HTTPException(
            status_code=400,
            detail="SINGLE_LEG_EXIT_REQUIRES_ID — single-leg exit must supply manual_trade_id.",
        )

    if price_mode == "MARKET":
        exit_price = None
        if engine_running:
            exit_price = _get_current_ltp(runner, label_str)
        if exit_price is None:
            raise HTTPException(
                status_code=400,
                detail=f"No LTP for {label_str}. Engine must be running for MARKET exit.",
            )
    else:  # LIMIT
        if request.price is None or request.price <= 0:
            raise HTTPException(status_code=400, detail="price must be > 0 for LIMIT mode")
        exit_price = request.price

    exit_reason = "MANUAL_LX" if direction == "LONG" else "MANUAL_SX"

    # close-matching semantics are preserved by the DB helper, which now also
    # excludes SINGLE_LEG rows (QTP-3) so they cannot be closed by label+direction.
    adapter_result = await _paper_adapter.close_matching_manual_trades(
        index=idx.value,
        label=label_str,
        direction=direction,
        exit_price=exit_price,
        exit_reason=exit_reason,
    )
    closed = adapter_result.raw.get("closed_trades", [])

    if not adapter_result.accepted or not closed:
        raise HTTPException(
            status_code=404,
            detail=f"No active {direction} trade found for {label_str}. Nothing to exit.",
        )

    logger.info(
        "MANUAL_EXIT | %s | %s | label=%s | exit=%.2f | count=%d | source=%s",
        idx.value, direction, label_str, exit_price, len(closed), source,
    )

    return {"status": "success", "data": {"closed_trades": closed}}


@router.get("")
async def list_manual_trades(index: str = "NIFTY") -> dict[str, Any]:
    """Return ACTIVE and CLOSED PAPER manual trades from DB. Active trades get live MTM from engine LTP."""
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    from db.manual_models import list_manual_trades as _list_from_db
    active_rows, closed_rows = await _list_from_db(idx.value)

    runner = get_runner(idx)
    engine_running = runner is not None and runner.state.engine_running

    active_out: list[dict[str, Any]] = []
    for trade in active_rows:
        current_price = trade["entry_price"]
        ltp_fresh = False

        if engine_running:
            # QTP-3: SINGLE_LEG CE floats on ce_close, SINGLE_LEG PE on pe_close,
            # STRADDLE/legacy on combined close — via the single resolver.
            ltp = _resolve_trade_current_price(runner, trade)
            if ltp is not None:
                current_price = round(ltp, 2)
                ltp_fresh = True

        qty = trade["qty"]
        entry = trade["entry_price"]
        direction = trade["direction"]
        if direction == "LONG":
            unrealized_pnl = round((current_price - entry) * qty, 2)
        else:
            unrealized_pnl = round((entry - current_price) * qty, 2)

        active_out.append({
            **trade,
            "current_price": current_price,
            "unrealized_pnl": unrealized_pnl,
            "ltp_fresh": ltp_fresh,
        })

    return {"status": "success", "data": {"trades": active_out, "closed_trades": closed_rows}}
