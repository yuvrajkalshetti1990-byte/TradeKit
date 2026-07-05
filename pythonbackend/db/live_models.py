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

# ── Table DDL (idempotent) ──────────────────────────────────────────────────
BROKER_FILLS_DDL = """
CREATE TABLE IF NOT EXISTS broker_fills (
    id                        TEXT PRIMARY KEY,
    trade_id                  TEXT,
    broker                    TEXT,
    execution_account_id      TEXT,
    broker_order_id           TEXT,
    broker_fill_id            TEXT,
    broker_trade_id           TEXT,
    broker_symbol             TEXT,
    canonical_instrument_json TEXT,
    side                      TEXT,
    fill_qty                  INTEGER,
    fill_price                REAL,
    fill_time                 TEXT,
    brokerage                 REAL,
    taxes                     REAL,
    source                    TEXT DEFAULT 'BROKER',
    raw_payload_json          TEXT,
    created_at                TEXT
)
"""

LIVE_ORDER_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS live_order_events (
    id                   TEXT PRIMARY KEY,
    trade_id             TEXT,
    broker               TEXT,
    execution_account_id TEXT,
    broker_order_id      TEXT,
    client_order_id      TEXT,
    correlation_id       TEXT,
    previous_status      TEXT,
    new_status           TEXT,
    event_type           TEXT,
    event_time           TEXT,
    message              TEXT,
    severity             TEXT,
    raw_payload_json     TEXT,
    created_at           TEXT
)
"""

LIVE_RECONCILIATION_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS live_reconciliation_events (
    id                   TEXT PRIMARY KEY,
    run_id               TEXT,
    checked_at           TEXT,
    broker               TEXT,
    execution_account_id TEXT,
    overall_status       TEXT,
    mismatch_type        TEXT,
    severity             TEXT,
    trade_id             TEXT,
    broker_order_id      TEXT,
    broker_symbol        TEXT,
    expected_qty         INTEGER,
    broker_qty           INTEGER,
    expected_status      TEXT,
    broker_status        TEXT,
    reason               TEXT,
    recommended_action   TEXT,
    raw_payload_json     TEXT,
    created_at           TEXT
)
"""

LIVE_ORDERS_DDL = """
CREATE TABLE IF NOT EXISTS live_orders (
    id                        TEXT PRIMARY KEY,
    trade_id                  TEXT,
    execution_broker          TEXT,
    execution_account_id      TEXT,
    canonical_instrument_json TEXT,
    broker_symbol             TEXT,
    broker_instrument_token   TEXT,
    broker_order_id           TEXT,
    broker_exchange_order_id  TEXT,
    client_order_id           TEXT,
    correlation_id            TEXT,
    straddle_group_id         TEXT,
    order_side                TEXT,
    transaction_type          TEXT,
    order_type                TEXT,
    product_type              TEXT,
    validity                  TEXT,
    requested_qty             INTEGER,
    filled_qty                INTEGER DEFAULT 0,
    pending_qty               INTEGER,
    avg_fill_price            REAL,
    last_fill_price           REAL,
    status                    TEXT,
    broker_status             TEXT,
    broker_rejection_reason   TEXT,
    submitted_at              TEXT,
    acknowledged_at           TEXT,
    filled_at                 TEXT,
    cancelled_at              TEXT,
    created_at                TEXT,
    updated_at                TEXT,
    raw_request_json          TEXT,
    raw_response_json         TEXT
)
"""

LIVE_RECONCILIATION_STATE_DDL = """
CREATE TABLE IF NOT EXISTS live_reconciliation_state (
    id                   TEXT PRIMARY KEY,
    broker               TEXT,
    execution_account_id TEXT,
    status               TEXT,
    blocking_reasons_json TEXT,
    reason               TEXT,
    source               TEXT,
    mode                 TEXT,
    checked_at           TEXT,
    updated_at           TEXT
)
"""

LIVE_TABLE_DDL: tuple[str, ...] = (
    LIVE_ORDERS_DDL,
    BROKER_FILLS_DDL,
    LIVE_ORDER_EVENTS_DDL,
    LIVE_RECONCILIATION_EVENTS_DDL,
    LIVE_RECONCILIATION_STATE_DDL,
)

# Additive columns for pre-existing tables created by an earlier LIVE-3 pass.
# Applied via ALTER TABLE ADD COLUMN only when missing (idempotent).
_ADDITIVE_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "broker_fills": [
        ("live_order_id", "TEXT"),
        ("transaction_type", "TEXT"),
        ("execution_broker", "TEXT"),
        ("raw_fill_json", "TEXT"),
    ],
    "live_order_events": [
        ("live_order_id", "TEXT"),
        ("old_status", "TEXT"),
        ("reason_code", "TEXT"),
        ("payload_json", "TEXT"),
    ],
    # LIVE-7: reconciliation flags on live_orders (UNKNOWN / ambiguous submit).
    # LIVE-7A T2D: straddle_group_id so the submit gate can treat a straddle's two
    # legs as ONE action (group-aware), not two concurrent orders.
    "live_orders": [
        ("reconciliation_status", "TEXT"),
        ("reconciliation_reason", "TEXT"),
        ("straddle_group_id", "TEXT"),
    ],
}

