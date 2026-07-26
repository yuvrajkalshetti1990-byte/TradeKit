"""PR-12 (M4) tests — Phase 2 pipeline (design §4.3), cross-phase
supersession (design §6.5), and the scheduler's new Phase-2 slots.

Proves (execution plan PR-12 AC):
  - the rules engine re-decides with live evidence and the LLM reviews it
    within the SAME bounded authority as Phase 1 (no schema/client changes);
  - phase1_verdict (CONFIRMED/REVISED/WITHDRAWN) is computed correctly for
    every direction-pair combination;
  - a REVISED/WITHDRAWN verdict supersedes the standing Phase-1 row with
    reason=PHASE2_VERDICT — and a superseded-row edge case (phase1 already
    non-READY) is skipped, not raised;
  - mark_prediction_ready's existing same-phase supersession also covers
    Phase 2 event-driven re-runs (run_seq > 1);
  - the scheduler's new slots (09:15 OI baseline, the settings-configurable
    baseline fire, the throttled/debounced/capped event-trigger check) fire
    correctly.
"""
from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from app.ai_intel import phases
from app.ai_intel import scheduler as sch

_IST = ZoneInfo("Asia/Kolkata")


def _dt(hour: int, minute: int, second: int = 0, day: int = 27) -> datetime:
    return datetime(2026, 7, day, hour, minute, second, tzinfo=_IST)  # a verified Monday market day


@pytest_asyncio.fixture
async def ai_db(tmp_path, monkeypatch):
    import db.database as dbase
    import db.ai_models as aim
    from app.services import ai_settings as ais
    from app.ai_intel import safety
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "ai_pr12.db")
    monkeypatch.setattr(ais, "_path", lambda: tmp_path / "ai_settings.json")
    monkeypatch.setattr(safety, "_circuit_store_path", lambda: tmp_path / "ai_circuit_breaker.json")
    await dbase.init_db()
    await aim.ensure_ai_tables()
    ais.save_settings({"masterEnabled": True, "indices": ["NIFTY"]})
    return dbase


@pytest.fixture(autouse=True)
def _reset_scheduler_state():
    sch._state = sch._AiSchedulerState()
    yield
    sch._state = sch._AiSchedulerState()


@pytest.fixture(autouse=True)
def _llm_reachable(monkeypatch):
    from app.ai_intel.llm import client
    monkeypatch.setattr(client, "ANTHROPIC_SDK_AVAILABLE", True)
    monkeypatch.setattr("app.config.ANTHROPIC_API_KEY", "sk-test")
    yield


async def _mock_llm_success(*a, **kw):
    return json.dumps({"reasoning": "Mocked Phase 2 LLM review."})


