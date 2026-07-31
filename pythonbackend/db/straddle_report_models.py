"""Daily Market-Open Straddle Report — schema + persistence (advisory-only).

Sibling of `db/ai_models.py`. One additive table, `daily_straddle_reports`, that
stores a per-(trading_date, index) ledger row: the market-open ATM short-straddle
actuals (gap, entry premium, 1-min & 3-min P&L) joined with a SNAPSHOT of the AI
Decision Engine's factors/prediction for that day (NIFTY only — the AI runs
NIFTY-only). This lets the UI show, day by day, what the AI predicted vs how the
market actually reacted.

Hard guarantees (mirrors ai_models.py):
  - Advisory storage ONLY — nothing here places/cancels/modifies an order or calls
    any broker API.
  - Writes ONLY to `daily_straddle_reports`. Never touches an existing table.
  - No ALTER TABLE on any pre-existing table.
  - All DDL is idempotent (CREATE TABLE/INDEX IF NOT EXISTS); re-running is safe.
  - Applied from the main.py lifespan via the fail-open `_startup_step` wrapper, NOT
    from the FROZEN `db/database.py::init_db`.

The full compact payload (factors checklist, per-leg detail, premium outlook) lives
in `report_json`; the flat columns are denormalized copies for cheap querying/sorting.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from db.database import get_db_connection

# ── Table DDL (idempotent) ──────────────────────────────────────────────────
# One row per (trading_date, index_name). A re-run for the same day overwrites
# (ON CONFLICT DO UPDATE) rather than duplicating — the 09:20 generation and the
# 15:45 outcome-enrichment both target the same row.
STRADDLE_REPORT_DDL = """
CREATE TABLE IF NOT EXISTS daily_straddle_reports (
    trading_date         TEXT,
    index_name           TEXT,
    gap_pts              REAL,
    spot_open            REAL,
    atm_strike           REAL,
    entry_total          REAL,
    pnl_1m               REAL,
    pnl_3m               REAL,
    ai_direction         TEXT,
    ai_confidence        REAL,
    ai_strategy_rec      TEXT,
    ai_premium_outlook   TEXT,
    direction_hit        INTEGER,
    actual_open_move_pct REAL,
    report_json          TEXT,
    created_at           TEXT,
    updated_at           TEXT,
    PRIMARY KEY (trading_date, index_name)
)
"""

STRADDLE_REPORT_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_straddle_reports_index_date "
    "ON daily_straddle_reports (index_name, trading_date DESC)"
)

_ALL_DDL = (STRADDLE_REPORT_DDL, STRADDLE_REPORT_INDEX_DDL)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def apply_straddle_report_schema(db) -> None:
    """Idempotently create the table + index on a caller-supplied connection
    (no commit here). Single source of truth for the report schema."""
    for ddl in _ALL_DDL:
        await db.execute(ddl)


async def ensure_straddle_report_tables() -> None:
    """Idempotently create the report schema on its own connection + commit.
    Called from the main.py lifespan. Safe to call repeatedly."""
    async with get_db_connection() as db:
        await apply_straddle_report_schema(db)
        await db.commit()


# ── Persistence ─────────────────────────────────────────────────────────────
async def upsert_straddle_report(payload: dict[str, Any]) -> None:
    """Insert-or-update one report row keyed on (trading_date, index_name).

    `payload` carries both the flat scalar fields and any nested structures
    (factors checklist, per-leg detail); the whole dict is stored as report_json
    while the queryable scalars are denormalized into columns. A re-run overwrites
    the row; created_at is preserved on update, updated_at always refreshed.
    """
    trading_date = payload.get("tradingDate") or payload.get("trading_date")
    index_name = payload.get("indexName") or payload.get("index_name")
    now = _now_iso()
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO daily_straddle_reports
               (trading_date, index_name, gap_pts, spot_open, atm_strike,
                entry_total, pnl_1m, pnl_3m, ai_direction, ai_confidence,
                ai_strategy_rec, ai_premium_outlook, direction_hit,
                actual_open_move_pct, report_json, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(trading_date, index_name) DO UPDATE SET
                 gap_pts              = excluded.gap_pts,
                 spot_open            = excluded.spot_open,
                 atm_strike           = excluded.atm_strike,
                 entry_total          = excluded.entry_total,
                 pnl_1m               = excluded.pnl_1m,
                 pnl_3m               = excluded.pnl_3m,
                 ai_direction         = excluded.ai_direction,
                 ai_confidence        = excluded.ai_confidence,
                 ai_strategy_rec      = excluded.ai_strategy_rec,
                 ai_premium_outlook   = excluded.ai_premium_outlook,
                 direction_hit        = excluded.direction_hit,
                 actual_open_move_pct = excluded.actual_open_move_pct,
                 report_json          = excluded.report_json,
                 updated_at           = excluded.updated_at""",
            (
                trading_date,
                index_name,
                payload.get("gapPts"),
                payload.get("spotOpen"),
                payload.get("atmStrike"),
                payload.get("entryTotal"),
                payload.get("pnl1m"),
                payload.get("pnl3m"),
                payload.get("aiDirection"),
                payload.get("aiConfidence"),
                payload.get("aiStrategyRec"),
                payload.get("aiPremiumOutlook"),
                payload.get("directionHit"),
                payload.get("actualOpenMovePct"),
                json.dumps(payload, separators=(",", ":")),
                now,
                now,
            ),
        )
        await db.commit()


def _row_to_dict(row) -> dict[str, Any]:
    """Return the stored payload (report_json) enriched with row-level timestamps.
    report_json is the canonical shape the UI consumes; scalar columns are a
    denormalized copy already present inside it."""
    d = dict(row)
    raw = d.get("report_json")
    if raw:
        try:
            payload = json.loads(raw)
            payload["createdAt"] = d.get("created_at")
            payload["updatedAt"] = d.get("updated_at")
            return payload
        except (ValueError, TypeError):
            pass
    d.pop("report_json", None)
    return d


async def get_straddle_reports(
    index_name: str, limit: int = 30
) -> list[dict[str, Any]]:
    """Most-recent report rows for an index, newest first."""
    async with get_db_connection() as db:
        async with db.execute(
            """SELECT * FROM daily_straddle_reports
               WHERE index_name = ?
               ORDER BY trading_date DESC LIMIT ?""",
            (index_name, limit),
        ) as cur:
            rows = await cur.fetchall()
    return [_row_to_dict(r) for r in rows]


async def get_straddle_report(
    trading_date: str, index_name: str
) -> dict[str, Any] | None:
    """One report row for a specific date/index, or None."""
    async with get_db_connection() as db:
        async with db.execute(
            """SELECT * FROM daily_straddle_reports
               WHERE trading_date = ? AND index_name = ?""",
            (trading_date, index_name),
        ) as cur:
            row = await cur.fetchone()
    return _row_to_dict(row) if row else None
