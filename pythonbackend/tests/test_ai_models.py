"""
PR-1 (M0) tests — AI schema, prediction lifecycle validator, and DAOs.

Proves (all against a throwaway DB, never the production DB):
  - all 8 `ai_*` tables + indexes are created, with exactly the columns design
    §6.2 specifies;
  - apply_ai_schema() is idempotent (double-apply is a no-op);
  - the lifecycle validator accepts exactly the §6.5 transition set and rejects
    every one of the other 40 combinations;
  - supersession is transactional: never two standing calls for a slot;
  - UNIQUE(trading_date, index_name, phase, run_seq) makes a double-fire fail;
  - every DAO round-trips;
  - the AI layer writes to zero pre-existing tables.

Storage primitives only — nothing here places an order or touches the runner.
"""

from __future__ import annotations

import inspect

import pytest
import pytest_asyncio


@pytest.fixture()
def throwaway_db(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "ai_pr1.db")
    return dbase


@pytest_asyncio.fixture()
async def ai_db(throwaway_db):
    """A throwaway DB with the full existing schema + the AI schema applied."""
    import db.ai_models as aim
    await throwaway_db.init_db()
    await aim.ensure_ai_tables()
    return throwaway_db


# ── Schema: presence, shape, idempotency ────────────────────────────────────

AI_TABLES = (
    "ai_context_packs", "ai_iv_history", "ai_predictions",
    "ai_prediction_outcomes", "ai_trade_links", "ai_prediction_transitions",
    "ai_session_timeline", "ai_run_log",
)


async def _columns(dbase, table: str) -> set[str]:
    async with dbase.get_db_connection() as db:
        async with db.execute(f"PRAGMA table_info({table})") as c:
            return {r[1] for r in await c.fetchall()}


async def _table_names(dbase) -> set[str]:
    async with dbase.get_db_connection() as db:
        async with db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ) as c:
            return {r[0] for r in await c.fetchall()}


@pytest.mark.asyncio
async def test_all_eight_tables_created(ai_db):
    names = await _table_names(ai_db)
    for t in AI_TABLES:
        assert t in names, f"missing AI table: {t}"


@pytest.mark.asyncio
async def test_predictions_columns_match_design_6_2(ai_db):
    """Design §6.2 column list, verbatim — minus the duplicate `status` the doc
    declares twice (SQLite rejects that outright: 'duplicate column name') —
    plus the post-6.2 additive columns (each added via the idempotent ALTER
    TABLE migration in apply_ai_schema so it lands on production too, not just
    a fresh DB): `factors_json` (PR-140 Factors checklist) and
    `premium_forecast_json` + `decision_json` (AI Decision Engine —
    docs/IMPL_PLAN_AI_DECISION_ENGINE.md §5)."""
    expected = {
        "id", "trading_date", "index_name", "phase", "run_seq", "trigger_type",
        "status", "superseded_by", "valid_until", "is_latest", "context_pack_id",
        "model", "prompt_version", "direction", "confidence_raw",
        "confidence_calibrated", "calibration_source", "strategy_rec",
        "strikes_json", "entry_window", "bias_whole_day", "trend_probability",
        "phase1_verdict", "rules_output_json", "llm_adjustments_json",
        "llm_disagreement", "risk_json", "reasoning", "evidence_json",
        "factors_json", "premium_forecast_json", "decision_json",
        "degraded", "late_open_mode", "raw_request_ref",
        "raw_response_json", "latency_ms", "created_at",
    }
    assert await _columns(ai_db, "ai_predictions") == expected


@pytest.mark.asyncio
async def test_remaining_table_columns_match_design_6_2(ai_db):
    expected = {
        "ai_context_packs": {
            "id", "trading_date", "index_name", "revision", "schema_version",
            "atm_strike", "window_lo", "window_hi", "window_rule",
            "payload_json", "iv_rank_source", "checksum", "build_ms", "status",
            "created_at",
        },
        "ai_iv_history": {
            "trading_date", "index_name", "expiry", "atm_iv", "vix_close",
        },
        "ai_prediction_outcomes": {
            "prediction_id", "actual_open_direction", "actual_open_move_pct",
            "actual_day_direction", "actual_day_move_pct", "direction_hit",
            "strategy_viable", "max_favorable_pct", "max_adverse_pct",
            "strike_premium_outcome_json", "brier", "notes", "evaluated_at",
        },
        "ai_trade_links": {
            "id", "prediction_id", "trade_id", "trade_source", "relation",
            "user_override", "trade_pnl", "counterfactual_note", "created_at",
        },
        "ai_prediction_transitions": {
            "id", "prediction_id", "from_status", "to_status", "reason",
            "actor", "created_at",
        },
        "ai_session_timeline": {
            "id", "trading_date", "index_name", "ts", "prediction_id", "kind",
            "direction", "confidence_calibrated", "index_price", "drivers_json",
        },
        "ai_run_log": {
            "id", "run_date", "job", "index_name", "status", "error",
            "duration_ms", "created_at",
        },
    }
    for table, cols in expected.items():
        assert await _columns(ai_db, table) == cols, f"column drift in {table}"