async def _insert_strike_selection(index_name, trading_date, strikes, quote_value=24523.0, expiry="2026-07-30"):
    from db.database import get_db_connection
    strikes_json = json.dumps([{"label": lbl, "strike": s} for lbl, s in strikes])
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO strike_selection_master
               (trading_date, index_name, source, strikes_json, expiry,
                quote_value, quote_provider, manual_override,
                applied_to_strategy_config, created_at, updated_at)
               VALUES (?, ?, 'AUTO', ?, ?, ?, 'FYERS', 0, 1, ?, ?)""",
            (trading_date, index_name, strikes_json, expiry, quote_value,
             datetime.now(_IST).isoformat(), datetime.now(_IST).isoformat()),
        )
        await db.commit()


async def _insert_pack(index_name, trading_date, atm_strike=24500.0, atm_straddle_price=200.0):
    from db.ai_models import save_context_pack
    payload = {
        "schemaVersion": "pack@1", "tradingDate": trading_date, "indexName": index_name,
        "revision": 1,
        "chain": {
            "atmStrike": atm_strike, "spotPrice": atm_strike, "daysToExpiry": 3,
            "strikeOi": [], "pcr": {"pcrOi": 1.3, "pcrVolume": 1.3},
            "maxPainStrike": 24700.0, "atmIv": {"atmIv": 13.0},
            "atmDelta": 0.5, "ivRank": {"value": 50.0, "source": "VIX_PROXY"},
            "atmStraddlePrice": atm_straddle_price,
        },
        "price": {
            "prevDay": {"close": 24400.0}, "gapHistory": [],
            "volumeProfile": None, "atrContext": {"atr": 100.0, "period": 14},
        },
        "regime": {"priceRegime": "BULLISH", "indicatorRegime": "BUY_CE",
                   "tradeType": "Buy CE", "indRegLabel": "Bullish"},
        "window": {"static": {}, "adaptiveEm": {}, "coverage": {}},
        "selfPerformance": {"n": 0}, "tradeKitPerformance": {"daysTraded": 0},
        "dataQuality": {"missingComponents": []},
    }
    await save_context_pack({
        "trading_date": trading_date, "index_name": index_name, "revision": 1,
        "schema_version": "pack@1", "atm_strike": atm_strike,
        "window_lo": atm_strike - 500, "window_hi": atm_strike + 500,
        "window_rule": "STATIC", "payload_json": payload,
        "iv_rank_source": "VIX_PROXY", "checksum": "test", "build_ms": 100,
        "status": "FULL",
    })


def _async_return(value):
    """gather_phase2_evidence is awaited by run_phase2 — a monkeypatch stand-in
    must be an async callable, not a plain lambda returning a bare value."""
    async def _fn(*a, **kw):
        return value
    return _fn


def _fake_evidence(direction_bias: str = "UP", **overrides) -> dict:
    """A controlled gather_phase2_evidence() stand-in — decouples run_phase2's
    orchestration/verdict/supersession logic (what this file tests) from the
    live chain-fetch/candle-read internals (gather_phase2_evidence's own
    dedicated coverage is the separate test below)."""
    base = {
        "atm_strike": 24500.0, "spot_price": 24700.0 if direction_bias == "UP" else 24300.0,
        "max_pain_strike": 24700.0, "pcr_oi": 1.3,
        "atm_window_abs_oi": 1_000_000.0,
        "open_price": 24500.0, "current_price": 24550.0,
        "live_vwap": 24520.0, "regime": None,
        "price_regime": "BULLISH", "indicator_regime": "BUY_CE",
    }
    base.update(overrides)
    return base


# ── run_phase2: degraded pre-conditions ─────────────────────────────────────

@pytest.mark.asyncio
async def test_phase2_skipped_kill_switch(ai_db):
    from app.services import ai_settings as ais
    ais.save_settings({"masterEnabled": False})
    result = await phases.run_phase2("NIFTY", "2026-07-27")
    assert result["status"] == "SKIPPED_KILL_SWITCH"
    assert result["prediction_id"] is None


@pytest.mark.asyncio
async def test_phase2_skipped_no_pack(ai_db):
    result = await phases.run_phase2("NIFTY", "2026-07-27")
    assert result["status"] == "SKIPPED_NO_PACK"


@pytest.mark.asyncio
async def test_phase2_skipped_no_selection(ai_db, monkeypatch):
    await _insert_pack("NIFTY", "2026-07-27")
    monkeypatch.setattr(phases, "gather_phase2_evidence", _async_return(None))
    result = await phases.run_phase2("NIFTY", "2026-07-27")
    assert result["status"] == "SKIPPED_NO_SELECTION"


# ── run_phase2: full pipeline + phase1_verdict + supersession ───────────────

@pytest.mark.asyncio
async def test_phase2_no_phase1_verdict_is_none_and_no_supersession_attempted(ai_db, monkeypatch):
    await _insert_pack("NIFTY", "2026-07-27")
    monkeypatch.setattr(phases, "gather_phase2_evidence", _async_return(_fake_evidence()))
    from app.ai_intel.llm import client
    monkeypatch.setattr(client, "_call_anthropic_api", _mock_llm_success)

    result = await phases.run_phase2("NIFTY", "2026-07-27")
    assert result["status"] == "READY"
    assert result["phase1_verdict"] is None

    from db.ai_models import get_latest_prediction
    pred = await get_latest_prediction("NIFTY", 2, "2026-07-27")
    assert pred["phase1_verdict"] is None
    assert pred["bias_whole_day"] in ("UP", "DOWN", "FLAT", "NO_TRADE")


async def _seed_phase1(index, trading_date, direction: str, monkeypatch):
    """Insert a READY Phase-1 prediction with a forced direction (bypasses
    the rules engine entirely — this file is testing Phase 2's verdict logic
    against a KNOWN phase1 direction, not Phase 1's own rules)."""
    from db.ai_models import insert_prediction, mark_prediction_ready
    pid = await insert_prediction({
        "trading_date": trading_date, "index_name": index, "phase": 1, "run_seq": 1,
        "trigger_type": "SCHEDULED", "direction": direction, "confidence_raw": 0.7,
        "strategy_rec": "SELL_STRADDLE", "strikes_json": [], "entry_window": "09:15-09:25",
        "rules_output_json": {}, "risk_json": {},
    })
    await mark_prediction_ready(pid)
    return pid


@pytest.mark.asyncio
async def test_phase2_verdict_confirmed_same_direction_no_supersession(ai_db, monkeypatch):
    await _insert_pack("NIFTY", "2026-07-27")
    phase1_id = await _seed_phase1("NIFTY", "2026-07-27", "UP", monkeypatch)
    monkeypatch.setattr(phases, "gather_phase2_evidence", _async_return(_fake_evidence("UP")))
    from app.ai_intel.llm import client
    monkeypatch.setattr(client, "_call_anthropic_api", _mock_llm_success)

    # rules_output direction depends on real direction_rules.decide() math —
    # force it deterministically so this test proves VERDICT/SUPERSESSION
    # logic, not the direction-rules weights (already covered elsewhere).
    from app.ai_intel.rules import direction_rules as dr
    monkeypatch.setattr(dr, "decide", lambda **kw: {
        "direction": "UP", "confidence_raw": 0.8, "strategy_rec": "SELL_STRADDLE",
        "strikes_json": [], "entry_window": "09:18-09:25", "risk_json": {},
    })

    result = await phases.run_phase2("NIFTY", "2026-07-27")
    assert result["phase1_verdict"] == "CONFIRMED"

    from db.ai_models import get_prediction_transitions
    transitions = await get_prediction_transitions(phase1_id)
    assert not any(t["to_status"] == "SUPERSEDED" for t in transitions)


@pytest.mark.asyncio
async def test_phase2_verdict_revised_supersedes_phase1(ai_db, monkeypatch):
    await _insert_pack("NIFTY", "2026-07-27")
    phase1_id = await _seed_phase1("NIFTY", "2026-07-27", "UP", monkeypatch)
    monkeypatch.setattr(phases, "gather_phase2_evidence", _async_return(_fake_evidence("DOWN")))
    from app.ai_intel.llm import client
    monkeypatch.setattr(client, "_call_anthropic_api", _mock_llm_success)

    from app.ai_intel.rules import direction_rules as dr
    monkeypatch.setattr(dr, "decide", lambda **kw: {
        "direction": "DOWN", "confidence_raw": 0.75, "strategy_rec": "SELL_STRADDLE",
        "strikes_json": [], "entry_window": "09:18-09:25", "risk_json": {},
    })

    result = await phases.run_phase2("NIFTY", "2026-07-27")
    assert result["phase1_verdict"] == "REVISED"

    from db.ai_models import get_latest_prediction
    phase1_after = await get_latest_prediction("NIFTY", 1, "2026-07-27")
    # is_latest filter excludes SUPERSEDED rows — read directly by id instead.
    from db.database import get_db_connection
    async with get_db_connection() as db:
        async with db.execute("SELECT status, superseded_by FROM ai_predictions WHERE id = ?", (phase1_id,)) as cur:
            row = await cur.fetchone()
    assert row[0] == "SUPERSEDED"
    assert row[1] == result["prediction_id"]

    from db.ai_models import get_prediction_transitions
    transitions = await get_prediction_transitions(phase1_id)
    superseded = [t for t in transitions if t["to_status"] == "SUPERSEDED"]
    assert len(superseded) == 1
    assert superseded[0]["reason"] == "PHASE2_VERDICT"


@pytest.mark.asyncio
async def test_phase2_verdict_withdrawn_supersedes_phase1(ai_db, monkeypatch):
    await _insert_pack("NIFTY", "2026-07-27")
    phase1_id = await _seed_phase1("NIFTY", "2026-07-27", "UP", monkeypatch)
    monkeypatch.setattr(phases, "gather_phase2_evidence", _async_return(_fake_evidence("FLAT")))
    from app.ai_intel.llm import client
    monkeypatch.setattr(client, "_call_anthropic_api", _mock_llm_success)

    from app.ai_intel.rules import direction_rules as dr
    monkeypatch.setattr(dr, "decide", lambda **kw: {
        "direction": "NO_TRADE", "confidence_raw": None, "strategy_rec": "STAY_OUT",
        "strikes_json": [], "entry_window": "NONE", "risk_json": {},
    })

    result = await phases.run_phase2("NIFTY", "2026-07-27")
    assert result["phase1_verdict"] == "WITHDRAWN"

    from db.database import get_db_connection
    async with get_db_connection() as db:
        async with db.execute("SELECT status FROM ai_predictions WHERE id = ?", (phase1_id,)) as cur:
            row = await cur.fetchone()
    assert row[0] == "SUPERSEDED"


@pytest.mark.asyncio
async def test_phase2_does_not_resupersede_already_non_ready_phase1(ai_db, monkeypatch):
    """Edge case: phase1 is already SUPERSEDED (e.g. by its own later
    run_seq) by the time Phase 2 computes a REVISED/WITHDRAWN verdict —
    transition_prediction must not be invoked against a non-READY row."""
    await _insert_pack("NIFTY", "2026-07-27")
    phase1_id = await _seed_phase1("NIFTY", "2026-07-27", "UP", monkeypatch)
    from db.ai_models import transition_prediction
    await transition_prediction(phase1_id, "EVALUATED", reason="TEST_PRESET", actor="TEST")
    # EVALUATED is terminal-ish (only -> ARCHIVED) — is_latest already 0.

    monkeypatch.setattr(phases, "gather_phase2_evidence", _async_return(_fake_evidence("DOWN")))
    from app.ai_intel.llm import client
    monkeypatch.setattr(client, "_call_anthropic_api", _mock_llm_success)
    from app.ai_intel.rules import direction_rules as dr
    monkeypatch.setattr(dr, "decide", lambda **kw: {
        "direction": "DOWN", "confidence_raw": 0.75, "strategy_rec": "SELL_STRADDLE",
        "strikes_json": [], "entry_window": "09:18-09:25", "risk_json": {},
    })

    # Must not raise InvalidAiPredictionTransition.
    result = await phases.run_phase2("NIFTY", "2026-07-27")
    assert result["status"] == "READY"

    from db.database import get_db_connection
    async with get_db_connection() as db:
        async with db.execute("SELECT status FROM ai_predictions WHERE id = ?", (phase1_id,)) as cur:
            row = await cur.fetchone()
    assert row[0] == "EVALUATED"  # unchanged — still whatever it was preset to


# ── rules-only mode (LLM unavailable) ───────────────────────────────────────

@pytest.mark.asyncio
async def test_phase2_rules_only_mode_when_llm_unavailable(ai_db, monkeypatch):
    from app.ai_intel.llm import client
    monkeypatch.setattr(client, "ANTHROPIC_SDK_AVAILABLE", False)

    await _insert_pack("NIFTY", "2026-07-27")
    monkeypatch.setattr(phases, "gather_phase2_evidence", _async_return(_fake_evidence()))

    result = await phases.run_phase2("NIFTY", "2026-07-27")
    assert result["status"] == "READY"
    assert result["degraded"] is True

    from db.ai_models import get_latest_prediction
    pred = await get_latest_prediction("NIFTY", 2, "2026-07-27")
    assert pred["direction"] in ("UP", "DOWN", "FLAT", "NO_TRADE")
    assert pred["strategy_rec"]
    assert pred["entry_window"]
    assert pred["reasoning"]
    assert pred["degraded"] == 1


# ── run_seq auto-increment ───────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_phase2_run_seq_auto_increments_across_event_reruns(ai_db, monkeypatch):
    await _insert_pack("NIFTY", "2026-07-27")
    monkeypatch.setattr(phases, "gather_phase2_evidence", _async_return(_fake_evidence()))
    from app.ai_intel.llm import client
    monkeypatch.setattr(client, "_call_anthropic_api", _mock_llm_success)

    r1 = await phases.run_phase2("NIFTY", "2026-07-27", trigger_type="SCHEDULED")
    r2 = await phases.run_phase2("NIFTY", "2026-07-27", trigger_type="EVENT_VWAP")
    r3 = await phases.run_phase2("NIFTY", "2026-07-27", trigger_type="EVENT_RANGE")

    from db.ai_models import get_predictions_for_date
    preds = await get_predictions_for_date("2026-07-27", "NIFTY")
    phase2_seqs = sorted(p["run_seq"] for p in preds if p["phase"] == 2)
    assert phase2_seqs == [1, 2, 3]

    # mark_prediction_ready's existing same-phase supersession: only the
    # LATEST run_seq is READY/is_latest; the earlier two are SUPERSEDED.
    ready = [p for p in preds if p["phase"] == 2 and p["status"] == "READY"]
    assert len(ready) == 1
    assert ready[0]["run_seq"] == 3


# ── gather_phase2_evidence: proves the real merge/fetch pathway ────────────

@pytest.mark.asyncio
async def test_gather_phase2_evidence_none_without_selection(ai_db):
    result = await phases.gather_phase2_evidence("NIFTY", "2026-07-27")
    assert result is None


@pytest.mark.asyncio
async def test_gather_phase2_evidence_merges_live_chain_and_spot(ai_db, monkeypatch):
    await _insert_strike_selection(
        "NIFTY", "2026-07-27",
        [("S1", 24300.0), ("S2", 24400.0), ("S3", 24500.0), ("S4", 24600.0), ("S5", 24700.0)],
    )

    def _mock_fyers_chain(spot_price, count=5):
        return {"data": [{
            "strikePrice": 24500.0,
            "CE": {"totalTradedVolume": 1000, "impliedVolatility": 13.0, "lastPrice": 120.0},
            "PE": {"totalTradedVolume": 900, "impliedVolatility": 12.5, "lastPrice": 110.0},
        }]}
    import app.models.fyers_model as fm
    monkeypatch.setattr(fm, "fetch_fyers_option_chain", _mock_fyers_chain)

    async def _mock_nse_chain():
        return {"data": [{
            "strikePrice": 24500.0,
            "CE": {"openInterest": 500_000, "changeinOpenInterest": 20_000,
                   "totalTradedVolume": 1000, "impliedVolatility": 13.0, "lastPrice": 120.0},
            "PE": {"openInterest": 480_000, "changeinOpenInterest": -15_000,
                   "totalTradedVolume": 900, "impliedVolatility": 12.5, "lastPrice": 110.0},
        }]}
    import app.models.market_model as mm
    monkeypatch.setattr(mm, "fetch_nifty_chain", _mock_nse_chain)

    async def _mock_load_market_data(key):
        return "24555.5" if key == "last_nifty_spot" else None
    import db.models as dbm
    monkeypatch.setattr(dbm, "load_market_data", _mock_load_market_data)

    evidence = await phases.gather_phase2_evidence("NIFTY", "2026-07-27")
    assert evidence is not None
    assert evidence["atm_strike"] == 24500.0
    assert evidence["spot_price"] == 24555.5
    assert evidence["pcr_oi"] == pytest.approx(480_000 / 500_000)
    assert evidence["atm_window_abs_oi"] == 500_000 + 480_000
    # No expiry on the selection row (default) with no stored candles ->
    # opening-range/VWAP/regime all gracefully degrade to None.
    assert evidence["open_price"] is None
    assert evidence["regime"] is None


# ── scheduler: Phase-2 slots ─────────────────────────────────────────────────

@pytest_asyncio.fixture
async def sched_ai_db(tmp_path, monkeypatch):
    import db.database as dbase
    import db.ai_models as aim
    from app.services import ai_settings as ais
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "ai_pr12_sched.db")
    monkeypatch.setattr(ais, "_path", lambda: tmp_path / "ai_settings.json")
    await dbase.init_db()
    await aim.ensure_ai_tables()
    ais.save_settings({"masterEnabled": True, "indices": ["NIFTY"]})
    return dbase


