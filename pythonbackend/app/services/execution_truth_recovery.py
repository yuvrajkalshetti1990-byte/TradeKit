"""LIVE-24 (24F) — Broker-truth recovery (consumes recon findings; broker is truth).

``live_reconciliation.reconcile_live_state`` stays DETECT-ONLY. This module is the
SANCTIONED consumer that turns two of its findings into local state so DB truth
converges to the broker:

  * POSITION_BROKER_ORPHAN (broker has a position/order, TradeKit is missing it):
      CREATE the missing TradeKit state — a live_orders row (and, when a broker
      position with qty+avg_price is supplied, a trades row) — with a FRESHLY minted
      ``execution_id`` (the ONE sanctioned generation point outside _live_entry),
      ``source='BROKER_TRUTH_RECOVERY'``, then emit a RECONCILED timeline event.
      Values are COPIED EXACTLY from broker truth; anything the broker does not report
      stays NULL / a documented sentinel — never fabricated.

  * POSITION_LOCAL_ORPHAN (TradeKit trade is active, broker reports nothing):
      mark the local trade ``ORPHANED`` and emit a FAILED execution state + audit log.
      NO broker mutation, ever.

Wired to run from the reconciliation consumption path (not its own timer) and gated
OFF by default (``LIVE_TRUTH_RECOVERY_ENABLED`` env, mirroring the recon runtime gate)
so the dormant detect-only pipeline is unchanged unless an operator enables recovery.
"""
from __future__ import annotations

import logging
import os
import uuid
from typing import Any

logger = logging.getLogger(__name__)

TRUTH_RECOVERY_ENABLED_VAR = "LIVE_TRUTH_RECOVERY_ENABLED"
RECOVERY_SOURCE = "BROKER_TRUTH_RECOVERY"


def is_truth_recovery_enabled() -> bool:
    """Recovery mutates local DB state; default OFF (detect-only pipeline unchanged)."""
    return os.getenv(TRUTH_RECOVERY_ENABLED_VAR, "").strip().lower() == "true"


def _mismatches(report: Any) -> list[dict[str, Any]]:
    if report is None:
        return []
    ms = getattr(report, "mismatches", None)
    if ms is None and isinstance(report, dict):
        ms = report.get("mismatches")
    return list(ms or [])


def _opt_type_from_symbol(sym: str | None) -> str:
    s = str(sym or "").upper()
    if s.endswith("CE"):
        return "CE"
    if s.endswith("PE"):
        return "PE"
    return "UNKNOWN"


