"""Repair strategy trades that were routed LIVE but stamped execution_mode='PAPER'.

Root cause (fixed forward in broker_registry.ownership_for_role): the trade-row
ownership stamp hardcoded execution_mode='PAPER' from the BA-3 era when LIVE was
blocked. A LIVE-selected strategy trade that placed real broker orders was therefore
recorded as PAPER, and every panel that reads trades.execution_mode showed the wrong
mode.

Broker truth is the live_orders table: a row is written there ONLY when an order is
genuinely sent to a broker. This script finds strategy trades that have a matching
FILLED live_orders row (proof of real broker routing) but are stamped PAPER, and
corrects them to execution_mode='LIVE', execution_broker='ZERODHA'. Originals are
archived first.

READ the matches in --dry-run before applying. Run with the engine STOPPED (after
15:30 IST close) so no active trade row is being written concurrently.

    python repair_execution_mode.py --dry-run   # preview only (default)
    python repair_execution_mode.py --apply      # archive + update
    python repair_execution_mode.py --apply --all-dates   # not just today
"""
from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

DB_PATH = Path(__file__).parent.parent / "strategy_data.db"
IST = ZoneInfo("Asia/Kolkata")
ARCHIVE_TABLE = "trades_execution_mode_repair_archive"


def _today_ist() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def find_repairable(conn: sqlite3.Connection, *, all_dates: bool,
                    today: str | None = None) -> list[sqlite3.Row]:
    """Return ONLY trades PROVEN live by a matching FILLED live_orders row and not
    already stamped LIVE. Broker truth is the sole criterion: the INNER JOIN on
    live_orders(status='FILLED') means a trade with no real broker fill is never
    selected. Selected Mode is deliberately NOT consulted — this must never bulk-convert
    trades merely because the session currently routes LIVE."""
    cur = conn.cursor()
    date_filter = "" if all_dates else "AND date(t.entry_time) = ?"
    params: tuple = () if all_dates else (today or _today_ist(),)
    cur.execute(
        f"""
        SELECT t.trade_id, t.strike_label, t.direction, t.entry_time,
               t.execution_mode, t.execution_broker,
               COUNT(lo.id) AS filled_orders
        FROM trades t
        JOIN live_orders lo
          ON lo.trade_id = t.trade_id AND lo.status = 'FILLED'
        WHERE (t.execution_mode IS NULL OR t.execution_mode != 'LIVE')
          {date_filter}
        GROUP BY t.trade_id
        """,
        params,
    )
    return cur.fetchall()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true",
                    help="Apply the repair (archive + update). Default is dry-run.")
    ap.add_argument("--all-dates", action="store_true",
                    help="Repair every date, not just today's IST session.")
    ap.add_argument("--db", default=str(DB_PATH), help="Path to strategy_data.db")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    rows = find_repairable(conn, all_dates=args.all_dates)

    if not rows:
        print("No mislabeled LIVE trades found — nothing to repair.")
        conn.close()
        return

    print(f"Found {len(rows)} trade(s) routed LIVE but not stamped LIVE:\n")
    for r in rows:
        print(f"  {r['trade_id']} | {r['strike_label']} {r['direction']} | "
              f"entry={r['entry_time']} | current mode={r['execution_mode']} "
              f"broker={r['execution_broker']} | filled_orders={r['filled_orders']} → LIVE/ZERODHA")

    if not args.apply:
        print("\nDRY-RUN — no changes written. Re-run with --apply to archive + update.")
        conn.close()
        return

    # Archive originals (idempotent table), then update.
    cur.execute(
        f"""CREATE TABLE IF NOT EXISTS {ARCHIVE_TABLE} (
                trade_id TEXT, old_execution_mode TEXT, old_execution_broker TEXT,
                new_execution_mode TEXT, new_execution_broker TEXT, archived_at TEXT)"""
    )
    now = datetime.now(IST).isoformat()
    for r in rows:
        cur.execute(
            f"""INSERT INTO {ARCHIVE_TABLE}
                (trade_id, old_execution_mode, old_execution_broker,
                 new_execution_mode, new_execution_broker, archived_at)
                VALUES (?, ?, ?, ?, ?, ?)""",
            (r["trade_id"], r["execution_mode"], r["execution_broker"],
             "LIVE", "ZERODHA", now),
        )
        cur.execute(
            "UPDATE trades SET execution_mode = 'LIVE', execution_broker = 'ZERODHA' "
            "WHERE trade_id = ?",
            (r["trade_id"],),
        )
    conn.commit()
    print(f"\nApplied. Archived {len(rows)} original(s) to {ARCHIVE_TABLE}; "
          f"trades.execution_mode → LIVE, execution_broker → ZERODHA.")
    conn.close()


if __name__ == "__main__":
    main()
