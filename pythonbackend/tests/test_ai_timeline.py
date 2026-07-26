"""PR-13 (M4) tests — timeline.py (design §4.6): the append-only
confidence-evolution log and the 15-min deterministic re-score job.

Not explicitly named in the execution plan's PR-13 test list (only
test_ai_calibration.py/test_ai_trade_links.py were), but timeline.py is a
new module with real logic (the rescore window check + the zero-LLM-cost
re-score orchestration) that deserves its own direct coverage rather than
riding solely on phases.py's/scheduler.py's incidental exercise of it.
"""
from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from app.ai_intel import timeline as tl

_IST = ZoneInfo("Asia/Kolkata")


def _dt(hour, minute, second=0):
    return datetime(2026, 7, 27, hour, minute, second, tzinfo=_IST)


# ── is_within_rescore_window ─────────────────────────────────────────────────

def test_rescore_window_before_start_is_false():
    assert tl.is_within_rescore_window(_dt(9, 0)) is False


def test_rescore_window_at_start_is_true():
    assert tl.is_within_rescore_window(_dt(9, 18, 0)) is True


def test_rescore_window_mid_session_is_true():
    assert tl.is_within_rescore_window(_dt(12, 0)) is True


def test_rescore_window_at_end_is_true():
    assert tl.is_within_rescore_window(_dt(15, 15, 0)) is True


def test_rescore_window_after_end_is_false():
    assert tl.is_within_rescore_window(_dt(15, 30)) is False


# ── append/record_* (DB-backed) ──────────────────────────────────────────────

@pytest_asyncio.fixture
async def ai_db(tmp_path, monkeypatch):
    import db.database as dbase
    import db.ai_models as aim
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "ai_pr13_timeline.db")
    await dbase.init_db()
    await aim.ensure_ai_tables()
    return dbase


@pytest.mark.asyncio
async def test_record_ready_writes_a_timeline_row(ai_db):
    await tl.record_ready(
        {"trading_date": "2026-07-27", "index_name": "NIFTY", "id": 1,
         "direction": "UP", "confidence_calibrated": 0.7},
        index_price=24550.0,
    )
    from db.ai_models import get_timeline
    rows = await get_timeline("2026-07-27", "NIFTY")
    assert len(rows) == 1
    assert rows[0]["kind"] == "READY"
    assert rows[0]["prediction_id"] == 1
    assert rows[0]["index_price"] == 24550.0


@pytest.mark.asyncio
async def test_record_event_trigger_logs_debounced_case(ai_db):
    await tl.record_event_trigger(
        "2026-07-27", "NIFTY", "EVENT_VWAP", "VWAP_CROSS_AGAINST_PREDICTION",
        rerun_fired=False, prediction_id=5,
    )
    from db.ai_models import get_timeline
    rows = await get_timeline("2026-07-27", "NIFTY")
    assert len(rows) == 1
    assert rows[0]["kind"] == "EVENT_TRIGGER"
    drivers = json.loads(rows[0]["drivers_json"])
    assert drivers["rerunFired"] is False
    assert drivers["triggerType"] == "EVENT_VWAP"


@pytest.mark.asyncio
async def test_record_supersession_and_verdict(ai_db):
    await tl.record_supersession("2026-07-27", "NIFTY", 1, 2, "PHASE2_VERDICT", "DOWN", 0.6, index_price=24400.0)
    await tl.record_verdict("2026-07-27", "NIFTY", 2, "REVISED", "DIRECTION_FLIP", "DOWN", 0.6, index_price=24400.0)

    from db.ai_models import get_timeline
    rows = await get_timeline("2026-07-27", "NIFTY")
    kinds = {r["kind"] for r in rows}
    assert kinds == {"SUPERSEDED", "VERDICT"}


