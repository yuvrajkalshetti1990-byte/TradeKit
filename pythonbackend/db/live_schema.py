"""
LIVE schema — single source of truth for LIVE table/column/index DDL (LIVE-3).

Moved verbatim from db/live_models.py in Phase 3 of the architecture
modernization program to break the db.database <-> db.live_models import cycle:
db.database.init_db imports THIS leaf module; db.live_models re-exports these
names for compatibility and keeps the read/write primitives.

All DDL is idempotent (CREATE ... IF NOT EXISTS / ALTER-when-missing);
apply_live_schema uses a caller-supplied connection and never commits.
"""

from __future__ import annotations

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

# LIVE-24 (24C) — append-only execution timeline, scoped by execution_id. This is
# the EXECUTION lifecycle audit (REQUESTED → READY → BROKER_* → TRADE_CREATED →
# POSITION_* → RECONCILED). Deliberately SEPARATE from live_order_events (per-order
# audit) — do NOT mix the two. Append-only; one row per emitted lifecycle event.
EXECUTION_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS execution_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    execution_id TEXT NOT NULL,
    event_type   TEXT NOT NULL,
    ts           TEXT NOT NULL,
    meta         TEXT
)
"""

LIVE_TABLE_DDL: tuple[str, ...] = (
    LIVE_ORDERS_DDL,
    BROKER_FILLS_DDL,
    LIVE_ORDER_EVENTS_DDL,
    LIVE_RECONCILIATION_EVENTS_DDL,
    LIVE_RECONCILIATION_STATE_DDL,
    EXECUTION_EVENTS_DDL,
)

# Additive columns for pre-existing tables created by an earlier LIVE-3 pass.
# Applied via ALTER TABLE ADD COLUMN only when missing (idempotent).
_ADDITIVE_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "broker_fills": [
        ("live_order_id", "TEXT"),
        ("transaction_type", "TEXT"),
        ("execution_broker", "TEXT"),
        ("raw_fill_json", "TEXT"),
        # LIVE-24 (24B): execution identity on the fill row.
        ("execution_id", "TEXT"),
        # Project B (B1, observational): logical strategy side (SHORT|LONG) of the
        # trade this fill belongs to. WRITE-PATH ONLY in B1 — reconciliation does not
        # read it yet (stays account-scoped). No behavior change.
        ("strategy_side", "TEXT"),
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
        # LIVE-24 (24B): execution identity on each order leg.
        ("execution_id", "TEXT"),
        # Project B (B1, observational): logical strategy side (SHORT|LONG) of the
        # trade this order leg belongs to. WRITE-PATH ONLY in B1 — reconciliation does
        # not read it yet (stays account-scoped). No behavior change.
        ("strategy_side", "TEXT"),
    ],
    # Project B (B2): per-side verdict rows. A row is either account-level
    # (id={broker}:{account}, strategy_side NULL — unchanged) OR per-side
    # (id={broker}:{account}:{SIDE}, strategy_side=SHORT|LONG). Additive column;
    # account-level rows keep strategy_side NULL so existing reads are unchanged.
    "live_reconciliation_state": [
        ("strategy_side", "TEXT"),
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
    # LIVE-24 (24B/24C): execution_id lookups across orders, fills, and timeline.
    "CREATE INDEX IF NOT EXISTS idx_live_orders_execution_id ON live_orders(execution_id)",
    "CREATE INDEX IF NOT EXISTS idx_broker_fills_execution_id ON broker_fills(execution_id)",
    "CREATE INDEX IF NOT EXISTS idx_execution_events_execution_id ON execution_events(execution_id)",
)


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
