"""
Signal flow monitor — P0 live market validation.

Tails audit_logs every 60s and prints any non-FLAT decisions or real signals.
Separate from snapshot monitor — run in a second terminal.

Captures for each signal bar:
  timestamp | strike | T.MODE | T.TYPE | regime | signal | decision | rejection_reason

Usage:
    cd pythonbackend
    python scratch/monitor_signals.py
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
POLL_SEC = 60


def _get_today() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def _tail(conn: sqlite3.Connection, since_id: int, today: str) -> list[dict]:
    cur = conn.execute(
        """
        SELECT id, timestamp, strike_price,
               json_extract(indicators, '$.tMode') as t_mode,
               trade_type,
               regime,
               signal,
               decision,
               rejection_reason
        FROM audit_logs
        WHERE date = ? AND id > ?
        ORDER BY id ASC
        """,
        (today, since_id),
    )
    rows = []
    for r in cur.fetchall():
        rows.append({
            "id":               r[0],
            "timestamp":        r[1],
            "strike_price":     r[2],
            "t_mode":           r[3],
            "t_type":           r[4],
            "regime":           r[5],
            "signal":           r[6],
            "decision":         r[7],
            "rejection_reason": r[8],
        })
    return rows


def _is_interesting(row: dict) -> bool:
    return (
        row["decision"] != "FLAT"
        or row["signal"] not in ("NONE", "—", None, "")
    )


def main():
    today = _get_today()
    log_path = LOG_DIR / f"signals_{today}.jsonl"
    print(f"Tailing audit_logs for {today}. Logging to {log_path}")
    print("Printing non-FLAT decisions and real signals only.\n")

    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row

    # Seed: start from current max id so we only see NEW rows
    cur = conn.execute("SELECT COALESCE(MAX(id), 0) FROM audit_logs WHERE date = ?", (today,))
    last_id = cur.fetchone()[0]
    print(f"Starting from audit_logs id={last_id}\n")

    while True:
        today = _get_today()
        rows = _tail(conn, last_id, today)
        for row in rows:
            last_id = row["id"]
            with open(log_path, "a") as f:
                f.write(json.dumps(row) + "\n")
            if _is_interesting(row):
                tag = "SIGNAL" if row["decision"] != "FLAT" else "COND"
                print(
                    f"[{row['timestamp']}] {tag}"
                    f"  strike={row['strike_price']}"
                    f"  T.MODE={row['t_mode']}"
                    f"  T.TYPE={row['t_type']}"
                    f"  regime={row['regime']}"
                    f"  signal={row['signal']}"
                    f"  decision={row['decision']}"
                    f"  reason={row['rejection_reason']}"
                )
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
