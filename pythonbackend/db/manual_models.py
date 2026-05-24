"""
Manual PAPER trade persistence layer.

Separate from the strategy `trades` table intentionally:
- Strategy trades are engine/system-owned (origin_type=SIGNAL)
- Manual/QTP trades are user-owned (PAPER simulation only)

Keeping them in separate tables prevents:
- orphan cleanup from touching manual trades
- load_active_trades() from seeing manual trades
- chart markers from picking up manual trades
- StrikeState.banked from being affected
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

from db.database import get_db_connection

logger = logging.getLogger(__name__)


async def ensure_manual_trades_table() -> None:
    """Idempotent — creates manual_trades table if it does not exist."""
    async with get_db_connection() as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS manual_trades (
                manual_trade_id TEXT PRIMARY KEY,
                index_name      TEXT NOT NULL,
                strike_label    TEXT NOT NULL,
                strike_price    REAL DEFAULT 0,
                direction       TEXT NOT NULL,
                source          TEXT NOT NULL,
                price_mode      TEXT NOT NULL DEFAULT 'MARKET',
                entry_price     REAL NOT NULL,
                entry_time      TEXT NOT NULL,
                exit_price      REAL,
                exit_time       TEXT,
                exit_reason     TEXT,
                lots            INTEGER NOT NULL,
                lot_size        INTEGER NOT NULL,
                qty             INTEGER NOT NULL,
                status          TEXT NOT NULL DEFAULT 'ACTIVE',
                realized_pnl    REAL DEFAULT 0,
                execution_mode  TEXT DEFAULT 'PAPER',
                session_date    TEXT,
                created_at      TEXT,
                updated_at      TEXT
            )
        """)
        await db.commit()
        logger.info("manual_trades table ensured.")


async def save_manual_trade(trade: dict[str, Any]) -> None:
    """Insert a new manual PAPER trade record. manual_trade_id must be unique."""
    now_str = datetime.now().isoformat()
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO manual_trades
               (manual_trade_id, index_name, strike_label, strike_price,
                direction, source, price_mode, entry_price, entry_time,
                lots, lot_size, qty, status, realized_pnl,
                execution_mode, session_date, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                trade["manual_trade_id"],
                trade["index"],
                trade["label"],
                trade.get("strike_price", 0),
                trade["direction"],
                trade["source"],
                trade.get("price_mode", "MARKET"),
                trade["entry_price"],
                trade["entry_time"],
                trade["lots"],
                trade["lot_size"],
                trade["qty"],
                "ACTIVE",
                0.0,
                "PAPER",
                trade.get("session_date"),
                now_str,
                now_str,
            ),
        )
        await db.commit()
    logger.info(
        "MANUAL_TRADE_PERSISTED | id=%s | index=%s | label=%s | dir=%s | entry=%.2f",
        trade["manual_trade_id"], trade["index"], trade["label"],
        trade["direction"], trade["entry_price"],
    )


async def close_matching_manual_trades(
    index_name: str,
    strike_label: str,
    direction: str,
    exit_price: float,
    exit_time: str,
    exit_reason: str,
) -> list[dict[str, Any]]:
    """
    Close ALL ACTIVE manual trades matching index + label + direction.
    Returns list of closed trade dicts (response-ready, with index/label keys).
    P&L formula: LONG = (exit - entry) × qty  |  SHORT = (entry - exit) × qty
    """
    now_str = datetime.now().isoformat()
    ep = round(exit_price, 2)

    async with get_db_connection() as db:
        async with db.execute(
            """SELECT * FROM manual_trades
               WHERE index_name = ? AND strike_label = ? AND direction = ? AND status = 'ACTIVE'
               ORDER BY entry_time ASC""",
            (index_name, strike_label, direction),
        ) as cursor:
            rows = [dict(r) for r in await cursor.fetchall()]

        if not rows:
            return []

        closed: list[dict[str, Any]] = []
        for row in rows:
            qty = row["qty"]
            entry = row["entry_price"]
            if direction == "LONG":
                realized_pnl = round((ep - entry) * qty, 2)
            else:
                realized_pnl = round((entry - ep) * qty, 2)

            await db.execute(
                """UPDATE manual_trades
                   SET status = 'CLOSED', exit_price = ?, exit_time = ?,
                       exit_reason = ?, realized_pnl = ?, updated_at = ?
                   WHERE manual_trade_id = ?""",
                (ep, exit_time, exit_reason, realized_pnl, now_str, row["manual_trade_id"]),
            )
            closed.append(_db_row_to_api(
                {**row,
                 "status": "CLOSED",
                 "exit_price": ep,
                 "exit_time": exit_time,
                 "exit_reason": exit_reason,
                 "realized_pnl": realized_pnl,
                 "current_price": ep,
                 "unrealized_pnl": 0.0,
                 }
            ))
            logger.info(
                "MANUAL_TRADE_CLOSED | id=%s | label=%s | dir=%s | exit=%.2f | pnl=%.2f",
                row["manual_trade_id"], strike_label, direction, ep, realized_pnl,
            )

        await db.commit()
        return closed


