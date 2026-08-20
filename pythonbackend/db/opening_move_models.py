"""Opening Move Strike — schema + persistence (advisory-only).

Sibling of `db/ai_models.py` / `db/straddle_report_models.py`. Two additive
tables:

  - `opening_move_predictions`: one row per (trading_date, index_name) — the
    pre-09:13 prediction of which S1–S5 strike is most likely to make +10..+15
    premium points in the first minute after the 09:15 open, under two
    INDEPENDENT rankings (MAX MOVEMENT and RISK-ADJUSTED). The full camelCase
    payload (candidates, provenance, flags) lives in `prediction_json`; flat
    columns are denormalized copies for cheap querying.
  - `opening_move_outcomes`: post-open actuals per candidate leg per horizon
    (60/180/300 s) — premium, MFE/MAE, +10/+15 hits, time-to-target. All 10
    candidate legs are captured (counterfactual learning), not just winners.

Hard guarantees (mirrors ai_models.py):
  - Advisory storage ONLY — nothing here places/cancels/modifies an order or
    calls any broker API.
  - Writes ONLY to the two tables above. Never touches an existing table.
  - All DDL is idempotent; re-running is safe.
  - Applied from the main.py lifespan via the fail-open `_startup_step`
    wrapper, NOT from the FROZEN `db/database.py::init_db`.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from db.database import get_db_connection

# ── Table DDL (idempotent) ──────────────────────────────────────────────────
OPENING_MOVE_PREDICTIONS_DDL = """
CREATE TABLE IF NOT EXISTS opening_move_predictions (
    trading_date     TEXT,
    index_name       TEXT,
    status           TEXT,
    no_trade_reason  TEXT,
    trigger_type     TEXT,
    direction        TEXT,
    confidence       REAL,
    option_side      TEXT,
    spot_ref         REAL,
    spot_source      TEXT,
    prev_close       REAL,
    gap_pts          REAL,
    atm_iv_pct       REAL,
    iv_source        TEXT,
    sigma_1m_pts     REAL,
    mu_1m_pts        REAL,
    max_move_winner  TEXT,
    risk_adj_winner  TEXT,
    prediction_json  TEXT,
    params_version   TEXT,
    error            TEXT,
    created_at       TEXT,
    updated_at       TEXT,
    PRIMARY KEY (trading_date, index_name)
)
"""

OPENING_MOVE_OUTCOMES_DDL = """
CREATE TABLE IF NOT EXISTS opening_move_outcomes (
    trading_date   TEXT,
    index_name     TEXT,
    label          TEXT,
    option_type    TEXT,
    symbol         TEXT,
    horizon_s      INTEGER,
    open_premium   REAL,
    premium_at     REAL,
    move_pts       REAL,
    mfe_pts        REAL,
    mae_pts        REAL,
    hit_10         INTEGER,
    hit_15         INTEGER,
    tt_10_s        REAL,
    tt_15_s        REAL,
    samples        INTEGER,
    capture_source TEXT,
    created_at     TEXT,
    PRIMARY KEY (trading_date, index_name, label, option_type, horizon_s)
)
"""

_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_om_pred_index_date "
    "ON opening_move_predictions (index_name, trading_date DESC)",
    "CREATE INDEX IF NOT EXISTS idx_om_out_date "
    "ON opening_move_outcomes (trading_date, index_name)",
)

_ALL_DDL = (OPENING_MOVE_PREDICTIONS_DDL, OPENING_MOVE_OUTCOMES_DDL) + _INDEX_DDL

# Scalar columns denormalized out of the camelCase payload, in table order.
_SCALAR_KEYS = (
    ("status", "status"),
    ("noTradeReason", "no_trade_reason"),
    ("triggerType", "trigger_type"),
    ("direction", "direction"),
    ("confidence", "confidence"),
    ("optionSide", "option_side"),
    ("spotRef", "spot_ref"),
    ("spotSource", "spot_source"),
    ("prevClose", "prev_close"),
    ("gapPts", "gap_pts"),
    ("atmIvPct", "atm_iv_pct"),
    ("ivSource", "iv_source"),
    ("sigma1mPts", "sigma_1m_pts"),
    ("mu1mPts", "mu_1m_pts"),
    ("maxMoveWinner", "max_move_winner"),
    ("riskAdjWinner", "risk_adj_winner"),
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def apply_opening_move_schema(db) -> None:
    """Idempotently create tables + indexes on a caller-supplied connection
    (no commit here). Single source of truth for the schema."""
    for ddl in _ALL_DDL:
        await db.execute(ddl)


async def ensure_opening_move_tables() -> None:
    """Idempotently create the schema on its own connection + commit.
    Called from the main.py lifespan. Safe to call repeatedly."""
    async with get_db_connection() as db:
        await apply_opening_move_schema(db)
        await db.commit()


# ── Predictions ─────────────────────────────────────────────────────────────
async def upsert_prediction(payload: dict[str, Any]) -> None:
    """Insert-or-update one prediction row keyed on (trading_date, index_name).

    `payload` is the canonical camelCase dict (must carry `tradingDate` and
    `index`); the whole dict is stored as prediction_json while queryable
    scalars are denormalized. Re-run overwrites; created_at preserved."""
    trading_date = payload.get("tradingDate")
    index_name = payload.get("index")
    now = _now_iso()
    scalars = [payload.get(k) for k, _ in _SCALAR_KEYS]
    set_clause = ", ".join(f"{col} = excluded.{col}" for _, col in _SCALAR_KEYS)
    await_cols = ", ".join(col for _, col in _SCALAR_KEYS)
    async with get_db_connection() as db:
        await db.execute(
            f"""INSERT INTO opening_move_predictions
               (trading_date, index_name, {await_cols},
                prediction_json, params_version, error, created_at, updated_at)
               VALUES ({", ".join("?" * (len(_SCALAR_KEYS) + 7))})
               ON CONFLICT(trading_date, index_name) DO UPDATE SET
                 {set_clause},
                 prediction_json = excluded.prediction_json,
                 params_version  = excluded.params_version,
                 error           = excluded.error,
                 updated_at      = excluded.updated_at""",
            (
                trading_date,
                index_name,
                *scalars,
                json.dumps(payload, separators=(",", ":")),
                payload.get("paramsVersion"),
                payload.get("error"),
                now,
                now,
            ),
        )
        await db.commit()


def _row_to_payload(row) -> dict[str, Any]:
    """Return the stored canonical payload (prediction_json) enriched with
    row-level timestamps."""
    d = dict(row)
    raw = d.get("prediction_json")
    if raw:
        try:
            payload = json.loads(raw)
            payload["createdAt"] = d.get("created_at")
            payload["updatedAt"] = d.get("updated_at")
            return payload
        except (ValueError, TypeError):
            pass
    d.pop("prediction_json", None)
    return d


async def get_prediction(trading_date: str, index_name: str) -> dict[str, Any] | None:
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM opening_move_predictions "
            "WHERE trading_date = ? AND index_name = ?",
            (trading_date, index_name),
        ) as cur:
            row = await cur.fetchone()
    return _row_to_payload(row) if row else None


async def get_all_predictions(index_name: str) -> list[dict[str, Any]]:
    """Every prediction row for an index, newest first. Used by the scorecard,
    which must not be silently truncated by the page-size clamp."""
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM opening_move_predictions WHERE index_name = ? "
            "ORDER BY trading_date DESC",
            (index_name,),
        ) as cur:
            rows = await cur.fetchall()
    return [_row_to_payload(r) for r in rows]


async def get_predictions_page(
    index_name: str, page: int = 1, page_size: int = 20
) -> dict[str, Any]:
    page = max(1, int(page))
    page_size = max(1, min(100, int(page_size)))
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT COUNT(*) AS n FROM opening_move_predictions WHERE index_name = ?",
            (index_name,),
        ) as cur:
            total = (await cur.fetchone())["n"]
        async with db.execute(
            "SELECT * FROM opening_move_predictions WHERE index_name = ? "
            "ORDER BY trading_date DESC LIMIT ? OFFSET ?",
            (index_name, page_size, (page - 1) * page_size),
        ) as cur:
            rows = await cur.fetchall()
    return {
        "rows": [_row_to_payload(r) for r in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


# ── Outcomes ────────────────────────────────────────────────────────────────
async def upsert_outcomes(rows: list[dict[str, Any]]) -> None:
    """Insert-or-replace outcome rows. Each row is a camelCase dict with keys
    matching the /today outcomes schema plus tradingDate/index/symbol."""
    if not rows:
        return
    now = _now_iso()
    async with get_db_connection() as db:
        for r in rows:
            await db.execute(
                """INSERT INTO opening_move_outcomes
                   (trading_date, index_name, label, option_type, symbol,
                    horizon_s, open_premium, premium_at, move_pts, mfe_pts,
                    mae_pts, hit_10, hit_15, tt_10_s, tt_15_s, samples,
                    capture_source, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(trading_date, index_name, label, option_type, horizon_s)
                   DO UPDATE SET
                     symbol = excluded.symbol,
                     open_premium = excluded.open_premium,
                     premium_at = excluded.premium_at,
                     move_pts = excluded.move_pts,
                     mfe_pts = excluded.mfe_pts,
                     mae_pts = excluded.mae_pts,
                     hit_10 = excluded.hit_10,
                     hit_15 = excluded.hit_15,
                     tt_10_s = excluded.tt_10_s,
                     tt_15_s = excluded.tt_15_s,
                     samples = excluded.samples,
                     capture_source = excluded.capture_source""",
                (
                    r.get("tradingDate"),
                    r.get("index"),
                    r.get("label"),
                    r.get("optionType"),
                    r.get("symbol"),
                    r.get("horizonS"),
                    r.get("openPremium"),
                    r.get("premiumAt"),
                    r.get("movePts"),
                    r.get("mfePts"),
                    r.get("maePts"),
                    1 if r.get("hit10") else 0,
                    1 if r.get("hit15") else 0,
                    r.get("tt10S"),
                    r.get("tt15S"),
                    r.get("samples"),
                    r.get("captureSource"),
                    now,
                ),
            )
        await db.commit()


def _outcome_row_to_dict(row) -> dict[str, Any]:
    d = dict(row)
    return {
        "tradingDate": d.get("trading_date"),
        "index": d.get("index_name"),
        "label": d.get("label"),
        "optionType": d.get("option_type"),
        "symbol": d.get("symbol"),
        "horizonS": d.get("horizon_s"),
        "openPremium": d.get("open_premium"),
        "premiumAt": d.get("premium_at"),
        "movePts": d.get("move_pts"),
        "mfePts": d.get("mfe_pts"),
        "maePts": d.get("mae_pts"),
        "hit10": bool(d.get("hit_10")),
        "hit15": bool(d.get("hit_15")),
        "tt10S": d.get("tt_10_s"),
        "tt15S": d.get("tt_15_s"),
        "samples": d.get("samples"),
        "captureSource": d.get("capture_source"),
    }


async def get_outcomes(trading_date: str, index_name: str) -> list[dict[str, Any]]:
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM opening_move_outcomes "
            "WHERE trading_date = ? AND index_name = ? "
            "ORDER BY label, option_type, horizon_s",
            (trading_date, index_name),
        ) as cur:
            rows = await cur.fetchall()
    return [_outcome_row_to_dict(r) for r in rows]


async def count_outcome_sessions(index_name: str) -> int:
    """Distinct trading dates with captured outcomes — drives observationMode."""
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT COUNT(DISTINCT trading_date) AS n FROM opening_move_outcomes "
            "WHERE index_name = ?",
            (index_name,),
        ) as cur:
            return (await cur.fetchone())["n"]


async def get_all_outcomes(index_name: str) -> list[dict[str, Any]]:
    """All outcome rows for an index (scorecard input)."""
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM opening_move_outcomes WHERE index_name = ? "
            "ORDER BY trading_date, label, option_type, horizon_s",
            (index_name,),
        ) as cur:
            rows = await cur.fetchall()
    return [_outcome_row_to_dict(r) for r in rows]
