"""PR-6 (M1) tests — Stage E evaluator (design §4.0).

Proves (execution plan PR-6 AC): "evaluator reproduces hand-scored outcomes
on 5 synthetic days" — every field of `score_prediction`'s output is hand-
verified against 5 constructed scenarios (correct UP, correct DOWN, wrong
call, NO_TRADE never scored, and a FLAT day), plus MFE/MAE and Brier
arithmetic. Also covers: defensive strikes_json parsing against an
undefined future shape (PR-7 hasn't fixed it yet), the async orchestration's
idempotency (already-EVALUATED rows untouched on a re-run), that SUPERSEDED
rows ARE scored (design §6.5), and graceful no-index-data degradation
(never a crash).
"""
from __future__ import annotations

import pytest
import pytest_asyncio

from app.ai_intel import evaluator as ev


# ── score_prediction: 5 hand-computed synthetic days ────────────────────────

def test_day1_correct_up_call():
    prediction = {"direction": "UP", "confidence_calibrated": 0.7}
    day_bar = {"open": 100.0, "high": 108.0, "low": 97.0, "close": 105.0}
    ref_bar = {"close": 102.0}  # ~09:45 snapshot

    out = ev.score_prediction(prediction, day_bar, ref_bar)

    assert out["actual_open_direction"] == "UP"
    assert out["actual_open_move_pct"] == pytest.approx(2.0)   # (102-100)/100*100
    assert out["actual_day_direction"] == "UP"
    assert out["actual_day_move_pct"] == pytest.approx(5.0)    # (105-100)/100*100
    assert out["direction_hit"] == 1
    assert out["max_favorable_pct"] == pytest.approx(8.0)      # (108-100)/100*100
    assert out["max_adverse_pct"] == pytest.approx(-3.0)       # (97-100)/100*100
    assert out["brier"] == pytest.approx((0.7 - 1) ** 2)       # 0.09
    assert out["strategy_viable"] is None
    assert out["notes"] is None


def test_day2_correct_down_call():
    prediction = {"direction": "DOWN", "confidence_calibrated": 0.65}
    day_bar = {"open": 100.0, "high": 101.0, "low": 92.0, "close": 95.0}
    ref_bar = {"close": 98.0}

    out = ev.score_prediction(prediction, day_bar, ref_bar)

    assert out["actual_open_direction"] == "DOWN"
    assert out["actual_open_move_pct"] == pytest.approx(-2.0)
    assert out["actual_day_direction"] == "DOWN"
    assert out["actual_day_move_pct"] == pytest.approx(-5.0)
    assert out["direction_hit"] == 1
    # DOWN prediction: favorable = (open-low)/open*100, adverse = (open-high)/open*100
    assert out["max_favorable_pct"] == pytest.approx((100 - 92) / 100 * 100)   # 8.0
    assert out["max_adverse_pct"] == pytest.approx((100 - 101) / 100 * 100)    # -1.0
    assert out["brier"] == pytest.approx((0.65 - 1) ** 2)


def test_day3_wrong_call():
    prediction = {"direction": "UP", "confidence_calibrated": 0.6}
    day_bar = {"open": 100.0, "high": 101.0, "low": 92.0, "close": 95.0}
    ref_bar = {"close": 98.0}  # actual was DOWN

    out = ev.score_prediction(prediction, day_bar, ref_bar)

    assert out["actual_open_direction"] == "DOWN"
    assert out["direction_hit"] == 0
    assert out["brier"] == pytest.approx((0.6 - 0) ** 2)  # 0.36
    # UP-oriented MFE/MAE even though the call was wrong — scoring is
    # relative to the PREDICTED direction, not the actual one.
    assert out["max_favorable_pct"] == pytest.approx((101 - 100) / 100 * 100)  # 1.0
    assert out["max_adverse_pct"] == pytest.approx((92 - 100) / 100 * 100)     # -8.0


def test_day4_no_trade_never_scored_right_or_wrong():
    prediction = {"direction": "NO_TRADE", "confidence_calibrated": None}
    day_bar = {"open": 100.0, "high": 106.0, "low": 99.0, "close": 104.0}
    ref_bar = {"close": 101.0}

    out = ev.score_prediction(prediction, day_bar, ref_bar)

    assert out["direction_hit"] is None
    assert out["brier"] is None
    assert out["actual_day_direction"] == "UP"  # actuals are still recorded


def test_day5_flat_day_correct_flat_call():
    prediction = {"direction": "FLAT", "confidence_calibrated": 0.5}
    day_bar = {"open": 100.0, "high": 100.3, "low": 99.8, "close": 100.01}
    ref_bar = {"close": 100.005}  # 0.005% move — inside the 0.02% FLAT tolerance

    out = ev.score_prediction(prediction, day_bar, ref_bar)

    assert out["actual_open_direction"] == "FLAT"
    assert out["actual_day_direction"] == "FLAT"
    assert out["direction_hit"] == 1
    assert out["brier"] == pytest.approx((0.5 - 1) ** 2)