async def recover_from_reconciliation(
    report: Any, *,
    broker: str = "ZERODHA", execution_account_id: str | None = None,
    broker_positions: list[dict[str, Any]] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Consume a ReconciliationReport and apply broker-truth recovery.

    ``broker_positions`` (optional) supplies the raw broker net-position rows so a
    BROKER_ORPHAN can adopt a trades row copying qty/avg_price exactly. ``force``
    bypasses the env gate (used by tests). Returns a summary dict. Never raises."""
    if not force and not is_truth_recovery_enabled():
        return {"enabled": False, "broker_orphans": 0, "local_orphans": 0}

    pos_by_symbol = {str(p.get("broker_symbol")): p for p in (broker_positions or [])}
    summary = {"enabled": True, "broker_orphans": 0, "local_orphans": 0,
               "execution_ids": [], "orphaned_trades": []}

    for m in _mismatches(report):
        mtype = m.get("type")
        try:
            if mtype == "POSITION_BROKER_ORPHAN":
                eid = await _recover_broker_orphan(
                    m, broker=broker, execution_account_id=execution_account_id,
                    position=pos_by_symbol.get(str(m.get("brokerSymbol"))))
                if eid:
                    summary["broker_orphans"] += 1
                    summary["execution_ids"].append(eid)
            elif mtype == "POSITION_LOCAL_ORPHAN":
                tid = await _mark_local_orphan(m)
                if tid:
                    summary["local_orphans"] += 1
                    summary["orphaned_trades"].append(tid)
        except Exception as exc:  # noqa: BLE001 — recovery must never crash the recon path
            logger.error("TRUTH_RECOVERY_ERROR | type=%s | symbol=%s | %s",
                         mtype, m.get("brokerSymbol"), type(exc).__name__)
    return summary


async def _recover_broker_orphan(
    mismatch: dict[str, Any], *, broker: str, execution_account_id: str | None,
    position: dict[str, Any] | None,
) -> str | None:
    """Adopt a broker-side position/order that TradeKit is missing. Mints ONE
    execution_id, writes a recovery live_orders row (+ trades row when position detail
    exists), emits RECONCILED. Copies broker truth exactly; unknowns stay NULL."""
    from db.live_models import (
        insert_live_order, insert_recovered_trade, emit_execution_event,
    )
    execution_id = uuid.uuid4().hex
    sym = mismatch.get("brokerSymbol")
    broker_qty = mismatch.get("brokerQty")

    # 1) live_orders recovery row — copy exactly what the broker reported.
    live_order_id = await insert_live_order({
        "execution_broker": broker, "execution_account_id": execution_account_id,
        "broker_symbol": sym,
        "broker_order_id": mismatch.get("brokerOrderId"),
        "requested_qty": broker_qty,
        "filled_qty": broker_qty,
        "execution_id": execution_id,
        "reconciliation_status": "RESOLVED_BROKER_TRUTH",
        "reconciliation_reason": RECOVERY_SOURCE,
        "status": "RECONCILIATION_REQUIRED",
    })

    # 2) trades row — only when we have real broker position detail to copy.
    trade_id = None
    if position is not None:
        net = position.get("net_qty")
        avg = position.get("avg_price")
        trade_id = await insert_recovered_trade({
            "index_name": position.get("index_name"),
            "strike_price": position.get("strike_price"),
            "direction": ("LONG" if (net or 0) > 0 else "SHORT"),
            "option_type": _opt_type_from_symbol(sym),
            "entry_price": avg,
            "lots": abs(int(net or 0)),
            "status": "ACTIVE",
            "execution_id": execution_id,
        })

    await emit_execution_event(execution_id, "RECONCILED", {
        "source": RECOVERY_SOURCE, "broker_symbol": sym, "broker_qty": broker_qty,
        "live_order_id": live_order_id, "trade_id": trade_id,
    })
    logger.warning(
        "TRUTH_RECOVERY_BROKER_ORPHAN_ADOPTED | execution_id=%s | symbol=%s | qty=%s | "
        "live_order=%s | trade=%s | source=%s",
        execution_id, sym, broker_qty, live_order_id, trade_id, RECOVERY_SOURCE)
    return execution_id


async def _mark_local_orphan(mismatch: dict[str, Any]) -> str | None:
    """A local trade is active but the broker reports no position → mark ORPHANED and
    emit a FAILED execution state. NO broker mutation."""
    from db.live_models import (
        find_live_orders_by_symbol, mark_trade_orphaned,
        get_trade_execution_id, emit_execution_event,
    )
    sym = mismatch.get("brokerSymbol")
    orders = await find_live_orders_by_symbol(sym)
    trade_ids = {o.get("trade_id") for o in orders if o.get("trade_id")}
    if not trade_ids:
        logger.warning("TRUTH_RECOVERY_LOCAL_ORPHAN_UNMAPPED | symbol=%s — no live_orders "
                       "trade mapping; operator must resolve", sym)
        return None

    marked = None
    for tid in trade_ids:
        if await mark_trade_orphaned(tid):
            marked = tid
            eid = await get_trade_execution_id(tid) or uuid.uuid4().hex
            await emit_execution_event(eid, "FAILED", {
                "reason": "POSITION_LOCAL_ORPHAN", "trade_id": tid, "broker_symbol": sym,
            }, unique=False)
            logger.critical(
                "TRUTH_RECOVERY_LOCAL_ORPHAN_MARKED | trade=%s | symbol=%s | status=ORPHANED "
                "| execution_state=FAILED | NO broker mutation", tid, sym)
    return marked
