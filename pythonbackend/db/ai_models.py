"""
AI Market Intelligence Engine — schema + persistence (PR-1 / M0).

ADVISORY STORAGE ONLY. This module owns the eight `ai_*` tables, the prediction
lifecycle state machine, and every read/write primitive the engine needs.

Hard guarantees:
  - NOTHING here places/cancels/modifies an order or calls any broker API.
  - NOTHING here writes to an existing table. The AI engine reads `candles`,
    `trades`, `manual_trades`, `daily_pnl` and `strike_selection_master` through
    their existing loaders and writes only to `ai_*` tables.
  - Zero ALTER TABLE on any pre-existing table (design guarantee: "no existing
    table gains a column").
  - All DDL is idempotent (CREATE TABLE/INDEX IF NOT EXISTS); re-running is safe.

Wiring divergence from the live-schema precedent — deliberate, do not "fix":
`apply_live_schema()` is invoked from inside `db/database.py::init_db` (L176).
`db/database.py` is FROZEN per project governance, so `apply_ai_schema()` is
invoked from the `main.py` lifespan instead, via the fail-open `_startup_step`
wrapper. A failed AI schema must never block app boot — trading comes first
(design §12: "no failure mode touches the trading pipeline").

Note on foreign keys: `PRAGMA foreign_keys` is never enabled in this codebase,
so SQLite would not enforce REFERENCES clauses. Following the `live_schema.py`
convention, logical FKs are plain columns with an index; the relationship is
documented in comments rather than declared and silently unenforced.

Baseline: docs/AI_MARKET_INTELLIGENCE_ENGINE_DESIGN.md v1.1 §6.2 / §6.5.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from db.database import get_db_connection

# ── Table DDL (idempotent) ──────────────────────────────────────────────────

# One per (trading_date, index, revision). The Phase 0 artifact.
AI_CONTEXT_PACKS_DDL = """
CREATE TABLE IF NOT EXISTS ai_context_packs (
    id             INTEGER PRIMARY KEY,
    trading_date   TEXT,
    index_name     TEXT,
    revision       INTEGER,
    schema_version TEXT,
    atm_strike     REAL,
    window_lo      REAL,
    window_hi      REAL,
    window_rule    TEXT,
    payload_json   TEXT,
    iv_rank_source TEXT,
    checksum       TEXT,
    build_ms       INTEGER,
    status         TEXT,
    created_at     TEXT,
    UNIQUE(trading_date, index_name, revision)
)
"""

# Daily ATM IV history: the IV-Rank raw material. Append-only, one row/day/index.
AI_IV_HISTORY_DDL = """
CREATE TABLE IF NOT EXISTS ai_iv_history (
    trading_date TEXT,
    index_name   TEXT,
    expiry       TEXT,
    atm_iv       REAL,
    vix_close    REAL,
    PRIMARY KEY (trading_date, index_name)
)
"""

# Every prediction ever made. Append-only; re-runs increment run_seq.
#   context_pack_id  → logical FK to ai_context_packs.id
#   superseded_by    → logical FK to ai_predictions.id
# UNIQUE(trading_date, index_name, phase, run_seq) makes restart/double-fire
# idempotency mechanical rather than conventional (approved addition to §6.2).
AI_PREDICTIONS_DDL = """
CREATE TABLE IF NOT EXISTS ai_predictions (
    id                     INTEGER PRIMARY KEY,
    trading_date           TEXT,
    index_name             TEXT,
    phase                  INTEGER,
    run_seq                INTEGER,
    trigger_type           TEXT,
    status                 TEXT,
    superseded_by          INTEGER,
    valid_until            TEXT,
    is_latest              INTEGER DEFAULT 0,
    context_pack_id        INTEGER,
    model                  TEXT,
    prompt_version         TEXT,
    direction              TEXT,
    confidence_raw         REAL,
    confidence_calibrated  REAL,
    calibration_source     TEXT,
    strategy_rec           TEXT,
    strikes_json           TEXT,
    entry_window           TEXT,
    bias_whole_day         TEXT,
    trend_probability      REAL,
    phase1_verdict         TEXT,
    rules_output_json      TEXT,
    llm_adjustments_json   TEXT,
    llm_disagreement       INTEGER DEFAULT 0,
    risk_json              TEXT,
    reasoning              TEXT,
    evidence_json          TEXT,
    factors_json           TEXT,
    premium_forecast_json  TEXT,
    decision_json          TEXT,
    degraded               INTEGER DEFAULT 0,
    late_open_mode         INTEGER DEFAULT 0,
    raw_request_ref        TEXT,
    raw_response_json      TEXT,
    latency_ms             INTEGER,
    created_at             TEXT,
    UNIQUE(trading_date, index_name, phase, run_seq)
)
"""

# Stage E results. One row per scored prediction.
#   prediction_id → logical FK to ai_predictions.id
AI_PREDICTION_OUTCOMES_DDL = """
CREATE TABLE IF NOT EXISTS ai_prediction_outcomes (
    prediction_id               INTEGER PRIMARY KEY,
    actual_open_direction       TEXT,
    actual_open_move_pct        REAL,
    actual_day_direction        TEXT,
    actual_day_move_pct         REAL,
    direction_hit               INTEGER,
    strategy_viable             INTEGER,
    max_favorable_pct           REAL,
    max_adverse_pct             REAL,
    strike_premium_outcome_json TEXT,
    brier                       REAL,
    notes                       TEXT,
    evaluated_at                TEXT
)
"""

# Prediction ↔ executed-trade linkage for AI-vs-Executed reporting.
#   prediction_id → logical FK to ai_predictions.id
#   trade_id      → logical FK into trades / manual_trades (per trade_source)
AI_TRADE_LINKS_DDL = """
CREATE TABLE IF NOT EXISTS ai_trade_links (
    id                  INTEGER PRIMARY KEY,
    prediction_id       INTEGER,
    trade_id            TEXT,
    trade_source        TEXT,
    relation            TEXT,
    user_override       INTEGER DEFAULT 0,
    trade_pnl           REAL,
    counterfactual_note TEXT,
    created_at          TEXT
)
"""

# Lifecycle audit: every state transition, validated before write (§6.5).
AI_PREDICTION_TRANSITIONS_DDL = """
CREATE TABLE IF NOT EXISTS ai_prediction_transitions (
    id            INTEGER PRIMARY KEY,
    prediction_id INTEGER,
    from_status   TEXT,
    to_status     TEXT,
    reason        TEXT,
    actor         TEXT,
    created_at    TEXT
)
"""

# Confidence-evolution telemetry (§4.6). Append-only; no action may originate here.
AI_SESSION_TIMELINE_DDL = """
CREATE TABLE IF NOT EXISTS ai_session_timeline (
    id                    INTEGER PRIMARY KEY,
    trading_date          TEXT,
    index_name            TEXT,
    ts                    TEXT,
    prediction_id         INTEGER,
    kind                  TEXT,
    direction             TEXT,
    confidence_calibrated REAL,
    index_price           REAL,
    drivers_json          TEXT
)
"""

# Operational log of every AI job run.
AI_RUN_LOG_DDL = """
CREATE TABLE IF NOT EXISTS ai_run_log (
    id          INTEGER PRIMARY KEY,
    run_date    TEXT,
    job         TEXT,
    index_name  TEXT,
    status      TEXT,
    error       TEXT,
    duration_ms INTEGER,
    created_at  TEXT
)
"""

AI_TABLE_DDL: tuple[str, ...] = (
    AI_CONTEXT_PACKS_DDL,
    AI_IV_HISTORY_DDL,
    AI_PREDICTIONS_DDL,
    AI_PREDICTION_OUTCOMES_DDL,
    AI_TRADE_LINKS_DDL,
    AI_PREDICTION_TRANSITIONS_DDL,
    AI_SESSION_TIMELINE_DDL,
    AI_RUN_LOG_DDL,
)

AI_INDEX_DDL: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_ai_packs_date_index "
    "ON ai_context_packs(trading_date, index_name)",
    "CREATE INDEX IF NOT EXISTS idx_ai_pred_date_index "
    "ON ai_predictions(trading_date, index_name)",
    # Hot read for GET /today: exactly one standing call per (index, phase).
    "CREATE INDEX IF NOT EXISTS idx_ai_pred_latest "
    "ON ai_predictions(index_name, phase) WHERE is_latest = 1",
    "CREATE INDEX IF NOT EXISTS idx_ai_pred_transitions_pred "
    "ON ai_prediction_transitions(prediction_id)",
    "CREATE INDEX IF NOT EXISTS idx_ai_trade_links_pred "
    "ON ai_trade_links(prediction_id)",
    "CREATE INDEX IF NOT EXISTS idx_ai_timeline_date "
    "ON ai_session_timeline(trading_date, index_name)",
    "CREATE INDEX IF NOT EXISTS idx_ai_runlog_date "
    "ON ai_run_log(run_date, job)",
)


# Columns added to `ai_predictions` AFTER its first production deploy.
# `CREATE TABLE IF NOT EXISTS` is a no-op once the table exists, so a column
# added only to AI_PREDICTIONS_DDL above would exist on a fresh DB but never
# appear on production until manually migrated — this list is that migration,
# applied idempotently below (SQLite has no `ADD COLUMN IF NOT EXISTS`, so a
# "duplicate column" error is caught and ignored rather than pre-checked via
# PRAGMA, keeping this a single statement per column).
AI_PREDICTIONS_ADDED_COLUMNS: tuple[str, ...] = (
    "factors_json TEXT",
    # AI Decision Engine (docs/IMPL_PLAN_AI_DECISION_ENGINE.md §5) — nullable,
    # additive; old rows/readers unaffected.
    "premium_forecast_json TEXT",
    "decision_json TEXT",
)


async def apply_ai_schema(db) -> None:
    """Idempotently create the AI tables + indexes using a caller-supplied
    connection (no commit here).

    Single source of truth for the AI schema. CREATE ... IF NOT EXISTS never
    drops or rewrites data, and no statement here touches a non-`ai_*` table.
    """
    for ddl in AI_TABLE_DDL:
        await db.execute(ddl)
    for column_def in AI_PREDICTIONS_ADDED_COLUMNS:
        try:
            await db.execute(f"ALTER TABLE ai_predictions ADD COLUMN {column_def}")
        except sqlite3.OperationalError as exc:
            if "duplicate column name" not in str(exc).lower():
                raise
    for ddl in AI_INDEX_DDL:
        await db.execute(ddl)


async def ensure_ai_tables() -> None:
    """Idempotently create the AI schema on its own connection + commit.

    Called from the main.py lifespan (see module docstring for why this is not
    wired into db/database.py). Safe to call repeatedly.
    """
    async with get_db_connection() as db:
        await apply_ai_schema(db)
        await db.commit()


# ── Prediction lifecycle state machine (§6.5) ───────────────────────────────
AI_PREDICTION_STATES: frozenset[str] = frozenset({
    "CREATED", "READY", "FAILED", "SUPERSEDED", "EVALUATED", "ARCHIVED",
})

# CREATED ──validate──▶ READY ──────────────▶ EVALUATED ──retention──▶ ARCHIVED
#    │                    │                       ▲
#    ▼                    ▼                       │
#  FAILED            SUPERSEDED ──────────────────┘
#
# SUPERSEDED rows are still scored: accuracy accounting must include abandoned
# calls, otherwise supersession becomes a way to hide misses (§6.5).
AI_PREDICTION_TRANSITIONS_MAP: dict[str, set[str]] = {
    "CREATED": {"READY", "FAILED"},
    "READY": {"SUPERSEDED", "EVALUATED"},
    "SUPERSEDED": {"EVALUATED"},
    "EVALUATED": {"ARCHIVED"},
    # Terminal states: no onward transition.
    "FAILED": set(),
    "ARCHIVED": set(),
}


class InvalidAiPredictionTransition(ValueError):
    """Raised by validate_ai_prediction_transition for a disallowed change."""


def is_valid_ai_prediction_transition(old: str | None, new: str) -> bool:
    """Pure check. A None/empty old state only permits CREATED (initial)."""
    if new not in AI_PREDICTION_STATES:
        return False
    if not old:
        return new == "CREATED"
    if old not in AI_PREDICTION_STATES:
        return False
    return new in AI_PREDICTION_TRANSITIONS_MAP.get(old, set())


def validate_ai_prediction_transition(old: str | None, new: str) -> None:
    if not is_valid_ai_prediction_transition(old, new):
        raise InvalidAiPredictionTransition(f"INVALID_TRANSITION {old} -> {new}")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _as_json(value: Any) -> str | None:
    """Accept an already-serialized string or a dict/list; store TEXT either way."""
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"))


async def _append_transition(
    db, prediction_id: int, from_status: str | None, to_status: str,
    reason: str | None, actor: str | None,
) -> None:
    """Append one audit row. Caller owns the transaction (never commits here)."""
    await db.execute(
        """INSERT INTO ai_prediction_transitions
           (prediction_id, from_status, to_status, reason, actor, created_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (prediction_id, from_status, to_status, reason, actor, _now_iso()),
    )


