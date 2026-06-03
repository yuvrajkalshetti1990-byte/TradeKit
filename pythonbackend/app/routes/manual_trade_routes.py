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


class ManualEntryRequest(BaseModel):
    index: str = "NIFTY"
    label: str
    direction: str
    source: str = "QTP"
    price_mode: str = "MARKET"
    price: float | None = None
    market_protection: bool = False
    lots: int | None = None


class ManualExitRequest(BaseModel):
    index: str = "NIFTY"
    label: str
    direction: str
    source: str = "QTP"
    price_mode: str = "MARKET"
    price: float | None = None
    market_protection: bool = False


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

    if price_mode == "MARKET":
        entry_price = _get_current_ltp(runner, label_str)
        if entry_price is None:
            raise HTTPException(
                status_code=400,
                detail=f"No LTP available for {label_str}. Engine may still be warming up.",
            )
    else:  # LIMIT
        if request.price is None or request.price <= 0:
            raise HTTPException(status_code=400, detail="price must be > 0 for LIMIT mode")
        entry_price = request.price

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
    )
    if not adapter_result.accepted:
        raise HTTPException(
            status_code=400,
            detail=adapter_result.message or "Manual PAPER entry rejected.",
        )
    trade = adapter_result.raw

    logger.info(
        "MANUAL_ENTRY | %s | %s | label=%s | price_mode=%s | entry=%.2f | qty=%d | source=%s",
        idx.value, direction, label_str, price_mode, entry_price, qty, source,
    )

    return {"status": "success", "data": trade}


@router.post("/exit")
async def exit_manual_trade(request: ManualExitRequest) -> dict[str, Any]:
    """Close ACTIVE PAPER manual trades matching index+label+direction. Persisted to DB."""
    idx, label_str, direction, source, price_mode = _validate_request(
        request.index, request.label, request.direction, request.source, request.price_mode
    )

    runner = get_runner(idx)

    if price_mode == "MARKET":
        exit_price: float | None = None
        if runner is not None and runner.state.engine_running:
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

    # Exit timestamp + DB close delegation are owned by the PaperExecutionAdapter
    # (Phase 5B). The route keeps validation, exit-price selection, and exit-reason
    # selection. close-all-matching semantics are preserved by the DB helper.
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
        label_str = trade["label"]
        current_price = trade["entry_price"]
        ltp_fresh = False

        if engine_running:
            ltp = _get_current_ltp(runner, label_str)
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