@pytest.mark.asyncio
async def test_append_write_failure_never_raises(ai_db, monkeypatch):
    """Telemetry must never break the run it's recording."""
    from db import ai_models as aim

    async def _boom(event):
        raise RuntimeError("simulated DB failure")
    monkeypatch.setattr(aim, "append_timeline_event", _boom)

    # Must not raise.
    await tl.record_ready(
        {"trading_date": "2026-07-27", "index_name": "NIFTY", "id": 1, "direction": "UP", "confidence_calibrated": 0.7},
    )


# ── run_periodic_rescore ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_run_periodic_rescore_no_standing_prediction_skips(ai_db):
    result = await tl.run_periodic_rescore("NIFTY", "2026-07-27")
    assert result["status"] == "SKIPPED_NO_STANDING_PREDICTION"


@pytest.mark.asyncio
async def test_run_periodic_rescore_no_evidence_skips(ai_db, monkeypatch):
    from db.ai_models import insert_prediction, mark_prediction_ready
    pid = await insert_prediction({
        "trading_date": "2026-07-27", "index_name": "NIFTY", "phase": 1, "run_seq": 1,
        "trigger_type": "SCHEDULED", "direction": "UP", "confidence_raw": 0.7,
        "strategy_rec": "directional CE", "strikes_json": [], "entry_window": "09:15-09:25",
        "rules_output_json": {}, "risk_json": {},
    })
    await mark_prediction_ready(pid)

    from app.ai_intel import phases
    async def _no_evidence(*a, **kw):
        return None
    monkeypatch.setattr(phases, "gather_phase2_evidence", _no_evidence)

    result = await tl.run_periodic_rescore("NIFTY", "2026-07-27")
    assert result["status"] == "SKIPPED_NO_EVIDENCE"


@pytest.mark.asyncio
async def test_run_periodic_rescore_records_a_zero_llm_telemetry_row(ai_db, monkeypatch):
    from db.ai_models import insert_prediction, mark_prediction_ready, save_context_pack
    pid = await insert_prediction({
        "trading_date": "2026-07-27", "index_name": "NIFTY", "phase": 1, "run_seq": 1,
        "trigger_type": "SCHEDULED", "direction": "UP", "confidence_raw": 0.7,
        "strategy_rec": "directional CE", "strikes_json": [], "entry_window": "09:15-09:25",
        "rules_output_json": {}, "risk_json": {},
    })
    await mark_prediction_ready(pid)

    await save_context_pack({
        "trading_date": "2026-07-27", "index_name": "NIFTY", "revision": 1,
        "schema_version": "pack@1", "atm_strike": 24500.0,
        "window_lo": 24000.0, "window_hi": 25000.0, "window_rule": "STATIC",
        "payload_json": {
            "chain": {"atmStrike": 24500.0, "ivRank": {"value": 50.0}, "atmStraddlePrice": 200.0},
            "price": {"atrContext": {"atr": 100.0}},
        },
        "iv_rank_source": "VIX_PROXY", "checksum": "t", "build_ms": 10, "status": "FULL",
    })

    from app.ai_intel import phases

    async def _evidence(*a, **kw):
        return {
            "atm_strike": 24500.0, "spot_price": 24600.0, "max_pain_strike": 24700.0,
            "pcr_oi": 1.2, "atm_window_abs_oi": 1_000_000.0,
            "open_price": 24500.0, "current_price": 24580.0, "live_vwap": 24540.0,
            "regime": None, "price_regime": "BULLISH", "indicator_regime": "BUY_CE",
        }
    monkeypatch.setattr(phases, "gather_phase2_evidence", _evidence)

    result = await tl.run_periodic_rescore("NIFTY", "2026-07-27")
    assert result["status"] == "RECORDED"

    from db.ai_models import get_timeline, get_predictions_for_date
    rows = await get_timeline("2026-07-27", "NIFTY")
    assert len(rows) == 1
    assert rows[0]["kind"] == "RESCORE_15M"
    assert rows[0]["prediction_id"] == pid

    # No new ai_predictions row was created — the whole point of a zero-cost re-score.
    preds = await get_predictions_for_date("2026-07-27", "NIFTY")
    assert len(preds) == 1
