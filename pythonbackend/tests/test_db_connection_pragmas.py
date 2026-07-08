"""Phase 1 (architecture modernization) — DB connection robustness.

Every connection from get_db_connection() must carry busy_timeout=5000 (wait for
locks instead of raising raw SQLITE_BUSY under WAL concurrency) and
synchronous=NORMAL (documented safe level for WAL). Behavior-preserving: these
PRAGMAs change lock-wait/fsync policy only, never query results.
"""
from __future__ import annotations

import pytest

import db.database as database
from db.database import get_db_connection


@pytest.mark.asyncio
async def test_connection_has_busy_timeout_and_synchronous_normal(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "pragma_test.db")
    async with get_db_connection() as conn:
        cur = await conn.execute("PRAGMA busy_timeout")
        assert (await cur.fetchone())[0] == 5000
        cur = await conn.execute("PRAGMA synchronous")
        assert (await cur.fetchone())[0] == 1  # 1 == NORMAL

        # Row factory (pre-existing contract) still applied.
        cur = await conn.execute("SELECT 1 AS one")
        row = await cur.fetchone()
        assert row["one"] == 1
