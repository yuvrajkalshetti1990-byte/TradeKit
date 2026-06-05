"""
LIVE-7 — Broker order_id + order-state DB transition ownership (SIMULATED).

Proves a live_order can move CREATED → SUBMITTING → SUBMITTED → ACKNOWLEDGED using
a SIMULATED broker response, owning broker_order_id assignment, raw request/response
storage, the event trail, duplicate-id protection, and ambiguous-submit handling —
all WITHOUT contacting Zerodha and WITHOUT creating any fill.

HARD GUARANTEES:
  - No broker call: no Kite SDK / HTTP / place_order / cancel / modify / order-book /
    trade-book / position call is made or imported.
  - No fills: broker_fills is never written here.
  - All state changes go through the LIVE-3 transition guard (update_live_order_status)
    — invalid transitions are blocked + audited, never forced.
  - Not wired into StrategyRunner / Paper / Manual-QTP / routes / readiness.

DB-write-failure invariant (PART D, documented; not executed here):
  If a REAL future submit succeeds at the broker but the DB cannot persist
  broker_order_id, the system MUST enter CRITICAL_RECONCILIATION_REQUIRED, block all
  LIVE entries, and require manual action — never silently proceed. This phase makes
  no broker call, so there is nothing to roll back; the invariant is asserted by test
  (a mid-transition DB failure must NOT leave the order ACKNOWLEDGED).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

# Result/reason codes
BROKER_ORDER_ID_DUPLICATE = "BROKER_ORDER_ID_DUPLICATE"
LIVE_ORDER_NOT_FOUND = "LIVE_ORDER_NOT_FOUND"
INVALID_START_STATE = "INVALID_START_STATE"
TRANSITION_BLOCKED = "TRANSITION_BLOCKED"
CRITICAL_RECONCILIATION_REQUIRED = "CRITICAL_RECONCILIATION_REQUIRED"
RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _get_order(live_order_id: str) -> dict[str, Any] | None:
    from db.database import get_db_connection
    async with get_db_connection() as db:
        async with db.execute("SELECT * FROM live_orders WHERE id = ?", (live_order_id,)) as c:
            row = await c.fetchone()
    return dict(row) if row else None


async def _broker_order_id_in_use(broker_order_id: str, exclude_id: str) -> bool:
    from db.database import get_db_connection
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT COUNT(*) FROM live_orders WHERE broker_order_id = ? AND id != ?",
            (broker_order_id, exclude_id),
        ) as c:
            return (await c.fetchone())[0] > 0


async def record_simulated_broker_submit(
    live_order_id: str,
    simulated_broker_order_id: str,
    simulated_exchange_order_id: str | None = None,
    raw_request: dict[str, Any] | None = None,
    raw_response: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Own the CREATED → SUBMITTING → SUBMITTED → ACKNOWLEDGED lifecycle using a
    SIMULATED broker acknowledgement. No broker call; no fill.

    Returns {accepted, status, brokerOrderId, ...}. On any guard/duplicate failure
    the order is NOT advanced to ACKNOWLEDGED.
    """
    from db.live_models import update_live_order_status, append_live_order_event

    order = await _get_order(live_order_id)
    if order is None:
        return {"accepted": False, "reason": LIVE_ORDER_NOT_FOUND, "sendOrder": False}

    if order.get("status") != "CREATED":
        return {"accepted": False, "reason": INVALID_START_STATE,
                "currentStatus": order.get("status"), "sendOrder": False}

    # ── Idempotency: a broker_order_id must map to exactly one live_order ──
    if await _broker_order_id_in_use(simulated_broker_order_id, live_order_id):
        await append_live_order_event({
            "trade_id": order.get("trade_id"), "live_order_id": live_order_id,
            "broker_order_id": simulated_broker_order_id,
            "event_type": "BROKER_ORDER_ID_DUPLICATE", "old_status": order.get("status"),
            "new_status": order.get("status"), "severity": "ERROR",
            "reason_code": BROKER_ORDER_ID_DUPLICATE,
            "message": f"broker_order_id {simulated_broker_order_id} already assigned to another live_order",
        })
        logger.warning(
            "BROKER_ORDER_ID_DUPLICATE | live_order_id=%s | broker_order_id=%s",
            live_order_id, simulated_broker_order_id,
        )
        return {"accepted": False, "reason": BROKER_ORDER_ID_DUPLICATE,
                "brokerOrderId": None, "sendOrder": False}

    # ── 1) CREATED → SUBMITTING (store/confirm raw request) ──
    r1 = await update_live_order_status(
        live_order_id, "SUBMITTING",
        extra={"raw_request_json": json.dumps(raw_request or {}, default=str),
               "submitted_at": _now_iso()},
        event_meta={"reason_code": "SIMULATED_SUBMIT",
                    "message": "Simulated submit started (no broker call)"},
    )
    if not r1.get("accepted"):
        return {"accepted": False, "reason": TRANSITION_BLOCKED, "detail": r1, "sendOrder": False}

    # ── 2) SUBMITTING → SUBMITTED (apply simulated broker response + ids) ──
    r2 = await update_live_order_status(
        live_order_id, "SUBMITTED",
        extra={
            "broker_order_id": simulated_broker_order_id,
            "broker_exchange_order_id": simulated_exchange_order_id,
            "raw_response_json": json.dumps(raw_response or {}, default=str),
            "broker_status": "SIMULATED_OK",
        },
        event_meta={"reason_code": "SIMULATED_BROKER_ACK",
                    "message": "Simulated broker accepted (no broker call)"},
    )
    if not r2.get("accepted"):
        return {"accepted": False, "reason": TRANSITION_BLOCKED, "detail": r2, "sendOrder": False}

    # ── 3) SUBMITTED → ACKNOWLEDGED ──
    r3 = await update_live_order_status(
        live_order_id, "ACKNOWLEDGED",
        extra={"acknowledged_at": _now_iso()},
        event_meta={"reason_code": "SIMULATED_BROKER_ACK",
                    "message": "Simulated order acknowledged"},
    )
    if not r3.get("accepted"):
        return {"accepted": False, "reason": TRANSITION_BLOCKED, "detail": r3, "sendOrder": False}

    final = await _get_order(live_order_id)
    return {
        "accepted": True,
        "status": final.get("status"),                 # ACKNOWLEDGED
        "brokerOrderId": final.get("broker_order_id"),
        "brokerExchangeOrderId": final.get("broker_exchange_order_id"),
        "filledQty": final.get("filled_qty"),          # 0
        "pendingQty": final.get("pending_qty"),        # == requested_qty
        "avgFillPrice": final.get("avg_fill_price"),   # None
        "lastFillPrice": final.get("last_fill_price"), # None
        "simulated": True,
        "sendOrder": False,
    }


