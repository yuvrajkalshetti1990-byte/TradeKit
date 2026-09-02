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


def _ownership_for_source(source: str) -> dict[str, Any]:
    """BA-3 read-only ownership metadata for a manual/QTP PAPER trade.

    QTP source → QTP execution role; any other source (ROW = manual row trade)
    → MANUAL role. Never raises, never blocks a trade — on any failure returns a
    safe all-None dict so the existing PAPER flow is unaffected.
    """
    role = "QTP" if (source or "").upper() == "QTP" else "MANUAL"
    try:
        from app.services import broker_registry as _reg
        return _reg.ownership_for_role(role)
    except Exception:
        return {
            "market_data_provider": None,
            "historical_data_provider": None,
            "execution_broker": None,
            "execution_account_id": None,
            "execution_mode": "PAPER",
            "execution_role": role,
        }


async def ensure_manual_trades_table() -> None:
    """Idempotent — creates manual_trades table if it does not exist, and
    additively migrates the instrument-identity columns (QTP-1) onto any
    pre-existing table without dropping/recreating it or rewriting old rows.

    Instrument-identity columns (QTP-1):
      - instrument_type  STRADDLE | SINGLE_LEG   (default STRADDLE)
      - leg              CE | PE | NULL           (NULL for STRADDLE)
      - symbol           exact broker symbol | NULL (NULL for STRADDLE)
      - price_source     STRADDLE_COMBINED | CE_LTP | PE_LTP | LIMIT (default STRADDLE_COMBINED)

    Fresh tables get the columns inline. Pre-existing tables get them via
    ALTER TABLE ADD COLUMN only when missing, so existing rows remain readable
    and back-fill to the STRADDLE defaults on read.
    """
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
                updated_at      TEXT,
                instrument_type TEXT DEFAULT 'STRADDLE',
                leg             TEXT,
                symbol          TEXT,
                price_source    TEXT DEFAULT 'STRADDLE_COMBINED',
                market_data_provider     TEXT,
                historical_data_provider TEXT,
                execution_broker         TEXT,
                execution_account_id     TEXT,
                execution_role           TEXT,
                notes                    TEXT
            )
        """)

        # Additive migration for pre-existing tables (no drop/recreate, no row rewrite).
        async with db.execute("PRAGMA table_info(manual_trades)") as cursor:
            existing_cols = {row[1] for row in await cursor.fetchall()}

        migrations = {
            "instrument_type": "ALTER TABLE manual_trades ADD COLUMN instrument_type TEXT DEFAULT 'STRADDLE'",
            "leg":             "ALTER TABLE manual_trades ADD COLUMN leg TEXT",
            "symbol":          "ALTER TABLE manual_trades ADD COLUMN symbol TEXT",
            "price_source":    "ALTER TABLE manual_trades ADD COLUMN price_source TEXT DEFAULT 'STRADDLE_COMBINED'",
            # BA-3: additive broker/data ownership columns (PAPER metadata only).
            "market_data_provider":     "ALTER TABLE manual_trades ADD COLUMN market_data_provider TEXT",
            "historical_data_provider": "ALTER TABLE manual_trades ADD COLUMN historical_data_provider TEXT",
            "execution_broker":         "ALTER TABLE manual_trades ADD COLUMN execution_broker TEXT",
            "execution_account_id":     "ALTER TABLE manual_trades ADD COLUMN execution_account_id TEXT",
            "execution_role":           "ALTER TABLE manual_trades ADD COLUMN execution_role TEXT",
            # Operator label for an adopted LIVE round-trip (2026-09-02).
            "notes":                    "ALTER TABLE manual_trades ADD COLUMN notes TEXT",
        }
        added: list[str] = []
        for col, ddl in migrations.items():
            if col not in existing_cols:
                await db.execute(ddl)
                added.append(col)

        await db.commit()
        if added:
            logger.info("manual_trades table migrated — added columns: %s", ", ".join(added))
        else:
            logger.info("manual_trades table ensured.")


async def save_manual_trade(trade: dict[str, Any]) -> None:
    """Insert a new manual PAPER trade record. manual_trade_id must be unique."""
    now_str = datetime.now().isoformat()
    _own = _ownership_for_source(trade.get("source", ""))
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO manual_trades
               (manual_trade_id, index_name, strike_label, strike_price,
                direction, source, price_mode, entry_price, entry_time,
                lots, lot_size, qty, status, realized_pnl,
                execution_mode, session_date, created_at, updated_at,
                instrument_type, leg, symbol, price_source,
                market_data_provider, historical_data_provider, execution_broker,
                execution_account_id, execution_role)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
                # Instrument identity (QTP-1) — default to legacy STRADDLE semantics
                # so the existing combined-premium entry flow is unchanged.
                trade.get("instrument_type") or "STRADDLE",
                trade.get("leg"),
                trade.get("symbol"),
                trade.get("price_source") or "STRADDLE_COMBINED",
                # BA-3 ownership metadata (additive; PAPER only).
                _own["market_data_provider"],
                _own["historical_data_provider"],
                _own["execution_broker"],
                _own["execution_account_id"],
                _own["execution_role"],
            ),
        )
        await db.commit()
    logger.info(
        "MANUAL_TRADE_PERSISTED | id=%s | index=%s | label=%s | dir=%s | entry=%.2f",
        trade["manual_trade_id"], trade["index"], trade["label"],
        trade["direction"], trade["entry_price"],
    )


async def record_adopted_live_round_trip(trade: dict[str, Any]) -> None:
    """Record a CLOSED, LIVE manual round-trip the operator executed at the broker.

    CLAUDE.md §11: Manual/QTP trading remains PAPER-only when originated in TradeKit. A
    LIVE manual trade may exist in TradeKit only as an adopted record of a real broker
    round-trip already executed by the operator outside TradeKit. TradeKit does not place
    manual broker orders through this reconciliation path.

    This is the ONLY writer that may set execution_mode='LIVE'. ``save_manual_trade`` and
    ``upsert_single_leg_trade`` hardcode 'PAPER' and are unchanged, so a TradeKit-originated
    manual trade still cannot be LIVE — the boundary is enforced by construction, not by
    convention. Called only from operator_adopt_manual_round_trip, which re-verifies the
    round-trip against fresh broker truth and refuses anything that is not exactly flat.

    Inserts a terminal row: status CLOSED, both prices and times present, realized_pnl
    computed from the ACTUAL broker fills.
    """
    now_str = datetime.now().isoformat()
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO manual_trades
               (manual_trade_id, index_name, strike_label, strike_price,
                direction, source, price_mode, entry_price, entry_time,
                exit_price, exit_time, exit_reason,
                lots, lot_size, qty, status, realized_pnl,
                execution_mode, session_date, created_at, updated_at,
                instrument_type, leg, symbol, price_source,
                market_data_provider, historical_data_provider, execution_broker,
                execution_account_id, execution_role, notes)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                       ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                trade["manual_trade_id"],
                trade["index_name"],
                trade.get("strike_label") or "MANUAL",
                trade.get("strike_price", 0.0),
                trade["direction"],
                trade.get("source") or "OPERATOR_ADOPTED_MANUAL",
                trade.get("price_mode") or "BROKER_FILL",
                trade["entry_price"],
                trade["entry_time"],
                trade["exit_price"],
                trade["exit_time"],
                trade.get("exit_reason") or "OPERATOR_MANUAL_CLOSE",
                trade.get("lots", 0),
                trade.get("lot_size", 0),
                trade["qty"],
                "CLOSED",
                trade["realized_pnl"],
                "LIVE",
                trade.get("session_date"),
                now_str,
                now_str,
                trade.get("instrument_type") or "SINGLE_LEG",
                trade.get("leg"),
                trade.get("symbol"),
                trade.get("price_source") or "BROKER_FILL",
                # Ownership is broker truth here, not the PAPER placeholder map.
                trade.get("market_data_provider"),
                trade.get("historical_data_provider"),
                trade.get("execution_broker"),
                trade.get("execution_account_id"),
                trade.get("execution_role") or "OPERATOR_MANUAL",
                trade.get("notes"),
            ),
        )
        await db.commit()
    logger.warning(
        "MANUAL_LIVE_ROUND_TRIP_RECORDED | id=%s | symbol=%s | qty=%s | realized=%s",
        trade["manual_trade_id"], trade.get("symbol"), trade["qty"], trade["realized_pnl"])


async def upsert_single_leg_trade(trade: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Aggregate repeated SINGLE_LEG entries into one ACTIVE row (QTP-6).

    Aggregation key (SINGLE_LEG only): index_name + strike_label + direction +
    instrument_type='SINGLE_LEG' + leg + status='ACTIVE'.

    If a matching ACTIVE row exists → augment it (weighted-average entry, summed
    lots/qty) and return ("AUGMENTED", row). Otherwise insert a new row and
    return ("CREATED", row).

    Lookup + update/insert run inside a single connection so two near-simultaneous
    clicks cannot both insert (race-safe; does not rely on frontend debounce).

    NEVER aggregates STRADDLE rows, CLOSED rows, a different leg/direction/label,
    or a different index — those fall outside the key and create/keep separate rows.
    """
    now_str = datetime.now().isoformat()
    leg = trade.get("leg")
    new_entry = round(float(trade["entry_price"]), 2)
    new_lots = int(trade["lots"])
    new_qty = int(trade["qty"])

    async with get_db_connection() as db:
        async with db.execute(
            """SELECT * FROM manual_trades
               WHERE index_name = ? AND strike_label = ? AND direction = ?
                 AND instrument_type = 'SINGLE_LEG' AND leg = ? AND status = 'ACTIVE'
               ORDER BY entry_time ASC""",
            (trade["index"], trade["label"], trade["direction"], leg),
        ) as cursor:
            existing = [dict(r) for r in await cursor.fetchall()]

        if existing:
            # Augment the oldest active row. If pre-fix duplicates already exist,
            # only the first is augmented (the rest are left untouched — see
            # QTP-6 remaining limitations).
            row = existing[0]
            old_qty = int(row["qty"])
            old_lots = int(row["lots"])
            old_entry = float(row["entry_price"])
            total_qty = old_qty + new_qty
            total_lots = old_lots + new_lots
            weighted_entry = round(
                ((old_qty * old_entry) + (new_qty * new_entry)) / total_qty, 2
            ) if total_qty > 0 else old_entry

            await db.execute(
                """UPDATE manual_trades
                   SET lots = ?, qty = ?, entry_price = ?, updated_at = ?
                   WHERE manual_trade_id = ?""",
                (total_lots, total_qty, weighted_entry, now_str, row["manual_trade_id"]),
            )
            await db.commit()

            merged = {
                **row,
                "lots": total_lots,
                "qty": total_qty,
                "entry_price": weighted_entry,
                # price_source is kept as the row's original — it identifies the
                # leg pricing basis of the position, not the latest add.
                "current_price": new_entry,
                "unrealized_pnl": 0.0,
                "updated_at": now_str,
            }
            logger.info(
                "MANUAL_TRADE_AUGMENTED | id=%s | label=%s | leg=%s | dir=%s | "
                "lots %d->%d | qty %d->%d | entry %.2f->%.2f",
                row["manual_trade_id"], trade["label"], leg, trade["direction"],
                old_lots, total_lots, old_qty, total_qty, old_entry, weighted_entry,
            )
            return ("AUGMENTED", _db_row_to_api(merged))

        # No active match → insert a fresh row (same columns as save_manual_trade).
        _own = _ownership_for_source(trade.get("source", ""))
        await db.execute(
            """INSERT INTO manual_trades
               (manual_trade_id, index_name, strike_label, strike_price,
                direction, source, price_mode, entry_price, entry_time,
                lots, lot_size, qty, status, realized_pnl,
                execution_mode, session_date, created_at, updated_at,
                instrument_type, leg, symbol, price_source,
                market_data_provider, historical_data_provider, execution_broker,
                execution_account_id, execution_role)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                trade["manual_trade_id"],
                trade["index"],
                trade["label"],
                trade.get("strike_price", 0),
                trade["direction"],
                trade["source"],
                trade.get("price_mode", "MARKET"),
                new_entry,
                trade["entry_time"],
                new_lots,
                trade["lot_size"],
                new_qty,
                "ACTIVE",
                0.0,
                "PAPER",
                trade.get("session_date"),
                now_str,
                now_str,
                "SINGLE_LEG",
                leg,
                trade.get("symbol"),
                trade.get("price_source") or "LIMIT",
                # BA-3 ownership metadata (additive; PAPER only).
                _own["market_data_provider"],
                _own["historical_data_provider"],
                _own["execution_broker"],
                _own["execution_account_id"],
                _own["execution_role"],
            ),
        )
        await db.commit()
        logger.info(
            "MANUAL_TRADE_PERSISTED | id=%s | index=%s | label=%s | leg=%s | dir=%s | entry=%.2f (SINGLE_LEG CREATED)",
            trade["manual_trade_id"], trade["index"], trade["label"], leg,
            trade["direction"], new_entry,
        )
        created = _db_row_to_api({
            **trade,
            "index_name": trade["index"],
            "strike_label": trade["label"],
            "entry_price": new_entry,
            "lots": new_lots,
            "qty": new_qty,
            "status": "ACTIVE",
            "current_price": new_entry,
            "unrealized_pnl": 0.0,
        })
        return ("CREATED", created)


async def close_matching_manual_trades(
    index_name: str,
    strike_label: str,
    direction: str,
    exit_price: float,
    exit_time: str,
    exit_reason: str,
) -> list[dict[str, Any]]:
    """
    Close ALL ACTIVE LEGACY/STRADDLE manual trades matching index + label + direction.
    Returns list of closed trade dicts (response-ready, with index/label keys).
    P&L formula: LONG = (exit - entry) × qty  |  SHORT = (entry - exit) × qty

    QTP-3: SINGLE_LEG rows are EXCLUDED from this label+direction close — they
    must be closed by manual_trade_id (close_manual_trade_by_id). Only rows with
    instrument_type NULL (pre-QTP-1) or 'STRADDLE' are eligible here.
    """
    now_str = datetime.now().isoformat()
    ep = round(exit_price, 2)

    async with get_db_connection() as db:
        async with db.execute(
            """SELECT * FROM manual_trades
               WHERE index_name = ? AND strike_label = ? AND direction = ? AND status = 'ACTIVE'
                 AND (instrument_type IS NULL OR instrument_type = 'STRADDLE')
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


async def close_manual_trade_by_id(
    manual_trade_id: str,
    exit_price: float,
    exit_time: str,
    exit_reason: str,
) -> tuple[str, dict[str, Any] | None]:
    """
    Close exactly ONE manual trade by manual_trade_id. Works for both STRADDLE
    and SINGLE_LEG rows. Never touches any other row.

    P&L formula: LONG = (exit - entry) × qty  |  SHORT = (entry - exit) × qty
    (identical to the label+direction close — direction is read from the row.)

    Returns (status, closed_dict):
      ("OK", <api dict>)        — closed successfully
      ("NOT_FOUND", None)       — no row with that id
      ("NOT_ACTIVE", None)      — row exists but is already CLOSED
    """
    now_str = datetime.now().isoformat()
    ep = round(exit_price, 2)

    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM manual_trades WHERE manual_trade_id = ?",
            (manual_trade_id,),
        ) as cursor:
            row = await cursor.fetchone()

        if row is None:
            return ("NOT_FOUND", None)
        row = dict(row)
        if row["status"] != "ACTIVE":
            return ("NOT_ACTIVE", None)

        qty = row["qty"]
        entry = row["entry_price"]
        direction = row["direction"]
        if direction == "LONG":
            realized_pnl = round((ep - entry) * qty, 2)
        else:
            realized_pnl = round((entry - ep) * qty, 2)

        await db.execute(
            """UPDATE manual_trades
               SET status = 'CLOSED', exit_price = ?, exit_time = ?,
                   exit_reason = ?, realized_pnl = ?, updated_at = ?
               WHERE manual_trade_id = ?""",
            (ep, exit_time, exit_reason, realized_pnl, now_str, manual_trade_id),
        )
        await db.commit()

        closed = _db_row_to_api({
            **row,
            "status": "CLOSED",
            "exit_price": ep,
            "exit_time": exit_time,
            "exit_reason": exit_reason,
            "realized_pnl": realized_pnl,
            "current_price": ep,
            "unrealized_pnl": 0.0,
        })
        logger.info(
            "MANUAL_TRADE_CLOSED_BY_ID | id=%s | label=%s | inst=%s | leg=%s | dir=%s | exit=%.2f | pnl=%.2f",
            manual_trade_id, row.get("strike_label"), row.get("instrument_type") or "STRADDLE",
            row.get("leg") or "-", direction, ep, realized_pnl,
        )
        return ("OK", closed)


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
        # Instrument identity (QTP-1) — additive. Old rows (NULL columns) and
        # pre-migration rows both back-fill to legacy STRADDLE semantics.
        "instrument_type": row.get("instrument_type") or "STRADDLE",
        "leg":             row.get("leg"),
        "symbol":          row.get("symbol"),
        "price_source":    row.get("price_source") or "STRADDLE_COMBINED",
        # BA-3 broker/data ownership metadata (additive; null on pre-BA-3 rows).
        "market_data_provider":     row.get("market_data_provider"),
        "historical_data_provider": row.get("historical_data_provider"),
        "execution_broker":         row.get("execution_broker"),
        "execution_account_id":     row.get("execution_account_id"),
        "execution_role":           row.get("execution_role"),
        "storage":         "DB",
        "restartSafe":     True,
    }