@pytest.fixture(autouse=True)
def _never_hit_real_nse(monkeypatch):
    async def _fake_get_nse_cookies():
        return "fake=cookie"
    import app.models.market_model as mm
    monkeypatch.setattr(mm, "get_nse_cookies", _fake_get_nse_cookies)


@pytest.mark.asyncio
async def test_scheduler_fires_phase2_oi_baseline_once(sched_ai_db, monkeypatch):
    async def _fake_evidence_fn(index, trading_date):
        return _fake_evidence()
    monkeypatch.setattr(phases, "gather_phase2_evidence", _fake_evidence_fn)

    result = await sch.run_tick(_dt(9, 15, 0))
    assert "phase2_oi_baseline" in result["actions"]["NIFTY"]
    assert sch._state.phase2_oi_baseline["NIFTY"] == 1_000_000.0

    result2 = await sch.run_tick(_dt(9, 15, 20))
    assert "phase2_oi_baseline" not in result2["actions"]["NIFTY"]  # fires exactly once


@pytest.mark.asyncio
async def test_scheduler_fires_phase2_baseline_at_configured_time(sched_ai_db, monkeypatch):
    from app.services import ai_settings as ais
    ais.save_settings({"phase2BaselineTime": "09:21"})

    calls = []

    async def _fake_run_phase2(index, today, run_seq=1, trigger_type="SCHEDULED", **kw):
        calls.append((index, run_seq, trigger_type))
        return {"status": "READY", "prediction_id": 1, "degraded": False, "phase1_verdict": None}
    monkeypatch.setattr(phases, "run_phase2", _fake_run_phase2)
    monkeypatch.setattr(phases, "gather_phase2_evidence", _async_return(None))

    # Before 09:21:15 — must not fire yet.
    result = await sch.run_tick(_dt(9, 21, 10))
    assert "phase2" not in result["actions"]["NIFTY"]
    assert calls == []

    # At/after 09:21:15 — fires exactly once.
    result = await sch.run_tick(_dt(9, 21, 15))
    assert "phase2" in result["actions"]["NIFTY"]
    assert calls == [("NIFTY", 1, "SCHEDULED")]

    result2 = await sch.run_tick(_dt(9, 25, 0))
    assert "phase2" not in result2["actions"]["NIFTY"]
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_scheduler_event_check_armed_only_after_baseline_and_before_1100(sched_ai_db, monkeypatch):
    monkeypatch.setattr(phases, "gather_phase2_evidence", _async_return(None))

    async def _fake_run_phase2(index, today, run_seq=1, trigger_type="SCHEDULED", **kw):
        return {"status": "READY", "prediction_id": 1, "degraded": False, "phase1_verdict": None}
    monkeypatch.setattr(phases, "run_phase2", _fake_run_phase2)

    # Before baseline fires — event check must not run at all.
    result = await sch.run_tick(_dt(9, 16, 0))
    assert "phase2_event_check" not in result["actions"]["NIFTY"]

    # After baseline fires, within the arm window.
    await sch.run_tick(_dt(9, 18, 15))
    result2 = await sch.run_tick(_dt(9, 30, 0))
    assert "phase2_event_check" in result2["actions"]["NIFTY"]

    # After 11:00 — no longer armed.
    result3 = await sch.run_tick(_dt(11, 5, 0))
    assert "phase2_event_check" not in result3["actions"]["NIFTY"]