# ── degradation: missing open-ref bar ────────────────────────────────────────

def test_missing_open_ref_degrades_to_day_direction_and_notes_it():
    prediction = {"direction": "UP", "confidence_calibrated": 0.7}
    day_bar = {"open": 100.0, "high": 108.0, "low": 97.0, "close": 105.0}

    out = ev.score_prediction(prediction, day_bar, None)

    assert out["actual_open_direction"] is None
    assert out["actual_open_move_pct"] is None
    assert out["direction_hit"] == 1  # scored vs actual_day_direction (also UP)
    assert "open_ref_unavailable" in out["notes"]


# ── strike premium outcomes ───────────────────────────────────────────────

def test_strike_premium_outcomes_hand_computed():
    prediction = {"direction": "UP", "confidence_calibrated": 0.7}
    day_bar = {"open": 100.0, "high": 108.0, "low": 97.0, "close": 105.0}
    strike_bars = {
        24500.0: {"day_open": 200.0, "day_close": 220.0},   # +10%
        24450.0: {"day_open": 150.0, "day_close": 148.5},   # -1%
        24550.0: {"day_open": 0.0, "day_close": 10.0},      # zero-open -> skipped
    }
    out = ev.score_prediction(prediction, day_bar, None, strike_bars)
    by_strike = {r["strike"]: r for r in out["strike_premium_outcome_json"]}
    assert by_strike[24500.0]["premiumMoveDirection"] == "UP"
    assert by_strike[24500.0]["premiumMovePct"] == pytest.approx(10.0)
    assert by_strike[24450.0]["premiumMoveDirection"] == "DOWN"
    assert by_strike[24450.0]["premiumMovePct"] == pytest.approx(-1.0)
    assert 24550.0 not in by_strike  # zero-open guarded, not a division-by-zero crash


def test_no_strike_bars_gives_none_not_empty_list():
    prediction = {"direction": "UP", "confidence_calibrated": 0.7}
    day_bar = {"open": 100.0, "high": 108.0, "low": 97.0, "close": 105.0}
    out = ev.score_prediction(prediction, day_bar, None, None)
    assert out["strike_premium_outcome_json"] is None


# ── _extract_strikes: defensive parsing of an undefined future shape ────────

def test_extract_strikes_bare_list_of_numbers():
    assert ev._extract_strikes([24500, 24450.0]) == [24500.0, 24450.0]


def test_extract_strikes_list_of_dicts():
    assert ev._extract_strikes([{"strike": 24500}, {"strikePrice": 24450}]) == [24500.0, 24450.0]


def test_extract_strikes_dict_with_top_key():
    assert ev._extract_strikes({"top": [24500, 24450]}) == [24500.0, 24450.0]


def test_extract_strikes_dict_with_strikes_key():
    assert ev._extract_strikes({"strikes": [24500]}) == [24500.0]


def test_extract_strikes_json_string():
    assert ev._extract_strikes('{"candidates": [24500, 24450]}') == [24500.0, 24450.0]


@pytest.mark.parametrize("raw", [None, "not json", 42, {"unknown_key": 1}, []])
def test_extract_strikes_garbage_degrades_to_empty_list(raw):
    assert ev._extract_strikes(raw) == []


# ── _last_bar_at_or_before ────────────────────────────────────────────────

def test_last_bar_at_or_before_hand_computed():
    bars = [
        {"date": "2026-07-27T09:15:00+05:30", "close": 100},
        {"date": "2026-07-27T09:42:00+05:30", "close": 102},
        {"date": "2026-07-27T09:48:00+05:30", "close": 103},  # after 09:45
        {"date": "2026-07-27T09:45:00+05:30", "close": 104},  # exactly 09:45
    ]
    ref = ev._last_bar_at_or_before(bars, target_hour=9, target_minute=45)
    assert ref["close"] == 104  # the latest bar <= 09:45 (the exact-match one)


def test_last_bar_at_or_before_none_when_all_after_target():
    bars = [{"date": "2026-07-27T09:50:00+05:30", "close": 100}]
    assert ev._last_bar_at_or_before(bars, 9, 45) is None


def test_last_bar_at_or_before_skips_unparseable_dates():
    bars = [{"date": "garbage", "close": 1}, {"date": "2026-07-27T09:20:00+05:30", "close": 2}]
    ref = ev._last_bar_at_or_before(bars, 9, 45)
    assert ref["close"] == 2


# ── async orchestration ──────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def ai_db(tmp_path, monkeypatch):
    import db.database as dbase
    import db.ai_models as aim
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "ai_pr6_eval.db")
    await dbase.init_db()
    await aim.ensure_ai_tables()
    return dbase


