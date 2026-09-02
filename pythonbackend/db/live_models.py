"""
LIVE order / fill / reconciliation persistence (LIVE-3).

ADDITIVE STORAGE ONLY. This module defines the schema and read/write primitives
for future LIVE execution truth:

  - broker_fills              — actual broker fills (authoritative LIVE fill price)
  - live_order_events         — append-only audit of every LIVE order state change
  - live_reconciliation_events — DB-vs-broker reconciliation findings

Hard guarantees for LIVE-3:
  - NOTHING here places/cancels/modifies an order or calls any broker API.
  - These helpers are NOT called from StrategyRunner or any trading runtime.
  - The strategy `trades` LIVE columns are migrated in db/database.py (additive).
  - All DDL is idempotent (CREATE TABLE/INDEX IF NOT EXISTS); re-running is safe.

The DDL constants are also imported by db.database.init_db so production gets the
tables on startup. Helper functions import get_db_connection lazily to avoid a
circular import with db.database.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

# ── LIVE schema: moved to db/live_schema.py (Phase 3 — breaks the
# db.database <-> db.live_models cycle). Re-exported here so existing
# importers keep working. db.database.init_db now imports db.live_schema.
from db.live_schema import (  # noqa: F401
    BROKER_FILLS_DDL, LIVE_ORDERS_DDL, LIVE_ORDER_EVENTS_DDL,
    LIVE_RECONCILIATION_EVENTS_DDL, LIVE_RECONCILIATION_STATE_DDL,
    EXECUTION_EVENTS_DDL,
    LIVE_TABLE_DDL, _ADDITIVE_COLUMNS, LIVE_INDEX_DDL,
    _add_missing_columns, apply_live_schema,
)

# ── LIVE order state-transition guard (pure; NOT wired into runtime) ─────────
# Mirrors live_execution_contract.md §2. Used to validate/audit transitions only.
LIVE_ORDER_STATES: frozenset[str] = frozenset({
    "CREATED", "SUBMITTING", "SUBMITTED", "ACKNOWLEDGED", "PARTIALLY_FILLED",
    "FILLED", "REJECTED", "CANCEL_REQUESTED", "CANCELLED", "MODIFY_REQUESTED",
    "EXPIRED", "UNKNOWN", "RECONCILIATION_REQUIRED",
})

# Terminal states have no onward transition (except escalation to RECON, allowed
# from ANY state).
LIVE_ORDER_TRANSITIONS: dict[str, set[str]] = {
    # UNKNOWN reachable from CREATED too: an ambiguous submit attempt may leave us
    # uncertain whether the order ever left CREATED (LIVE-7).
    "CREATED": {"SUBMITTING", "CANCELLED", "UNKNOWN"},
    "SUBMITTING": {"SUBMITTED", "REJECTED", "UNKNOWN"},
    "SUBMITTED": {"ACKNOWLEDGED", "REJECTED", "UNKNOWN"},
    "ACKNOWLEDGED": {"PARTIALLY_FILLED", "FILLED", "REJECTED",
                     "CANCEL_REQUESTED", "MODIFY_REQUESTED", "EXPIRED", "UNKNOWN"},
    "PARTIALLY_FILLED": {"PARTIALLY_FILLED", "FILLED", "CANCEL_REQUESTED",
                         "EXPIRED", "UNKNOWN"},
    "CANCEL_REQUESTED": {"CANCELLED", "PARTIALLY_FILLED", "FILLED", "UNKNOWN"},
    "MODIFY_REQUESTED": {"ACKNOWLEDGED", "REJECTED", "UNKNOWN"},
    "UNKNOWN": {"ACKNOWLEDGED", "PARTIALLY_FILLED", "FILLED", "REJECTED",
                "CANCELLED", "EXPIRED", "RECONCILIATION_REQUIRED"},
    # Terminal states: no onward transition (RECON escalation handled below).
    "FILLED": set(),
    "REJECTED": set(),
    "CANCELLED": set(),
    "EXPIRED": set(),
    "RECONCILIATION_REQUIRED": set(),
}


class InvalidLiveOrderTransition(ValueError):
    """Raised by validate_live_order_transition for a disallowed state change."""


def is_valid_live_order_transition(old: str | None, new: str) -> bool:
    """Pure check. RECONCILIATION_REQUIRED may be entered from ANY known state.
    A None/empty old state only permits CREATED (initial)."""
    if new not in LIVE_ORDER_STATES:
        return False
    if not old:
        return new == "CREATED"
    if old not in LIVE_ORDER_STATES:
        return False
    if new == "RECONCILIATION_REQUIRED":
        return True  # escalation allowed from any state
    return new in LIVE_ORDER_TRANSITIONS.get(old, set())


def validate_live_order_transition(old: str | None, new: str) -> None:
    if not is_valid_live_order_transition(old, new):
        raise InvalidLiveOrderTransition(f"INVALID_TRANSITION {old} -> {new}")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def ensure_live_order_tables() -> None:
    """Idempotently create/upgrade the LIVE order/fill/event tables + indexes.

    Safe to call repeatedly. Imports get_db_connection lazily to avoid a circular
    import with db.database.
    """
    from db.database import get_db_connection

    async with get_db_connection() as db:
        await apply_live_schema(db)
        await db.commit()


# ── Write primitives (NOT wired into any trading runtime) ───────────────────
async def insert_broker_fill(fill: dict[str, Any]) -> str:
    """Insert one broker fill row. Returns the row id. LIVE fill records must use
    source='BROKER'; never an LTP-derived price (see live_execution_contract.md §4)."""
    from db.database import get_db_connection

    row_id = fill.get("id") or uuid4().hex
    # execution_broker is the LIVE-3 spec column; accept legacy "broker" too.
    exec_broker = fill.get("execution_broker") or fill.get("broker")
    txn = fill.get("transaction_type") or fill.get("side")
    raw_fill = fill.get("raw_fill_json") or fill.get("raw_payload_json")
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO broker_fills
               (id, trade_id, live_order_id, broker, execution_broker,
                execution_account_id, broker_order_id, broker_fill_id, broker_trade_id,
                broker_symbol, canonical_instrument_json, side, transaction_type,
                fill_qty, fill_price, fill_time, brokerage, taxes, source,
                raw_payload_json, raw_fill_json, execution_id, strategy_side, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row_id,
                fill.get("trade_id"),
                fill.get("live_order_id"),
                exec_broker,
                exec_broker,
                fill.get("execution_account_id"),
                fill.get("broker_order_id"),
                fill.get("broker_fill_id"),
                fill.get("broker_trade_id"),
                fill.get("broker_symbol"),
                fill.get("canonical_instrument_json"),
                fill.get("side") or txn,
                txn,
                fill.get("fill_qty"),
                fill.get("fill_price"),
                fill.get("fill_time"),
                fill.get("brokerage"),
                fill.get("taxes"),
                fill.get("source", "BROKER"),
                raw_fill,
                raw_fill,
                fill.get("execution_id"),
                fill.get("strategy_side"),
                fill.get("created_at") or _now_iso(),
            ),
        )
        await db.commit()
    return row_id


async def insert_live_order_event(event: dict[str, Any]) -> str:
    """Append one LIVE order audit event. Returns the row id."""
    from db.database import get_db_connection

    row_id = event.get("id") or uuid4().hex
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO live_order_events
               (id, trade_id, broker, execution_account_id, broker_order_id,
                client_order_id, correlation_id, previous_status, new_status,
                event_type, event_time, message, severity, raw_payload_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row_id,
                event.get("trade_id"),
                event.get("broker"),
                event.get("execution_account_id"),
                event.get("broker_order_id"),
                event.get("client_order_id"),
                event.get("correlation_id"),
                event.get("previous_status"),
                event.get("new_status"),
                event.get("event_type"),
                event.get("event_time") or _now_iso(),
                event.get("message"),
                event.get("severity"),
                event.get("raw_payload_json"),
                event.get("created_at") or _now_iso(),
            ),
        )
        await db.commit()
    return row_id


async def insert_reconciliation_event(event: dict[str, Any]) -> str:
    """Insert one reconciliation finding. Returns the row id."""
    from db.database import get_db_connection

    row_id = event.get("id") or uuid4().hex
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO live_reconciliation_events
               (id, run_id, checked_at, broker, execution_account_id, overall_status,
                mismatch_type, severity, trade_id, broker_order_id, broker_symbol,
                expected_qty, broker_qty, expected_status, broker_status, reason,
                recommended_action, raw_payload_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row_id,
                event.get("run_id"),
                event.get("checked_at") or _now_iso(),
                event.get("broker"),
                event.get("execution_account_id"),
                event.get("overall_status"),
                event.get("mismatch_type"),
                event.get("severity"),
                event.get("trade_id"),
                event.get("broker_order_id"),
                event.get("broker_symbol"),
                event.get("expected_qty"),
                event.get("broker_qty"),
                event.get("expected_status"),
                event.get("broker_status"),
                event.get("reason"),
                event.get("recommended_action"),
                event.get("raw_payload_json"),
                event.get("created_at") or _now_iso(),
            ),
        )
        await db.commit()
    return row_id


# ── Read primitives ─────────────────────────────────────────────────────────
async def get_broker_fills_for_trade(trade_id: str) -> list[dict[str, Any]]:
    from db.database import get_db_connection

    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM broker_fills WHERE trade_id = ? ORDER BY fill_time ASC",
            (trade_id,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]


async def get_live_order_events_for_trade(trade_id: str) -> list[dict[str, Any]]:
    from db.database import get_db_connection

    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM live_order_events WHERE trade_id = ? ORDER BY event_time ASC",
            (trade_id,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]


async def get_reconciliation_events_for_run(run_id: str) -> list[dict[str, Any]]:
    from db.database import get_db_connection

    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM live_reconciliation_events WHERE run_id = ? ORDER BY checked_at ASC",
            (run_id,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]


# ── live_orders write/read primitives (NOT wired into any trading runtime) ──
_OPEN_LIVE_ORDER_STATES = (
    "CREATED", "SUBMITTING", "SUBMITTED", "ACKNOWLEDGED",
    "PARTIALLY_FILLED", "CANCEL_REQUESTED", "MODIFY_REQUESTED",
    "UNKNOWN", "RECONCILIATION_REQUIRED",
)


async def insert_live_order(order: dict[str, Any]) -> str:
    """Insert one live_orders row. Returns the row id. Storage only — no broker call.

    Defaults status to CREATED and validates it is a known LIVE order state.
    """
    from db.database import get_db_connection

    row_id = order.get("id") or uuid4().hex
    status = order.get("status") or "CREATED"
    if status not in LIVE_ORDER_STATES:
        raise InvalidLiveOrderTransition(f"UNKNOWN_INITIAL_STATUS {status}")
    now = _now_iso()
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO live_orders
               (id, trade_id, execution_broker, execution_account_id,
                canonical_instrument_json, broker_symbol, broker_instrument_token,
                broker_order_id, broker_exchange_order_id, client_order_id,
                correlation_id, straddle_group_id, execution_id, order_side,
                transaction_type, order_type,
                product_type, validity, requested_qty, filled_qty, pending_qty,
                avg_fill_price, last_fill_price, status, broker_status,
                broker_rejection_reason, submitted_at, acknowledged_at, filled_at,
                cancelled_at, created_at, updated_at, raw_request_json, raw_response_json,
                strategy_side)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row_id,
                order.get("trade_id"),
                order.get("execution_broker"),
                order.get("execution_account_id"),
                order.get("canonical_instrument_json"),
                order.get("broker_symbol"),
                order.get("broker_instrument_token"),
                order.get("broker_order_id"),
                order.get("broker_exchange_order_id"),
                order.get("client_order_id"),
                order.get("correlation_id"),
                order.get("straddle_group_id"),
                order.get("execution_id"),
                order.get("order_side"),
                order.get("transaction_type"),
                order.get("order_type"),
                order.get("product_type"),
                order.get("validity"),
                order.get("requested_qty"),
                order.get("filled_qty", 0),
                order.get("pending_qty"),
                order.get("avg_fill_price"),
                order.get("last_fill_price"),
                status,
                order.get("broker_status"),
                order.get("broker_rejection_reason"),
                order.get("submitted_at"),
                order.get("acknowledged_at"),
                order.get("filled_at"),
                order.get("cancelled_at"),
                order.get("created_at") or now,
                order.get("updated_at") or now,
                order.get("raw_request_json"),
                order.get("raw_response_json"),
                order.get("strategy_side"),
            ),
        )
        await db.commit()
    return row_id


async def update_live_order_status(
    live_order_id: str, new_status: str, *,
    enforce_transition: bool = True, extra: dict[str, Any] | None = None,
    event_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Transition a live_orders row to new_status, appending an audit event.

    When the transition is invalid: the row is NOT changed, an
    INVALID_TRANSITION_BLOCKED event is appended, and a dict with
    accepted=False is returned (does not raise — the guard is the audit).
    On a valid transition the row's status (+ optional `extra` columns) updates
    and an ORDER_<NEW_STATUS> event is appended. Storage only — no broker call.
    """
    from db.database import get_db_connection

    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM live_orders WHERE id = ?", (live_order_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return {"accepted": False, "reason": "LIVE_ORDER_NOT_FOUND"}
        order = dict(row)
        old_status = order.get("status")

        valid = is_valid_live_order_transition(old_status, new_status)
        if enforce_transition and not valid:
            await _append_event_db(db, {
                "trade_id": order.get("trade_id"),
                "live_order_id": live_order_id,
                "broker_order_id": order.get("broker_order_id"),
                "event_type": "INVALID_TRANSITION_BLOCKED",
                "old_status": old_status, "new_status": new_status,
                "severity": "ERROR", "reason_code": "INVALID_TRANSITION",
                "message": f"Blocked invalid transition {old_status} -> {new_status}",
            })
            await db.commit()
            return {"accepted": False, "reason": "INVALID_TRANSITION",
                    "old_status": old_status, "new_status": new_status}

        sets = ["status = ?", "updated_at = ?"]
        params: list[Any] = [new_status, _now_iso()]
        for k, v in (extra or {}).items():
            sets.append(f"{k} = ?")
            params.append(v)
        params.append(live_order_id)
        await db.execute(f"UPDATE live_orders SET {', '.join(sets)} WHERE id = ?", params)

        await _append_event_db(db, {
            "trade_id": order.get("trade_id"),
            "live_order_id": live_order_id,
            "broker_order_id": order.get("broker_order_id"),
            "event_type": f"ORDER_{new_status}",
            "old_status": old_status, "new_status": new_status,
            "severity": (event_meta or {}).get("severity", "INFO"),
            "reason_code": (event_meta or {}).get("reason_code"),
            "message": (event_meta or {}).get("message", f"{old_status} -> {new_status}"),
            "payload_json": (event_meta or {}).get("payload_json"),
        })
        await db.commit()
        return {"accepted": True, "old_status": old_status, "new_status": new_status}