# ── Context packs ───────────────────────────────────────────────────────────
async def save_context_pack(pack: dict[str, Any]) -> int:
    """Insert one context pack row. Returns its id.

    Idempotent per (trading_date, index_name, revision): a re-run at the same
    revision overwrites the row rather than duplicating it (§4.1 — "re-runs
    overwrite the same pack with a bumped revision").
    """
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO ai_context_packs
               (trading_date, index_name, revision, schema_version, atm_strike,
                window_lo, window_hi, window_rule, payload_json, iv_rank_source,
                checksum, build_ms, status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(trading_date, index_name, revision) DO UPDATE SET
                 schema_version = excluded.schema_version,
                 atm_strike     = excluded.atm_strike,
                 window_lo      = excluded.window_lo,
                 window_hi      = excluded.window_hi,
                 window_rule    = excluded.window_rule,
                 payload_json   = excluded.payload_json,
                 iv_rank_source = excluded.iv_rank_source,
                 checksum       = excluded.checksum,
                 build_ms       = excluded.build_ms,
                 status         = excluded.status,
                 created_at     = excluded.created_at""",
            (
                pack.get("trading_date"),
                pack.get("index_name"),
                pack.get("revision", 1),
                pack.get("schema_version"),
                pack.get("atm_strike"),
                pack.get("window_lo"),
                pack.get("window_hi"),
                pack.get("window_rule"),
                _as_json(pack.get("payload_json")),
                pack.get("iv_rank_source"),
                pack.get("checksum"),
                pack.get("build_ms"),
                pack.get("status"),
                pack.get("created_at") or _now_iso(),
            ),
        )
        await db.commit()
        async with db.execute(
            """SELECT id FROM ai_context_packs
               WHERE trading_date = ? AND index_name = ? AND revision = ?""",
            (pack.get("trading_date"), pack.get("index_name"),
             pack.get("revision", 1)),
        ) as cur:
            row = await cur.fetchone()
    return int(row[0])


async def get_recent_context_packs(
    index_name: str, limit: int = 60,
) -> list[dict[str, Any]]:
    """Trailing `limit` packs for an index, newest first, one per
    trading_date (highest revision only) — the window adoption-gate report's
    (PR-13) raw material (design §4.5's '>= 60 sessions' gate)."""
    async with get_db_connection() as db:
        async with db.execute(
            """SELECT * FROM ai_context_packs WHERE index_name = ?
               AND revision = (
                   SELECT MAX(revision) FROM ai_context_packs p2
                   WHERE p2.trading_date = ai_context_packs.trading_date
                     AND p2.index_name = ai_context_packs.index_name
               )
               ORDER BY trading_date DESC LIMIT ?""",
            (index_name, limit),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def get_latest_context_pack(
    trading_date: str, index_name: str
) -> dict[str, Any] | None:
    """Highest-revision pack for the date/index, or None."""
    async with get_db_connection() as db:
        async with db.execute(
            """SELECT * FROM ai_context_packs
               WHERE trading_date = ? AND index_name = ?
               ORDER BY revision DESC LIMIT 1""",
            (trading_date, index_name),
        ) as cur:
            row = await cur.fetchone()
    return dict(row) if row else None


# ── IV history ──────────────────────────────────────────────────────────────
async def append_iv_history(entry: dict[str, Any]) -> None:
    """Upsert one daily ATM-IV row (PK is (trading_date, index_name))."""
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO ai_iv_history
               (trading_date, index_name, expiry, atm_iv, vix_close)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(trading_date, index_name) DO UPDATE SET
                 expiry    = excluded.expiry,
                 atm_iv    = excluded.atm_iv,
                 vix_close = excluded.vix_close""",
            (
                entry.get("trading_date"),
                entry.get("index_name"),
                entry.get("expiry"),
                entry.get("atm_iv"),
                entry.get("vix_close"),
            ),
        )
        await db.commit()


async def get_iv_history(index_name: str, limit: int = 252) -> list[dict[str, Any]]:
    """Most recent `limit` daily IV rows, newest first (IV-Rank raw material)."""
    async with get_db_connection() as db:
        async with db.execute(
            """SELECT * FROM ai_iv_history WHERE index_name = ?
               ORDER BY trading_date DESC LIMIT ?""",
            (index_name, limit),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── Predictions ─────────────────────────────────────────────────────────────
_PREDICTION_COLUMNS: tuple[str, ...] = (
    "trading_date", "index_name", "phase", "run_seq", "trigger_type",
    "valid_until", "context_pack_id", "model", "prompt_version", "direction",
    "confidence_raw", "confidence_calibrated", "calibration_source",
    "strategy_rec", "strikes_json", "entry_window", "bias_whole_day",
    "trend_probability", "phase1_verdict", "rules_output_json",
    "llm_adjustments_json", "llm_disagreement", "risk_json", "reasoning",
    "evidence_json", "factors_json", "degraded", "late_open_mode",
    "raw_request_ref", "raw_response_json", "latency_ms",
    "premium_forecast_json", "decision_json",
)

_JSON_COLUMNS: frozenset[str] = frozenset({
    "strikes_json", "rules_output_json", "llm_adjustments_json", "risk_json",
    "evidence_json", "factors_json", "raw_response_json",
    "premium_forecast_json", "decision_json",
})


async def insert_prediction(prediction: dict[str, Any]) -> int:
    """Insert one prediction in status CREATED (is_latest=0) and audit it.

    A prediction only becomes visible to the UI once mark_prediction_ready()
    validates it — CREATED rows are never rendered as advice (§6.5).
    """
    values = []
    for col in _PREDICTION_COLUMNS:
        raw = prediction.get(col)
        values.append(_as_json(raw) if col in _JSON_COLUMNS else raw)

    placeholders = ", ".join("?" for _ in _PREDICTION_COLUMNS)
    columns = ", ".join(_PREDICTION_COLUMNS)

    async with get_db_connection() as db:
        cur = await db.execute(
            f"""INSERT INTO ai_predictions
                ({columns}, status, is_latest, created_at)
                VALUES ({placeholders}, 'CREATED', 0, ?)""",
            (*values, prediction.get("created_at") or _now_iso()),
        )
        prediction_id = int(cur.lastrowid)
        await _append_transition(
            db, prediction_id, None, "CREATED",
            prediction.get("reason") or "INSERT",
            prediction.get("actor") or "ENGINE",
        )
        await db.commit()
    return prediction_id


_UPDATABLE_PREDICTION_COLUMNS: frozenset[str] = frozenset({
    "direction", "confidence_calibrated", "calibration_source", "strikes_json",
    "llm_adjustments_json", "llm_disagreement", "risk_json", "reasoning",
    "evidence_json", "degraded", "late_open_mode", "raw_response_json",
    "latency_ms", "model",
    # Decision Engine outputs — written ONLY by phases._build_forecast_and_decision
    # (deterministic, never LLM-derived; isolation pinned by tests).
    "premium_forecast_json", "decision_json",
})


async def update_prediction_fields(prediction_id: int, fields: dict[str, Any]) -> None:
    """Fill in the LLM-merge fields on a still-CREATED row before
    mark_prediction_ready() publishes it (PR-9: rules fields are inserted
    first via insert_prediction — "publishable on its own" — this call
    layers the LLM's bounded merge on top). Only permitted while status is
    still CREATED: predictions are immutable once READY (design §6.3,
    "corrections are new rows") — this is a pre-publish assembly step, not a
    post-hoc edit."""
    unknown = set(fields) - _UPDATABLE_PREDICTION_COLUMNS
    if unknown:
        raise ValueError(f"not updatable via update_prediction_fields: {sorted(unknown)}")
    if not fields:
        return

    async with get_db_connection() as db:
        status = await _get_status(db, prediction_id)
        if status != "CREATED":
            raise InvalidAiPredictionTransition(
                f"update_prediction_fields requires status=CREATED, got {status!r}"
            )
        columns = ", ".join(f"{k} = ?" for k in fields)
        values = [_as_json(v) if k in _JSON_COLUMNS else v for k, v in fields.items()]
        await db.execute(
            f"UPDATE ai_predictions SET {columns} WHERE id = ?", (*values, prediction_id),
        )
        await db.commit()


async def _get_status(db, prediction_id: int) -> str | None:
    async with db.execute(
        "SELECT status FROM ai_predictions WHERE id = ?", (prediction_id,)
    ) as cur:
        row = await cur.fetchone()
    return row[0] if row else None


async def mark_prediction_ready(
    prediction_id: int, actor: str = "VALIDATOR",
) -> list[int]:
    """CREATED → READY, demoting any prior standing call in the SAME transaction.

    Prior READY rows for the same (trading_date, index_name, phase) transition to
    SUPERSEDED with superseded_by set, and `is_latest` is recomputed inside this
    one transaction — so a concurrent GET /today read can never observe two
    standing calls for a slot (§6.5).

    Returns the list of prediction ids just superseded (empty on a normal
    first-of-the-day run) — PR-13's timeline.py uses this to record a
    same-phase SUPERSEDED mark for event-driven Phase-2 re-runs; existing
    callers that ignore the return value are unaffected (was None before).
    """
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT status, trading_date, index_name, phase FROM ai_predictions "
            "WHERE id = ?",
            (prediction_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            raise InvalidAiPredictionTransition(f"UNKNOWN_PREDICTION {prediction_id}")
        current, trading_date, index_name, phase = row
        validate_ai_prediction_transition(current, "READY")

        async with db.execute(
            """SELECT id, status FROM ai_predictions
               WHERE trading_date = ? AND index_name = ? AND phase = ?
                 AND id != ? AND status = 'READY'""",
            (trading_date, index_name, phase, prediction_id),
        ) as cur:
            prior = await cur.fetchall()

        for prior_id, prior_status in prior:
            validate_ai_prediction_transition(prior_status, "SUPERSEDED")
            await db.execute(
                """UPDATE ai_predictions
                   SET status = 'SUPERSEDED', superseded_by = ?, is_latest = 0
                   WHERE id = ?""",
                (prediction_id, int(prior_id)),
            )
            await _append_transition(
                db, int(prior_id), prior_status, "SUPERSEDED",
                "NEWER_RUN_SEQ", actor,
            )

        await db.execute(
            "UPDATE ai_predictions SET status = 'READY', is_latest = 1 WHERE id = ?",
            (prediction_id,),
        )
        await _append_transition(db, prediction_id, current, "READY", None, actor)
        await db.commit()
        return [int(prior_id) for prior_id, _ in prior]


async def transition_prediction(
    prediction_id: int, to_status: str, reason: str | None = None,
    actor: str = "ENGINE", superseded_by: int | None = None,
) -> None:
    """Validate + apply any lifecycle transition, auditing it in the same txn.

    Use mark_prediction_ready() for CREATED → READY: it additionally demotes the
    prior standing call. This function handles the rest (FAILED, SUPERSEDED via
    a Phase-2 verdict, EVALUATED, ARCHIVED).
    """
    async with get_db_connection() as db:
        current = await _get_status(db, prediction_id)
        if current is None:
            raise InvalidAiPredictionTransition(f"UNKNOWN_PREDICTION {prediction_id}")
        validate_ai_prediction_transition(current, to_status)

        # Leaving READY always clears the standing-call flag.
        if to_status in ("SUPERSEDED", "FAILED"):
            await db.execute(
                """UPDATE ai_predictions
                   SET status = ?, is_latest = 0,
                       superseded_by = COALESCE(?, superseded_by)
                   WHERE id = ?""",
                (to_status, superseded_by, prediction_id),
            )
        else:
            await db.execute(
                "UPDATE ai_predictions SET status = ? WHERE id = ?",
                (to_status, prediction_id),
            )
        await _append_transition(db, prediction_id, current, to_status, reason, actor)
        await db.commit()


async def get_latest_prediction(
    index_name: str, phase: int, trading_date: str | None = None,
) -> dict[str, Any] | None:
    """The standing call for a slot (is_latest = 1), or None."""
    sql = ("SELECT * FROM ai_predictions "
           "WHERE index_name = ? AND phase = ? AND is_latest = 1")
    params: list[Any] = [index_name, phase]
    if trading_date is not None:
        sql += " AND trading_date = ?"
        params.append(trading_date)
    sql += " ORDER BY id DESC LIMIT 1"

    async with get_db_connection() as db:
        async with db.execute(sql, tuple(params)) as cur:
            row = await cur.fetchone()
    return dict(row) if row else None


async def get_predictions_for_date(
    trading_date: str, index_name: str,
) -> list[dict[str, Any]]:
    """Every prediction for a date/index, oldest first (history + evaluation)."""
    async with get_db_connection() as db:
        async with db.execute(
            """SELECT * FROM ai_predictions
               WHERE trading_date = ? AND index_name = ? ORDER BY id ASC""",
            (trading_date, index_name),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def get_predictions_paged(
    index_name: str,
    from_date: str | None = None,
    to_date: str | None = None,
    phase: int | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[dict[str, Any]], int]:
    """History across a date range, joined with outcomes (PR-10 — the
    Trade-tab AI view's history table). Returns (rows, total_count). Newest
    first — a history table reads top-down by recency."""
    clauses = ["p.index_name = ?"]
    params: list[Any] = [index_name]
    if from_date is not None:
        clauses.append("p.trading_date >= ?")
        params.append(from_date)
    if to_date is not None:
        clauses.append("p.trading_date <= ?")
        params.append(to_date)
    if phase is not None:
        clauses.append("p.phase = ?")
        params.append(phase)
    where = " AND ".join(clauses)

    async with get_db_connection() as db:
        async with db.execute(
            f"SELECT COUNT(*) FROM ai_predictions p WHERE {where}", tuple(params),
        ) as cur:
            total = (await cur.fetchone())[0]

        page = max(1, page)
        offset = (page - 1) * page_size
        async with db.execute(
            f"""SELECT p.*, o.actual_open_direction, o.actual_open_move_pct,
                       o.actual_day_direction, o.actual_day_move_pct,
                       o.direction_hit, o.brier, o.evaluated_at
                FROM ai_predictions p
                LEFT JOIN ai_prediction_outcomes o ON o.prediction_id = p.id
                WHERE {where}
                ORDER BY p.trading_date DESC, p.id DESC
                LIMIT ? OFFSET ?""",
            (*params, page_size, offset),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows], total


async def get_prediction_transitions(prediction_id: int) -> list[dict[str, Any]]:
    """Full lifecycle audit trail for one prediction, oldest first."""
    async with get_db_connection() as db:
        async with db.execute(
            """SELECT * FROM ai_prediction_transitions
               WHERE prediction_id = ? ORDER BY id ASC""",
            (prediction_id,),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── Stage E: outcomes + trade links ─────────────────────────────────────────
async def save_prediction_outcome(outcome: dict[str, Any]) -> None:
    """Upsert one Stage E outcome row (PK is prediction_id — rescoring replaces)."""
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO ai_prediction_outcomes
               (prediction_id, actual_open_direction, actual_open_move_pct,
                actual_day_direction, actual_day_move_pct, direction_hit,
                strategy_viable, max_favorable_pct, max_adverse_pct,
                strike_premium_outcome_json, brier, notes, evaluated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(prediction_id) DO UPDATE SET
                 actual_open_direction       = excluded.actual_open_direction,
                 actual_open_move_pct        = excluded.actual_open_move_pct,
                 actual_day_direction        = excluded.actual_day_direction,
                 actual_day_move_pct         = excluded.actual_day_move_pct,
                 direction_hit               = excluded.direction_hit,
                 strategy_viable             = excluded.strategy_viable,
                 max_favorable_pct           = excluded.max_favorable_pct,
                 max_adverse_pct             = excluded.max_adverse_pct,
                 strike_premium_outcome_json = excluded.strike_premium_outcome_json,
                 brier                       = excluded.brier,
                 notes                       = excluded.notes,
                 evaluated_at                = excluded.evaluated_at""",
            (
                outcome.get("prediction_id"),
                outcome.get("actual_open_direction"),
                outcome.get("actual_open_move_pct"),
                outcome.get("actual_day_direction"),
                outcome.get("actual_day_move_pct"),
                outcome.get("direction_hit"),
                outcome.get("strategy_viable"),
                outcome.get("max_favorable_pct"),
                outcome.get("max_adverse_pct"),
                _as_json(outcome.get("strike_premium_outcome_json")),
                outcome.get("brier"),
                outcome.get("notes"),
                outcome.get("evaluated_at") or _now_iso(),
            ),
        )
        await db.commit()


async def get_prediction_outcome(prediction_id: int) -> dict[str, Any] | None:
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM ai_prediction_outcomes WHERE prediction_id = ?",
            (prediction_id,),
        ) as cur:
            row = await cur.fetchone()
    return dict(row) if row else None


async def insert_trade_link(link: dict[str, Any]) -> int:
    """Link one executed trade to a prediction (FOLLOWED/DIVERGED/UNRELATED)."""
    async with get_db_connection() as db:
        cur = await db.execute(
            """INSERT INTO ai_trade_links
               (prediction_id, trade_id, trade_source, relation, user_override,
                trade_pnl, counterfactual_note, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                link.get("prediction_id"),
                link.get("trade_id"),
                link.get("trade_source"),
                link.get("relation"),
                1 if link.get("user_override") else 0,
                link.get("trade_pnl"),
                link.get("counterfactual_note"),
                link.get("created_at") or _now_iso(),
            ),
        )
        link_id = int(cur.lastrowid)
        await db.commit()
    return link_id


async def get_trade_link_pnl_summary(index_name: str) -> dict[str, dict[str, Any]]:
    """FOLLOWED vs DIVERGED vs UNRELATED trade counts + summed P&L for an
    index, across all linked trades (design §4.0: 'Record P&L of followed
    vs diverged') — the scoreboard's (PR-13) followed/diverged P&L panel.
    Joins through `ai_predictions` since `ai_trade_links` has no index_name
    column of its own."""
    async with get_db_connection() as db:
        async with db.execute(
            """SELECT l.relation, COUNT(*) as n, SUM(l.trade_pnl) as total_pnl
               FROM ai_trade_links l JOIN ai_predictions p ON p.id = l.prediction_id
               WHERE p.index_name = ?
               GROUP BY l.relation""",
            (index_name,),
        ) as cur:
            rows = await cur.fetchall()
    summary = {
        rel: {"n": 0, "totalPnl": None} for rel in ("FOLLOWED", "DIVERGED", "UNRELATED")
    }
    for row in rows:
        summary[row["relation"]] = {"n": row["n"], "totalPnl": row["total_pnl"]}
    return summary


async def get_trade_links(prediction_id: int) -> list[dict[str, Any]]:
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM ai_trade_links WHERE prediction_id = ? ORDER BY id ASC",
            (prediction_id,),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── Session timeline (§4.6) ─────────────────────────────────────────────────
async def append_timeline_event(event: dict[str, Any]) -> int:
    """Append one confidence-evolution mark.

    Advisory telemetry only: no consumer of this table may trigger an action
    (design §12 safety invariant).
    """
    async with get_db_connection() as db:
        cur = await db.execute(
            """INSERT INTO ai_session_timeline
               (trading_date, index_name, ts, prediction_id, kind, direction,
                confidence_calibrated, index_price, drivers_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                event.get("trading_date"),
                event.get("index_name"),
                event.get("ts") or _now_iso(),
                event.get("prediction_id"),
                event.get("kind"),
                event.get("direction"),
                event.get("confidence_calibrated"),
                event.get("index_price"),
                _as_json(event.get("drivers_json")),
            ),
        )
        event_id = int(cur.lastrowid)
        await db.commit()
    return event_id


async def get_timeline(trading_date: str, index_name: str) -> list[dict[str, Any]]:
    """Ordered timeline rows for the confidence-vs-price chart."""
    async with get_db_connection() as db:
        async with db.execute(
            """SELECT * FROM ai_session_timeline
               WHERE trading_date = ? AND index_name = ?
               ORDER BY ts ASC, id ASC""",
            (trading_date, index_name),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── Run log ─────────────────────────────────────────────────────────────────
async def write_run_log(entry: dict[str, Any]) -> int:
    """Record one AI job run. Also the restart-recovery source for the scheduler
    (PR-6 reconstructs today's fired-set from this table)."""
    async with get_db_connection() as db:
        cur = await db.execute(
            """INSERT INTO ai_run_log
               (run_date, job, index_name, status, error, duration_ms, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                entry.get("run_date"),
                entry.get("job"),
                entry.get("index_name"),
                entry.get("status"),
                entry.get("error"),
                entry.get("duration_ms"),
                entry.get("created_at") or _now_iso(),
            ),
        )
        run_id = int(cur.lastrowid)
        await db.commit()
    return run_id


async def get_run_log(run_date: str, index_name: str | None = None) -> list[dict[str, Any]]:
    """Every run recorded for a date, oldest first."""
    sql = "SELECT * FROM ai_run_log WHERE run_date = ?"
    params: list[Any] = [run_date]
    if index_name is not None:
        sql += " AND index_name = ?"
        params.append(index_name)
    sql += " ORDER BY id ASC"

    async with get_db_connection() as db:
        async with db.execute(sql, tuple(params)) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── Read-only helpers over EXISTING (non-ai_) tables (PR-5) ─────────────────
#
# Execution plan §6: "Existing tables reused (read-only SELECTs from AI
# DAOs): candles ..., trades + manual_trades ..., daily_pnl (TradeKit-
# performance pack section), strike_selection_master." db/models.py is FROZEN
# and "no new functions added to this file — AI DAOs live in db/ai_models.py"
# (execution plan §2.1) — these are plain read-only SELECTs against tables
# this module does not own or write to.

async def get_daily_pnl_history(index_name: str, limit: int = 30) -> list[dict[str, Any]]:
    """Trailing `limit` rows from the EXISTING `daily_pnl` table, newest first.
    Feeds context_builder's TradeKit-performance pack section (PR-5)."""
    async with get_db_connection() as db:
        async with db.execute(
            """SELECT * FROM daily_pnl WHERE index_name = ?
               ORDER BY date DESC LIMIT ?""",
            (index_name, limit),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def get_calibration_inputs(
    index_name: str, limit: int = 90,
) -> list[dict[str, Any]]:
    """Trailing `limit` EVALUATED predictions with a scored direction_hit,
    newest first — the raw material for calibration.py's binned/isotonic
    fit (design §12.7: 'binned reliability over the trailing 60 scored
    sessions'). Deliberately reads `confidence_raw` (the pre-calibration
    input) rather than `confidence_calibrated` — get_recent_evaluated_outcomes
    (PR-5) reads the latter for the pack's self-performance section, a
    different question (rolling accuracy, not calibration-curve fitting).
    NO_TRADE predictions (direction_hit IS NULL) are excluded — they made no
    directional call and cannot inform a confidence calibration curve."""
    async with get_db_connection() as db:
        async with db.execute(
            """SELECT p.confidence_raw, o.direction_hit
               FROM ai_predictions p JOIN ai_prediction_outcomes o
               ON o.prediction_id = p.id
               WHERE p.index_name = ? AND p.status = 'EVALUATED'
                 AND p.confidence_raw IS NOT NULL AND o.direction_hit IS NOT NULL
               ORDER BY p.trading_date DESC, p.id DESC LIMIT ?""",
            (index_name, limit),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def get_stored_candles_for_symbol_date(
    symbol: str, trading_date: str,
) -> list[dict[str, Any]]:
    """One trading day's stored candles for a symbol (e.g. a
    `STRADDLE:{INDEX}:{STRIKE}` row the runner already wrote), oldest first.
    Read-only SELECT against the EXISTING `candles` table (PR-6 — Stage E's
    strike-premium-outcome scoring)."""
    async with get_db_connection() as db:
        async with db.execute(
            """SELECT * FROM candles WHERE symbol = ? AND timestamp LIKE ?
               ORDER BY timestamp ASC""",
            (symbol, f"{trading_date}%"),
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def get_recent_evaluated_outcomes(
    index_name: str, before_date: str | None = None, limit: int = 90,
) -> list[dict[str, Any]]:
    """Trailing `limit` EVALUATED predictions joined with their outcomes,
    newest first. Feeds context_builder's self-performance pack section
    (PR-5). Empty until Stage E (PR-6) starts writing outcomes — callers must
    treat an empty list as the normal cold-start case, not an error."""
    sql = (
        "SELECT p.trading_date, p.phase, p.direction, p.confidence_calibrated, "
        "o.direction_hit, o.brier, o.actual_day_direction "
        "FROM ai_predictions p JOIN ai_prediction_outcomes o "
        "ON o.prediction_id = p.id "
        "WHERE p.index_name = ? AND p.status = 'EVALUATED'"
    )
    params: list[Any] = [index_name]
    if before_date is not None:
        sql += " AND p.trading_date < ?"
        params.append(before_date)
    sql += " ORDER BY p.trading_date DESC LIMIT ?"
    params.append(limit)

    async with get_db_connection() as db:
        async with db.execute(sql, tuple(params)) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]
