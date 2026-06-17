"""Broker-confirmed LIVE fill lifecycle + P&L.

``broker_fills`` is the SOLE source of truth for LIVE fill qty/price/time. LTP is
NEVER used. Fills are deduped (broker_trade_id, else broker_order_id + fill_time
+ fill_qty + fill_price) so a re-read / re-poll cannot double-count. Gross P&L is
computed from entry and exit broker fills only. Pure functions + thin DB readers;
no broker call, no mutation.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

STATUS_ACKNOWLEDGED = "ACKNOWLEDGED"
STATUS_PARTIALLY_FILLED = "PARTIALLY_FILLED"
STATUS_FILLED = "FILLED"


def fill_dedupe_key(f: dict[str, Any]) -> str:
    """broker_trade_id when present, else a deterministic composite key."""
    tid = f.get("broker_trade_id") or f.get("broker_fill_id")
    if tid:
        return f"TID:{tid}"
    return (f"COMP:{f.get('broker_order_id')}|{f.get('fill_time')}|"
            f"{f.get('fill_qty')}|{f.get('fill_price')}")


def dedupe_fills(fills: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for f in fills:
        k = fill_dedupe_key(f)
        if k in seen:
            continue
        seen.add(k)
        out.append(f)
    return out


def aggregate_fills(fills: list[dict[str, Any]]) -> dict[str, Any]:
    """Dedupe then qty-weighted aggregate. Returns {qty, avg_price, count}."""
    uniq = dedupe_fills(fills)
    total_qty = 0
    notional = 0.0
    for f in uniq:
        q = int(f.get("fill_qty") or 0)
        p = float(f.get("fill_price") or 0.0)
        total_qty += q
        notional += q * p
    avg = round(notional / total_qty, 4) if total_qty else 0.0
    return {"qty": total_qty, "avg_price": avg, "count": len(uniq)}


def derive_status(requested_qty: int, filled_qty: int) -> str:
    """Map executed quantity to lifecycle status. ACKNOWLEDGED is NOT a fill."""
    if filled_qty <= 0:
        return STATUS_ACKNOWLEDGED
    if filled_qty < requested_qty:
        return STATUS_PARTIALLY_FILLED
    return STATUS_FILLED


def compute_gross_pnl(
    entry_fills: list[dict[str, Any]], exit_fills: list[dict[str, Any]],
    *, entry_side: str,
) -> dict[str, Any]:
    """Gross P&L (no charges) from broker fills only. Long (BUY entry):
    (exit_avg-entry_avg)*matched. Short (SELL entry): (entry_avg-exit_avg)*matched.
    matched = min(entry_qty, exit_qty). Returns dict incl. matched_qty and avgs."""
    e = aggregate_fills(entry_fills)
    x = aggregate_fills(exit_fills)
    matched = min(e["qty"], x["qty"])
    if matched == 0:
        return {"gross_pnl": 0.0, "matched_qty": 0, "entry_avg": e["avg_price"],
                "exit_avg": x["avg_price"], "open_qty": e["qty"] - x["qty"]}
    side = (entry_side or "").upper()
    if side == "BUY":
        pnl = (x["avg_price"] - e["avg_price"]) * matched
    elif side == "SELL":
        pnl = (e["avg_price"] - x["avg_price"]) * matched
    else:
        raise ValueError(f"BAD_ENTRY_SIDE:{entry_side}")
    return {"gross_pnl": round(pnl, 2), "matched_qty": matched,
            "entry_avg": e["avg_price"], "exit_avg": x["avg_price"],
            "open_qty": e["qty"] - x["qty"]}


# ── DB readers (read-only) ───────────────────────────────────────────────────

async def fills_for_order(live_order_id: str) -> list[dict[str, Any]]:
    from db.database import get_db_connection
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM broker_fills WHERE live_order_id = ?", (live_order_id,)
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def live_order_fill_summary(live_order_id: str) -> dict[str, Any]:
    """Broker-confirmed fill summary for one live order (read-only). Drives
    filled_qty / avg_fill_price / status from broker_fills — never LTP."""
    fills = await fills_for_order(live_order_id)
    agg = aggregate_fills(fills)
    from db.database import get_db_connection
    requested = 0
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT requested_qty FROM live_orders WHERE id = ?", (live_order_id,)
        ) as cur:
            row = await cur.fetchone()
            if row is not None:
                requested = int(row[0] or 0)
    pending = max(0, requested - agg["qty"])
    return {"live_order_id": live_order_id, "requested_qty": requested,
            "filled_qty": agg["qty"], "pending_qty": pending,
            "avg_fill_price": agg["avg_price"], "fill_count": agg["count"],
            "status": derive_status(requested, agg["qty"])}


async def live_trade_gross_pnl(entry_live_order_id: str, exit_live_order_id: str,
                               *, entry_side: str) -> dict[str, Any]:
    """Gross P&L from the entry and exit live orders' broker fills (read-only)."""
    entry = await fills_for_order(entry_live_order_id)
    exit_ = await fills_for_order(exit_live_order_id)
    return compute_gross_pnl(entry, exit_, entry_side=entry_side)
