"""Task 15 — Query / write baseline.

Pins the DB write footprint of a deterministic session replay: row counts per
table after replay_session(high_vol_day). A net-new write or unexpected count
change is Final-Gate criterion 8 ("no new DB writes"). Tables with volatile
runtime rows (e.g. audit/session logs with timestamps) are counted but their
exact counts are the current-truth baseline.
"""
from __future__ import annotations
import sqlite3
import pytest
from tests.characterization._harness import assert_or_capture


def _table_counts(db_path) -> dict:
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
        tables = [r[0] for r in cur.fetchall()]
        counts = {}
        for t in tables:
            try:
                cur.execute(f'SELECT COUNT(*) FROM "{t}"')
                counts[t] = cur.fetchone()[0]
            except sqlite3.Error:
                counts[t] = None
        return counts
    finally:
        conn.close()


def test_query_write_baseline(runner_for_scenario):
    sr = runner_for_scenario("high_vol_day")
    sr.replay_session()
    counts = _table_counts(sr._db_path)
    # Only assert tables that actually received writes (drop all-zero noise for stability)
    written = {t: n for t, n in counts.items() if n}
    assert_or_capture("query_write_baseline_high_vol_day", written)
