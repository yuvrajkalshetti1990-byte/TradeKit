"""LIVE-9A — runtime risk enforcement at the broker-mutation boundary.

Turns the EXISTING risk settings (live_risk_config — the same source readiness
reports) into a fail-closed runtime gate evaluated inside submit_live_order BEFORE
any broker send. Creates NO new risk configuration source. Reads runtime risk
state from the EXISTING authorities only:

  - open live orders : scan_in_flight_live_orders()  (DB live_orders)
  - account MTM/realized : runner.state.account.realized_pnl / floating_pnl
                           (the same fields /mtm/summary reads)

Fail-closed: missing/invalid config → RISK_CONFIG_MISSING; any inability to
compute risk state or any exception → RISK_VALIDATION_ERROR. Never raises to the
caller — always returns a verdict (block on error). No broker call, no mutation,
no strategy-state change. Lot size is NOT sourced here (strategy config owns it).
"""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

# Reason codes (returned verbatim to the caller; no hardcoded limit values).
RISK_CONFIG_MISSING = "RISK_CONFIG_MISSING"
RISK_DAILY_MTM_LIMIT_EXCEEDED = "RISK_DAILY_MTM_LIMIT_EXCEEDED"
RISK_DAILY_LOSS_LIMIT_EXCEEDED = "RISK_DAILY_LOSS_LIMIT_EXCEEDED"
RISK_MAX_OPEN_ORDERS_EXCEEDED = "RISK_MAX_OPEN_ORDERS_EXCEEDED"
RISK_MAX_LOTS_PER_ORDER_EXCEEDED = "RISK_MAX_LOTS_PER_ORDER_EXCEEDED"
RISK_VALIDATION_ERROR = "RISK_VALIDATION_ERROR"

# Injectable provider: (straddle_group_id) -> {"mtm", "realized_loss", "open_orders"}
RiskStateProvider = Callable[[str | None], Awaitable[dict[str, Any]]]


async def _default_risk_state(straddle_group_id: str | None) -> dict[str, Any]:
    """Production risk state from EXISTING authorities (no new source).

    open_orders excludes sibling legs of the SAME straddle action (shared
    straddle_group_id) so a two-leg straddle is not self-blocked — identical to the
    submit gate's group-awareness. account MTM/realized are summed across RUNNING
    runners' account state (the /mtm/summary authority). Raises on failure so the
    caller fails closed (RISK_VALIDATION_ERROR)."""
    from app.services.live_lifecycle_runtime import scan_in_flight_live_orders
    summary = await scan_in_flight_live_orders()
    open_orders = sum(
        1 for o in summary["active"]
        if not (straddle_group_id and o.get("straddle_group_id") == straddle_group_id)
    )

    from app.strategy.strategy_runner import get_all_runners
    realized = 0.0
    floating = 0.0
    for r in get_all_runners().values():
        if not getattr(getattr(r, "state", None), "engine_running", False):
            continue
        acct = getattr(r.state, "account", None)
        if acct is None:
            continue
        realized += float(getattr(acct, "realized_pnl", 0.0) or 0.0)
        floating += float(getattr(acct, "floating_pnl", 0.0) or 0.0)
    return {
        "mtm": round(realized + floating, 2),
        "realized_loss": round(max(0.0, -realized), 2),
        "open_orders": int(open_orders),
    }


def _risk_limits() -> dict[str, Any] | None:
    """The enforced limits from the SINGLE risk authority (live_risk_config store).
    Returns None when any required limit is missing/invalid (→ caller blocks
    RISK_CONFIG_MISSING). maxLotsPerOrder is a safety CEILING (LIVE-10B) — the
    strategy lot dropdown remains the execution lot source; this only caps it."""
    from app.services.live_risk_config import get_risk_config
    rc = get_risk_config()
    vals = rc.get("values") or {}
    mtm = vals.get("dailyMtmLimit")
    loss = vals.get("dailyLossLimit")
    mx = vals.get("maxOpenLiveOrders")
    lots = vals.get("maxLotsPerOrder")
    if not (rc.get("dailyMtmLimitConfigured") and rc.get("dailyLossLimitConfigured")
            and rc.get("maxOpenLiveOrdersConfigured") and rc.get("maxLotsPerOrderConfigured")):
        return None
    if mtm is None or loss is None or mx is None or lots is None:
        return None
    return {"dailyMtmLimit": float(mtm), "dailyLossLimit": float(loss),
            "maxOpenLiveOrders": int(mx), "maxLotsPerOrder": int(lots)}


async def evaluate_runtime_risk(
    *, straddle_group_id: str | None = None,
    lots: int | None = None,
    state_provider: RiskStateProvider | None = None,
) -> dict[str, Any]:
    """Fail-closed runtime risk verdict. Returns
    {"blocked": bool, "reason": str|None, "detail": {...}}. Never raises.

    Order of checks: config presence → MTM → daily loss → max open orders. The
    FIRST failing check wins. Any exception while computing state → block with
    RISK_VALIDATION_ERROR."""
    try:
        limits = _risk_limits()
    except Exception as exc:  # config read must never crash the gate
        logger.warning("RISK_CONFIG_READ_ERROR | %s", type(exc).__name__)
        return {"blocked": True, "reason": RISK_VALIDATION_ERROR,
                "detail": {"error": type(exc).__name__}}
    if limits is None:
        return {"blocked": True, "reason": RISK_CONFIG_MISSING, "detail": {}}

    # Lot ceiling (LIVE-10B): strategy lots are the execution source; this caps them.
    # Checked first (cheap, deterministic) — exceeding the ceiling blocks regardless
    # of P&L state. lots None (caller did not supply) → ceiling not applicable.
    if lots is not None and int(lots) > limits["maxLotsPerOrder"]:
        return {"blocked": True, "reason": RISK_MAX_LOTS_PER_ORDER_EXCEEDED,
                "detail": {"lots": int(lots), "maxLotsPerOrder": limits["maxLotsPerOrder"]}}

    provider = state_provider or _default_risk_state
    try:
        state = await provider(straddle_group_id)
        mtm = float(state["mtm"])
        realized_loss = float(state["realized_loss"])
        open_orders = int(state["open_orders"])
    except Exception as exc:  # cannot compute state → fail closed
        logger.warning("RISK_STATE_ERROR | %s", type(exc).__name__)
        return {"blocked": True, "reason": RISK_VALIDATION_ERROR,
                "detail": {"error": type(exc).__name__}}

    detail = {"mtm": mtm, "realizedLoss": realized_loss, "openOrders": open_orders,
              "limits": limits}
    # 1) Daily MTM limit (MTM at or below -limit).
    if mtm <= -limits["dailyMtmLimit"]:
        return {"blocked": True, "reason": RISK_DAILY_MTM_LIMIT_EXCEEDED, "detail": detail}
    # 2) Daily realized-loss limit (loss magnitude at or above limit).
    if realized_loss >= limits["dailyLossLimit"]:
        return {"blocked": True, "reason": RISK_DAILY_LOSS_LIMIT_EXCEEDED, "detail": detail}
    # 3) Max concurrent open live orders.
    if open_orders >= limits["maxOpenLiveOrders"]:
        return {"blocked": True, "reason": RISK_MAX_OPEN_ORDERS_EXCEEDED, "detail": detail}
    return {"blocked": False, "reason": None, "detail": detail}