async def _mock_index_history(symbol, resolution="1", range_from=None, range_to=None):
    return [
        {"date": "2026-07-27T09:15:00+05:30", "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.2, "volume": 1000},
        {"date": "2026-07-27T09:45:00+05:30", "open": 100.2, "high": 102.0, "low": 100.0, "close": 101.9, "volume": 1200},
        {"date": "2026-07-27T15:29:00+05:30", "open": 104.0, "high": 105.0, "low": 103.5, "close": 104.8, "volume": 1500},
    ]


def _prediction_row(**over):
    base = {
        "trading_date": "2026-07-27", "index_name": "NIFTY", "phase": 1,
        "run_seq": 1, "trigger_type": "SCHEDULED", "direction": "UP",
        "confidence_raw": 0.62, "confidence_calibrated": 0.58,
        "calibration_source": "UNCALIBRATED", "strategy_rec": "directional CE",
        "prompt_version": "p1@v1", "model": "claude-sonnet-4-5", "degraded": 0,
    }
    base.update(over)
    return base


@pytest.mark.asyncio
async def test_evaluate_predictions_for_date_scores_and_transitions(ai_db, monkeypatch):
    import app.models.fyers_model as fm
    import db.ai_models as aim
    monkeypatch.setattr(fm, "fetch_symbol_history", _mock_index_history)

    pid = await aim.insert_prediction(_prediction_row())
    await aim.mark_prediction_ready(pid)

    result = await ev.evaluate_predictions_for_date("NIFTY", "2026-07-27")
    assert result["scored"] == 1
    assert result["errors"] == []

    outcome = await aim.get_prediction_outcome(pid)
    assert outcome is not None
    assert outcome["direction_hit"] == 1  # UP predicted, ref@09:45=101.9 > open=100.0

    rows = await aim.get_predictions_for_date("2026-07-27", "NIFTY")
    assert rows[0]["status"] == "EVALUATED"


@pytest.mark.asyncio
async def test_evaluate_is_idempotent_already_evaluated_rows_skipped(ai_db, monkeypatch):
    import app.models.fyers_model as fm
    import db.ai_models as aim
    monkeypatch.setattr(fm, "fetch_symbol_history", _mock_index_history)

    pid = await aim.insert_prediction(_prediction_row())
    await aim.mark_prediction_ready(pid)
    await ev.evaluate_predictions_for_date("NIFTY", "2026-07-27")

    second = await ev.evaluate_predictions_for_date("NIFTY", "2026-07-27")
    assert second["scored"] == 0
    assert second["skipped_reason"] == "no_unscored_predictions"


@pytest.mark.asyncio
async def test_superseded_rows_are_scored_not_skipped(ai_db, monkeypatch):
    import app.models.fyers_model as fm
    import db.ai_models as aim
    monkeypatch.setattr(fm, "fetch_symbol_history", _mock_index_history)

    first = await aim.insert_prediction(_prediction_row(run_seq=1))
    await aim.mark_prediction_ready(first)
    second = await aim.insert_prediction(_prediction_row(run_seq=2))
    await aim.mark_prediction_ready(second)  # supersedes `first`

    rows = await aim.get_predictions_for_date("2026-07-27", "NIFTY")
    assert {r["id"]: r["status"] for r in rows}[first] == "SUPERSEDED"

    result = await ev.evaluate_predictions_for_date("NIFTY", "2026-07-27")
    assert result["scored"] == 2  # BOTH scored — design §6.5

    rows_after = await aim.get_predictions_for_date("2026-07-27", "NIFTY")
    assert all(r["status"] == "EVALUATED" for r in rows_after)


@pytest.mark.asyncio
async def test_no_unscored_predictions_short_circuits_before_any_fetch(ai_db, monkeypatch):
    import app.models.fyers_model as fm

    def _boom(*a, **kw):
        raise AssertionError("should never be called — no predictions to score")
    monkeypatch.setattr(fm, "fetch_symbol_history", _boom)

    result = await ev.evaluate_predictions_for_date("NIFTY", "2026-07-27")
    assert result == {"scored": 0, "total_candidates": 0,
                       "skipped_reason": "no_unscored_predictions", "errors": []}


@pytest.mark.asyncio
async def test_no_index_data_degrades_gracefully_never_raises(ai_db, monkeypatch):
    import app.models.fyers_model as fm
    import db.ai_models as aim

    async def _empty(*a, **kw):
        return []
    monkeypatch.setattr(fm, "fetch_symbol_history", _empty)

    pid = await aim.insert_prediction(_prediction_row())
    await aim.mark_prediction_ready(pid)

    result = await ev.evaluate_predictions_for_date("NIFTY", "2026-07-27")
    assert result["scored"] == 0
    assert result["skipped_reason"] == "no_index_data"

    rows = await aim.get_predictions_for_date("2026-07-27", "NIFTY")
    assert rows[0]["status"] == "READY"  # untouched — nothing was falsely scored


@pytest.mark.asyncio
async def test_non_nifty_index_degrades_not_guessed(ai_db, monkeypatch):
    import db.ai_models as aim

    pid = await aim.insert_prediction(_prediction_row(index_name="BANKNIFTY"))
    await aim.mark_prediction_ready(pid)

    result = await ev.evaluate_predictions_for_date("BANKNIFTY", "2026-07-27")
    assert result["skipped_reason"] == "no_index_data"
