"""
Database Models — functions for persisting strategy objects.
"""

from __future__ import annotations

import json
from typing import Any
import logging
from datetime import datetime

from db.database import get_db_connection
from app.strategy.types import TradeState, IndexType, StrikeLabel, OptionType, TradeDirection, SignalType, ExitReason

logger = logging.getLogger(__name__)

async def record_trade_event(
    trade_id: str,
    session_id: str | None,
    event_type: str,
    old_status: str | None,
    new_status: str | None,
    reason: str | None = None,
    payload: dict | None = None,
    db: aiosqlite.Connection | None = None
) -> None:
    """Append-only audit event log for trade state transitions."""
    if db is None:
        async with get_db_connection() as new_db:
            await _execute_audit_insert(new_db, trade_id, session_id, event_type, old_status, new_status, reason, payload)
            await new_db.commit()
    else:
        await _execute_audit_insert(db, trade_id, session_id, event_type, old_status, new_status, reason, payload)

async def _execute_audit_insert(db: aiosqlite.Connection, trade_id, session_id, event_type, old_status, new_status, reason, payload):
    await db.execute(
        """
        INSERT INTO trade_audit_events 
        (trade_id, session_id, event_type, old_status, new_status, event_reason, payload_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            trade_id,
            session_id,
            event_type,
            old_status,
            new_status,
            reason,
            json.dumps(payload) if payload else None,
            datetime.now().isoformat()
        )
    )


async def save_trade(trade: TradeState, status: str = "CLOSED", date_str: str = "") -> None:
    """Save or update a trade in the database with strict provenance immutability.

    The row write is a SINGLE atomic upsert. It used to be SELECT-then-INSERT/UPDATE
    across three statements on a deferred-isolation connection, so a concurrent writer
    on the same trade_id (the 1 Hz tick loop's update_floating_pnl vs the entry/exit
    paths) could slip into the gap between the read and the write: both callers saw
    "no row", both took the INSERT branch, and the loser raised IntegrityError on the
    trade_id PRIMARY KEY -- inside the entry path, i.e. after broker legs had filled.

    Immutability is now enforced by the SQL itself instead of by branching: the
    DO UPDATE clause names ONLY the mutable columns, so origin_type, entry_price,
    entry_time, lots, provenance and the created-session/entry-snapshot fields are
    physically unreachable on the update path.

    NOT fixed here, deliberately: concurrent saves remain last-writer-wins on the
    mutable columns, so a stale status="ACTIVE" save issued after a CLOSED write
    still reopens the row. That is an ordering problem in the callers, not an
    atomicity gap in this function, and refusing it here would be new behaviour in
    a frozen file -- it would also break the legitimate CLOSED -> ACTIVE paths
    (operator adoption, the repair scripts).
    """
    async with get_db_connection() as db:
        # Read only to classify the audit event and to decide whether the ownership
        # stamp is worth computing. NOT a correctness gate any more -- the upsert
        # below is atomic regardless of what this sees.
        async with db.execute("SELECT status, origin_type FROM trades WHERE trade_id = ?", (trade.trade_id,)) as cursor:
            existing = await cursor.fetchone()

        old_status = existing[0] if existing else None

        # BA-3: stamp broker/data ownership (read-only routing lookup) on
        # strategy PAPER trades. Skipped for replay rows so backtest stays
        # byte-identical and does no per-trade file read. Never blocks a trade.
        # Still gated on `not existing` so the 1 Hz floating-pnl saves do not pay for
        # a routing lookup on every tick; the provenance columns are insert-only in
        # the SQL below, so a stale read here cannot corrupt them either way.
        _own: dict | None = None
        if not existing and not getattr(trade, "is_replay", False):
            try:
                from app.services import broker_registry as _reg
                _own = _reg.ownership_for_role("STRATEGY")
            except Exception:
                _own = None

        await db.execute(
                """
                INSERT INTO trades
                (trade_id, index_name, strike_label, strike_price, direction, option_type,
                 entry_price, entry_time, exit_price, exit_time, exit_reason, lots, lot_size,
                 realized_pnl, status, current_price, highest_high, lowest_low,
                 sl_safe, trailing_sl_active, trailing_sl_level, floating_pnl, date,
                 source, is_replay, prev_regime, execution_score, signal_type,
                 origin_type, resolution_type, created_session_id, resolved_session_id,
                 entry_snapshot_json, exit_snapshot_json,
                 market_data_provider, historical_data_provider, execution_broker,
                 execution_account_id, execution_mode, execution_role)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trade_id) DO UPDATE SET
                    exit_price          = excluded.exit_price,
                    exit_time           = excluded.exit_time,
                    exit_reason         = excluded.exit_reason,
                    realized_pnl        = excluded.realized_pnl,
                    status              = excluded.status,
                    current_price       = excluded.current_price,
                    highest_high        = excluded.highest_high,
                    lowest_low          = excluded.lowest_low,
                    sl_safe             = excluded.sl_safe,
                    trailing_sl_active  = excluded.trailing_sl_active,
                    trailing_sl_level   = excluded.trailing_sl_level,
                    floating_pnl        = excluded.floating_pnl,
                    resolution_type     = excluded.resolution_type,
                    resolved_session_id = excluded.resolved_session_id,
                    exit_snapshot_json  = excluded.exit_snapshot_json
                """,
                (
                    trade.trade_id,
                    trade.index.value if hasattr(trade.index, "value") else trade.index,
                    trade.strike_label.value if hasattr(trade.strike_label, "value") else trade.strike_label,
                    trade.strike_price,
                    trade.direction.value if hasattr(trade.direction, "value") else trade.direction,
                    trade.option_type.value if hasattr(trade.option_type, "value") else trade.option_type,
                    trade.entry_price,
                    trade.entry_time.isoformat() if trade.entry_time else None,
                    trade.exit_price if trade.exit_time else None,
                    trade.exit_time.isoformat() if trade.exit_time else None,
                    trade.exit_reason.value if hasattr(trade.exit_reason, "value") else trade.exit_reason,
                    trade.lots,
                    trade.lot_size if trade.lot_size else None,
                    trade.realized_pnl if trade.exit_time else None,
                    status,
                    trade.current_price,
                    trade.highest_high,
                    trade.lowest_low,
                    1 if trade.sl_safe else 0,
                    1 if trade.trailing_sl_active else 0,
                    trade.trailing_sl_level,
                    trade.floating_pnl,
                    date_str,
                    getattr(trade, "source", "LIVE").value if hasattr(getattr(trade, "source", "LIVE"), "value") else getattr(trade, "source", "LIVE"),
                    1 if getattr(trade, "is_replay", False) else 0,
                    getattr(trade, "prev_regime", None),
                    getattr(trade, "execution_score", None),
                    trade.signal_type.value if hasattr(trade, "signal_type") and hasattr(trade.signal_type, "value") else getattr(trade, "signal_type", "base"),
                    trade.origin_type.value if hasattr(trade.origin_type, "value") else trade.origin_type,
                    trade.resolution_type.value if trade.resolution_type and hasattr(trade.resolution_type, "value") else (trade.resolution_type if trade.resolution_type else None),
                    trade.created_session_id,
                    trade.resolved_session_id,
                    getattr(trade, "entry_snapshot_json", None),
                    getattr(trade, "exit_snapshot_json", None),
                    _own["market_data_provider"] if _own else None,
                    _own["historical_data_provider"] if _own else None,
                    _own["execution_broker"] if _own else None,
                    _own["execution_account_id"] if _own else None,
                    _own["execution_mode"] if _own else None,
                    _own["execution_role"] if _own else None,
                )
        )

        # Which branch did the upsert actually take? get_db_connection() yields a
        # fresh connection, so last_insert_rowid() is 0 until an INSERT succeeds on
        # it, and the DO UPDATE path performs no insert. This is the authoritative
        # answer even if the SELECT above raced a concurrent writer: the audit event
        # is classified from what the database did, not from what we predicted.
        async with db.execute("SELECT last_insert_rowid()") as cursor:
            row_inserted = bool((await cursor.fetchone())[0])

        if row_inserted:
            await record_trade_event(trade.trade_id, trade.created_session_id, "TRADE_OPEN", None, status, payload={"origin": trade.origin_type}, db=db)
        elif old_status is not None and old_status != status:
            # `old_status is None` here means the SELECT saw no row but the upsert
            # still took the UPDATE path -- i.e. we lost a race to a concurrent
            # first-save. The winner already logged TRADE_OPEN; logging a
            # None -> ACTIVE "transition" on top of it would be noise, not truth.
            await record_trade_event(trade.trade_id, trade.resolved_session_id, "STATE_TRANSITION", old_status, status, reason=trade.exit_reason.value if hasattr(trade.exit_reason, "value") else trade.exit_reason, db=db)
        await db.commit()


async def load_active_trades(index_name: str, date_str: str = None) -> list[TradeState]:
    """Load all active trades for an index to rehydrate memory state. Optionally filters by date."""
    trades = []
    async with get_db_connection() as db:
        query = "SELECT * FROM trades WHERE index_name = ? AND status = 'ACTIVE'"
        params = [index_name]
        
        if date_str:
            query += " AND date = ?"
            params.append(date_str)
            
        async with db.execute(query, params) as cursor:
            rows = await cursor.fetchall()
            for row in rows:
                row_dict = dict(row)
                t = TradeState(
                    trade_id=row_dict["trade_id"],
                    index=IndexType(row_dict["index_name"]),
                    strike_label=StrikeLabel(row_dict["strike_label"]),
                    strike_price=row_dict["strike_price"],
                    option_type=OptionType(row_dict["option_type"]),
                    direction=TradeDirection(row_dict["direction"]),
                    signal_type=SignalType(row_dict.get("signal_type")) if row_dict.get("signal_type") else SignalType.TREND,
                    entry_price=row_dict["entry_price"],
                    entry_time=datetime.fromisoformat(row_dict["entry_time"]) if row_dict["entry_time"] else None,
                    lots=row_dict["lots"],
                    lot_size=row_dict.get("lot_size") or 0,
                    highest_high=row_dict.get("highest_high") or row_dict["entry_price"],
                    lowest_low=row_dict.get("lowest_low") or row_dict["entry_price"],
                    current_price=row_dict.get("current_price") or row_dict["entry_price"],
                )
                t.sl_safe = bool(row_dict["sl_safe"])
                t.trailing_sl_active = bool(row_dict["trailing_sl_active"])
                t.trailing_sl_level = row_dict.get("trailing_sl_level") or 0.0
                t.floating_pnl = row_dict.get("floating_pnl") or 0.0
                setattr(t, "prev_regime", row_dict.get("prev_regime"))
                setattr(t, "execution_score", row_dict.get("execution_score"))
                from app.strategy.types import TradeSource
                t.is_replay = bool(row_dict.get("is_replay"))
                
                # Rehydrate new telemetry and session fields
                from app.strategy.types import TradeOrigin, TradeResolution
                t.origin_type = TradeOrigin(row_dict.get("origin_type", "SIGNAL"))
                res_type = row_dict.get("resolution_type")
                t.resolution_type = TradeResolution(res_type) if res_type else None
                t.created_session_id = row_dict.get("created_session_id")
                t.resolved_session_id = row_dict.get("resolved_session_id")
                
                trades.append(t)
    return trades


async def save_strategy_state(
    index_name: str, day_open: float, short_trades: int, long_trades: int, date_str: str
) -> None:
    """Save global strategy state variables."""
    async with get_db_connection() as db:
        await db.execute(
            """
            INSERT OR REPLACE INTO strategy_state 
            (index_name, day_open, short_trades, long_trades, date)
            VALUES (?, ?, ?, ?, ?)
            """,
            (index_name, day_open, short_trades, long_trades, date_str)
        )
        await db.commit()


async def load_strategy_state(index_name: str, current_date: str) -> dict[str, Any]:
    """Load global strategy state. Resets counters if date doesn't match."""
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM strategy_state WHERE index_name = ?",
            (index_name,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                if row["date"] == current_date:
                    return {
                        "day_open": row["day_open"],
                        "short_trades": row["short_trades"],
                        "long_trades": row["long_trades"],
                        "date": row["date"]
                    }
                else:
                    return {
                        "day_open": 0.0,
                        "short_trades": 0,
                        "long_trades": 0,
                        "date": current_date
                    }
            return {
                "day_open": 0.0,
                "short_trades": 0,
                "long_trades": 0,
                "date": current_date
            }


async def save_signal(
    index_name: str, strike_label: str, signal_type: str, direction: str,
    strength: float, reason: str, timestamp: str
) -> None:
    """Save a generated signal."""
    async with get_db_connection() as db:
        await db.execute(
            """
            INSERT INTO signals 
            (timestamp, index_name, strike_label, signal_type, direction, strength, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (timestamp, index_name, strike_label, signal_type, direction, strength, reason)
        )
        await db.commit()

async def save_strike_state(strike_price: float, state_dict: dict, date_str: str = "") -> None:
    """Save the current strike state as JSON to the database, keyed by (strike_price, date)."""
    async with get_db_connection() as db:
        await db.execute(
            'INSERT OR REPLACE INTO strike_state (strike_price, date, data) VALUES (?, ?, ?)',
            (strike_price, date_str, json.dumps(state_dict))
        )
        await db.commit()

async def load_strike_state_json(strike_price: float, date_str: str | None = None) -> dict | None:
    """Load the strike state from the database. If date_str is provided, only returns a row
    matching that date — stale rows from prior sessions are silently ignored."""
    async with get_db_connection() as db:
        if date_str:
            async with db.execute(
                'SELECT data FROM strike_state WHERE strike_price = ? AND date = ?',
                (strike_price, date_str)
            ) as cursor:
                row = await cursor.fetchone()
        else:
            async with db.execute(
                'SELECT data FROM strike_state WHERE strike_price = ? ORDER BY date DESC LIMIT 1',
                (strike_price,)
            ) as cursor:
                row = await cursor.fetchone()
        if row:
            return json.loads(row[0])
    return None

async def load_last_session_snapshot() -> tuple[str | None, list[dict]]:
    """
    Return all strike_state rows for the most recent date in the DB.
    Used by get_table_snapshot() when the engine is offline.
    Returns (last_date, [{"strike_price": float, "data": dict}, ...]) ordered by strike_price.
    """
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT MAX(date) as max_date FROM strike_state WHERE date != ''"
        ) as cursor:
            row = await cursor.fetchone()
        if not row or not row["max_date"]:
            return None, []
        last_date = row["max_date"]
        async with db.execute(
            "SELECT strike_price, data FROM strike_state WHERE date = ? ORDER BY strike_price",
            (last_date,)
        ) as cursor:
            rows = await cursor.fetchall()
    result = []
    for r in rows:
        raw = r["data"] if isinstance(r, dict) else r[1]
        if raw:
            try:
                result.append({"strike_price": r["strike_price"] if isinstance(r, dict) else r[0],
                                "data": json.loads(raw)})
            except Exception:
                pass
    return last_date, result


async def save_market_data(key: str, value: str) -> None:
    async with get_db_connection() as db:
        await db.execute(
            "INSERT OR REPLACE INTO market_data (key, value, updated_at) VALUES (?, ?, ?)",
            (key, value, datetime.utcnow().isoformat())
        )
        await db.commit()


async def load_market_data(key: str) -> str | None:
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT value FROM market_data WHERE key = ?", (key,)
        ) as cursor:
            row = await cursor.fetchone()
    if row:
        return row["value"] if isinstance(row, dict) else row[0]
    return None


# ---------------------------------------------------------------------------
# PNL-B: per-row (trade-keyed) PAPER-only SL/TARGET risk controls CRUD.
# Mirrors the save/load_market_data connection style. Values in RUPEES.
# ---------------------------------------------------------------------------

async def get_row_risk_controls(trade_id: str) -> dict | None:
    """Return {'sl': float|None, 'target': float|None, 'updated_at': str|None}
    for the given trade_id, or None if no controls row exists."""
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT sl_value, target_value, updated_at FROM strategy_row_risk_controls WHERE trade_id = ?",
            (trade_id,),
        ) as cursor:
            row = await cursor.fetchone()
    if not row:
        return None
    return {
        "sl": row["sl_value"],
        "target": row["target_value"],
        "updated_at": row["updated_at"],
    }


async def upsert_row_risk_controls(trade_id: str, sl: float | None, target: float | None) -> dict:
    """Insert or update SL/TARGET controls for a trade_id. created_at set on
    insert, updated_at always refreshed. Stores None for null sides."""
    now = datetime.now().isoformat()
    async with get_db_connection() as db:
        await db.execute(
            """
            INSERT INTO strategy_row_risk_controls (trade_id, sl_value, target_value, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(trade_id) DO UPDATE SET
                sl_value = excluded.sl_value,
                target_value = excluded.target_value,
                updated_at = excluded.updated_at
            """,
            (trade_id, sl, target, now, now),
        )
        await db.commit()
    return {"sl": sl, "target": target, "updated_at": now}


async def delete_row_risk_controls(trade_id: str) -> None:
    """Remove any SL/TARGET controls row for a trade_id (no-op if absent)."""
    async with get_db_connection() as db:
        await db.execute(
            "DELETE FROM strategy_row_risk_controls WHERE trade_id = ?",
            (trade_id,),
        )
        await db.commit()


async def load_all_row_risk_controls() -> dict[str, dict]:
    """Bulk read for the tick loop: trade_id -> {'sl': float|None, 'target': float|None}."""
    out: dict[str, dict] = {}
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT trade_id, sl_value, target_value FROM strategy_row_risk_controls"
        ) as cursor:
            rows = await cursor.fetchall()
    for row in rows:
        out[row["trade_id"]] = {"sl": row["sl_value"], "target": row["target_value"]}
    return out


async def load_trade_history(
    strike_price: float = None, limit: int = None, date: str = None
) -> list[dict]:
    """Load trade history from the database.

    Args:
        strike_price: optional filter by strike.
        limit: optional row cap (most recent first).
        date: optional filter by IST trading date string ("YYYY-MM-DD"), matched
            against the `trades.date` column. Used by the consecutive-loss risk
            switch to scope the streak to the current session. Additive and
            backward compatible — existing callers that omit it are unaffected.
    """
    async with get_db_connection() as db:
        query = "SELECT * FROM trades"
        clauses = []
        params = []
        if strike_price:
            clauses.append("strike_price = ?")
            params.append(strike_price)
        if date:
            clauses.append("date = ?")
            params.append(date)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY entry_time DESC"
        if limit:
            query += " LIMIT ?"
            params.append(limit)

        async with db.execute(query, params) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

# save_operational_event moved to db/audit.py (Phase 3 — breaks the
# fyers_model -> db.models -> broker_registry -> fyers_model cycle).
# Re-exported here so existing importers keep working.
from db.audit import save_operational_event  # noqa: F401,E402

async def save_audit_log(
    timestamp: str, index_name: str, strike_price: float, ohlc: dict, 
    indicators: dict, regime: str, trade_type: str, signal: str, 
    decision: str, rejection_reason: str, telemetry: dict, date_str: str
) -> None:
    """Save a detailed audit log entry."""
    async with get_db_connection() as db:
        await db.execute(
            """
            INSERT INTO audit_logs 
            (timestamp, index_name, strike_price, ohlc, indicators, regime, 
             trade_type, signal, decision, rejection_reason, telemetry, date)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                timestamp, index_name, strike_price, json.dumps(ohlc), 
                json.dumps(indicators), regime, trade_type, signal, 
                decision, rejection_reason, json.dumps(telemetry), date_str
            )
        )
        await db.commit()

import hashlib

def calculate_candle_signature(ohlc: dict) -> str:
    """Calculate a stable hash of OHLC values."""
    s = f"{ohlc.get('open')}|{ohlc.get('high')}|{ohlc.get('low')}|{ohlc.get('close')}|{ohlc.get('volume')}"
    return hashlib.md5(s.encode()).hexdigest()

async def save_candle_snapshot(symbol: str, timestamp: str, ohlc: dict, is_straddle: bool = False) -> None:
    """Save a candle snapshot to the database."""
    sig = calculate_candle_signature(ohlc)
    now_str = datetime.now().isoformat()
    async with get_db_connection() as db:
        await db.execute(
            """
            INSERT OR REPLACE INTO candles 
            (symbol, timestamp, open, high, low, close, volume, signature, fetch_time, is_straddle)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                symbol, timestamp, ohlc.get('open'), ohlc.get('high'), ohlc.get('low'), 
                ohlc.get('close'), ohlc.get('volume', 0), sig, now_str, 1 if is_straddle else 0
            )
        )
        await db.commit()

async def detect_candle_revision(symbol: str, timestamp: str, new_ohlc: dict) -> bool:
    """Detect if a candle has been revised by the broker."""
    new_sig = calculate_candle_signature(new_ohlc)
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT signature FROM candles WHERE symbol = ? AND timestamp = ?", 
            (symbol, timestamp)
        ) as cursor:
            row = await cursor.fetchone()
            if row and row[0] != new_sig:
                return True
    return False

async def log_data_quality_event(event_type: str, symbol: str, message: str, details: dict = None) -> None:
    """Log a data quality event."""
    now_str = datetime.now().isoformat()
    async with get_db_connection() as db:
        await db.execute(
            "INSERT INTO data_quality_logs (timestamp, event_type, symbol, message, details) VALUES (?, ?, ?, ?, ?)",
            (now_str, event_type, symbol, message, json.dumps(details) if details else None)
        )
        await db.commit()

async def save_strike_migration(
    index_name: str, timestamp: str, old_strike: float, new_strike: float, 
    old_premium: float, new_premium: float, reason: str, details: dict = None
) -> None:
    """Save a strike migration event."""
    async with get_db_connection() as db:
        await db.execute(
            """
            INSERT INTO strike_migrations 
            (index_name, timestamp, old_strike, new_strike, old_premium, new_premium, reason, details)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                index_name, timestamp, old_strike, new_strike, 
                old_premium, new_premium, reason, json.dumps(details) if details else None
            )
        )
        await db.commit()

