"""PR-13 (M4) tests — trade-link classification (design §4.0 point 4),
lead/lag stats, and the window adoption-gate report (design §4.5).
"""
from __future__ import annotations

import json

import pytest
import pytest_asyncio

from app.ai_intel import evaluator as ev


# ── classify_trade_link (pure) ──────────────────────────────────────────────

def _prediction(strategy_rec="directional CE", strikes=None, entry_window="09:15-09:25"):
    strikes = strikes if strikes is not None else [{"strike": 24500.0}, {"strike": 24600.0}]
    return {"strategy_rec": strategy_rec, "strikes_json": json.dumps(strikes), "entry_window": entry_window}


def test_followed_matches_leg_strike_and_window():
    pred = _prediction()
    relation, reason = ev.classify_trade_link(pred, "CE", 24500.0, "2026-07-27T09:18:00", strike_step=50.0)
    assert relation == "FOLLOWED"
    assert reason == "MATCHES_RECOMMENDATION"


def test_diverged_wrong_leg():
    pred = _prediction(strategy_rec="directional CE")
    relation, _ = ev.classify_trade_link(pred, "PE", 24500.0, "2026-07-27T09:18:00", strike_step=50.0)
    assert relation == "DIVERGED"


def test_diverged_strike_too_far():
    pred = _prediction()
    relation, _ = ev.classify_trade_link(pred, "CE", 25500.0, "2026-07-27T09:18:00", strike_step=50.0)
    assert relation == "DIVERGED"


def test_followed_strike_within_one_step_tolerance():
    pred = _prediction(strikes=[{"strike": 24500.0}])
    # 24549 is within 50 points of 24500.
    relation, _ = ev.classify_trade_link(pred, "CE", 24549.0, "2026-07-27T09:18:00", strike_step=50.0)
    assert relation == "FOLLOWED"


def test_diverged_entered_outside_window():
    pred = _prediction(entry_window="09:15-09:25")
    relation, _ = ev.classify_trade_link(pred, "CE", 24500.0, "2026-07-27T11:00:00", strike_step=50.0)
    assert relation == "DIVERGED"


def test_unrelated_when_recommendation_is_stay_out():
    pred = _prediction(strategy_rec="stay-out")
    relation, reason = ev.classify_trade_link(pred, "CE", 24500.0, "2026-07-27T09:18:00", strike_step=50.0)
    assert relation == "UNRELATED"
    assert reason == "NO_ACTIONABLE_RECOMMENDATION"


def test_short_straddle_matches_either_leg():
    pred = _prediction(strategy_rec="short-straddle")
    ce_relation, _ = ev.classify_trade_link(pred, "CE", 24500.0, "2026-07-27T09:18:00", strike_step=50.0)
    pe_relation, _ = ev.classify_trade_link(pred, "PE", 24500.0, "2026-07-27T09:18:00", strike_step=50.0)
    assert ce_relation == "FOLLOWED"
    assert pe_relation == "FOLLOWED"


def test_unparseable_window_degrades_open_not_a_rejection():
    pred = _prediction(entry_window="NONE")
    relation, _ = ev.classify_trade_link(pred, "CE", 24500.0, "2026-07-27T14:00:00", strike_step=50.0)
    assert relation == "FOLLOWED"  # window couldn't be parsed -> time_match stays True


# ── link_trades_for_date (async, DB-backed) ─────────────────────────────────

@pytest_asyncio.fixture
async def ai_db(tmp_path, monkeypatch):
    import db.database as dbase
    import db.ai_models as aim
    import db.manual_models as manual
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "ai_pr13_links.db")
    await dbase.init_db()
    await aim.ensure_ai_tables()
    await manual.ensure_manual_trades_table()
    return dbase


