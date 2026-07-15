"""The execution_mode repair must convert ONLY broker-proven trades.

User-flagged safety requirement: --dry-run should surface only trades whose LIVE mode
can be established from live_orders (a FILLED broker fill exists); it must NEVER
bulk-convert trades merely because Selected Mode currently routes LIVE.

find_repairable() keys exclusively on an INNER JOIN to live_orders(status='FILLED') and
never consults Selected Mode, so these properties hold by construction — locked here.
"""
from __future__ import annotations

import sqlite3

import pytest

import repair_execution_mode as repair


def _mk_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE trades (
            trade_id TEXT PRIMARY KEY, strike_label TEXT, direction TEXT,
            entry_time TEXT, execution_mode TEXT, execution_broker TEXT);
        CREATE TABLE live_orders (
            id TEXT PRIMARY KEY, trade_id TEXT, status TEXT);
        """
    )
    return conn


def _add_trade(conn, tid, mode="PAPER", entry="2026-07-15T09:15:40+05:30"):
    conn.execute(
        "INSERT INTO trades (trade_id, strike_label, direction, entry_time, "
        "execution_mode, execution_broker) VALUES (?, 'S3', 'SHORT', ?, ?, 'ZERODHA')",
        (tid, entry, mode),
    )


def _add_order(conn, oid, tid, status):
    conn.execute(
        "INSERT INTO live_orders (id, trade_id, status) VALUES (?, ?, ?)",
        (oid, tid, status),
    )


def test_only_broker_filled_trades_are_selected():
    conn = _mk_db()
    # A: PAPER trade WITH a FILLED broker order → PROVEN live → selected.
    _add_trade(conn, "T_proven")
    _add_order(conn, "o1", "T_proven", "FILLED")
    # B: PAPER trade with NO broker order at all → pure paper → NOT selected.
    _add_trade(conn, "T_paper_no_order")
    # C: PAPER trade whose only broker order is NOT filled (rejected) → NOT selected.
    _add_trade(conn, "T_rejected_order")
    _add_order(conn, "o3", "T_rejected_order", "REJECTED")
    conn.commit()

    ids = {r["trade_id"] for r in repair.find_repairable(conn, all_dates=True)}
    assert ids == {"T_proven"}, (
        f"Only broker-FILLED trades may be repaired. Got: {ids}")


def test_already_live_trade_is_skipped():
    conn = _mk_db()
    _add_trade(conn, "T_live", mode="LIVE")
    _add_order(conn, "o1", "T_live", "FILLED")
    conn.commit()
    assert repair.find_repairable(conn, all_dates=True) == [], (
        "A trade already stamped LIVE must not be re-selected.")


def test_selected_mode_is_never_consulted():
    """No paper trade is converted just because the session routes LIVE — the selector
    has no dependency on Selected Mode; a paper trade without a FILLED order stays out
    regardless of any global mode."""
    conn = _mk_db()
    for i in range(5):
        _add_trade(conn, f"T_paper_{i}")  # PAPER, no broker orders
    conn.commit()
    assert repair.find_repairable(conn, all_dates=True) == [], (
        "Paper trades with no broker fills must never be converted.")


def test_date_scope_defaults_to_today():
    conn = _mk_db()
    _add_trade(conn, "T_today", entry="2026-07-15T09:15:40+05:30")
    _add_order(conn, "o1", "T_today", "FILLED")
    _add_trade(conn, "T_old", entry="2026-07-10T09:15:40+05:30")
    _add_order(conn, "o2", "T_old", "FILLED")
    conn.commit()

    today_only = {r["trade_id"] for r in
                  repair.find_repairable(conn, all_dates=False, today="2026-07-15")}
    assert today_only == {"T_today"}
    all_dates = {r["trade_id"] for r in repair.find_repairable(conn, all_dates=True)}
    assert all_dates == {"T_today", "T_old"}