@pytest.mark.asyncio
async def test_indexes_created(ai_db):
    async with ai_db.get_db_connection() as db:
        async with db.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        ) as c:
            names = {r[0] for r in await c.fetchall()}
    for idx in ("idx_ai_packs_date_index", "idx_ai_pred_date_index",
                "idx_ai_pred_latest", "idx_ai_timeline_date",
                "idx_ai_runlog_date"):
        assert idx in names, f"missing index: {idx}"


@pytest.mark.asyncio
async def test_double_apply_is_a_noop(ai_db):
    """AC: applying the schema twice changes neither shape nor data."""
    import db.ai_models as aim

    await aim.write_run_log(
        {"run_date": "2026-07-27", "job": "POST_CLOSE",
         "index_name": "NIFTY", "status": "OK", "duration_ms": 12}
    )
    before = {t: await _columns(ai_db, t) for t in AI_TABLES}

    await aim.ensure_ai_tables()  # second application

    after = {t: await _columns(ai_db, t) for t in AI_TABLES}
    assert before == after
    assert len(await aim.get_run_log("2026-07-27")) == 1


@pytest.mark.asyncio
async def test_added_column_migrates_onto_a_pre_existing_table(throwaway_db):
    """The actual production scenario `AI_PREDICTIONS_ADDED_COLUMNS` exists
    for: `ai_predictions` already exists WITHOUT `factors_json` (any table
    created before this column was added to the DDL) — `CREATE TABLE IF NOT
    EXISTS` alone would leave it missing forever. Simulated here by hand-
    creating the table in its pre-factors_json shape, then applying the
    CURRENT schema."""
    import db.ai_models as aim

    await throwaway_db.init_db()
    async with throwaway_db.get_db_connection() as db:
        await db.execute(
            "CREATE TABLE ai_predictions (id INTEGER PRIMARY KEY, "
            "trading_date TEXT, index_name TEXT, phase INTEGER, "
            "is_latest INTEGER DEFAULT 0, evidence_json TEXT)"
        )
        await db.commit()

    await aim.ensure_ai_tables()

    assert "factors_json" in await _columns(throwaway_db, "ai_predictions")
    # A second apply against a table that NOW has the column must still be a
    # no-op, not an unhandled "duplicate column name" error.
    await aim.ensure_ai_tables()
    assert "factors_json" in await _columns(throwaway_db, "ai_predictions")


# ── Lifecycle validator — the full 7×6 matrix (§6.5) ────────────────────────

_STATES = ("CREATED", "READY", "FAILED", "SUPERSEDED", "EVALUATED", "ARCHIVED")

# Exactly the transitions design §6.5 sanctions. Everything else must be refused.
_LEGAL = {
    (None, "CREATED"),
    ("CREATED", "READY"),
    ("CREATED", "FAILED"),
    ("READY", "SUPERSEDED"),
    ("READY", "EVALUATED"),
    ("SUPERSEDED", "EVALUATED"),
    ("EVALUATED", "ARCHIVED"),
}


@pytest.mark.parametrize("old", (None, *_STATES))
@pytest.mark.parametrize("new", _STATES)
def test_transition_matrix_is_exhaustive(old, new):
    from db.ai_models import is_valid_ai_prediction_transition

    assert is_valid_ai_prediction_transition(old, new) is ((old, new) in _LEGAL)


def test_terminal_states_have_no_exit():
    from db.ai_models import is_valid_ai_prediction_transition

    for terminal in ("FAILED", "ARCHIVED"):
        for new in _STATES:
            assert is_valid_ai_prediction_transition(terminal, new) is False


def test_unknown_states_rejected():
    from db.ai_models import is_valid_ai_prediction_transition

    assert is_valid_ai_prediction_transition("READY", "PUBLISHED") is False
    assert is_valid_ai_prediction_transition("NONSENSE", "READY") is False
    assert is_valid_ai_prediction_transition(None, "READY") is False