async def _append_event_db(db, event: dict[str, Any]) -> str:
    """Insert a live_order_events row on an existing connection (no commit)."""
    row_id = event.get("id") or uuid4().hex
    now = _now_iso()
    await db.execute(
        """INSERT INTO live_order_events
           (id, trade_id, live_order_id, broker_order_id, event_type,
            old_status, previous_status, new_status, severity, reason_code,
            message, payload_json, raw_payload_json, event_time, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            row_id,
            event.get("trade_id"),
            event.get("live_order_id"),
            event.get("broker_order_id"),
            event.get("event_type"),
            event.get("old_status"),
            event.get("old_status"),          # mirror to legacy previous_status
            event.get("new_status"),
            event.get("severity"),
            event.get("reason_code"),
            event.get("message"),
            event.get("payload_json"),
            event.get("payload_json"),         # mirror to legacy raw_payload_json
            now,
            now,
        ),
    )
    return row_id


async def append_live_order_event(event: dict[str, Any]) -> str:
    """Append an append-only LIVE order audit event (canonical LIVE-3 writer)."""
    from db.database import get_db_connection

    async with get_db_connection() as db:
        row_id = await _append_event_db(db, event)
        await db.commit()
    return row_id


async def get_live_orders_for_trade(trade_id: str) -> list[dict[str, Any]]:
    from db.database import get_db_connection

    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM live_orders WHERE trade_id = ? ORDER BY created_at ASC",
            (trade_id,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]


async def set_live_order_trade_id(live_order_id: str, trade_id: str) -> bool:
    """LIVE-13 — attach a live_orders row to its strategy trade (storage-only join).
    Deliberately does NOT go through the status-transition guard (it changes no
    status), so it can be called after the trade row is created post-ACK. Returns
    True when a row was updated."""
    from db.database import get_db_connection

    async with get_db_connection() as db:
        cur = await db.execute(
            "UPDATE live_orders SET trade_id = ?, updated_at = ? WHERE id = ?",
            (trade_id, _now_iso(), live_order_id),
        )
        await db.commit()
        return (cur.rowcount or 0) > 0


async def set_trade_execution_id(trade_id: str, execution_id: str) -> bool:
    """LIVE-24 (24B) — stamp a strategy trades row with its execution_id (storage-only
    additive UPDATE). Kept OFF the frozen db.models.save_trade path deliberately: the
    trades INSERT/UPDATE there never references execution_id, so this additive UPDATE
    is never overwritten. LIVE path only; PAPER trades stay execution_id=NULL. Returns
    True when a row was updated."""
    from db.database import get_db_connection

    async with get_db_connection() as db:
        cur = await db.execute(
            "UPDATE trades SET execution_id = ? WHERE trade_id = ?",
            (execution_id, trade_id),
        )
        await db.commit()
        return (cur.rowcount or 0) > 0


async def set_trade_entry_price(trade_id: str, entry_price: float) -> bool:
    """Lock a strategy trades row's ``entry_price`` to the BROKER FILL average.

    Why this exists as a separate additive UPDATE (same precedent as
    ``set_trade_execution_id`` above): ``db.models.save_trade`` writes ``entry_price``
    ONLY in its INSERT branch — the UPDATE branch does not list the column at all. So
    ``live_fill_bridge`` could set ``trade.entry_price`` in memory and persist, and the
    fill price was silently dropped on every LIVE trade; the row kept the provisional
    decision-time LTP forever. (Realized P&L was unaffected because ``_book_live_close``
    computes it from raw fills, which is why this went unseen.)

    STATUS-AGNOSTIC BY DESIGN. The broker fill is the truth about what was paid, and it
    stays the truth after the trade closes — a position can be exited before its entry
    fill is confirmed (observed 2026-08-20: exit at 09:15:14, entry fill confirmed at
    09:15:15). Gating this on status would leave exactly that trade permanently wrong.
    Writes ONE column; touches no status, P&L, exit or provenance field.

    Rejects a non-positive or non-finite price (never overwrite a real entry with 0).
    Returns True when a row was updated."""
    import math

    from db.database import get_db_connection

    # Strict: a str/None/bool price is a CALLER error, not something to coerce — a
    # money column must never be written from a guessed conversion.
    if not isinstance(entry_price, (int, float)) or isinstance(entry_price, bool):
        return False
    price = float(entry_price)
    if not math.isfinite(price) or price <= 0:
        return False

    async with get_db_connection() as db:
        cur = await db.execute(
            "UPDATE trades SET entry_price = ? WHERE trade_id = ?",
            (price, trade_id),
        )
        await db.commit()
        return (cur.rowcount or 0) > 0


async def set_trade_realized_pnl(trade_id: str, realized_pnl: float,
                                 exit_price: float | None = None) -> bool:
    """Rewrite a TERMINAL trade's realized P&L to the fill-derived truth.

    Same additive-UPDATE precedent as ``set_trade_entry_price`` — deliberately OFF the
    frozen ``db.models.save_trade`` path, because rebooking needs to happen for a trade
    that is no longer in ``active_trades`` and therefore has no TradeState to persist.

    WHY (2026-09-02): ``_book_live_close`` is the only thing that computes fill-based
    realized P&L, and it runs ONLY while the trade is still in ``active_trades``. When a
    manual exit leg is adopted AFTER the trade went terminal, the order and its fills are
    recorded but the P&L is never recomputed — the row keeps a partial, single-leg figure
    forever. Production: NIFTY_SHORT_c0aafb98 booked -243.75 (CE leg only) while the DB
    held all four fills proving -445.25.

    Writes realized_pnl (and exit_price when given); touches no status, entry, provenance
    or lifecycle field. Rejects a non-finite P&L. Returns True when a row was updated.
    """
    import math

    from db.database import get_db_connection

    if not isinstance(realized_pnl, (int, float)) or isinstance(realized_pnl, bool):
        return False
    pnl = float(realized_pnl)
    if not math.isfinite(pnl):
        return False

    sets, params = ["realized_pnl = ?"], [pnl]
    if exit_price is not None:
        if not isinstance(exit_price, (int, float)) or isinstance(exit_price, bool):
            return False
        xp = float(exit_price)
        if not math.isfinite(xp) or xp <= 0:
            return False
        sets.append("exit_price = ?")
        params.append(xp)
    params.append(trade_id)

    async with get_db_connection() as db:
        cur = await db.execute(
            f"UPDATE trades SET {', '.join(sets)} WHERE trade_id = ?", tuple(params))
        await db.commit()
        return (cur.rowcount or 0) > 0


async def set_trade_option_type(trade_id: str, option_type: str) -> bool:
    """Correct a strategy trade's recorded SHAPE to what the broker actually opened.

    Same additive-UPDATE precedent as ``set_trade_execution_id`` / ``set_trade_entry_price``
    — deliberately OFF the frozen ``db.models.save_trade`` path, whose UPDATE branch does
    not write ``option_type``.

    WHY (2026-08-25): a broker ACK is not an acceptance. A STR entry ACKed both legs, the
    trades row was created as a straddle, and Zerodha REJECTED the CE one second later on
    insufficient margin. Only the PE ever existed, but the row still claimed STR — so risk
    controls measured a combined price that was never held, the exit tried to close a leg
    that was never opened, and shape reconciliation reported SHAPE_MISSING_EXPECTED_LEG
    against a broker that was correct.

    Only ever narrows a shape to what actually filled. Writes ONE column; touches no
    price, status, P&L or provenance field. Returns True when a row was updated."""
    from db.database import get_db_connection

    if option_type not in ("CE", "PE", "STR"):
        return False
    async with get_db_connection() as db:
        cur = await db.execute(
            "UPDATE trades SET option_type = ? WHERE trade_id = ?", (option_type, trade_id))
        await db.commit()
        return (cur.rowcount or 0) > 0


async def count_active_live_trades() -> int:
    """How many trades rows are still ACTIVE with execution_mode='LIVE'.

    This is LIVE exposure the runtime may not know about. `has_active_positions()` reads
    the RUNNER's in-memory active trades and additionally requires them to be
    broker-backed, so a LIVE row whose broker legs were never linked is invisible to it.

    Production 2026-08-27: trade e24e3340 filled at the broker, its trades row was
    written, but the exception that followed meant _link_legs_to_trade never ran — an
    ACTIVE LIVE row with ZERO linked orders. The broker read flat, the runtime saw no
    broker-backed position, so the LIVE->PAPER switch was permitted, and the PAPER book
    then closed that LIVE trade at an LTP (fabricating +539.50 against a true -1199.25).

    Deliberately NOT date-scoped: an ACTIVE LIVE row is exposure however old it is.
    ORPHANED / CLOSED rows are excluded — they are already resolved states."""
    from db.database import get_db_connection

    async with get_db_connection() as db:
        async with db.execute(
            "SELECT COUNT(*) FROM trades WHERE status = 'ACTIVE' "
            "AND UPPER(COALESCE(execution_mode, '')) = 'LIVE'"
        ) as cur:
            row = await cur.fetchone()
    return int(row[0] or 0) if row else 0


async def get_trade_execution_id(trade_id: str) -> str | None:
    """Read back the execution_id stamped on a trades row, or None (legacy/PAPER)."""
    from db.database import get_db_connection

    async with get_db_connection() as db:
        async with db.execute(
            "SELECT execution_id FROM trades WHERE trade_id = ?", (trade_id,)
        ) as cur:
            row = await cur.fetchone()
    if row is None:
        return None
    val = row[0] if not isinstance(row, dict) else row.get("execution_id")
    return str(val) if val else None


async def get_trade_accounting_row(trade_id: str) -> dict[str, Any] | None:
    """The few ``trades`` columns needed to rebook a terminal trade's P&L, or None.

    Deliberately narrow: direction (entry side), realized_pnl (what is booked now),
    lots/lot_size (the banked-points divisor), date (is this today?) and strike_label
    (which strike's banked to correct). Read-only.
    """
    from db.database import get_db_connection

    cols = ("direction", "realized_pnl", "lots", "lot_size", "date", "strike_label")
    async with get_db_connection() as db:
        async with db.execute(
            f"SELECT {', '.join(cols)} FROM trades WHERE trade_id = ?", (trade_id,)
        ) as cur:
            row = await cur.fetchone()
    if row is None:
        return None
    if isinstance(row, dict):
        return {c: row.get(c) for c in cols}
    return dict(zip(cols, row))


async def get_trade_direction(trade_id: str) -> str | None:
    """Read back the strategy side (``trades.direction`` = SHORT|LONG) for a trade, or
    None. Project B3B: the authoritative DB-linkage side for adopting a broker order
    into an existing trade — `direction` is the Identity-Chain side of that trade."""
    from db.database import get_db_connection

    async with get_db_connection() as db:
        async with db.execute(
            "SELECT direction FROM trades WHERE trade_id = ?", (trade_id,)
        ) as cur:
            row = await cur.fetchone()
    if row is None:
        return None
    val = row[0] if not isinstance(row, dict) else row.get("direction")
    return str(val).upper() if val else None


# ════════════════════════════════════════════════════════════════════════════
# LIVE-24 (24C) — execution timeline (append-only, execution_id-scoped)
# ════════════════════════════════════════════════════════════════════════════
# Single writer. Distinct from live_order_events (per-order audit). One row per
# emitted lifecycle event; SEPARATE table (execution_events). Idempotent for the
# unique lifecycle stages (skip-if-exists per (execution_id, event_type)); per-leg /
# per-attempt events pass unique=False and carry leg/attempt in meta.

# Lifecycle events that must occur at most ONCE per execution_id (skip-if-exists).
_UNIQUE_EXECUTION_EVENTS = frozenset({
    "REQUESTED", "READY", "BROKER_ACK", "TRADE_CREATED",
    "POSITION_OPEN", "EXIT_REQUESTED", "EXIT_ACK", "POSITION_CLOSED",
    "RECONCILED",
})


async def emit_execution_event(
    execution_id: str | None, event_type: str,
    meta: dict[str, Any] | None = None, *, unique: bool | None = None,
) -> str | None:
    """Append one execution-timeline row. The SINGLE writer for execution_events.

    ``unique`` controls idempotency: when True (default for the lifecycle stages in
    ``_UNIQUE_EXECUTION_EVENTS``), a row with the same (execution_id, event_type) is
    NOT inserted twice — safe under retries. Per-leg/per-attempt events
    (BROKER_SUBMIT, EXIT_*_LEG, etc.) should pass unique=False and include leg/attempt
    in ``meta``. Returns the row id inserted, or None when skipped / execution_id is
    missing. Never raises on a bad meta (falls back to a string)."""
    if not execution_id:
        return None
    if unique is None:
        unique = event_type in _UNIQUE_EXECUTION_EVENTS

    try:
        meta_json = json.dumps(meta) if meta is not None else None
    except Exception:
        meta_json = json.dumps({"repr": str(meta)})

    from db.database import get_db_connection
    async with get_db_connection() as db:
        if unique:
            async with db.execute(
                "SELECT 1 FROM execution_events WHERE execution_id = ? AND event_type = ? LIMIT 1",
                (execution_id, event_type),
            ) as cur:
                if await cur.fetchone() is not None:
                    return None  # already emitted — skip-if-exists
        cur = await db.execute(
            "INSERT INTO execution_events (execution_id, event_type, ts, meta) "
            "VALUES (?, ?, ?, ?)",
            (execution_id, event_type, _now_iso(), meta_json),
        )
        await db.commit()
        return str(cur.lastrowid)


async def get_execution_events(execution_id: str) -> list[dict[str, Any]]:
    """Read the ordered timeline for one execution_id (append order = id ASC)."""
    from db.database import get_db_connection

    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM execution_events WHERE execution_id = ? ORDER BY id ASC",
            (execution_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


# ── LIVE-24 (24F) — broker-truth recovery DB helpers (recon path only) ───────
async def mark_trade_orphaned(trade_id: str, *, reason: str | None = None) -> bool:
    """Mark a strategy trade ORPHANED (LIVE-24 24F): the local trade is active but the
    broker reports no matching position. Additive UPDATE only — status is a free-text
    column (verified). NEVER touches the broker. Returns True if a row changed."""
    from db.database import get_db_connection

    async with get_db_connection() as db:
        cur = await db.execute(
            "UPDATE trades SET status = 'ORPHANED' WHERE trade_id = ?", (trade_id,))
        await db.commit()
        return (cur.rowcount or 0) > 0


async def find_live_orders_by_symbol(broker_symbol: str) -> list[dict[str, Any]]:
    """Current-session live_orders for a broker_symbol (used to map a broker symbol
    back to its strategy trade during local-orphan recovery)."""
    return [o for o in await get_current_session_live_orders()
            if str(o.get("broker_symbol")) == str(broker_symbol)]


async def insert_recovered_trade(trade: dict[str, Any]) -> str:
    """LIVE-24 (24F) — insert a minimal strategy trades row adopted from BROKER TRUTH
    (POSITION_BROKER_ORPHAN). Copies broker-reported values EXACTLY; the NOT NULL
    strategy columns that the broker cannot report use documented sentinels (0 /
    'UNKNOWN'), never a fabricated market value. Stamped with the recovery
    ``execution_id`` and ``source='BROKER_TRUTH_RECOVERY'``. Storage only — no broker
    call. Returns the trade_id."""
    from db.database import get_db_connection

    trade_id = trade.get("trade_id") or f"RECOV_{uuid4().hex[:16]}"
    now = _now_iso()
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO trades
               (trade_id, index_name, strike_label, strike_price, direction,
                option_type, entry_price, entry_time, lots, lot_size, status,
                source, origin_type, date, execution_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                trade_id,
                trade.get("index_name") or "UNKNOWN",
                trade.get("strike_label") or "UNKNOWN",
                float(trade.get("strike_price") or 0),
                trade.get("direction") or "UNKNOWN",
                trade.get("option_type") or "UNKNOWN",
                float(trade.get("entry_price") or 0),
                trade.get("entry_time") or now,
                int(trade.get("lots") or 0),
                trade.get("lot_size"),
                trade.get("status") or "ACTIVE",
                "BROKER_TRUTH_RECOVERY",
                "RECOVERED",
                trade.get("date") or now[:10],
                trade.get("execution_id"),
            ),
        )
        await db.commit()
    return trade_id


async def get_open_live_orders() -> list[dict[str, Any]]:
    """Return live_orders that are not in a terminal state."""
    from db.database import get_db_connection

    placeholders = ", ".join("?" for _ in _OPEN_LIVE_ORDER_STATES)
    async with get_db_connection() as db:
        async with db.execute(
            f"SELECT * FROM live_orders WHERE status IN ({placeholders}) ORDER BY created_at ASC",
            _OPEN_LIVE_ORDER_STATES,
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]


def _recon_state_row_id(broker: str, account: str,
                        strategy_side: str | None) -> str:
    """Row-id convention (Project B2). Account-level rows keep the historical
    '<broker>:<account>' id (strategy_side NULL); per-side rows append the side:
    '<broker>:<account>:<SIDE>'. Keeping the account-level id unchanged is what makes
    every existing account-scoped read/write byte-identical."""
    base = f"{broker}:{account}"
    return f"{base}:{strategy_side.upper()}" if strategy_side else base


async def save_reconciliation_state(state: dict[str, Any]) -> None:
    """Upsert the latest reconciliation-blocking state for a broker/account
    (LIVE-9B). `id` defaults to '<broker>:<account|DEFAULT>'. Storage only.

    Project B2: an optional ``strategy_side`` (SHORT|LONG) writes a SEPARATE per-side
    row ('<broker>:<account>:<SIDE>'); absent → the account-level row exactly as
    before. Per-side rows are additive — they never touch the account-level row, so
    account-scoped reads are unchanged."""
    from db.database import get_db_connection
    broker = state.get("broker") or "ZERODHA"
    account = state.get("execution_account_id") or "DEFAULT"
    side = state.get("strategy_side")
    row_id = state.get("id") or _recon_state_row_id(broker, account, side)
    now = _now_iso()
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO live_reconciliation_state
               (id, broker, execution_account_id, strategy_side, status,
                blocking_reasons_json, reason, source, mode, checked_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 broker=excluded.broker,
                 execution_account_id=excluded.execution_account_id,
                 strategy_side=excluded.strategy_side,
                 status=excluded.status,
                 blocking_reasons_json=excluded.blocking_reasons_json,
                 reason=excluded.reason,
                 source=excluded.source,
                 mode=excluded.mode,
                 checked_at=excluded.checked_at,
                 updated_at=excluded.updated_at""",
            (
                row_id, broker, state.get("execution_account_id"),
                side.upper() if side else None,
                state.get("status"),
                json.dumps(state.get("blocking_reasons") or []),
                state.get("reason"), state.get("source"), state.get("mode"),
                state.get("checked_at") or now, now,
            ),
        )
        await db.commit()


async def load_reconciliation_state(
    broker: str = "ZERODHA", execution_account_id: str | None = None,
    strategy_side: str | None = None,
) -> dict[str, Any] | None:
    """Load the latest reconciliation-blocking state, or None if never recorded.

    Project B2: ``strategy_side`` selects the per-side row; absent → the account-level
    row (unchanged)."""
    from db.database import get_db_connection
    row_id = _recon_state_row_id(broker, execution_account_id or "DEFAULT", strategy_side)
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM live_reconciliation_state WHERE id = ?", (row_id,)
        ) as c:
            row = await c.fetchone()
    if row is None:
        return None
    d = dict(row)
    try:
        d["blocking_reasons"] = json.loads(d.get("blocking_reasons_json") or "[]")
    except Exception:
        d["blocking_reasons"] = []
    return d