async def list_manual_trades(index_name: str) -> tuple[list[dict], list[dict]]:
    """
    Return (active_rows, closed_rows) for an index, newest first.
    Floating P&L is NOT computed here — caller injects current_price and unrealized_pnl.
    """
    async with get_db_connection() as db:
        async with db.execute(
            """SELECT * FROM manual_trades
               WHERE index_name = ? ORDER BY entry_time DESC""",
            (index_name,),
        ) as cursor:
            rows = [dict(r) for r in await cursor.fetchall()]

    active = [_db_row_to_api(r) for r in rows if r["status"] == "ACTIVE"]
    closed = [_db_row_to_api(r) for r in rows if r["status"] == "CLOSED"]
    return active, closed


async def get_manual_trade(manual_trade_id: str) -> dict[str, Any] | None:
    """Return a single manual trade by ID, or None if not found."""
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM manual_trades WHERE manual_trade_id = ?",
            (manual_trade_id,),
        ) as cursor:
            row = await cursor.fetchone()
            return _db_row_to_api(dict(row)) if row else None


def _default_scope_state() -> dict[str, Any]:
    return {
        "highest_mtm": 0.0,
        "active_stop": None,
        "halted": False,
        "halt_reason": None,
        "halt_time": None,
    }


def _default_mtm_state(session_date: str) -> dict[str, Any]:
    return {
        "session_date": session_date,
        "scopes": {
            "account": _default_scope_state(),
            "strategy": _default_scope_state(),
            "manual": _default_scope_state(),
        },
    }


async def load_mtm_state(index_name: str) -> dict[str, Any]:
    """Load today's MTM state from market_data KV store. Returns default if missing or stale.
    Migrates old flat format to scoped format automatically.
    """
    from db.models import load_market_data
    today = datetime.now().strftime("%Y-%m-%d")
    raw = await load_market_data(f"mtm_state_{index_name}")
    if raw:
        try:
            state = json.loads(raw)
            if state.get("session_date") == today:
                # Migrate old flat state (no "scopes" key) to scoped format
                if "scopes" not in state:
                    state = {
                        "session_date": today,
                        "scopes": {
                            "account": {
                                "highest_mtm": state.get("highest_mtm", 0.0),
                                "active_stop": state.get("active_stop"),
                                "halted": state.get("halted", False),
                                "halt_reason": state.get("halt_reason"),
                                "halt_time": state.get("halt_time"),
                            },
                            "strategy": _default_scope_state(),
                            "manual": _default_scope_state(),
                        },
                    }
                return state
        except Exception:
            pass
    return _default_mtm_state(today)


async def save_mtm_state(index_name: str, state: dict[str, Any]) -> None:
    """Persist MTM state to market_data KV store."""
    from db.models import save_market_data
    await save_market_data(f"mtm_state_{index_name}", json.dumps(state))


def _db_row_to_api(row: dict[str, Any]) -> dict[str, Any]:
    """Map DB column names to the API/frontend field names expected by OngoingTradesTable."""
    return {
        "manual_trade_id": row["manual_trade_id"],
        "index":           row.get("index_name", row.get("index", "")),
        "label":           row.get("strike_label", row.get("label", "")),
        "strike_price":    row.get("strike_price", 0),
        "direction":       row["direction"],
        "source":          row["source"],
        "price_mode":      row.get("price_mode", "MARKET"),
        "lots":            row["lots"],
        "lot_size":        row["lot_size"],
        "qty":             row["qty"],
        "entry_price":     round(row["entry_price"], 2),
        "current_price":   round(row.get("current_price", row["entry_price"]), 2),
        "unrealized_pnl":  round(row.get("unrealized_pnl", 0.0), 2),
        "exit_price":      round(row["exit_price"], 2) if row.get("exit_price") is not None else None,
        "exit_time":       row.get("exit_time"),
        "exit_reason":     row.get("exit_reason"),
        "realized_pnl":    round(row.get("realized_pnl") or 0.0, 2),
        "entry_time":      row["entry_time"],
        "status":          row["status"],
        "execution_mode":  row.get("execution_mode", "PAPER"),
        "storage":         "DB",
        "restartSafe":     True,
    }