def test_validate_raises_on_illegal():
    from db.ai_models import (
        InvalidAiPredictionTransition, validate_ai_prediction_transition,
    )

    validate_ai_prediction_transition("CREATED", "READY")  # no raise
    with pytest.raises(InvalidAiPredictionTransition):
        validate_ai_prediction_transition("READY", "CREATED")


# ── Predictions: persistence, supersession, is_latest integrity ─────────────

def _prediction(run_seq: int = 1, phase: int = 1, **over):
    base = {
        "trading_date": "2026-07-27", "index_name": "NIFTY", "phase": phase,
        "run_seq": run_seq, "trigger_type": "SCHEDULED", "direction": "UP",
        "confidence_raw": 0.62, "confidence_calibrated": 0.58,
        "calibration_source": "UNCALIBRATED", "strategy_rec": "short-straddle",
        "strikes_json": {"top": [24500, 24450]}, "prompt_version": "p1@v1",
        "model": "claude-sonnet-4-5", "degraded": 0,
    }
    base.update(over)
    return base


@pytest.mark.asyncio
async def test_update_prediction_fields_round_trip(ai_db):
    import db.ai_models as aim
    pid = await aim.insert_prediction(_prediction())
    await aim.update_prediction_fields(pid, {
        "direction": "NO_TRADE", "confidence_calibrated": 0.4,
        "calibration_source": "UNCALIBRATED", "degraded": 1,
        "reasoning": "template fallback", "evidence_json": [{"metric": "pcrOi"}],
    })
    rows = await aim.get_predictions_for_date("2026-07-27", "NIFTY")
    row = rows[0]
    assert row["direction"] == "NO_TRADE"
    assert row["confidence_calibrated"] == 0.4
    assert row["degraded"] == 1
    assert row["reasoning"] == "template fallback"
    assert row["evidence_json"] == '[{"metric":"pcrOi"}]'
    assert row["status"] == "CREATED"  # update alone does not publish


@pytest.mark.asyncio
async def test_update_prediction_fields_rejects_unknown_column(ai_db):
    import db.ai_models as aim
    pid = await aim.insert_prediction(_prediction())
    with pytest.raises(ValueError):
        await aim.update_prediction_fields(pid, {"trading_date": "2099-01-01"})


@pytest.mark.asyncio
async def test_update_prediction_fields_rejects_after_ready(ai_db):
    import db.ai_models as aim
    pid = await aim.insert_prediction(_prediction())
    await aim.mark_prediction_ready(pid)
    with pytest.raises(aim.InvalidAiPredictionTransition):
        await aim.update_prediction_fields(pid, {"reasoning": "too late"})


@pytest.mark.asyncio
async def test_update_prediction_fields_empty_is_a_noop(ai_db):
    import db.ai_models as aim
    pid = await aim.insert_prediction(_prediction())
    await aim.update_prediction_fields(pid, {})  # must not raise
    rows = await aim.get_predictions_for_date("2026-07-27", "NIFTY")
    assert rows[0]["status"] == "CREATED"


@pytest.mark.asyncio
async def test_insert_starts_created_and_not_latest(ai_db):
    import db.ai_models as aim

    pid = await aim.insert_prediction(_prediction())
    rows = await aim.get_predictions_for_date("2026-07-27", "NIFTY")
    assert len(rows) == 1
    assert rows[0]["status"] == "CREATED"
    assert rows[0]["is_latest"] == 0
    # A CREATED row is never the standing call.
    assert await aim.get_latest_prediction("NIFTY", 1) is None
    # ...and the insert is audited.
    trans = await aim.get_prediction_transitions(pid)
    assert [(t["from_status"], t["to_status"]) for t in trans] == [(None, "CREATED")]


@pytest.mark.asyncio
async def test_mark_ready_publishes_and_serializes_json(ai_db):
    import db.ai_models as aim

    pid = await aim.insert_prediction(_prediction())
    await aim.mark_prediction_ready(pid)

    latest = await aim.get_latest_prediction("NIFTY", 1)
    assert latest["id"] == pid
    assert latest["status"] == "READY"
    assert latest["is_latest"] == 1
    # dicts are stored as TEXT
    assert latest["strikes_json"] == '{"top":[24500,24450]}'


