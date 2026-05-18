#!/usr/bin/env python3
"""
Repair corrupted 09:15 forced-entry prices caused by broker subscription snapshot.

Root cause: Fyers WS initial snapshot at market open stamps last_traded_time=09:15
(current session) while still serving previous-session LTP. The existing ltt>=session_open
guard passed, causing forced entries at stale prices.
Now fixed via vol_traded_today > 0 guard (Session 13 — strategy_runner.py _tick_update).
This script repairs the already-captured corrupted rows in today's trades table.

PREREQUISITE: Stop the engine before running. Restart after.
Running with the engine active risks the tick loop overwriting lowest_low/highest_high
corrections on the next save_trade() call.

Usage (from pythonbackend/):
    python repair_entry_prices.py

Dry-run (no writes):
    python repair_entry_prices.py --dry-run
"""

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# ── Config ──────────────────────────────────────────────────────────────────

DB_PATH = Path(__file__).parent.parent / "strategy_data.db"
IST = ZoneInfo("Asia/Kolkata")
TODAY = datetime.now(IST).strftime("%Y-%m-%d")
LOT_SIZE_NIFTY = 65

# Proven corrupted entries: strike_label -> (corrupted_entry_price, correct_entry_price)
# correct_entry_price = 09:15 straddle (CE+PE combined) OPEN from live candle
REPAIR_MAP: dict[str, tuple[float, float]] = {
    "S2": (377.25, 293.80),
    "S3": (338.95, 310.00),
    "S4": (232.50, 285.00),
}
PRICE_MATCH_TOLERANCE = 0.50  # ₹ — guards against accidental row collision

# ── P&L formula (mirrors close_trade() in trade_state.py) ───────────────────

def recalc_realized_pnl(direction: str, entry: float, exit_price: float, lots: int) -> float:
    if direction == "SHORT":
        return (entry - exit_price) * lots * LOT_SIZE_NIFTY
    return (exit_price - entry) * lots * LOT_SIZE_NIFTY


# ── Main ─────────────────────────────────────────────────────────────────────

