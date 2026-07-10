"""
Database Layer — SQLite connection manager.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
import sqlite3
import json
from typing import Any

# Use aiosqlite in production, sqlite3 for basic initialization
import aiosqlite

logger = logging.getLogger(__name__)

DB_PATH = Path(__file__).parent.parent.parent / "strategy_data.db"


async def init_db() -> None:
    """Initialize database tables."""
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS trades (
                    trade_id TEXT PRIMARY KEY,
                    index_name TEXT NOT NULL,
                    strike_label TEXT NOT NULL,
                    strike_price REAL NOT NULL,
                    direction TEXT NOT NULL,
                    option_type TEXT NOT NULL,
                    entry_price REAL NOT NULL,
                    entry_time TEXT,
                    exit_price REAL,
                    exit_time TEXT,
                    exit_reason TEXT,
                    lots INTEGER NOT NULL,
                    lot_size INTEGER,
                    realized_pnl REAL,
                    status TEXT NOT NULL,
                    current_price REAL,
                    highest_high REAL,
                    lowest_low REAL,
                    sl_safe INTEGER DEFAULT 0,
                    trailing_sl_active INTEGER DEFAULT 0,
                    trailing_sl_level REAL,
                    floating_pnl REAL,
                    date TEXT,
                    prev_regime TEXT,
                    execution_score REAL,
                    source TEXT DEFAULT 'LIVE',
                    is_replay INTEGER DEFAULT 0,
                    signal_type TEXT DEFAULT 'TREND',
                    origin_type TEXT DEFAULT 'SIGNAL',
                    resolution_type TEXT,
                    created_session_id TEXT,
                    resolved_session_id TEXT,
                    entry_snapshot_json TEXT,
                    exit_snapshot_json TEXT
                )
            """)

            # Migration: Add signal_type column to trades if it doesn't exist
            try:
                await db.execute("ALTER TABLE trades ADD COLUMN signal_type TEXT DEFAULT 'TREND'")
                await db.commit()
                logger.info("Database Migration: Added signal_type column to trades table.")
            except Exception:
                pass

            # Migration: Add Phase 3 snapshot columns to trades
            for _snap_col in ("entry_snapshot_json", "exit_snapshot_json"):
                try:
                    await db.execute(f"ALTER TABLE trades ADD COLUMN {_snap_col} TEXT")
                    await db.commit()
                    logger.info(f"Database Migration: Added {_snap_col} column to trades table.")
                except Exception:
                    pass  # column already exists

            # Migration: Add lot_size column to trades (Phase 2.5)
            try:
                await db.execute("ALTER TABLE trades ADD COLUMN lot_size INTEGER")
                await db.commit()
                logger.info("Database Migration: Added lot_size column to trades table.")
            except Exception:
                pass  # column already exists

            # Migration: Add new telemetry columns to trades
            for col, default_val in [
                ("origin_type", "'SIGNAL'"),
                ("resolution_type", "NULL"),
                ("created_session_id", "NULL"),
                ("resolved_session_id", "NULL"),
                ("notes", "NULL"),
            ]:
                try:
                    await db.execute(f"ALTER TABLE trades ADD COLUMN {col} TEXT DEFAULT {default_val}")
                    await db.commit()
                    logger.info(f"Database Migration: Added {col} column to trades table.")
                except Exception:
                    pass

            # Migration (BA-3): additive broker/data ownership columns. PAPER-only
            # metadata — no behavior change. Old rows default to NULL and read fine.
            for col, default_val in [
                ("market_data_provider", "NULL"),
                ("historical_data_provider", "NULL"),
                ("execution_broker", "NULL"),
                ("execution_account_id", "NULL"),
                ("execution_mode", "NULL"),
                ("execution_role", "NULL"),
            ]:
                try:
                    await db.execute(f"ALTER TABLE trades ADD COLUMN {col} TEXT DEFAULT {default_val}")
                    await db.commit()
                    logger.info(f"Database Migration (BA-3): Added {col} column to trades table.")
                except Exception:
                    pass

            # Migration (LIVE-3): additive LIVE order columns on trades. Storage
            # only — no LIVE execution. Old PAPER rows default NULL and read/display
            # unchanged; PAPER P&L math is untouched (LIVE P&L will use broker fills).
            # PRAGMA-gated so re-running adds nothing and never errors.
            async with db.execute("PRAGMA table_info(trades)") as _cur:
                _existing_cols = {row[1] for row in await _cur.fetchall()}
            _live_trade_cols: list[tuple[str, str]] = [
                ("canonical_instrument_json", "TEXT"),
                ("broker_symbol", "TEXT"),
                ("broker_instrument_token", "TEXT"),
                ("broker_order_id", "TEXT"),
                ("broker_exchange_order_id", "TEXT"),
                ("broker_parent_order_id", "TEXT"),
                ("client_order_id", "TEXT"),
                ("correlation_id", "TEXT"),
                ("order_side", "TEXT"),
                ("order_type", "TEXT"),
                ("requested_qty", "INTEGER"),
                ("filled_qty", "INTEGER DEFAULT 0"),
                ("pending_qty", "INTEGER"),
                ("avg_fill_price", "REAL"),
                ("last_fill_price", "REAL"),
                ("order_status", "TEXT"),
                ("order_status_updated_at", "TEXT"),
                ("broker_rejection_reason", "TEXT"),
                ("submitted_at", "TEXT"),
                ("acknowledged_at", "TEXT"),
                ("filled_at", "TEXT"),
                ("cancelled_at", "TEXT"),
                ("last_reconciled_at", "TEXT"),
                ("reconciliation_status", "TEXT"),
                ("reconciliation_reason", "TEXT"),
                # LIVE-24 (24B): execution identity — one uuid per LIVE strategy
                # action, shared by the trades row + both live_orders legs + fills +
                # timeline. Additive, storage-only. PAPER rows default NULL.
                ("execution_id", "TEXT"),
            ]
            _added_live: list[str] = []
            for col, coltype in _live_trade_cols:
                if col not in _existing_cols:
                    try:
                        await db.execute(f"ALTER TABLE trades ADD COLUMN {col} {coltype}")
                        _added_live.append(col)
                    except Exception:
                        pass
            if _added_live:
                await db.commit()
                logger.info(
                    "Database Migration (LIVE-3): added %d LIVE order columns to trades: %s",
                    len(_added_live), ", ".join(_added_live),
                )

            # LIVE-3: additive LIVE order/fill/event/reconciliation schema.
            # Idempotent (CREATE IF NOT EXISTS + ALTER-when-missing); inserts no rows.
            from db.live_schema import apply_live_schema
            await apply_live_schema(db)
            await db.commit()

            await db.execute("""
                CREATE TABLE IF NOT EXISTS engine_sessions (
                    session_id TEXT PRIMARY KEY,
                    index_name TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    termination_type TEXT
                )
            """)
            
            await db.execute("""
                CREATE TABLE IF NOT EXISTS trade_audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trade_id TEXT NOT NULL,
                    session_id TEXT,
                    event_type TEXT,
                    old_status TEXT,
                    new_status TEXT,
                    event_reason TEXT,
                    payload_json TEXT,
                    created_at TEXT NOT NULL
                )
            """)
            
            await db.execute("""
                CREATE TABLE IF NOT EXISTS strategy_state (
                    index_name TEXT PRIMARY KEY,
                    day_open REAL,
                    short_trades INTEGER DEFAULT 0,
                    long_trades INTEGER DEFAULT 0,
                    date TEXT
                )
            """)
            
            await db.execute("""
                CREATE TABLE IF NOT EXISTS signals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    index_name TEXT NOT NULL,
                    strike_label TEXT NOT NULL,
                    signal_type TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    strength REAL,
                    reason TEXT
                )
            """)
            
            await db.execute("""
                CREATE TABLE IF NOT EXISTS daily_pnl (
                    date TEXT PRIMARY KEY,
                    index_name TEXT NOT NULL,
                    short_trades INTEGER NOT NULL,
                    long_trades INTEGER NOT NULL,
                    realized_pnl REAL NOT NULL
                )
            """)

            await db.execute("""
                CREATE TABLE IF NOT EXISTS strike_state (
                    strike_price REAL NOT NULL,
                    date TEXT NOT NULL DEFAULT '',
                    data TEXT,
                    PRIMARY KEY (strike_price, date)
                )
            """)

            # Migration: add date column if this is an existing single-PK table
            try:
                await db.execute("ALTER TABLE strike_state ADD COLUMN date TEXT NOT NULL DEFAULT ''")
                await db.commit()
                logger.info("Database Migration: Added date column to strike_state table.")
            except Exception:
                pass

            await db.execute("""
                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    index_name TEXT NOT NULL,
                    strike_price REAL NOT NULL,
                    ohlc TEXT,
                    indicators TEXT,
                    regime TEXT,
                    trade_type TEXT,
                    signal TEXT,
                    decision TEXT,
                    rejection_reason TEXT,
                    telemetry TEXT,
                    date TEXT
                )
            """)

            await db.execute("""
                CREATE TABLE IF NOT EXISTS candles (
                    symbol TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    open REAL,
                    high REAL,
                    low REAL,
                    close REAL,
                    volume INTEGER,
                    signature TEXT,
                    fetch_time TEXT,
                    is_straddle INTEGER DEFAULT 0,
                    PRIMARY KEY (symbol, timestamp)
                )
            """)

            await db.execute("""
                CREATE TABLE IF NOT EXISTS data_quality_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    symbol TEXT,
                    message TEXT,
                    details TEXT
                )
            """)

            await db.execute("""
                CREATE TABLE IF NOT EXISTS drift_analysis (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trade_id TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    event_type TEXT NOT NULL, -- ENTRY or EXIT
                    live_price REAL,
                    replay_price REAL,
                    live_time TEXT,
                    replay_time TEXT,
                    price_drift REAL,
                    time_drift_sec REAL,
                    details TEXT
                )
            """)

            await db.execute("""
                CREATE TABLE IF NOT EXISTS strike_migrations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    index_name TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    old_strike REAL,
                    new_strike REAL,
                    old_premium REAL,
                    new_premium REAL,
                    reason TEXT,
                    details TEXT
                )
            """)

            # --- Shadow Validation & Observability ---
            await db.execute("""
                CREATE TABLE IF NOT EXISTS execution_hashes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    hash TEXT NOT NULL,
                    state_json TEXT
                )
            """)

            await db.execute("""
                CREATE TABLE IF NOT EXISTS shadow_audit_reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date TEXT NOT NULL,
                    total_bars INTEGER DEFAULT 0,
                    divergence_count INTEGER DEFAULT 0,
                    drift_count INTEGER DEFAULT 0,
                    breach_count INTEGER DEFAULT 0,
                    missed_candles INTEGER DEFAULT 0,
                    recovery_events INTEGER DEFAULT 0,
                    report_json TEXT,
                    created_at TEXT NOT NULL
                )
            """)

            await db.execute("""
                CREATE TABLE IF NOT EXISTS operational_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    event_type TEXT NOT NULL, -- RECURSIVE_RESET, ANCHOR_FAILURE, SYNTHETIC_MISALIGNMENT, CRASH_RECOVERY
                    index_name TEXT,
                    strike_label TEXT,
                    message TEXT,
                    details_json TEXT
                )
            """)
            
            await db.execute("""
                CREATE TABLE IF NOT EXISTS market_data (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)

            # PNL-B: per-row (trade-keyed) PAPER-only SL/TARGET risk controls.
            # Additive table — no change to trades or any other table. Keyed by
            # trade_id (UNIQUE). sl_value/target_value in RUPEES, compared directly
            # to trade.floating_pnl. NULL = control unset for that side.
            await db.execute("""
                CREATE TABLE IF NOT EXISTS strategy_row_risk_controls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trade_id TEXT UNIQUE NOT NULL,
                    sl_value REAL,
                    target_value REAL,
                    created_at TEXT,
                    updated_at TEXT
                )
            """)

            # Strike Selection Master (Phase B) — durable record of the strikes
            # chosen for a trading date per index, with source provenance + quote
            # evidence. One row per (trading_date, index). MANUAL wins over AUTO.
            await db.execute("""
                CREATE TABLE IF NOT EXISTS strike_selection_master (
                    trading_date TEXT NOT NULL,
                    index_name TEXT NOT NULL,
                    source TEXT NOT NULL,
                    strikes_json TEXT NOT NULL,
                    expiry TEXT,
                    quote_value REAL,
                    quote_provider TEXT,
                    quote_timestamp TEXT,
                    freshness_age_s REAL,
                    manual_override INTEGER NOT NULL DEFAULT 0,
                    applied_to_strategy_config INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT,
                    updated_at TEXT,
                    PRIMARY KEY (trading_date, index_name)
                )
            """)

            await db.execute("PRAGMA journal_mode=WAL")
            await db.commit()
            logger.info(f"Database initialized at {DB_PATH} in WAL mode.")
    except Exception as e:
        logger.error(f"Database initialization failed: {e}")


@asynccontextmanager
async def get_db_connection():
    """Context manager for database connections."""
    conn = await aiosqlite.connect(DB_PATH)
    try:
        conn.row_factory = aiosqlite.Row
        # Robustness under WAL with concurrent writers (tick loop, order poller,
        # API): wait up to 5s for a lock instead of surfacing raw SQLITE_BUSY.
        # synchronous=NORMAL is the documented safe level for WAL mode.
        await conn.execute("PRAGMA busy_timeout=5000")
        await conn.execute("PRAGMA synchronous=NORMAL")
        yield conn
    finally:
        await conn.close()
