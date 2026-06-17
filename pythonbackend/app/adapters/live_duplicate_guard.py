"""Phase 9 — Pre-send duplicate-entry / idempotency guard.

A dormant, READ-ONLY (DB SELECT only) check intended to run immediately BEFORE
any future broker submit. It blocks a new live order when:

  1. an order with the same ``correlation_id`` (idempotency key) already exists
     in ANY state  → DUPLICATE_CORRELATION_ID;
  2. a NON-TERMINAL order already exists for the same instrument signature
     (execution_broker + broker_symbol + side)  → DUPLICATE_ACTIVE_INSTRUMENT;
  3. ANY order for this account is UNKNOWN or RECONCILIATION_REQUIRED
     → BLOCKED_UNKNOWN / BLOCKED_RECONCILIATION (must reconcile first).

It performs NO broker call and is NOT wired into StrategyRunner. The future live
submit path will call ``assert_no_duplicate_live_order`` before sending.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# Terminal states cannot conflict with a new order for the same instrument.
_TERMINAL_STATES = frozenset({"FILLED", "REJECTED", "CANCELLED", "EXPIRED"})

ALLOWED = "ALLOWED"
DUPLICATE_CORRELATION_ID = "DUPLICATE_CORRELATION_ID"
DUPLICATE_ACTIVE_INSTRUMENT = "DUPLICATE_ACTIVE_INSTRUMENT"
BLOCKED_UNKNOWN = "BLOCKED_UNKNOWN_ORDER"
BLOCKED_RECONCILIATION = "BLOCKED_RECONCILIATION_REQUIRED"


async def check_no_duplicate_live_order(
    *,
    execution_broker: str,
    broker_symbol: str,
    side: str,
    correlation_id: str | None = None,
    execution_account_id: str | None = None,
) -> dict[str, Any]:
    """Return {"allowed": bool, "reason": str, "conflictingOrderId": str|None}.

    Fail-closed: on any DB error, returns allowed=False (BLOCKED). Read-only.
    """
    from db.database import get_db_connection

    try:
        async with get_db_connection() as db:
            # (1) idempotency: same correlation_id in ANY state blocks.
            if correlation_id:
                async with db.execute(
                    "SELECT id FROM live_orders WHERE correlation_id = ? LIMIT 1",
                    (correlation_id,),
                ) as cur:
                    hit = await cur.fetchone()
                if hit:
                    return _block(DUPLICATE_CORRELATION_ID, hit[0])

            # (2) account-level safety: any UNKNOWN / RECON order blocks new sends.
            acct_clause = ""
            acct_params: tuple[Any, ...] = ()
            if execution_account_id:
                acct_clause = " AND execution_account_id = ?"
                acct_params = (execution_account_id,)
            async with db.execute(
                "SELECT id, status, reconciliation_status FROM live_orders "
                "WHERE (status = 'UNKNOWN' OR status = 'RECONCILIATION_REQUIRED' "
                "       OR reconciliation_status = 'RECONCILIATION_REQUIRED')" + acct_clause,
                acct_params,
            ) as cur:
                blockers = await cur.fetchall()
            for oid, status, recon in blockers:
                if status == "UNKNOWN":
                    return _block(BLOCKED_UNKNOWN, oid)
                return _block(BLOCKED_RECONCILIATION, oid)

            # (3) same instrument + side in a non-terminal state blocks.
            async with db.execute(
                "SELECT id, status FROM live_orders "
                "WHERE execution_broker = ? AND broker_symbol = ? "
                "AND (order_side = ? OR transaction_type = ?)",
                (execution_broker, broker_symbol, side, side),
            ) as cur:
                rows = await cur.fetchall()
            for oid, status in rows:
                if status not in _TERMINAL_STATES:
                    return _block(DUPLICATE_ACTIVE_INSTRUMENT, oid)
    except Exception as exc:  # fail-closed
        logger.warning("DUPLICATE_GUARD_DB_ERROR | %s — failing closed", type(exc).__name__)
        return {"allowed": False, "reason": "DUPLICATE_GUARD_DB_ERROR", "conflictingOrderId": None}

    return {"allowed": True, "reason": ALLOWED, "conflictingOrderId": None}


def _block(reason: str, conflicting_id: str | None) -> dict[str, Any]:
    logger.warning("DUPLICATE_BLOCKED | reason=%s | conflictingOrderId=%s", reason, conflicting_id)
    return {"allowed": False, "reason": reason, "conflictingOrderId": conflicting_id}


class DuplicateLiveOrder(RuntimeError):
    def __init__(self, reason: str, conflicting_id: str | None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.conflicting_order_id = conflicting_id


async def assert_no_duplicate_live_order(**kwargs: Any) -> None:
    """Guard for the future live submit path. Raises DuplicateLiveOrder when a
    duplicate/blocking condition is found."""
    res = await check_no_duplicate_live_order(**kwargs)
    if not res["allowed"]:
        raise DuplicateLiveOrder(res["reason"], res.get("conflictingOrderId"))