@pytest.mark.asyncio
async def test_supersession_leaves_exactly_one_standing_call(ai_db):
    """§6.5: is_latest is recomputed in the same transaction, so a reader can
    never observe two standing calls for one (date, index, phase)."""
    import db.ai_models as aim

    first = await aim.insert_prediction(_prediction(run_seq=1))
    await aim.mark_prediction_ready(first)
    second = await aim.insert_prediction(_prediction(run_seq=2))
    await aim.mark_prediction_ready(second)

    rows = await aim.get_predictions_for_date("2026-07-27", "NIFTY")
    assert sum(r["is_latest"] for r in rows) == 1

    by_id = {r["id"]: r for r in rows}
    assert by_id[first]["status"] == "SUPERSEDED"
    assert by_id[first]["superseded_by"] == second
    assert by_id[first]["is_latest"] == 0
    assert by_id[second]["status"] == "READY"
    assert (await aim.get_latest_prediction("NIFTY", 1))["id"] == second

    # The supersession is audited on the demoted row.
    trans = await aim.get_prediction_transitions(first)
    assert ("READY", "SUPERSEDED") in [
        (t["from_status"], t["to_status"]) for t in trans
    ]
    assert trans[-1]["reason"] == "NEWER_RUN_SEQ"


@pytest.mark.asyncio
async def test_phases_have_independent_standing_calls(ai_db):
    """A Phase-2 publish must not demote the Phase-1 row implicitly — only an
    explicit PHASE2_VERDICT supersession does that (§6.5)."""
    import db.ai_models as aim

    p1 = await aim.insert_prediction(_prediction(phase=1))
    await aim.mark_prediction_ready(p1)
    p2 = await aim.insert_prediction(_prediction(phase=2))
    await aim.mark_prediction_ready(p2)

    assert (await aim.get_latest_prediction("NIFTY", 1))["id"] == p1
    assert (await aim.get_latest_prediction("NIFTY", 2))["id"] == p2


@pytest.mark.asyncio
async def test_phase2_verdict_supersedes_phase1_row(ai_db):
    import db.ai_models as aim

    p1 = await aim.insert_prediction(_prediction(phase=1))
    await aim.mark_prediction_ready(p1)
    p2 = await aim.insert_prediction(_prediction(phase=2, phase1_verdict="REVISED"))
    await aim.mark_prediction_ready(p2)

    await aim.transition_prediction(
        p1, "SUPERSEDED", reason="PHASE2_VERDICT", superseded_by=p2,
    )

    rows = {r["id"]: r for r in await aim.get_predictions_for_date("2026-07-27", "NIFTY")}
    assert rows[p1]["status"] == "SUPERSEDED"
    assert rows[p1]["superseded_by"] == p2
    assert rows[p1]["is_latest"] == 0
    assert await aim.get_latest_prediction("NIFTY", 1) is None


@pytest.mark.asyncio
async def test_superseded_rows_are_still_scoreable(ai_db):
    """§6.5: 'Superseded rows are still scored — otherwise supersession becomes
    a way to hide misses.'"""
    import db.ai_models as aim

    p1 = await aim.insert_prediction(_prediction(run_seq=1))
    await aim.mark_prediction_ready(p1)
    p2 = await aim.insert_prediction(_prediction(run_seq=2))
    await aim.mark_prediction_ready(p2)

    await aim.transition_prediction(p1, "EVALUATED", reason="STAGE_E")
    rows = {r["id"]: r for r in await aim.get_predictions_for_date("2026-07-27", "NIFTY")}
    assert rows[p1]["status"] == "EVALUATED"


@pytest.mark.asyncio
async def test_illegal_transition_is_refused_at_the_dao(ai_db):
    import db.ai_models as aim

    pid = await aim.insert_prediction(_prediction())
    with pytest.raises(aim.InvalidAiPredictionTransition):
        await aim.transition_prediction(pid, "EVALUATED")  # CREATED → EVALUATED

    rows = await aim.get_predictions_for_date("2026-07-27", "NIFTY")
    assert rows[0]["status"] == "CREATED"  # unchanged
    # ...and nothing was audited for the refused move.
    assert len(await aim.get_prediction_transitions(pid)) == 1


@pytest.mark.asyncio
async def test_unknown_prediction_id_refused(ai_db):
    import db.ai_models as aim

    with pytest.raises(aim.InvalidAiPredictionTransition):
        await aim.transition_prediction(9999, "READY")
    with pytest.raises(aim.InvalidAiPredictionTransition):
        await aim.mark_prediction_ready(9999)


@pytest.mark.asyncio
async def test_duplicate_run_seq_rejected(ai_db):
    """The approved UNIQUE(trading_date, index_name, phase, run_seq): a
    double-fire after restart fails loudly instead of duplicating a call."""
    import sqlite3

    import db.ai_models as aim

    await aim.insert_prediction(_prediction(run_seq=1))
    with pytest.raises(sqlite3.IntegrityError):
        await aim.insert_prediction(_prediction(run_seq=1))