LIVE_INDEX_DDL: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_live_orders_broker_order_id ON live_orders(broker_order_id)",
    "CREATE INDEX IF NOT EXISTS idx_live_orders_client_order_id ON live_orders(client_order_id)",
    "CREATE INDEX IF NOT EXISTS idx_live_orders_trade_id ON live_orders(trade_id)",
    "CREATE INDEX IF NOT EXISTS idx_live_orders_status ON live_orders(status)",
    "CREATE INDEX IF NOT EXISTS idx_broker_fills_trade_id ON broker_fills(trade_id)",
    "CREATE INDEX IF NOT EXISTS idx_broker_fills_order_id ON broker_fills(broker_order_id)",
    "CREATE INDEX IF NOT EXISTS idx_broker_fills_fill_id ON broker_fills(broker_fill_id)",
    "CREATE INDEX IF NOT EXISTS idx_live_order_events_trade_id ON live_order_events(trade_id)",
    "CREATE INDEX IF NOT EXISTS idx_live_order_events_order_id ON live_order_events(broker_order_id)",
    "CREATE INDEX IF NOT EXISTS idx_live_recon_run_id ON live_reconciliation_events(run_id)",
    "CREATE INDEX IF NOT EXISTS idx_live_recon_trade_id ON live_reconciliation_events(trade_id)",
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


async def _add_missing_columns(db, table: str, cols: list[tuple[str, str]]) -> None:
    """ALTER TABLE ADD COLUMN only for columns not already present (idempotent)."""
    async with db.execute(f"PRAGMA table_info({table})") as cur:
        existing = {row[1] for row in await cur.fetchall()}
    for col, coltype in cols:
        if col not in existing:
            try:
                await db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {coltype}")
            except Exception:
                pass


async def apply_live_schema(db) -> None:
    """Idempotently create LIVE tables, add any missing additive columns, and
    create indexes — using a caller-supplied connection (no commit here).

    Single source of truth for the LIVE schema; called from db.database.init_db
    and from ensure_live_order_tables(). CREATE ... IF NOT EXISTS never drops or
    rewrites data.
    """
    for ddl in LIVE_TABLE_DDL:
        await db.execute(ddl)
    for table, cols in _ADDITIVE_COLUMNS.items():
        await _add_missing_columns(db, table, cols)
    for ddl in LIVE_INDEX_DDL:
        await db.execute(ddl)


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
                raw_payload_json, raw_fill_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
                correlation_id, straddle_group_id, order_side, transaction_type, order_type,
                product_type, validity, requested_qty, filled_qty, pending_qty,
                avg_fill_price, last_fill_price, status, broker_status,
                broker_rejection_reason, submitted_at, acknowledged_at, filled_at,
                cancelled_at, created_at, updated_at, raw_request_json, raw_response_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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


async def save_reconciliation_state(state: dict[str, Any]) -> None:
    """Upsert the latest reconciliation-blocking state for a broker/account
    (LIVE-9B). `id` defaults to '<broker>:<account|DEFAULT>'. Storage only."""
    from db.database import get_db_connection
    broker = state.get("broker") or "ZERODHA"
    account = state.get("execution_account_id") or "DEFAULT"
    row_id = state.get("id") or f"{broker}:{account}"
    now = _now_iso()
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO live_reconciliation_state
               (id, broker, execution_account_id, status, blocking_reasons_json,
                reason, source, mode, checked_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 broker=excluded.broker,
                 execution_account_id=excluded.execution_account_id,
                 status=excluded.status,
                 blocking_reasons_json=excluded.blocking_reasons_json,
                 reason=excluded.reason,
                 source=excluded.source,
                 mode=excluded.mode,
                 checked_at=excluded.checked_at,
                 updated_at=excluded.updated_at""",
            (
                row_id, broker, state.get("execution_account_id"),
                state.get("status"),
                json.dumps(state.get("blocking_reasons") or []),
                state.get("reason"), state.get("source"), state.get("mode"),
                state.get("checked_at") or now, now,
            ),
        )
        await db.commit()


async def load_reconciliation_state(
    broker: str = "ZERODHA", execution_account_id: str | None = None
) -> dict[str, Any] | None:
    """Load the latest reconciliation-blocking state, or None if never recorded."""
    from db.database import get_db_connection
    row_id = f"{broker}:{execution_account_id or 'DEFAULT'}"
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