async def mark_live_order_unknown_after_submit_attempt(
    live_order_id: str,
    reason: str,
    raw_request: dict[str, Any] | None = None,
    raw_response: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Model an ambiguous submit (broker timeout / DB-handoff uncertain): move
    CREATED|SUBMITTING → UNKNOWN, flag RECONCILIATION_REQUIRED, audit ORDER_UNKNOWN.
    No broker_order_id is invented; no fill.
    """
    from db.live_models import update_live_order_status

    order = await _get_order(live_order_id)
    if order is None:
        return {"accepted": False, "reason": LIVE_ORDER_NOT_FOUND, "sendOrder": False}
    if order.get("status") not in ("CREATED", "SUBMITTING"):
        return {"accepted": False, "reason": INVALID_START_STATE,
                "currentStatus": order.get("status"), "sendOrder": False}

    r = await update_live_order_status(
        live_order_id, "UNKNOWN",
        extra={
            "reconciliation_status": RECONCILIATION_REQUIRED,
            "reconciliation_reason": reason,
            "raw_request_json": json.dumps(raw_request or {}, default=str),
            "raw_response_json": json.dumps(raw_response or {}, default=str) if raw_response is not None else None,
        },
        event_meta={"severity": "ERROR", "reason_code": reason,
                    "message": f"Ambiguous submit — reconciliation required: {reason}"},
    )
    if not r.get("accepted"):
        return {"accepted": False, "reason": TRANSITION_BLOCKED, "detail": r, "sendOrder": False}

    final = await _get_order(live_order_id)
    logger.warning(
        "LIVE_ORDER_UNKNOWN | live_order_id=%s | reason=%s | reconciliation=%s",
        live_order_id, reason, final.get("reconciliation_status"),
    )
    return {
        "accepted": True,
        "status": final.get("status"),                       # UNKNOWN
        "reconciliationStatus": final.get("reconciliation_status"),
        "reconciliationReason": final.get("reconciliation_reason"),
        "brokerOrderId": final.get("broker_order_id"),       # unchanged (likely None)
        "sendOrder": False,
    }


# ── LIVE-8: simulated broker fill ownership ─────────────────────────────────
INVALID_FILL_QTY = "INVALID_FILL_QTY"
INVALID_FILL_PRICE = "INVALID_FILL_PRICE"
FILL_QTY_EXCEEDS_PENDING = "FILL_QTY_EXCEEDS_PENDING"
BROKER_FILL_DUPLICATE = "BROKER_FILL_DUPLICATE"
BROKER_ORDER_ID_MISSING = "BROKER_ORDER_ID_MISSING"
LIVE_ORDER_NOT_ACKNOWLEDGED = "LIVE_ORDER_NOT_ACKNOWLEDGED"

_FILLABLE_STATES = ("ACKNOWLEDGED", "PARTIALLY_FILLED")


async def _fill_exists(broker_fill_id: str, broker_order_id: str, execution_broker: str) -> bool:
    from db.database import get_db_connection
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT COUNT(*) FROM broker_fills WHERE broker_fill_id = ? AND broker_order_id = ? "
            "AND execution_broker = ?",
            (broker_fill_id, broker_order_id, execution_broker),
        ) as c:
            return (await c.fetchone())[0] > 0


async def _weighted_avg_fill(live_order_id: str) -> tuple[int, float]:
    """Return (total_qty, weighted_avg_price) across all broker_fills for an order."""
    from db.database import get_db_connection
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT fill_qty, fill_price FROM broker_fills WHERE live_order_id = ?",
            (live_order_id,),
        ) as c:
            rows = await c.fetchall()
    total_qty = sum(int(r[0]) for r in rows)
    if total_qty <= 0:
        return 0, 0.0
    notional = sum(int(r[0]) * float(r[1]) for r in rows)
    return total_qty, round(notional / total_qty, 4)


async def record_simulated_broker_fill(
    live_order_id: str,
    broker_fill_id: str,
    fill_qty: int,
    fill_price: float,
    fill_time: Any = None,
    raw_fill: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply a SIMULATED broker fill to an ACKNOWLEDGED/PARTIALLY_FILLED order.

    Inserts a broker_fills row (source=BROKER, broker fill price — NEVER LTP),
    updates filled/pending/avg/last, and transitions to PARTIALLY_FILLED or FILLED
    via the LIVE-3 guard. No broker call; no strategy P&L; no trade open/close.
    """
    from db.live_models import insert_broker_fill, update_live_order_status

    order = await _get_order(live_order_id)
    if order is None:
        return {"accepted": False, "reason": LIVE_ORDER_NOT_FOUND, "sendOrder": False}
    if order.get("status") not in _FILLABLE_STATES:
        return {"accepted": False, "reason": LIVE_ORDER_NOT_ACKNOWLEDGED,
                "currentStatus": order.get("status"), "sendOrder": False}
    broker_order_id = order.get("broker_order_id")
    if not broker_order_id:
        return {"accepted": False, "reason": BROKER_ORDER_ID_MISSING, "sendOrder": False}

    # Validate fill numbers.
    if not isinstance(fill_qty, int) or fill_qty <= 0:
        return {"accepted": False, "reason": INVALID_FILL_QTY, "sendOrder": False}
    try:
        fill_price = float(fill_price)
    except (TypeError, ValueError):
        return {"accepted": False, "reason": INVALID_FILL_PRICE, "sendOrder": False}
    if fill_price <= 0:
        return {"accepted": False, "reason": INVALID_FILL_PRICE, "sendOrder": False}

    requested = int(order.get("requested_qty") or 0)
    already = int(order.get("filled_qty") or 0)
    pending = requested - already
    if fill_qty > pending:
        return {"accepted": False, "reason": FILL_QTY_EXCEEDS_PENDING,
                "pendingQty": pending, "sendOrder": False}

    execution_broker = order.get("execution_broker")
    # Idempotency: a broker_fill_id is unique per (order, broker).
    if await _fill_exists(broker_fill_id, broker_order_id, execution_broker):
        return {"accepted": False, "reason": BROKER_FILL_DUPLICATE,
                "brokerFillId": broker_fill_id, "sendOrder": False}

    # 1) Persist the broker fill (authoritative price; source=BROKER).
    await insert_broker_fill({
        "trade_id": order.get("trade_id"),
        "live_order_id": live_order_id,
        "broker_order_id": broker_order_id,
        "broker_fill_id": broker_fill_id,
        "execution_broker": execution_broker,
        "execution_account_id": order.get("execution_account_id"),
        "broker_symbol": order.get("broker_symbol"),
        "transaction_type": order.get("transaction_type") or order.get("order_side"),
        "fill_qty": fill_qty,
        "fill_price": fill_price,
        "fill_time": fill_time if isinstance(fill_time, str) else (fill_time.isoformat() if fill_time else _now_iso()),
        "source": "BROKER",
        "raw_fill_json": json.dumps(raw_fill or {}, default=str),
    })

    # 2) Recompute aggregates from the broker fills (never from LTP).
    filled_qty, avg_price = await _weighted_avg_fill(live_order_id)
    pending_qty = requested - filled_qty
    new_status = "FILLED" if pending_qty == 0 else "PARTIALLY_FILLED"

    extra: dict[str, Any] = {
        "filled_qty": filled_qty,
        "pending_qty": pending_qty,
        "avg_fill_price": avg_price,
        "last_fill_price": fill_price,
    }
    if new_status == "FILLED":
        extra["filled_at"] = _now_iso()

    r = await update_live_order_status(
        live_order_id, new_status, extra=extra,
        event_meta={
            "reason_code": "SIMULATED_BROKER_FILL",
            "message": f"Simulated broker fill {fill_qty}@{fill_price} -> {new_status}",
            "payload_json": json.dumps({
                "brokerFillId": broker_fill_id, "fillQty": fill_qty,
                "fillPrice": fill_price, "avgFillPrice": avg_price,
                "filledQty": filled_qty, "pendingQty": pending_qty,
            }),
        },
    )
    if not r.get("accepted"):
        return {"accepted": False, "reason": TRANSITION_BLOCKED, "detail": r, "sendOrder": False}

    final = await _get_order(live_order_id)
    return {
        "accepted": True,
        "status": final.get("status"),
        "filledQty": final.get("filled_qty"),
        "pendingQty": final.get("pending_qty"),
        "avgFillPrice": final.get("avg_fill_price"),
        "lastFillPrice": final.get("last_fill_price"),
        "brokerFillId": broker_fill_id,
        "fillSource": "BROKER",
        "simulated": True,
        "sendOrder": False,
    }