@pytest.mark.asyncio
async def test_failed_clears_latest_and_is_terminal(ai_db):
    import db.ai_models as aim

    pid = await aim.insert_prediction(_prediction())
    await aim.transition_prediction(pid, "FAILED", reason="CONTRACT_VIOLATION")

    rows = await aim.get_predictions_for_date("2026-07-27", "NIFTY")
    assert rows[0]["status"] == "FAILED"
    assert rows[0]["is_latest"] == 0
    with pytest.raises(aim.InvalidAiPredictionTransition):
        await aim.transition_prediction(pid, "READY")


# ── PR-10: paged prediction history ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_predictions_paged_newest_first_with_total_count(ai_db):
    import db.ai_models as aim
    for i, d in enumerate(["2026-07-20", "2026-07-21", "2026-07-22"]):
        pid = await aim.insert_prediction(_prediction(run_seq=1, trading_date=d))
        await aim.mark_prediction_ready(pid)

    rows, total = await aim.get_predictions_paged("NIFTY")
    assert total == 3
    assert [r["trading_date"] for r in rows] == ["2026-07-22", "2026-07-21", "2026-07-20"]


@pytest.mark.asyncio
async def test_predictions_paged_pagination(ai_db):
    import db.ai_models as aim
    for d in ["2026-07-20", "2026-07-21", "2026-07-22", "2026-07-23"]:
        pid = await aim.insert_prediction(_prediction(run_seq=1, trading_date=d))
        await aim.mark_prediction_ready(pid)

    rows, total = await aim.get_predictions_paged("NIFTY", page=1, page_size=2)
    assert total == 4
    assert [r["trading_date"] for r in rows] == ["2026-07-23", "2026-07-22"]

    rows2, total2 = await aim.get_predictions_paged("NIFTY", page=2, page_size=2)
    assert total2 == 4
    assert [r["trading_date"] for r in rows2] == ["2026-07-21", "2026-07-20"]


@pytest.mark.asyncio
async def test_predictions_paged_filters_by_date_range_and_phase(ai_db):
    import db.ai_models as aim
    await aim.insert_prediction(_prediction(run_seq=1, trading_date="2026-07-20", phase=1))
    await aim.insert_prediction(_prediction(run_seq=1, trading_date="2026-07-21", phase=2))
    await aim.insert_prediction(_prediction(run_seq=1, trading_date="2026-07-22", phase=1))

    rows, total = await aim.get_predictions_paged("NIFTY", from_date="2026-07-21", to_date="2026-07-22")
    assert total == 2

    rows_p1, total_p1 = await aim.get_predictions_paged("NIFTY", phase=1)
    assert total_p1 == 2
    assert all(r["phase"] == 1 for r in rows_p1)


@pytest.mark.asyncio
async def test_predictions_paged_joins_outcome_fields(ai_db):
    import db.ai_models as aim
    pid = await aim.insert_prediction(_prediction(run_seq=1, trading_date="2026-07-20"))
    await aim.mark_prediction_ready(pid)
    await aim.save_prediction_outcome({"prediction_id": pid, "direction_hit": 1, "brier": 0.12})

    rows, _ = await aim.get_predictions_paged("NIFTY")
    assert rows[0]["direction_hit"] == 1
    assert rows[0]["brier"] == 0.12


@pytest.mark.asyncio
async def test_predictions_paged_empty_is_not_an_error(ai_db):
    import db.ai_models as aim
    rows, total = await aim.get_predictions_paged("NIFTY")
    assert rows == [] and total == 0


# ── Remaining DAO round-trips ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_context_pack_round_trip_and_revision_bump(ai_db):
    import db.ai_models as aim

    pack = {
        "trading_date": "2026-07-27", "index_name": "NIFTY", "revision": 1,
        "schema_version": "pack@1", "atm_strike": 24500.0, "window_lo": 24000.0,
        "window_hi": 25000.0, "window_rule": "STATIC", "iv_rank_source": "VIX_PROXY",
        "payload_json": {"pcr": 1.31}, "checksum": "abc123", "build_ms": 4200,
        "status": "FULL",
    }
    pid = await aim.save_context_pack(pack)
    got = await aim.get_latest_context_pack("2026-07-27", "NIFTY")
    assert got["id"] == pid
    assert got["payload_json"] == '{"pcr":1.31}'
    assert got["iv_rank_source"] == "VIX_PROXY"

    # Same revision re-run overwrites in place (§4.1), no duplicate row.
    await aim.save_context_pack({**pack, "checksum": "def456"})
    assert (await aim.get_latest_context_pack("2026-07-27", "NIFTY"))["checksum"] == "def456"

    # A bumped revision wins the "latest" read.
    await aim.save_context_pack({**pack, "revision": 2, "checksum": "rev2"})
    latest = await aim.get_latest_context_pack("2026-07-27", "NIFTY")
    assert latest["revision"] == 2 and latest["checksum"] == "rev2"