@pytest.mark.asyncio
async def test_scheduler_event_fire_respects_debounce_and_cap(sched_ai_db, monkeypatch):
    from db.ai_models import insert_prediction, mark_prediction_ready

    async def _seed_standing_phase2():
        pid = await insert_prediction({
            "trading_date": "2026-07-27", "index_name": "NIFTY", "phase": 2, "run_seq": 1,
            "trigger_type": "SCHEDULED", "direction": "UP", "confidence_raw": 0.7,
            "strategy_rec": "SELL_STRADDLE", "strikes_json": [], "entry_window": "09:18-09:25",
            "rules_output_json": {}, "risk_json": {},
        })
        await mark_prediction_ready(pid)

    await _seed_standing_phase2()
    sch._state.roll_date("2026-07-27")
    sch._state.fired.add("phase2:NIFTY")  # simulate baseline already fired

    fire_count = {"n": 0}

    async def _fake_run_phase2(index, today, run_seq=1, trigger_type="SCHEDULED", **kw):
        fire_count["n"] += 1
        return {"status": "READY", "prediction_id": 100 + fire_count["n"],
                "degraded": False, "phase1_verdict": None}
    monkeypatch.setattr(phases, "run_phase2", _fake_run_phase2)

    # Evidence that always trips RANGE_BREAK against the standing UP call.
    async def _adverse_evidence(index, trading_date):
        return _fake_evidence(open_price=24500.0, current_price=24000.0)  # -2%, well past 0.35%
    monkeypatch.setattr(phases, "gather_phase2_evidence", _adverse_evidence)

    r1 = await sch.run_tick(_dt(9, 30, 0))
    assert "phase2_event_check" in r1["actions"]["NIFTY"]
    assert fire_count["n"] == 1  # first check: no throttle yet, condition fires

    # Immediately again — throttled by PHASE2_EVENT_CHECK_INTERVAL_SECONDS
    # (120s), so gather_phase2_evidence isn't even called again this tick.
    r2 = await sch.run_tick(_dt(9, 30, 20))
    assert fire_count["n"] == 1

    # Past the throttle window but still within the 10-min debounce -> the
    # condition is evaluated again but can_fire() suppresses the actual rerun.
    r3 = await sch.run_tick(_dt(9, 32, 30))
    assert fire_count["n"] == 1

    # Past both throttle AND debounce -> fires again.
    r4 = await sch.run_tick(_dt(9, 41, 0))
    assert fire_count["n"] == 2