async def get_all_live_orders() -> list[dict[str, Any]]:
    """Return all live_orders (any state) — used by LIVE-9 reconciliation."""
    from db.database import get_db_connection
    async with get_db_connection() as db:
        async with db.execute("SELECT * FROM live_orders ORDER BY created_at ASC") as cursor:
            return [dict(r) for r in await cursor.fetchall()]


async def get_all_broker_fills() -> list[dict[str, Any]]:
    """Return all broker_fills rows — used by LIVE-9 reconciliation."""
    from db.database import get_db_connection
    async with get_db_connection() as db:
        async with db.execute("SELECT * FROM broker_fills ORDER BY created_at ASC") as cursor:
            return [dict(r) for r in await cursor.fetchall()]


# ════════════════════════════════════════════════════════════════════════════
# LIVE-20 — Current-IST-session scoping (broker is the source of truth)
# ════════════════════════════════════════════════════════════════════════════
# Runtime reconciliation must compare TODAY's broker state against TODAY's runtime
# ONLY (never yesterday's). The broker's live position book authoritatively holds
# every still-open position (overnight NRML appears there; closed intraday MIS does
# not), so any prior-IST-session DB row not reflected there is HISTORY — it must not
# feed reconciliation, readiness, or execution blocking. These helpers scope the DB
# side to the current IST trading session. Read-only; small tables (LIVE orders are
# rare), so Python-side date filtering is exact and cheap.