@pytest.mark.asyncio
async def test_iv_history_round_trip_and_upsert(ai_db):
    import db.ai_models as aim

    await aim.append_iv_history({
        "trading_date": "2026-07-27", "index_name": "NIFTY",
        "expiry": "2026-07-30", "atm_iv": 12.4, "vix_close": 11.8,
    })
    await aim.append_iv_history({
        "trading_date": "2026-07-28", "index_name": "NIFTY",
        "expiry": "2026-07-30", "atm_iv": 13.1, "vix_close": 12.2,
    })
    # Same key re-append corrects rather than duplicates.
    await aim.append_iv_history({
        "trading_date": "2026-07-28", "index_name": "NIFTY",
        "expiry": "2026-07-30", "atm_iv": 13.9, "vix_close": 12.2,
    })

    hist = await aim.get_iv_history("NIFTY")
    assert len(hist) == 2
    assert hist[0]["trading_date"] == "2026-07-28"  # newest first
    assert hist[0]["atm_iv"] == 13.9


@pytest.mark.asyncio
async def test_outcome_round_trip_and_rescore(ai_db):
    import db.ai_models as aim

    pid = await aim.insert_prediction(_prediction())
    await aim.save_prediction_outcome({
        "prediction_id": pid, "actual_open_direction": "UP",
        "actual_open_move_pct": 0.42, "direction_hit": 1, "brier": 0.18,
        "strike_premium_outcome_json": {"24500": "+12"},
    })
    got = await aim.get_prediction_outcome(pid)
    assert got["direction_hit"] == 1 and got["brier"] == 0.18
    assert got["strike_premium_outcome_json"] == '{"24500":"+12"}'

    # Rescoring replaces rather than duplicating (PK is prediction_id).
    await aim.save_prediction_outcome({
        "prediction_id": pid, "direction_hit": 0, "brier": 0.71,
    })
    assert (await aim.get_prediction_outcome(pid))["brier"] == 0.71


@pytest.mark.asyncio
async def test_trade_links_round_trip(ai_db):
    import db.ai_models as aim

    pid = await aim.insert_prediction(_prediction())
    await aim.insert_trade_link({
        "prediction_id": pid, "trade_id": "T-1", "trade_source": "STRATEGY",
        "relation": "FOLLOWED", "trade_pnl": 1250.0,
    })
    await aim.insert_trade_link({
        "prediction_id": pid, "trade_id": "M-9", "trade_source": "MANUAL",
        "relation": "DIVERGED", "user_override": True, "trade_pnl": -300.0,
    })
    links = await aim.get_trade_links(pid)
    assert [l["relation"] for l in links] == ["FOLLOWED", "DIVERGED"]
    assert links[1]["user_override"] == 1


@pytest.mark.asyncio
async def test_timeline_round_trip_is_ordered(ai_db):
    import db.ai_models as aim

    for ts, conf in (("09:18:15", 0.58), ("09:33:00", 0.51), ("09:48:00", 0.44)):
        await aim.append_timeline_event({
            "trading_date": "2026-07-27", "index_name": "NIFTY", "ts": ts,
            "kind": "RESCORE_15M", "direction": "UP",
            "confidence_calibrated": conf, "index_price": 24512.5,
            "drivers_json": {"vwap": "below"},
        })
    rows = await aim.get_timeline("2026-07-27", "NIFTY")
    assert [r["confidence_calibrated"] for r in rows] == [0.58, 0.51, 0.44]
    assert rows[0]["drivers_json"] == '{"vwap":"below"}'