# ---------------------------------------------------------------------------
# Engine Session & Lifecycle Reconciliation
# ---------------------------------------------------------------------------

async def create_engine_session(session_id: str, index_name: str) -> None:
    """Create a new engine session record."""
    now_str = datetime.now().isoformat()
    async with get_db_connection() as db:
        await db.execute(
            "INSERT INTO engine_sessions (session_id, index_name, started_at) VALUES (?, ?, ?)",
            (session_id, index_name, now_str)
        )
        await db.commit()

async def close_engine_session(session_id: str, termination_type: str) -> None:
    """Close an engine session with a termination type."""
    now_str = datetime.now().isoformat()
    async with get_db_connection() as db:
        await db.execute(
            "UPDATE engine_sessions SET ended_at = ?, termination_type = ? WHERE session_id = ?",
            (now_str, termination_type, session_id)
        )
        await db.commit()

async def get_last_engine_session(index_name: str) -> dict | None:
    """Get the last engine session for an index."""
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM engine_sessions WHERE index_name = ? ORDER BY started_at DESC LIMIT 1",
            (index_name,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return dict(row)
    return None

async def cancel_all_active_trades(index_name: str, exit_reason: str, shutdown_reason: str, session_id: str | None = None) -> int:
    """Transition all ACTIVE trades for an index to CANCELLED with resolution tracing."""
    now_str = datetime.now().isoformat()
    async with get_db_connection() as db:
        # Get active SIGNAL trades to record events for each.
        # origin_type='SIGNAL' guard: manual/QTP trades are in-memory (_manual_trades dict)
        # and never reach this table as ACTIVE, but the filter is explicit for safety.
        async with db.execute(
            "SELECT trade_id FROM trades WHERE index_name = ? AND status = 'ACTIVE' AND origin_type = 'SIGNAL'",
            (index_name,)
        ) as cursor:
            active_ids = [row[0] for row in await cursor.fetchall()]

        count = len(active_ids)

        if count > 0:
            res_type = "CANCELLED_BY_ENGINE_STOP"
            if shutdown_reason == "CRASH_RECOVERY":
                res_type = "CANCELLED_BY_RECOVERY"

            await db.execute(
                """
                UPDATE trades
                SET status = 'CANCELLED', exit_time = ?, exit_reason = ?,
                    resolution_type = ?, resolved_session_id = ?
                WHERE index_name = ? AND status = 'ACTIVE' AND origin_type = 'SIGNAL'
                """,
                (now_str, exit_reason, res_type, session_id, index_name)
            )

            # Record audit events for each cancellation
            for trade_id in active_ids:
                await record_trade_event(
                    trade_id=trade_id,
                    session_id=session_id,
                    event_type="SYSTEM_CANCELLATION",
                    old_status="ACTIVE",
                    new_status="CANCELLED",
                    reason=res_type,
                    db=db
                )

            # Log this reconciliation
            logger.warning(f"LIFECYCLE RECONCILIATION: Cancelled {count} orphaned ACTIVE SIGNAL trades for {index_name} due to {shutdown_reason}.")
            await db.commit()
            
        return count

async def cancel_stale_prior_day_active_trades(
    index_name: str, today_str: str, session_id: str | None = None
) -> int:
    """Cancel SIGNAL trades that are ACTIVE but dated before today.

    Safety net for both CLEAN_START and CRASH_RECOVERY. If a prior session ended
    without running stop() (e.g. SIGKILL), any ACTIVE trades from that day will
    linger in the DB. This function ensures they cannot survive into a new trading day.
    """
    now_str = datetime.now().isoformat()
    async with get_db_connection() as db:
        async with db.execute(
            """SELECT trade_id FROM trades
               WHERE index_name = ? AND status = 'ACTIVE'
               AND origin_type = 'SIGNAL' AND (date IS NULL OR date != ?)""",
            (index_name, today_str),
        ) as cursor:
            stale_ids = [row[0] for row in await cursor.fetchall()]

        count = len(stale_ids)
        if count > 0:
            await db.execute(
                """UPDATE trades
                   SET status = 'CANCELLED', exit_time = ?,
                       exit_reason = 'ENGINE_STOP',
                       resolution_type = 'CANCELLED_BY_STALE_RESTART',
                       resolved_session_id = ?
                   WHERE index_name = ? AND status = 'ACTIVE'
                   AND origin_type = 'SIGNAL' AND (date IS NULL OR date != ?)""",
                (now_str, session_id, index_name, today_str),
            )
            for trade_id in stale_ids:
                await record_trade_event(
                    trade_id=trade_id,
                    session_id=session_id,
                    event_type="STALE_TRADE_CLEANUP",
                    old_status="ACTIVE",
                    new_status="CANCELLED",
                    reason="CANCELLED_BY_STALE_RESTART",
                    db=db,
                )
            logger.warning(
                f"STALE_TRADE_CLEANUP: cancelled {count} prior-day ACTIVE SIGNAL trade(s) "
                f"for {index_name} (today={today_str})"
            )
            await db.commit()
        return count


async def cancel_active_trades_by_ids(
    index_name: str,
    trade_ids: list[str],
    exit_reason: str,
    resolution_type: str,
    session_id: str | None = None,
) -> int:
    """Cancel a SPECIFIC set of ACTIVE SIGNAL trades with an explicit reason.

    Used by PAPER crash-recovery reconciliation to close only the trades proven
    invalid (label-not-in-config, duplicate-active-for-strike) — never a blanket
    cancel of valid same-day ACTIVE trades. origin_type='SIGNAL' guard keeps
    manual/QTP trades untouched. No schema change; mirrors cancel_all_active_trades.
    """
    if not trade_ids:
        return 0
    now_str = datetime.now().isoformat()
    placeholders = ",".join("?" for _ in trade_ids)
    async with get_db_connection() as db:
        async with db.execute(
            f"""SELECT trade_id FROM trades
                WHERE index_name = ? AND status = 'ACTIVE' AND origin_type = 'SIGNAL'
                AND trade_id IN ({placeholders})""",
            (index_name, *trade_ids),
        ) as cursor:
            ids = [row[0] for row in await cursor.fetchall()]

        count = len(ids)
        if count > 0:
            await db.execute(
                f"""UPDATE trades
                    SET status = 'CANCELLED', exit_time = ?, exit_reason = ?,
                        resolution_type = ?, resolved_session_id = ?
                    WHERE index_name = ? AND status = 'ACTIVE' AND origin_type = 'SIGNAL'
                    AND trade_id IN ({placeholders})""",
                (now_str, exit_reason, resolution_type, session_id, index_name, *ids),
            )
            for trade_id in ids:
                await record_trade_event(
                    trade_id=trade_id,
                    session_id=session_id,
                    event_type="SYSTEM_CANCELLATION",
                    old_status="ACTIVE",
                    new_status="CANCELLED",
                    reason=resolution_type,
                    db=db,
                )
            await db.commit()
        return count


async def get_db_active_count(index_name: str, date_str: str = None) -> int:
    """Get the true count of ACTIVE trades from the database."""
    async with get_db_connection() as db:
        query = "SELECT COUNT(*) FROM trades WHERE index_name = ? AND status = 'ACTIVE'"
        params = [index_name]
        if date_str:
            query += " AND date = ?"
            params.append(date_str)
            
        async with db.execute(query, params) as cursor:
            return (await cursor.fetchone())[0]

# ---------------------------------------------------------------------------
# Shadow Validation Persistence
# ---------------------------------------------------------------------------

async def save_execution_hash(session_id: str, timestamp: str, hash_val: str, state_dict: dict = None) -> None:
    """Persist deterministic execution hash for long-duration auditing."""
    async with get_db_connection() as db:
        await db.execute(
            "INSERT INTO execution_hashes (session_id, timestamp, hash, state_json) VALUES (?, ?, ?, ?)",
            (session_id, timestamp, hash_val, json.dumps(state_dict, default=lambda o: o.isoformat() if isinstance(o, datetime) else str(o)) if state_dict else None)
        )
        await db.commit()

async def save_shadow_report(date_str: str, summary: dict, report_details: dict) -> None:
    """Save a daily shadow validation report."""
    now_str = datetime.now().isoformat()
    async with get_db_connection() as db:
        await db.execute(
            """
            INSERT INTO shadow_audit_reports 
            (date, total_bars, divergence_count, drift_count, breach_count, 
             missed_candles, recovery_events, report_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                date_str,
                summary.get("total_bars", 0),
                summary.get("divergence_count", 0),
                summary.get("drift_count", 0),
                summary.get("breach_count", 0),
                summary.get("missed_candles", 0),
                summary.get("recovery_events", 0),
                json.dumps(report_details),
                now_str
            )
        )
        await db.commit()