def _ist_session_date(created_at_iso: str | None) -> str | None:
    """IST calendar date (YYYY-MM-DD) of a stored timestamp. `created_at` is stored
    as an ISO string (usually UTC, sometimes naive). Naive → assume UTC. None/bad →
    None (caller treats as NOT current session → excluded, fail-closed toward
    history)."""
    if not created_at_iso:
        return None
    try:
        from zoneinfo import ZoneInfo
        dt = datetime.fromisoformat(str(created_at_iso))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(ZoneInfo("Asia/Kolkata")).date().isoformat()
    except Exception:
        return None


def _is_current_ist_session(created_at_iso: str | None) -> bool:
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    return _ist_session_date(created_at_iso) == today


async def get_current_session_live_orders() -> list[dict[str, Any]]:
    """live_orders created in the CURRENT IST trading session only. Prior-day rows
    are history and must never enter today's reconciliation/readiness."""
    return [o for o in await get_all_live_orders()
            if _is_current_ist_session(o.get("created_at"))]


async def get_current_session_broker_fills() -> list[dict[str, Any]]:
    """broker_fills recorded in the CURRENT IST trading session only. This is what
    fixes the phantom-position leak: net-position truth is derived from TODAY's fills,
    so a prior-day BUY never nets against a broker that is flat today."""
    return [f for f in await get_all_broker_fills()
            if _is_current_ist_session(f.get("created_at"))]