@pytest.mark.asyncio
async def test_run_log_round_trip_and_filter(ai_db):
    import db.ai_models as aim

    await aim.write_run_log({"run_date": "2026-07-27", "job": "POST_CLOSE",
                             "index_name": "NIFTY", "status": "OK",
                             "duration_ms": 4100})
    await aim.write_run_log({"run_date": "2026-07-27", "job": "PRE_OPEN",
                             "index_name": "NIFTY", "status": "DEGRADED",
                             "error": "LLM timeout", "duration_ms": 20300})
    await aim.write_run_log({"run_date": "2026-07-27", "job": "PRE_OPEN",
                             "index_name": "BANKNIFTY", "status": "OK"})

    assert len(await aim.get_run_log("2026-07-27")) == 3
    nifty = await aim.get_run_log("2026-07-27", "NIFTY")
    assert [r["job"] for r in nifty] == ["POST_CLOSE", "PRE_OPEN"]
    assert nifty[1]["error"] == "LLM timeout"
    assert await aim.get_run_log("2026-07-26") == []


# ── PR-5: read-only helpers over EXISTING (non-ai_) tables ──────────────────

@pytest.mark.asyncio
async def test_daily_pnl_history_round_trip_and_ordering(ai_db):
    import db.ai_models as aim

    async with ai_db.get_db_connection() as db:
        await db.execute(
            "INSERT INTO daily_pnl (date, index_name, short_trades, long_trades, realized_pnl) "
            "VALUES (?, ?, ?, ?, ?)",
            ("2026-07-24", "NIFTY", 2, 1, 1250.0),
        )
        await db.execute(
            "INSERT INTO daily_pnl (date, index_name, short_trades, long_trades, realized_pnl) "
            "VALUES (?, ?, ?, ?, ?)",
            ("2026-07-25", "NIFTY", 1, 0, -300.0),
        )
        await db.execute(
            "INSERT INTO daily_pnl (date, index_name, short_trades, long_trades, realized_pnl) "
            "VALUES (?, ?, ?, ?, ?)",
            ("2026-07-23", "BANKNIFTY", 3, 0, 900.0),
        )
        await db.commit()

    rows = await aim.get_daily_pnl_history("NIFTY", limit=30)
    assert [r["date"] for r in rows] == ["2026-07-25", "2026-07-24"]  # newest first
    assert rows[0]["realized_pnl"] == -300.0


@pytest.mark.asyncio
async def test_daily_pnl_history_respects_limit(ai_db):
    import db.ai_models as aim

    async with ai_db.get_db_connection() as db:
        for d in ("2026-07-20", "2026-07-21", "2026-07-22"):
            await db.execute(
                "INSERT INTO daily_pnl (date, index_name, short_trades, long_trades, realized_pnl) "
                "VALUES (?, 'NIFTY', 1, 0, 100.0)", (d,),
            )
        await db.commit()

    rows = await aim.get_daily_pnl_history("NIFTY", limit=2)
    assert len(rows) == 2
    assert [r["date"] for r in rows] == ["2026-07-22", "2026-07-21"]


@pytest.mark.asyncio
async def test_daily_pnl_history_empty_is_not_an_error(ai_db):
    import db.ai_models as aim
    assert await aim.get_daily_pnl_history("NIFTY") == []


@pytest.mark.asyncio
async def test_stored_candles_for_symbol_date_round_trip_and_ordering(ai_db):
    import db.ai_models as aim

    async with ai_db.get_db_connection() as db:
        await db.execute(
            "INSERT INTO candles (symbol, timestamp, open, high, low, close, volume, is_straddle) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
            ("STRADDLE:NIFTY:24500", "2026-07-27T09:18:00+05:30", 201, 210, 198, 205, 2000),
        )
        await db.execute(
            "INSERT INTO candles (symbol, timestamp, open, high, low, close, volume, is_straddle) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
            ("STRADDLE:NIFTY:24500", "2026-07-27T09:15:00+05:30", 195, 205, 193, 201, 1500),
        )
        await db.execute(
            "INSERT INTO candles (symbol, timestamp, open, high, low, close, volume, is_straddle) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
            ("STRADDLE:NIFTY:24500", "2026-07-26T09:15:00+05:30", 190, 200, 188, 196, 1200),
        )
        await db.commit()

    rows = await aim.get_stored_candles_for_symbol_date("STRADDLE:NIFTY:24500", "2026-07-27")
    assert len(rows) == 2
    assert rows[0]["timestamp"] == "2026-07-27T09:15:00+05:30"  # oldest first
    assert rows[1]["timestamp"] == "2026-07-27T09:18:00+05:30"


@pytest.mark.asyncio
async def test_stored_candles_for_symbol_date_empty_is_not_an_error(ai_db):
    import db.ai_models as aim
    assert await aim.get_stored_candles_for_symbol_date("STRADDLE:NIFTY:99999", "2026-07-27") == []


