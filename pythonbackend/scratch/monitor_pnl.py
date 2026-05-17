"""
P&L lifecycle monitor — P0 live market validation.

Tails the trades table and prints every status transition:
  ENTRY → ACTIVE → EXIT → CLOSED

Also prints current open P&L for active trades every poll cycle.

Usage:
    cd pythonbackend
    python scratch/monitor_pnl.py
"""

import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
DB_PATH = Path(__file__).parent.parent.parent / "strategy_data.db"
LOG_DIR = Path(__file__).parent / "logs"
LOG_DIR.mkdir(exist_ok=True)
POLL_SEC = 30


def _get_today() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def _fetch_trades(conn: sqlite3.Connection, today: str) -> list[dict]:
    cur = conn.execute(
        """
        SELECT trade_id, strike_label, strike_price, direction, option_type,
               entry_price, entry_time,
               exit_price, exit_time, exit_reason,
               lots, realized_pnl, floating_pnl,
               status, signal_type, origin_type, resolution_type,
               created_session_id
        FROM trades
        WHERE date = ?
        ORDER BY entry_time ASC
        """,
        (today,),
    )
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def _fmt_trade(t: dict) -> str:
    pnl_str = ""
    if t["status"] == "CLOSED" and t["realized_pnl"] is not None:
        pnl_str = f"  realized_pnl={t['realized_pnl']:+.2f}"
    elif t["floating_pnl"] is not None:
        pnl_str = f"  floating_pnl={t['floating_pnl']:+.2f}"
    return (
        f"  trade_id={t['trade_id']}"
        f"  label={t['strike_label']}"
        f"  strike={t['strike_price']}"
        f"  dir={t['direction']}"
        f"  lots={t['lots']}"
        f"  entry={t['entry_price']} @ {t['entry_time']}"
        f"  status={t['status']}"
        f"{pnl_str}"
        + (f"  exit_reason={t['exit_reason']}" if t["exit_reason"] else "")
    )


def main():
    today = _get_today()
    log_path = LOG_DIR / f"pnl_{today}.jsonl"
    print(f"Monitoring trades for {today}. Logging to {log_path}")
    print(f"Polling every {POLL_SEC}s.\n")

    conn = sqlite3.connect(str(DB_PATH))

    seen_statuses: dict[str, str] = {}  # trade_id → last known status

    while True:
        today = _get_today()
        trades = _fetch_trades(conn, today)

        new_entries = []
        transitions = []
        active_trades = []

        for t in trades:
            tid = t["trade_id"]
            status = t["status"]
            prev = seen_statuses.get(tid)

            if prev is None:
                new_entries.append(t)
                seen_statuses[tid] = status
            elif prev != status:
                transitions.append((prev, t))
                seen_statuses[tid] = status

            if status in ("OPEN", "ACTIVE"):
                active_trades.append(t)

        for t in new_entries:
            msg = f"[ENTRY] {_fmt_trade(t)}"
            print(msg)
            with open(log_path, "a") as f:
                f.write(json.dumps({"event": "ENTRY", **t}) + "\n")

        for (prev_status, t) in transitions:
            event = "EXIT" if t["status"] == "CLOSED" else f"TRANSITION:{prev_status}->{t['status']}"
            msg = f"[{event}]{_fmt_trade(t)}"
            print(msg)
            with open(log_path, "a") as f:
                f.write(json.dumps({"event": event, **t}) + "\n")

        if active_trades:
            now_str = datetime.now(IST).strftime("%H:%M:%S")
            print(f"\n[ACTIVE @ {now_str}] {len(active_trades)} open trade(s):")
            for t in active_trades:
                print(_fmt_trade(t))
            print()

        if not trades and not seen_statuses:
            print(f"[{datetime.now(IST).strftime('%H:%M:%S')}] No trades yet today.")

        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