# Order statuses that are already terminal (no live exposure) — left untouched.
_ARCHIVE_SKIP_RECON = {"ARCHIVED_PRIOR_DAY"}


async def archive_prior_day_open_orders() -> dict[str, Any]:
    """Mark prior-IST-session, still-unresolved live_orders as historical so they
    leave reconciliation/readiness/UI automatically — the daily source-of-truth
    reset. Idempotent: only rows from a PRIOR IST session whose reconciliation_status
    is unresolved (NULL/empty or RECONCILIATION_REQUIRED) are stamped
    'ARCHIVED_PRIOR_DAY'. Already-resolved (RESOLVED_*) and already-archived rows are
    left as-is. Records are RETAINED for reporting — only their runtime participation
    is removed. This NEVER touches the broker and NEVER closes a real position: a
    still-open overnight position lives in the broker book and is recovered from
    there, not from these rows."""
    from db.database import get_db_connection
    archived: list[str] = []
    async with get_db_connection() as db:
        async with db.execute("SELECT id, created_at, reconciliation_status FROM live_orders") as cur:
            rows = [dict(r) for r in await cur.fetchall()]
        for o in rows:
            if _is_current_ist_session(o.get("created_at")):
                continue  # today's rows stay live
            rs = (o.get("reconciliation_status") or "").strip()
            if rs in _ARCHIVE_SKIP_RECON or (rs and rs != "RECONCILIATION_REQUIRED"):
                continue  # already resolved/archived → keep
            archived.append(o["id"])
        if archived:
            ts = datetime.now(timezone.utc).isoformat()
            await db.executemany(
                "UPDATE live_orders SET reconciliation_status='ARCHIVED_PRIOR_DAY', "
                "updated_at=? WHERE id=?",
                [(ts, oid) for oid in archived])
            await db.commit()
    return {"archived_count": len(archived), "archived_ids": archived}


async def get_live_order_events(
    trade_id: str | None = None, broker_order_id: str | None = None
) -> list[dict[str, Any]]:
    """Read events filtered by trade_id and/or broker_order_id (either/both/neither)."""
    from db.database import get_db_connection

    clauses, params = [], []
    if trade_id is not None:
        clauses.append("trade_id = ?")
        params.append(trade_id)
    if broker_order_id is not None:
        clauses.append("broker_order_id = ?")
        params.append(broker_order_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    async with get_db_connection() as db:
        async with db.execute(
            f"SELECT * FROM live_order_events {where} ORDER BY created_at ASC", params
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]