@pytest.mark.asyncio
async def test_recent_evaluated_outcomes_round_trip(ai_db):
    import db.ai_models as aim

    pid1 = await aim.insert_prediction(_prediction(run_seq=1))
    await aim.mark_prediction_ready(pid1)
    await aim.transition_prediction(pid1, "EVALUATED")
    await aim.save_prediction_outcome({"prediction_id": pid1, "direction_hit": 1, "brier": 0.12})

    pid2 = await aim.insert_prediction(_prediction(run_seq=2, trading_date="2026-07-28"))
    await aim.mark_prediction_ready(pid2)
    await aim.transition_prediction(pid2, "EVALUATED")
    await aim.save_prediction_outcome({"prediction_id": pid2, "direction_hit": 0, "brier": 0.81})

    rows = await aim.get_recent_evaluated_outcomes("NIFTY")
    assert len(rows) == 2
    assert rows[0]["trading_date"] == "2026-07-28"  # newest first
    assert rows[0]["direction_hit"] == 0
    assert rows[1]["direction_hit"] == 1


@pytest.mark.asyncio
async def test_recent_evaluated_outcomes_excludes_non_evaluated(ai_db):
    import db.ai_models as aim

    pid = await aim.insert_prediction(_prediction())
    await aim.mark_prediction_ready(pid)  # still READY, never EVALUATED
    assert await aim.get_recent_evaluated_outcomes("NIFTY") == []


@pytest.mark.asyncio
async def test_recent_evaluated_outcomes_before_date_filter(ai_db):
    import db.ai_models as aim

    pid1 = await aim.insert_prediction(_prediction(run_seq=1, trading_date="2026-07-20"))
    await aim.mark_prediction_ready(pid1)
    await aim.transition_prediction(pid1, "EVALUATED")
    await aim.save_prediction_outcome({"prediction_id": pid1, "direction_hit": 1})

    pid2 = await aim.insert_prediction(_prediction(run_seq=1, trading_date="2026-07-27"))
    await aim.mark_prediction_ready(pid2)
    await aim.transition_prediction(pid2, "EVALUATED")
    await aim.save_prediction_outcome({"prediction_id": pid2, "direction_hit": 0})

    rows = await aim.get_recent_evaluated_outcomes("NIFTY", before_date="2026-07-27")
    assert len(rows) == 1
    assert rows[0]["trading_date"] == "2026-07-20"


@pytest.mark.asyncio
async def test_recent_evaluated_outcomes_empty_is_cold_start_not_error(ai_db):
    import db.ai_models as aim
    assert await aim.get_recent_evaluated_outcomes("NIFTY") == []


# ── Isolation guarantees ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_ai_layer_writes_to_zero_existing_tables(ai_db):
    """Design §5: the AI engine 'writes only to ai_* tables'. Exercise every
    write DAO and assert no pre-existing table's row count moved."""
    import db.ai_models as aim

    existing = sorted(t for t in await _table_names(ai_db)
                      if not t.startswith("ai_") and not t.startswith("sqlite_"))
    assert existing, "sanity: the base schema should have created tables"

    async def counts():
        out = {}
        async with ai_db.get_db_connection() as db:
            for t in existing:
                async with db.execute(f"SELECT COUNT(*) FROM {t}") as c:
                    out[t] = (await c.fetchone())[0]
        return out

    before = await counts()

    pid = await aim.insert_prediction(_prediction())
    await aim.mark_prediction_ready(pid)
    await aim.save_context_pack({"trading_date": "2026-07-27",
                                 "index_name": "NIFTY", "revision": 1})
    await aim.append_iv_history({"trading_date": "2026-07-27",
                                 "index_name": "NIFTY", "atm_iv": 12.4})
    await aim.save_prediction_outcome({"prediction_id": pid, "direction_hit": 1})
    await aim.insert_trade_link({"prediction_id": pid, "trade_id": "T-1",
                                 "trade_source": "STRATEGY",
                                 "relation": "FOLLOWED"})
    await aim.append_timeline_event({"trading_date": "2026-07-27",
                                     "index_name": "NIFTY", "kind": "READY"})
    await aim.write_run_log({"run_date": "2026-07-27", "job": "PRE_OPEN",
                             "status": "OK"})

    assert await counts() == before


def test_no_broker_or_execution_import_in_storage_layer():
    """The isolation contract, checked at the source level (PR-3 generalises
    this into an AST boundary test across the whole ai_intel package)."""
    import db.ai_models as aim

    src = inspect.getsource(aim)
    for forbidden in ("execution_service", "live_order", "adapters",
                      "place_order", "strategy_runner", "fyers_model"):
        assert forbidden not in src, f"storage layer references {forbidden}"