def main(dry_run: bool) -> None:
    if not DB_PATH.exists():
        print(f"ERROR: DB not found at {DB_PATH}")
        sys.exit(1)

    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row

    mode_label = "DRY RUN" if dry_run else "LIVE"
    print(f"\n{'='*70}")
    print(f"ENTRY REPAIR SCRIPT  [{mode_label}]  date={TODAY}")
    print(f"DB: {DB_PATH}")
    print(f"{'='*70}\n")

    # ── STEP 1: Create archive table ─────────────────────────────────────────
    conn.execute("""
        CREATE TABLE IF NOT EXISTS trades_entry_repair_archive (
            archive_id           INTEGER PRIMARY KEY AUTOINCREMENT,
            archived_at          TEXT NOT NULL,
            repair_note          TEXT,
            trade_id             TEXT,
            index_name           TEXT,
            strike_label         TEXT,
            strike_price         REAL,
            direction            TEXT,
            option_type          TEXT,
            entry_price          REAL,
            entry_time           TEXT,
            exit_price           REAL,
            exit_time            TEXT,
            exit_reason          TEXT,
            lots                 INTEGER,
            realized_pnl         REAL,
            status               TEXT,
            current_price        REAL,
            highest_high         REAL,
            lowest_low           REAL,
            sl_safe              INTEGER,
            trailing_sl_active   INTEGER,
            trailing_sl_level    REAL,
            floating_pnl         REAL,
            date                 TEXT,
            source               TEXT,
            is_replay            INTEGER,
            prev_regime          TEXT,
            execution_score      REAL,
            signal_type          TEXT,
            origin_type          TEXT,
            resolution_type      TEXT,
            created_session_id   TEXT,
            resolved_session_id  TEXT
        )
    """)

    # ── STEP 2: Identify, archive, and update corrupted rows ─────────────────
    rows_archived = 0
    rows_modified = 0
    report: list[dict] = []

    for label, (old_price, new_price) in REPAIR_MAP.items():
        cur = conn.execute(
            """
            SELECT * FROM trades
            WHERE  index_name  = 'NIFTY'
              AND  strike_label = ?
              AND  date         = ?
              AND  source       = 'LIVE'
              AND  ABS(entry_price - ?) < ?
            """,
            (label, TODAY, old_price, PRICE_MATCH_TOLERANCE),
        )
        rows = cur.fetchall()

        if not rows:
            print(f"[{label}]  No corrupted row found "
                  f"(expected entry≈{old_price}, date={TODAY}) — skipping.")
            continue

        for row in rows:
            d = dict(row)
            tid         = d["trade_id"]
            status      = d["status"]
            direction   = d["direction"]
            lots        = d["lots"] or 1
            exit_price  = d["exit_price"]
            old_entry   = d["entry_price"]
            old_pnl     = d["realized_pnl"]
            old_ll      = d["lowest_low"]
            old_hh      = d["highest_high"]

            # ── Archive original row ──────────────────────────────────────
            if not dry_run:
                conn.execute(
                    """
                    INSERT INTO trades_entry_repair_archive (
                        archived_at, repair_note, trade_id, index_name, strike_label,
                        strike_price, direction, option_type, entry_price, entry_time,
                        exit_price, exit_time, exit_reason, lots, realized_pnl, status,
                        current_price, highest_high, lowest_low, sl_safe,
                        trailing_sl_active, trailing_sl_level, floating_pnl, date,
                        source, is_replay, prev_regime, execution_score, signal_type,
                        origin_type, resolution_type, created_session_id, resolved_session_id
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        datetime.now(IST).isoformat(),
                        f"snapshot_entry_corruption | old_entry={old_entry:.2f}",
                        d["trade_id"], d["index_name"], d["strike_label"],
                        d["strike_price"], d["direction"], d["option_type"],
                        d["entry_price"], d["entry_time"], d["exit_price"],
                        d["exit_time"], d["exit_reason"], d["lots"],
                        d["realized_pnl"], d["status"], d["current_price"],
                        d["highest_high"], d["lowest_low"], d["sl_safe"],
                        d["trailing_sl_active"], d["trailing_sl_level"],
                        d["floating_pnl"], d["date"], d["source"],
                        d["is_replay"], d["prev_regime"], d["execution_score"],
                        d["signal_type"], d["origin_type"], d["resolution_type"],
                        d["created_session_id"], d["resolved_session_id"],
                    ),
                )
            rows_archived += 1

            # ── Compute corrected values ──────────────────────────────────
            new_entry   = new_price
            new_pnl     = None

            if status == "CLOSED" and exit_price is not None:
                new_pnl = recalc_realized_pnl(direction, new_entry, exit_price, lots)

            # Only reset TSL anchors that are still pinned to the corrupted entry.
            # If the tick loop has already moved them (market movement), preserve them.
            new_ll = old_ll
            new_hh = old_hh
            if old_ll is not None and abs(old_ll - old_entry) < PRICE_MATCH_TOLERANCE:
                new_ll = new_entry
            if old_hh is not None and abs(old_hh - old_entry) < PRICE_MATCH_TOLERANCE:
                new_hh = new_entry

            # ── Apply update ──────────────────────────────────────────────
            if not dry_run:
                if status == "CLOSED":
                    conn.execute(
                        """
                        UPDATE trades
                        SET    entry_price  = ?,
                               realized_pnl = ?,
                               highest_high = ?,
                               lowest_low   = ?
                        WHERE  trade_id = ?
                        """,
                        (new_entry, new_pnl, new_hh, new_ll, tid),
                    )
                else:
                    # ACTIVE: entry + TSL anchors only.
                    # floating_pnl is recalculated by tick loop on next run.
                    conn.execute(
                        """
                        UPDATE trades
                        SET    entry_price  = ?,
                               highest_high = ?,
                               lowest_low   = ?
                        WHERE  trade_id = ?
                        """,
                        (new_entry, new_hh, new_ll, tid),
                    )
            rows_modified += 1

            report.append({
                "label":       label,
                "trade_id":    tid,
                "status":      status,
                "direction":   direction,
                "lots":        lots,
                "old_entry":   old_entry,
                "new_entry":   new_entry,
                "exit_price":  exit_price,
                "old_pnl":     old_pnl,
                "new_pnl":     new_pnl,
                "old_ll":      old_ll,
                "new_ll":      new_ll,
                "old_hh":      old_hh,
                "new_hh":      new_hh,
            })

    if not dry_run:
        conn.commit()
    conn.close()

    # ── STEP 3: Report ────────────────────────────────────────────────────────
    print(f"Rows archived : {rows_archived}")
    print(f"Rows modified : {rows_modified}  {'(dry-run — no writes)' if dry_run else ''}")

    if not report:
        print("\nNo corrupted rows found. Nothing to repair.")
        return

    HDR = (
        f"\n{'Label':<6} {'Status':<8} {'Dir':<6} {'Lots':>4}  "
        f"{'OldEntry':>10} {'NewEntry':>10}  "
        f"{'ExitPx':>10}  "
        f"{'OldPNL(₹)':>13} {'NewPNL(₹)':>13}  "
        f"{'OldLL':>10} {'NewLL':>10}"
    )
    print(HDR)
    print("-" * len(HDR.rstrip()))
    for r in report:
        pnl_delta = (r["new_pnl"] or 0) - (r["old_pnl"] or 0) if r["new_pnl"] is not None else 0
        print(
            f"{r['label']:<6} {r['status']:<8} {r['direction']:<6} {r['lots']:>4}  "
            f"{r['old_entry']:>10.2f} {r['new_entry']:>10.2f}  "
            f"{(r['exit_price'] or 0):>10.2f}  "
            f"{(r['old_pnl'] or 0):>13.2f} {(r['new_pnl'] or 0):>13.2f}  "
            f"{(r['old_ll'] or 0):>10.2f} {(r['new_ll'] or 0):>10.2f}  "
            f"PNL_DELTA={pnl_delta:+.2f}"
        )

    # P&L consistency check
    total_old = sum(r["old_pnl"] or 0 for r in report if r["new_pnl"] is not None)
    total_new = sum(r["new_pnl"] or 0 for r in report if r["new_pnl"] is not None)
    print(f"\nTotal realized P&L across repaired CLOSED rows:")
    print(f"  Before repair : ₹{total_old:,.2f}")
    print(f"  After  repair : ₹{total_new:,.2f}")
    print(f"  Delta         : ₹{total_new - total_old:+,.2f}")

    print(f"\n{'='*70}")
    if dry_run:
        print("DRY RUN complete — no writes made. Re-run without --dry-run to apply.")
    else:
        print("REPAIR COMPLETE.")
        print()
        print("Next steps:")
        print("  1. Restart engine: bash start-all.sh --rebuild")
        print("  2. On restart, _sync_strike_state_from_db() reloads corrected")
        print("     entry prices and recalculates banked P&L from new realized_pnl.")
        print("  3. Verify UI P&L table shows consistent values.")
    print(f"{'='*70}\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Repair corrupted 09:15 entry prices.")
    parser.add_argument("--dry-run", action="store_true", help="Print changes without writing.")
    args = parser.parse_args()
    main(dry_run=args.dry_run)