async def _insert_prediction_ready(index_name, trading_date, phase, strategy_rec, strikes, entry_window="09:15-09:25"):
    from db.ai_models import insert_prediction, mark_prediction_ready
    pid = await insert_prediction({
        "trading_date": trading_date, "index_name": index_name, "phase": phase, "run_seq": 1,
        "trigger_type": "SCHEDULED", "direction": "UP", "confidence_raw": 0.7,
        "strategy_rec": strategy_rec, "strikes_json": strikes, "entry_window": entry_window,
        "rules_output_json": {}, "risk_json": {},
    })
    await mark_prediction_ready(pid)
    return pid


async def _insert_strategy_trade(trade_id, index_name, trading_date, option_type, strike_price, entry_time, realized_pnl):
    from db.database import get_db_connection
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO trades
               (trade_id, index_name, strike_label, strike_price, direction, option_type,
                entry_price, entry_time, lots, status, date, realized_pnl)
               VALUES (?, ?, 'S3', ?, 'SHORT', ?, 100.0, ?, 1, 'CLOSED', ?, ?)""",
            (trade_id, index_name, strike_price, option_type, entry_time, trading_date, realized_pnl),
        )
        await db.commit()


@pytest.mark.asyncio
async def test_link_trades_for_date_classifies_followed_trade(ai_db):
    pid = await _insert_prediction_ready(
        "NIFTY", "2026-07-27", 2, "directional CE",
        json.dumps([{"strike": 24500.0}]),
    )
    await _insert_strategy_trade(
        "T1", "NIFTY", "2026-07-27", "CE", 24500.0, "2026-07-27T09:18:00", 500.0,
    )

    links = await ev.link_trades_for_date("NIFTY", "2026-07-27")
    assert len(links) == 1
    assert links[0]["relation"] == "FOLLOWED"
    assert links[0]["prediction_id"] == pid

    from db.ai_models import get_trade_links
    persisted = await get_trade_links(pid)
    assert len(persisted) == 1
    assert persisted[0]["trade_source"] == "STRATEGY"
    assert persisted[0]["trade_pnl"] == 500.0


@pytest.mark.asyncio
async def test_link_trades_for_date_no_prediction_is_unrelated(ai_db):
    await _insert_strategy_trade("T1", "NIFTY", "2026-07-27", "CE", 24500.0, "2026-07-27T09:18:00", 500.0)
    links = await ev.link_trades_for_date("NIFTY", "2026-07-27")
    assert len(links) == 1
    assert links[0]["relation"] == "UNRELATED"
    assert links[0]["prediction_id"] is None  # nothing to persist against


@pytest.mark.asyncio
async def test_link_trades_for_date_prefers_phase2_over_phase1(ai_db):
    await _insert_prediction_ready("NIFTY", "2026-07-27", 1, "directional PE", json.dumps([{"strike": 24400.0}]))
    phase2_id = await _insert_prediction_ready("NIFTY", "2026-07-27", 2, "directional CE", json.dumps([{"strike": 24500.0}]))
    await _insert_strategy_trade("T1", "NIFTY", "2026-07-27", "CE", 24500.0, "2026-07-27T09:18:00", 500.0)

    links = await ev.link_trades_for_date("NIFTY", "2026-07-27")
    assert links[0]["prediction_id"] == phase2_id
    assert links[0]["relation"] == "FOLLOWED"  # would be DIVERGED against phase1's PE rec


# ── lead/lag stats ───────────────────────────────────────────────────────────

def test_lead_lag_detects_confidence_decay():
    rows = [
        {"ts": "2026-07-27T09:18:00", "direction": "UP", "confidence_calibrated": 0.8},
        {"ts": "2026-07-27T10:00:00", "direction": "UP", "confidence_calibrated": 0.75},
        {"ts": "2026-07-27T11:00:00", "direction": "UP", "confidence_calibrated": 0.55},  # -0.25, decay
        {"ts": "2026-07-27T15:15:00", "direction": "UP", "confidence_calibrated": 0.5},
    ]
    result = ev.compute_lead_lag_stats(rows, actual_day_direction="DOWN")
    assert result["decayDetected"] is True
    assert result["decayTimestamp"] == "2026-07-27T11:00:00"
    assert result["minutesBeforeClose"] == pytest.approx(255.0)  # 11:00 -> 15:15 = 4h15m


def test_lead_lag_no_decay_detected():
    rows = [
        {"ts": "2026-07-27T09:18:00", "direction": "UP", "confidence_calibrated": 0.7},
        {"ts": "2026-07-27T15:15:00", "direction": "UP", "confidence_calibrated": 0.72},
    ]
    result = ev.compute_lead_lag_stats(rows, actual_day_direction="UP")
    assert result["decayDetected"] is False
    assert result["minutesBeforeClose"] is None


def test_lead_lag_too_few_rows():
    result = ev.compute_lead_lag_stats([], actual_day_direction="UP")
    assert result["decayDetected"] is False


# ── window adoption-gate report ──────────────────────────────────────────────

async def _insert_pack_with_coverage(index_name, trading_date, static_pct_oi, adaptive_pct_oi,
                                      static_strikes=21, adaptive_strikes=15,
                                      static_range_inside=True, adaptive_range_inside=True):
    from db.ai_models import save_context_pack
    payload = {
        "window": {
            "static": {}, "adaptiveEm": {},
            "coverage": {
                "pctOiCaptured": static_pct_oi, "pctVolumeCaptured": static_pct_oi,
                "dayRangeInsideWindow": static_range_inside, "allRecommendedStrikesInside": True,
                "strikeCount": static_strikes,
            },
            "adaptiveCoverage": {
                "pctOiCaptured": adaptive_pct_oi, "pctVolumeCaptured": adaptive_pct_oi,
                "dayRangeInsideWindow": adaptive_range_inside, "allRecommendedStrikesInside": True,
                "strikeCount": adaptive_strikes,
            },
        },
    }
    await save_context_pack({
        "trading_date": trading_date, "index_name": index_name, "revision": 1,
        "schema_version": "pack@1", "atm_strike": 24500.0,
        "window_lo": 24000.0, "window_hi": 25000.0, "window_rule": "STATIC",
        "payload_json": payload, "iv_rank_source": "VIX_PROXY",
        "checksum": "t", "build_ms": 10, "status": "FULL",
    })


@pytest.mark.asyncio
async def test_adoption_gate_insufficient_sessions(ai_db):
    for i in range(10):
        await _insert_pack_with_coverage("NIFTY", f"2026-01-{i + 1:02d}", 95.0, 96.0)
    report = await ev.compute_window_adoption_gate_report("NIFTY")
    assert report["eligible"] is False
    assert report["reason"] == "INSUFFICIENT_SESSIONS"
    assert report["sessionsAvailable"] == 10


@pytest.mark.asyncio
async def test_adoption_gate_criterion_a_met(ai_db):
    # 60 sessions where adaptive captures >= 95% of static's OI while using fewer strikes.
    for i in range(60):
        await _insert_pack_with_coverage(
            "NIFTY", f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}",
            static_pct_oi=90.0, adaptive_pct_oi=88.0,  # ratio 88/90 = 0.9778 >= 0.95
            static_strikes=21, adaptive_strikes=15,
        )
    report = await ev.compute_window_adoption_gate_report("NIFTY")
    assert report["sessionsAvailable"] == 60
    assert report["criterionA"]["met"] is True
    assert report["eligible"] is True


@pytest.mark.asyncio
async def test_adoption_gate_neither_criterion_met(ai_db):
    for i in range(60):
        await _insert_pack_with_coverage(
            "NIFTY", f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}",
            static_pct_oi=95.0, adaptive_pct_oi=50.0,  # ratio far below 0.95
            static_strikes=21, adaptive_strikes=15,
            static_range_inside=True, adaptive_range_inside=True,
        )
    report = await ev.compute_window_adoption_gate_report("NIFTY")
    assert report["criterionA"]["met"] is False
    assert report["criterionB"]["met"] is False
    assert report["eligible"] is False
