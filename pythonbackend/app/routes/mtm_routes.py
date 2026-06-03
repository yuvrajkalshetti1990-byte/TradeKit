"""
Account-level MTM trailing-stop — display and config endpoints.

Ownership:
  Evaluation / halt trigger / squareoff → StrategyRunner._evaluate_mtm()  (backend-owned)
  State persistence                     → market_data KV key mtm_state_{index}
  Display                               → GET /api/v1/mtm/summary   (read-only)
  Config mutations                      → POST /api/v1/mtm/config
  Manual reset                          → POST /api/v1/mtm/reset

GET /summary does NOT mutate state and does NOT trigger squareoff.
MTM protection fires from the runner tick loop regardless of browser state.

Scopes:
  account  — combined T.MTM (strategy + manual); blocks all entries on halt
  strategy — strategy trades only; blocks strategy entries on halt
  manual   — manual/QTP trades only; blocks manual entries on halt

PAPER only.  No broker order placement anywhere in this file.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, field_validator

from app.strategy.types import IndexType
from app.strategy.strategy_runner import get_runner

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/mtm", tags=["mtm"])

IST = ZoneInfo("Asia/Kolkata")

_VALID_SCOPES = {"account", "strategy", "manual"}


# ─── P&L helpers ─────────────────────────────────────────────────────────────

async def _get_strategy_pnl(idx: IndexType) -> tuple[float, float, int, int]:
    """Return (realized, floating, active_count, closed_count_today)."""
    runner = get_runner(idx)
    if runner is not None:
        realized = float(getattr(getattr(runner.state, "account", None), "realized_pnl", None) or 0.0)
        floating = float(getattr(getattr(runner.state, "account", None), "floating_pnl", None) or 0.0)
        active_count = sum(1 for t in runner.state.active_trades if getattr(t, "is_active", False))
        closed_count = len(runner.state.active_trades) - active_count  # approximation from in-memory
        return round(realized, 2), round(floating, 2), active_count, 0

    from db.database import get_db_connection
    today = datetime.now(IST).strftime("%Y-%m-%d")
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT COALESCE(SUM(realized_pnl), 0) FROM trades "
            "WHERE index_name = ? AND date = ? AND status = 'CLOSED' AND origin_type = 'SIGNAL'",
            (idx.value, today),
        ) as cursor:
            row = await cursor.fetchone()
            realized = float(row[0]) if row else 0.0
    return round(realized, 2), 0.0, 0, 0


async def _get_manual_pnl(idx: IndexType) -> tuple[float, float, bool, int, int]:
    """Return (realized, floating, price_reliable, active_count, closed_count_today).

    price_reliable=False when any active manual trade has no valid LTP.
    When LTP unavailable, that trade's floating contribution is 0 (not faked).
    """
    from db.manual_models import list_manual_trades as _list_from_db
    from app.strategy.types import StrikeLabel

    active_rows, closed_rows = await _list_from_db(idx.value)
    today = datetime.now(IST).strftime("%Y-%m-%d")

    realized = round(sum(
        float(r.get("realized_pnl") or 0)
        for r in closed_rows
        if (r.get("entry_time") or "")[:10] == today
    ), 2)

    runner = get_runner(idx)
    engine_running = runner is not None and getattr(runner.state, "engine_running", False)

    floating = 0.0
    price_reliable = True
    for trade in active_rows:
        entry = float(trade["entry_price"])
        qty = int(trade["qty"])
        direction = trade["direction"]
        ltp = None
        if engine_running:
            try:
                sl = StrikeLabel(trade["label"])
                strike = runner.strikes.get(sl)
                if strike and strike.close and strike.close > 0:
                    ltp = float(strike.close)
            except (ValueError, AttributeError):
                pass
        if ltp is None:
            price_reliable = False
            continue  # DO NOT fall back to entry_price
        if direction == "SHORT":
            floating += (entry - ltp) * qty
        else:
            floating += (ltp - entry) * qty

    closed_today = sum(1 for r in closed_rows if (r.get("entry_time") or "")[:10] == today)
    return realized, round(floating, 2), price_reliable, len(active_rows), closed_today


def _scope_protection_dict(scope_state: dict, scope_cfg) -> dict[str, Any]:
    return {
        "enabled": scope_cfg.enabled,
        "highestMtm": scope_state.get("highest_mtm", 0.0),
        "activeStop": scope_state.get("active_stop"),
        "halted": scope_state.get("halted", False),
        "haltReason": scope_state.get("halt_reason"),
        "haltTime": scope_state.get("halt_time"),
        "lastTriggerReason": scope_state.get("last_trigger_reason"),
        "lastTriggerTime": scope_state.get("last_trigger_time"),
        "lastSquareoffStatus": scope_state.get("last_squareoff_status", "NONE"),
        "lastSquareoffError": scope_state.get("last_squareoff_error"),
    }


# ─── Endpoints ───────────────────────────────────────────────────────────────

@router.get("/summary")
async def get_mtm_summary(index: str = "NIFTY") -> dict[str, Any]:
    """Read-only scoped MTM snapshot.

    Reflects state last written by StrategyRunner._evaluate_mtm().
    Does NOT mutate state. Does NOT trigger squareoff.
    """
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    from db.manual_models import load_mtm_state
    from app.strategy.config import MtmConfig

    runner = get_runner(idx)
    mtm_cfg: MtmConfig = (
        runner.config.mtm
        if runner is not None and hasattr(runner.config, "mtm")
        else MtmConfig()
    )

    # Prefer runner in-memory (up-to-the-tick), fall back to KV store
    if runner is not None and hasattr(runner, "_mtm_state") and runner._mtm_state.get("session_date"):
        state = runner._mtm_state
    else:
        state = await load_mtm_state(idx.value)

    scopes = state.get("scopes", {})
    acct_state = scopes.get("account", {})
    strat_state = scopes.get("strategy", {})
    man_state = scopes.get("manual", {})

    strategy_realized, strategy_floating, strat_active, _ = await _get_strategy_pnl(idx)
    manual_realized, manual_floating, manual_price_reliable, man_active, man_closed = await _get_manual_pnl(idx)

    strategy_total = round(strategy_realized + strategy_floating, 2)
    manual_total = round(manual_realized + manual_floating, 2)
    account_total = round(strategy_total + manual_total, 2)

    # Strategy price reliability — check active strategy trades
    strategy_price_reliable = True
    if runner is not None:
        for trade in runner.state.active_trades:
            if not getattr(trade, "is_active", False):
                continue
            sl = getattr(trade, "strike_label", None)
            if sl is not None:
                strike = runner.strikes.get(sl)
                if not strike or not strike.close or strike.close <= 0:
                    strategy_price_reliable = False
                    break

    account_price_reliable = strategy_price_reliable and manual_price_reliable

    warnings: list[str] = []
    if not strategy_price_reliable:
        warnings.append("STRATEGY_PRICE_UNRELIABLE")
    if not manual_price_reliable:
        warnings.append("MANUAL_PRICE_UNRELIABLE")
    if acct_state.get("halted"):
        warnings.append(f"ACCOUNT_MTM_HALTED:{acct_state.get('halt_reason', '')}")
    if strat_state.get("halted"):
        warnings.append(f"STRATEGY_MTM_HALTED:{strat_state.get('halt_reason', '')}")
    if man_state.get("halted"):
        warnings.append(f"MANUAL_MTM_HALTED:{man_state.get('halt_reason', '')}")
    _sq_strat = strat_state.get("last_squareoff_status", "NONE")
    _sq_manual = man_state.get("last_squareoff_status", "NONE")
    if _sq_strat in ("PARTIAL_FAILED", "FAILED"):
        warnings.append(f"STRATEGY_MTM_SQUAREOFF_{_sq_strat}:{strat_state.get('last_squareoff_error', '')}")
    if _sq_manual in ("PARTIAL_FAILED", "FAILED"):
        warnings.append(f"MANUAL_MTM_SQUAREOFF_{_sq_manual}:{man_state.get('last_squareoff_error', '')}")

    return {
        "status": "success",
        "data": {
            "index": idx.value,
            "date": datetime.now(IST).strftime("%Y-%m-%d"),
            "executionMode": runner.config.execution_mode if runner else "PAPER",
            "strategy": {
                "realized": strategy_realized,
                "floating": strategy_floating,
                "total": strategy_total,
                "activeCount": strat_active,
                "priceReliable": strategy_price_reliable,
                "protection": _scope_protection_dict(strat_state, mtm_cfg.strategy),
                "savedConfig": {
                    "enabled": mtm_cfg.strategy.enabled,
                    "mtmTarget": mtm_cfg.strategy.mtm_target,
                    "trailTrigger": mtm_cfg.strategy.trail_trigger,
                    "trailJump": mtm_cfg.strategy.trail_jump,
                    "mtmSl": mtm_cfg.strategy.mtm_sl,
                },
            },
            "manual": {
                "realized": manual_realized,
                "floating": manual_floating,
                "total": manual_total,
                "activeCount": man_active,
                "closedCount": man_closed,
                "storage": "DB",
                "restartSafe": True,
                "priceReliable": manual_price_reliable,
                "protection": _scope_protection_dict(man_state, mtm_cfg.manual),
                "savedConfig": {
                    "enabled": mtm_cfg.manual.enabled,
                    "mtmTarget": mtm_cfg.manual.mtm_target,
                    "trailTrigger": mtm_cfg.manual.trail_trigger,
                    "trailJump": mtm_cfg.manual.trail_jump,
                    "mtmSl": mtm_cfg.manual.mtm_sl,
                },
            },
            "account": {
                "realized": round(strategy_realized + manual_realized, 2),
                "floating": round(strategy_floating + manual_floating, 2),
                "totalMtm": account_total,
                "priceReliable": account_price_reliable,
                "protection": _scope_protection_dict(acct_state, mtm_cfg.account),
                "savedConfig": {
                    "enabled": mtm_cfg.account.enabled,
                    "mtmTarget": mtm_cfg.account.mtm_target,
                    "trailTrigger": mtm_cfg.account.trail_trigger,
                    "trailJump": mtm_cfg.account.trail_jump,
                    "mtmSl": mtm_cfg.account.mtm_sl,
                },
            },
            "warnings": warnings,
        },
    }


class MtmConfigRequest(BaseModel):
    index: str = "NIFTY"
    scope: str = "account"
    enabled: bool | None = None
    mtm_target: float | None = None
    trail_trigger: float | None = None
    trail_jump: float | None = None
    mtm_sl: float | None = None

    @field_validator("scope")
    @classmethod
    def _validate_scope(cls, v: str) -> str:
        if v not in _VALID_SCOPES:
            raise ValueError(f"scope must be one of: {', '.join(sorted(_VALID_SCOPES))}")
        return v


@router.post("/config")
async def update_mtm_config(request: MtmConfigRequest) -> dict[str, Any]:
    """Patch MTM config for a specific scope on the live runner and save to disk."""
    try:
        idx = IndexType(request.index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {request.index}")

    runner = get_runner(idx)
    if runner is None:
        raise HTTPException(status_code=404, detail="No runner found for this index. Start the engine first.")

    scope_cfg = getattr(runner.config.mtm, request.scope)
    if request.enabled is not None:
        scope_cfg.enabled = request.enabled
    if request.mtm_target is not None:
        scope_cfg.mtm_target = request.mtm_target
    if request.trail_trigger is not None:
        scope_cfg.trail_trigger = request.trail_trigger
    if request.trail_jump is not None:
        scope_cfg.trail_jump = max(1.0, request.trail_jump)
    if request.mtm_sl is not None:
        scope_cfg.mtm_sl = request.mtm_sl

    runner.config.save_to_disk()
    logger.info(
        "MTM_CONFIG_UPDATED | index=%s | scope=%s | enabled=%s | target=%s | sl=%s",
        idx.value, request.scope, scope_cfg.enabled, scope_cfg.mtm_target, scope_cfg.mtm_sl,
    )

    return {
        "status": "success",
        "data": {
            "scope": request.scope,
            "enabled": scope_cfg.enabled,
            "mtmTarget": scope_cfg.mtm_target,
            "trailTrigger": scope_cfg.trail_trigger,
            "trailJump": scope_cfg.trail_jump,
            "mtmSl": scope_cfg.mtm_sl,
        },
    }


@router.post("/reset")
async def reset_mtm_state(index: str = "NIFTY", scope: str = "all") -> dict[str, Any]:
    """Reset MTM state for a scope — clears halt, peak, active stop, AND saved config.

    scope: "account" | "strategy" | "manual" | "all"
    """
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    if scope not in _VALID_SCOPES and scope != "all":
        raise HTTPException(status_code=400, detail=f"scope must be one of: account, strategy, manual, all")

    from db.manual_models import save_mtm_state, _default_scope_state, load_mtm_state
    from app.strategy.strategy_runner import _make_mtm_default_state
    from app.strategy.config import StrategyConfig

    runner = get_runner(idx)
    scopes_to_reset = list(_VALID_SCOPES) if scope == "all" else [scope]

    if runner is not None:
        current_state = runner._mtm_state
    else:
        current_state = await load_mtm_state(idx.value)

    today = datetime.now(IST).strftime("%Y-%m-%d")
    current_state["session_date"] = today
    if "scopes" not in current_state:
        current_state["scopes"] = {s: _default_scope_state() for s in _VALID_SCOPES}

    for s in scopes_to_reset:
        current_state["scopes"][s] = _default_scope_state()
        if runner is not None:
            runner._mtm_halted[s] = False

    if runner is not None:
        runner._mtm_state = current_state
        runner._mtm_eval_tick = 0

    await save_mtm_state(idx.value, current_state)

    # Also clear saved config for the reset scopes and persist to disk.
    if runner is not None:
        cfg = runner.config
    else:
        try:
            cfg = StrategyConfig.load_from_disk(idx)
        except Exception:
            cfg = None

    if cfg is not None:
        for s in scopes_to_reset:
            scope_cfg = getattr(cfg.mtm, s, None)
            if scope_cfg is not None:
                scope_cfg.mtm_target = None
                scope_cfg.trail_trigger = None
                scope_cfg.trail_jump = None
                scope_cfg.mtm_sl = 0.0
        cfg.save_to_disk()
        logger.info(
            "MTM_CONFIG_CLEARED | index=%s | scopes=%s",
            idx.value, scopes_to_reset,
        )

    logger.info("MTM_STATE_RESET | index=%s | scope=%s", idx.value, scope)
    return {"status": "success", "data": {"reset_scopes": scopes_to_reset, "state": current_state}}
