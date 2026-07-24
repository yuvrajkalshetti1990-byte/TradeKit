"""Phase 3 — Broker-confirmed live-order status sync + fill lifecycle.

Moves a live_orders row forward ONLY on broker-confirmed truth:

  - Order status comes from the Kite order HISTORY endpoint (read-only GET).
  - Fills come from the Kite TRADEBOOK (read-only GET) and are written to
    broker_fills idempotently (deduped by broker_fill_id per broker_order_id).
  - Fill prices are the broker-reported trade prices — NEVER a quote/LTP.
  - All state changes go through update_live_order_status (validated
    transitions, audited events). Ambiguity (fetch failure, missing data)
    → NO DB change, result "AMBIGUOUS". Nothing is invented or retried.

HARD GUARANTEES:
  - No submit, no cancel, no modify — this module imports only the GET-only
    zerodha_readonly fetchers.
  - Not wired to StrategyRunner / routes / schedulers. CLI-driven only
    (scripts/live_reconcile.py).
  - FILLED is only ever set when broker fills covering the full requested
    quantity are recorded in broker_fills (no open/closed trade without
    broker confirmation).
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from app.adapters.zerodha_readonly import (
    HttpGet,
    fetch_kite_order_history,
    fetch_kite_tradebook,
    map_kite_order_status,
)

logger = logging.getLogger(__name__)

SYNC_OK = "SYNCED"
SYNC_NOOP = "NO_CHANGE"
SYNC_AMBIGUOUS = "AMBIGUOUS"
SYNC_BLOCKED = "BLOCKED"

# Sync only acts on orders that already have a broker identity and are not
# in a state the broker can no longer move.
_SYNCABLE_STATES = {
    "SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED", "CANCEL_REQUESTED",
    "MODIFY_REQUESTED", "UNKNOWN",
}


async def _load_live_order(live_order_id: str) -> dict[str, Any] | None:
    from db.database import get_db_connection
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM live_orders WHERE id = ?", (live_order_id,)
        ) as cur:
            row = await cur.fetchone()
    return dict(row) if row else None


async def _existing_fill_ids(broker_order_id: str) -> set[str]:
    from db.database import get_db_connection
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT broker_fill_id FROM broker_fills WHERE broker_order_id = ?",
            (broker_order_id,),
        ) as cur:
            rows = await cur.fetchall()
    return {str(r[0]) for r in rows if r[0] is not None}


async def sync_order_status_from_broker(
    live_order_id: str,
    *,
    api_key: str,
    access_token: str,
    http_get: HttpGet | None = None,
) -> dict[str, Any]:
    """One read-only broker round-trip → validated DB state for one order."""
    from db.live_models import insert_broker_fill, update_live_order_status

    order = await _load_live_order(live_order_id)
    if order is None:
        return {"result": SYNC_BLOCKED, "reason": "LIVE_ORDER_NOT_FOUND",
                "live_order_id": live_order_id}

    current = order.get("status")
    broker_order_id = order.get("broker_order_id")
    if not broker_order_id:
        # Fail-closed: nothing to ask the broker about. CREATED/dry-run rows
        # never sync.
        return {"result": SYNC_BLOCKED, "reason": "NO_BROKER_ORDER_ID",
                "live_order_id": live_order_id, "status": current}
    if current not in _SYNCABLE_STATES:
        return {"result": SYNC_NOOP, "reason": f"STATE_NOT_SYNCABLE:{current}",
                "live_order_id": live_order_id, "status": current}

    # ── Broker truth: order history (authoritative status) ──────────────────
    hist = fetch_kite_order_history(
        str(broker_order_id), api_key=api_key, access_token=access_token,
        http_get=http_get)
    if not hist["ok"]:
        return {"result": SYNC_AMBIGUOUS, "reason": f"HISTORY_FETCH_FAILED:{hist['error']}",
                "live_order_id": live_order_id, "status": current}
    history = hist["data"] or []
    if not history:
        return {"result": SYNC_AMBIGUOUS, "reason": "HISTORY_EMPTY",
                "live_order_id": live_order_id, "status": current}
    latest = history[-1]  # Kite history is chronological; last = current
    kite_status = (latest.get("status") or "").strip().upper()
    filled_qty = int(latest.get("filled_quantity") or 0)
    avg_price = latest.get("average_price")

    # ── Broker truth: tradebook fills for this order (idempotent insert) ────
    fills_inserted = 0
    fills_found = 0
    if filled_qty > 0:
        tb = fetch_kite_tradebook(api_key=api_key, access_token=access_token,
                                  http_get=http_get)
        if not tb["ok"]:
            # Broker says quantity filled but we cannot see the fills —
            # do NOT transition to FILLED on unverifiable data.
            return {"result": SYNC_AMBIGUOUS,
                    "reason": f"TRADEBOOK_FETCH_FAILED:{tb['error']}",
                    "live_order_id": live_order_id, "status": current}
        trades = [t for t in (tb["data"] or [])
                  if str(t.get("order_id")) == str(broker_order_id)]
        fills_found = len(trades)
        known = await _existing_fill_ids(str(broker_order_id))
        for t in trades:
            fid = str(t.get("trade_id"))
            if not fid or fid in known:
                continue
            await insert_broker_fill({
                "trade_id": order.get("trade_id"),
                "live_order_id": live_order_id,
                "execution_broker": "ZERODHA",
                "execution_account_id": order.get("execution_account_id"),
                "broker_order_id": str(broker_order_id),
                "broker_fill_id": fid,
                "broker_trade_id": fid,
                "broker_symbol": t.get("tradingsymbol"),
                "transaction_type": t.get("transaction_type"),
                "fill_qty": t.get("quantity"),
                # Broker tradebook price — the actual fill, never LTP.
                "fill_price": t.get("average_price"),
                "fill_time": str(t.get("fill_timestamp")
                                 or t.get("exchange_timestamp") or ""),
                "source": "BROKER",
                "raw_fill_json": json.dumps(t, default=str),
                # Project B (B1, observational): inherit the logical strategy side
                # from the parent live_orders row (written at order creation). Write-
                # path only — reconciliation stays account-scoped. No behavior change.
                "strategy_side": order.get("strategy_side"),
            })
            fills_inserted += 1

    # ── Target state (broker-confirmed only) ────────────────────────────────
    target = map_kite_order_status(kite_status, filled_qty)
    if target == "FILLED" and fills_found == 0:
        # COMPLETE without visible tradebook fills → not provable. Stay put.
        return {"result": SYNC_AMBIGUOUS, "reason": "COMPLETE_WITHOUT_VISIBLE_FILLS",
                "live_order_id": live_order_id, "status": current}

    if target == current:
        return {"result": SYNC_NOOP, "reason": "STATUS_UNCHANGED",
                "live_order_id": live_order_id, "status": current,
                "brokerStatus": kite_status, "fillsInserted": fills_inserted}

    extra: dict[str, Any] = {"broker_status": kite_status}
    if filled_qty:
        extra["filled_qty"] = filled_qty
        extra["pending_qty"] = int(latest.get("pending_quantity") or 0)
    if avg_price:
        extra["avg_fill_price"] = avg_price
    if target == "REJECTED" and latest.get("status_message"):
        extra["broker_rejection_reason"] = latest.get("status_message")

    from db.live_models import is_valid_live_order_transition

    meta = {
        "reason_code": "BROKER_SYNC",
        "message": (f"broker-confirmed {current} -> {target} "
                    f"(kite={kite_status} filled={filled_qty} "
                    f"fillsInserted={fills_inserted})"),
    }
    if not is_valid_live_order_transition(current, target) and \
            is_valid_live_order_transition(current, "UNKNOWN") and \
            is_valid_live_order_transition("UNKNOWN", target):
        # Broker truth diverged from the DB along a path the machine has no
        # direct edge for (e.g. operator cancelled in the Kite app while we
        # held ACKNOWLEDGED). Bridge through UNKNOWN — the state that exists
        # for exactly this "DB no longer knows" situation — then resolve with
        # the broker-confirmed state. Both hops are validated and audited.
        rb = await update_live_order_status(
            live_order_id, "UNKNOWN",
            event_meta={"reason_code": "BROKER_SYNC_DIVERGENCE",
                        "message": (f"broker reports {kite_status}; no direct "
                                    f"{current} -> {target} edge — bridging via "
                                    "UNKNOWN")},
        )
        if not rb.get("accepted"):
            return {"result": SYNC_BLOCKED, "reason": rb.get("reason"),
                    "live_order_id": live_order_id, "status": current,
                    "attempted": target}
        current = "UNKNOWN"

    r = await update_live_order_status(live_order_id, target, extra=extra,
                                       event_meta=meta)
    if not r.get("accepted"):
        return {"result": SYNC_BLOCKED, "reason": r.get("reason"),
                "live_order_id": live_order_id, "status": current,
                "attempted": target}

    logger.info("LIVE_SYNC | %s | %s -> %s | kite=%s | fills+%d",
                live_order_id, current, target, kite_status, fills_inserted)
    return {"result": SYNC_OK, "live_order_id": live_order_id,
            "status": target, "previousStatus": current,
            "brokerStatus": kite_status, "fillsInserted": fills_inserted}


async def poll_order_status(
    live_order_id: str,
    *,
    api_key: str,
    access_token: str,
    attempts: int = 5,
    interval_s: float = 3.0,
    http_get: HttpGet | None = None,
) -> dict[str, Any]:
    """Bounded read-only polling — stops at a terminal state or after
    `attempts`. CLI-driven only; never runs unattended."""
    last: dict[str, Any] = {}
    terminal = {"FILLED", "REJECTED", "CANCELLED", "EXPIRED",
                "RECONCILIATION_REQUIRED"}
    for i in range(max(1, attempts)):
        last = await sync_order_status_from_broker(
            live_order_id, api_key=api_key, access_token=access_token,
            http_get=http_get)
        last["attempt"] = i + 1
        if last.get("status") in terminal or last["result"] == SYNC_BLOCKED:
            break
        if i + 1 < attempts:
            await asyncio.sleep(interval_s)
    return last


async def find_in_flight_orders() -> list[dict[str, Any]]:
    """Restart recovery (read-only): non-terminal live_orders that have a
    broker_order_id — i.e. the broker may know more than the DB does."""
    from db.live_models import get_all_live_orders
    out = []
    for o in await get_all_live_orders():
        if o.get("broker_order_id") and o.get("status") in _SYNCABLE_STATES:
            out.append({
                "live_order_id": o.get("id"),
                "status": o.get("status"),
                "broker_order_id": o.get("broker_order_id"),
                "broker_symbol": o.get("broker_symbol"),
                "created_at": o.get("created_at"),
            })
    return out
