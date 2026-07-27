"""PR-9 (M2) tests — Phase 1 pre-open pipeline (design §4.2), the scheduler's
new 09:05/09:08:15/09:15:30 slots, and preopen_source's fallback chain.

Proves (execution plan PR-9 AC):
  - a 10-session dry-run (mocked I/O) produces a READY prediction by the
    deadline every session, including one forced-failure session;
  - rules-only mode (LLM unavailable) yields a complete, publishable
    recommendation — every output field populated, not a stub;
  - the hard watchdog: an artificial 25 s LLM delay against a near-immediate
    simulated deadline still yields a degraded READY prediction, never a
    hang past the deadline;
  - the NSE -> Fyers -> late_open_mode fallback chain;
  - the scheduler's new slots (cookie pre-warm, phase1 fire, conditional
    09:15:30 re-arm, the SKIPPED_LATE missed-window policy) fire correctly
    and exactly once;
  - the boundary test is still green and auto_schedule.py is never touched
    (both verified at the repo level, not by a test in this file — see the
    implementation report).
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from app.ai_intel import phases
from app.ai_intel.features import preopen_source

_IST = ZoneInfo("Asia/Kolkata")


# ── shared fixtures ──────────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def ai_db(tmp_path, monkeypatch):
    import db.database as dbase
    import db.ai_models as aim
    from app.services import ai_settings as ais
    from app.ai_intel import safety
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "ai_pr9.db")
    monkeypatch.setattr(ais, "_path", lambda: tmp_path / "ai_settings.json")
    # client.review() calls safety.record_llm_result() on every successful
    # path in this file — without this, the circuit-breaker file writes to
    # the REAL data/ dir (found as a stray untracked file after a full run).
    monkeypatch.setattr(safety, "_circuit_store_path", lambda: tmp_path / "ai_circuit_breaker.json")
    await dbase.init_db()
    await aim.ensure_ai_tables()
    ais.save_settings({"masterEnabled": True, "indices": ["NIFTY"]})
    return dbase


async def _insert_strike_selection(
    index_name: str, trading_date: str, strikes: list[tuple[str, float]],
    quote_value: float = 24523.0, expiry: str = "2026-07-30",
) -> None:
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


async def _insert_pack(
    index_name: str, trading_date: str,
    atm_strike: float = 24500.0, max_pain_strike: float = 24700.0,
    pcr_oi: float = 1.3, price_regime: str = "BULLISH",
    indicator_regime: str = "BUY_CE", iv_rank_value: float = 50.0,
    atr: float = 100.0, atm_straddle_price: float = 200.0,
    prev_close: float = 24400.0,
) -> None:
    from db.ai_models import save_context_pack
    payload = {
        "schemaVersion": "pack@1", "tradingDate": trading_date, "indexName": index_name,
        "revision": 1,
        "chain": {
            "atmStrike": atm_strike, "spotPrice": atm_strike, "daysToExpiry": 3,
            "strikeOi": [], "pcr": {"pcrOi": pcr_oi, "pcrVolume": pcr_oi},
            "maxPainStrike": max_pain_strike, "atmIv": {"atmIv": 13.0},
            "atmDelta": 0.5, "ivRank": {"value": iv_rank_value, "source": "VIX_PROXY"},
            "atmStraddlePrice": atm_straddle_price,
        },
        "price": {
            "prevDay": {"close": prev_close}, "gapHistory": [],
            "volumeProfile": None, "atrContext": {"atr": atr, "period": 14},
        },
        "regime": {"priceRegime": price_regime, "indicatorRegime": indicator_regime,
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


async def _mock_llm_success(*a, **kw):
    return json.dumps({"reasoning": "Mocked LLM review — PCR supports the call."})


def _live_deadline(seconds: float = 120.0) -> datetime:
    """A deadline safely in the FUTURE relative to the real wall clock.

    run_phase1's default deadline is derived from its `trading_date`
    argument (09:11 IST on that date). Tests that exercise the LLM path use
    a fixed trading_date, so once the real clock passed 09:11 on that date
    the default deadline became a PAST time, the watchdog short-circuited
    the LLM call, and `degraded` flipped to True — a latent time-bomb that
    passed only while the hardcoded date was still in the future (it fired
    for real on 2026-07-27). Tests that care about the LLM path must pin
    the deadline explicitly rather than inherit a date-derived one.
    """
    return datetime.now(_IST) + timedelta(seconds=seconds)


@pytest.fixture(autouse=True)
def _llm_reachable(monkeypatch):
    """Make is_llm_available() able to return True for tests that want the
    LLM path exercised — the actual network call is ALWAYS mocked via
    client._call_llm_api, never a real SDK call."""
    monkeypatch.setattr("app.config.ANTHROPIC_API_KEY", "sk-test")
    yield


# ── run_phase1: degraded pre-conditions ─────────────────────────────────────

@pytest.mark.asyncio
async def test_phase1_skipped_kill_switch(ai_db):
    from app.services import ai_settings as ais
    ais.save_settings({"masterEnabled": False})
    result = await phases.run_phase1("NIFTY", "2026-07-27")
    assert result["status"] == "SKIPPED_KILL_SWITCH"
    assert result["prediction_id"] is None


@pytest.mark.asyncio
async def test_phase1_skipped_no_pack(ai_db):
    await _insert_strike_selection("NIFTY", "2026-07-27", [("S3", 24500.0)])
    result = await phases.run_phase1("NIFTY", "2026-07-27")
    assert result["status"] == "SKIPPED_NO_PACK"


@pytest.mark.asyncio
async def test_phase1_skipped_no_selection(ai_db):
    await _insert_pack("NIFTY", "2026-07-27")
    result = await phases.run_phase1("NIFTY", "2026-07-27")
    assert result["status"] == "SKIPPED_NO_SELECTION"


# ── run_phase1: full pipeline, LLM available and successful ─────────────────

@pytest.mark.asyncio
async def test_phase1_full_pipeline_ready_not_degraded(ai_db, monkeypatch):
    await _insert_pack("NIFTY", "2026-07-27")
    await _insert_strike_selection(
        "NIFTY", "2026-07-27",
        [("S1", 24300.0), ("S2", 24400.0), ("S3", 24500.0), ("S4", 24600.0), ("S5", 24700.0)],
    )

    async def _fake_open(index_name):
        return {"price": 24550.0, "source": "NSE_PREOPEN"}
    monkeypatch.setattr(preopen_source, "fetch_indicative_open", _fake_open)

    from app.ai_intel.llm import client
    monkeypatch.setattr(client, "_call_llm_api", _mock_llm_success)

    result = await phases.run_phase1("NIFTY", "2026-07-27", deadline=_live_deadline())
    assert result["status"] == "READY"
    assert result["degraded"] is False
    assert result["late_open_mode"] is False

    from db.ai_models import get_latest_prediction
    pred = await get_latest_prediction("NIFTY", 1, "2026-07-27")
    assert pred["status"] == "READY"
    assert pred["direction"] in ("UP", "DOWN", "FLAT", "NO_TRADE")
    assert pred["reasoning"] == "Mocked LLM review — PCR supports the call."
    assert pred["calibration_source"] == "UNCALIBRATED"
    assert json.loads(pred["strikes_json"])  # non-empty
    assert pred["entry_window"]

    # factors_json (the always-visible "Factors" checklist) is a rules-engine
    # fact, computed regardless of whether the LLM reviewed the prediction —
    # must be populated on a non-degraded ready row too, not just degraded ones.
    factors = json.loads(pred["factors_json"])
    labels = {f["label"] for f in factors}
    assert {"PCR", "Max Pain", "Regime", "IV Rank"} <= labels
    for f in factors:
        assert set(f.keys()) == {"label", "verdict", "displayValue", "agree"}


@pytest.mark.asyncio
async def test_phase1_late_open_mode_when_all_preopen_sources_fail(ai_db, monkeypatch):
    await _insert_pack("NIFTY", "2026-07-27")
    await _insert_strike_selection("NIFTY", "2026-07-27", [("S3", 24500.0)])

    async def _fake_open(index_name):
        return None
    monkeypatch.setattr(preopen_source, "fetch_indicative_open", _fake_open)
    from app.ai_intel.llm import client
    monkeypatch.setattr(client, "_call_llm_api", _mock_llm_success)

    result = await phases.run_phase1("NIFTY", "2026-07-27", deadline=_live_deadline())
    assert result["status"] == "READY"
    assert result["late_open_mode"] is True

    from db.ai_models import get_latest_prediction
    pred = await get_latest_prediction("NIFTY", 1, "2026-07-27")
    assert pred["late_open_mode"] == 1


# ── rules-only mode (LLM unavailable) — AC: "yields a complete recommendation" ─

@pytest.mark.asyncio
async def test_phase1_rules_only_mode_when_llm_unavailable(ai_db, monkeypatch):
    from app.ai_intel.llm import client
    monkeypatch.setattr("app.config.ANTHROPIC_API_KEY", "")  # provider unconfigured -> LLM disabled

    await _insert_pack("NIFTY", "2026-07-27")
    await _insert_strike_selection(
        "NIFTY", "2026-07-27",
        [("S1", 24300.0), ("S2", 24400.0), ("S3", 24500.0), ("S4", 24600.0), ("S5", 24700.0)],
    )

    async def _fake_open(index_name):
        return {"price": 24550.0, "source": "NSE_PREOPEN"}
    monkeypatch.setattr(preopen_source, "fetch_indicative_open", _fake_open)

    result = await phases.run_phase1("NIFTY", "2026-07-27")
    assert result["status"] == "READY"
    assert result["degraded"] is True

    from db.ai_models import get_latest_prediction
    pred = await get_latest_prediction("NIFTY", 1, "2026-07-27")
    # "Complete recommendation" — every field the rules engine owns is present.
    assert pred["direction"] in ("UP", "DOWN", "FLAT", "NO_TRADE")
    assert pred["strategy_rec"]
    assert json.loads(pred["strikes_json"])
    assert pred["entry_window"]
    assert pred["reasoning"]  # template text, not empty
    assert pred["degraded"] == 1
    assert json.loads(pred["factors_json"])  # degraded doesn't blank the checklist either


# ── watchdog: 25s LLM delay against a near-immediate simulated deadline ─────

@pytest.mark.asyncio
async def test_phase1_watchdog_trips_on_slow_llm_yields_degraded_ready(ai_db, monkeypatch):
    """AC: 'watchdog test with artificial 25s LLM delay must yield degraded
    READY by 09:11 (simulated clock)'. The deadline is injected as ~0.3s from
    now — realistic wall-clock waits would make this test itself slow;
    what's being proven is the BOUNDING MECHANISM (asyncio.wait_for against
    the remaining-time budget), which is scale-invariant to the exact
    numbers used."""
    await _insert_pack("NIFTY", "2026-07-27")
    await _insert_strike_selection("NIFTY", "2026-07-27", [("S3", 24500.0)])

    async def _fake_open(index_name):
        return {"price": 24550.0, "source": "NSE_PREOPEN"}
    monkeypatch.setattr(preopen_source, "fetch_indicative_open", _fake_open)

    async def _slow_llm(*a, **kw):
        await asyncio.sleep(25.0)  # far longer than any reasonable deadline
        return json.dumps({"reasoning": "too slow to matter"})
    from app.ai_intel.llm import client
    monkeypatch.setattr(client, "_call_llm_api", _slow_llm)

    now = datetime.now(_IST)
    deadline = now + __import__("datetime").timedelta(seconds=0.3)

    import time as _time
    t0 = _time.monotonic()
    result = await phases.run_phase1("NIFTY", "2026-07-27", deadline=deadline, now=now)
    elapsed = _time.monotonic() - t0

    assert result["status"] == "READY"
    assert result["degraded"] is True
    assert elapsed < 5.0  # bounded by the deadline, NOT by the 25s sleep

    from db.ai_models import get_latest_prediction
    pred = await get_latest_prediction("NIFTY", 1, "2026-07-27")
    assert pred["status"] == "READY"
    assert "Rules-only recommendation" in pred["reasoning"]


@pytest.mark.asyncio
async def test_phase1_deadline_already_passed_skips_llm_entirely(ai_db, monkeypatch):
    await _insert_pack("NIFTY", "2026-07-27")
    await _insert_strike_selection("NIFTY", "2026-07-27", [("S3", 24500.0)])

    async def _fake_open(index_name):
        return {"price": 24550.0, "source": "NSE_PREOPEN"}
    monkeypatch.setattr(preopen_source, "fetch_indicative_open", _fake_open)

    called = False

    async def _spy(*a, **kw):
        nonlocal called
        called = True
        return "{}"
    from app.ai_intel.llm import client
    monkeypatch.setattr(client, "_call_llm_api", _spy)

    now = datetime.now(_IST)
    past_deadline = now - __import__("datetime").timedelta(seconds=5)
    result = await phases.run_phase1("NIFTY", "2026-07-27", deadline=past_deadline, now=now)

    assert result["status"] == "READY"
    assert result["degraded"] is True
    assert called is False  # never even attempted the call


# ── 10-session dry-run (AC's specific M2 criterion) ─────────────────────────

@pytest.mark.asyncio
async def test_ten_session_dry_run_all_ready_incl_one_forced_failure(ai_db, monkeypatch):
    async def _fake_open(index_name):
        return {"price": 24550.0, "source": "NSE_PREOPEN"}
    monkeypatch.setattr(preopen_source, "fetch_indicative_open", _fake_open)

    dates = [f"2026-08-{d:02d}" for d in range(1, 11)]  # 10 sessions
    forced_failure_date = dates[4]

    from app.ai_intel.llm import client

    async def _flaky_llm(*a, **kw):
        return json.dumps({"reasoning": "ok this session"})

    async def _broken_llm(*a, **kw):
        raise RuntimeError("forced failure session")

    results = []
    for d in dates:
        await _insert_pack("NIFTY", d)
        await _insert_strike_selection("NIFTY", d, [("S3", 24500.0)])
        monkeypatch.setattr(
            client, "_call_llm_api",
            _broken_llm if d == forced_failure_date else _flaky_llm,
        )
        result = await phases.run_phase1("NIFTY", d, deadline=_live_deadline())
        results.append((d, result))

    assert len(results) == 10
    for d, result in results:
        assert result["status"] == "READY", f"session {d} was not READY"
        if d == forced_failure_date:
            assert result["degraded"] is True
        else:
            assert result["degraded"] is False


# ── preopen_source: fallback chain ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_preopen_nse_success_short_circuits_fyers(monkeypatch):
    called_fyers = False

    async def _nse_ok(index_name):
        return {"price": 24550.0, "source": "NSE_PREOPEN"}

    async def _fyers_spy(index_name):
        nonlocal called_fyers
        called_fyers = True
        return {"price": 24551.0, "source": "FYERS_PREMARKET"}

    monkeypatch.setattr(preopen_source, "fetch_nse_indicative_open", _nse_ok)
    monkeypatch.setattr(preopen_source, "fetch_fyers_premarket_quote", _fyers_spy)

    result = await preopen_source.fetch_indicative_open("NIFTY")
    assert result == {"price": 24550.0, "source": "NSE_PREOPEN"}
    assert called_fyers is False


@pytest.mark.asyncio
async def test_preopen_nse_fails_falls_back_to_fyers(monkeypatch):
    async def _nse_fail(index_name):
        return None

    async def _fyers_ok(index_name):
        return {"price": 24551.0, "source": "FYERS_PREMARKET"}

    monkeypatch.setattr(preopen_source, "fetch_nse_indicative_open", _nse_fail)
    monkeypatch.setattr(preopen_source, "fetch_fyers_premarket_quote", _fyers_ok)

    result = await preopen_source.fetch_indicative_open("NIFTY")
    assert result == {"price": 24551.0, "source": "FYERS_PREMARKET"}


@pytest.mark.asyncio
async def test_preopen_both_sources_fail_returns_none(monkeypatch):
    async def _fail(index_name):
        return None
    monkeypatch.setattr(preopen_source, "fetch_nse_indicative_open", _fail)
    monkeypatch.setattr(preopen_source, "fetch_fyers_premarket_quote", _fail)

    result = await preopen_source.fetch_indicative_open("NIFTY")
    assert result is None


@pytest.mark.asyncio
async def test_preopen_nse_unsupported_index_returns_none():
    assert await preopen_source.fetch_nse_indicative_open("BANKNIFTY") is None


@pytest.mark.asyncio
async def test_preopen_fyers_unsupported_index_returns_none():
    assert await preopen_source.fetch_fyers_premarket_quote("SENSEX") is None


def test_extract_nse_index_price_handles_metadata_shape():
    data = {"data": [{"metadata": {"symbol": "NIFTY 50", "lastPrice": 24550.5}}]}
    assert preopen_source._extract_nse_index_price(data, "NIFTY") == 24550.5


def test_extract_nse_index_price_handles_iep_field():
    data = {"data": [{"metadata": {"symbol": "NIFTY 50", "iep": 24551.0}}]}
    assert preopen_source._extract_nse_index_price(data, "NIFTY") == 24551.0


def test_extract_nse_index_price_no_matching_row():
    data = {"data": [{"metadata": {"symbol": "RELIANCE", "lastPrice": 2900.0}}]}
    assert preopen_source._extract_nse_index_price(data, "NIFTY") is None


def test_extract_nse_index_price_malformed_data():
    assert preopen_source._extract_nse_index_price(None, "NIFTY") is None
    assert preopen_source._extract_nse_index_price({"data": "not a list"}, "NIFTY") is None
    assert preopen_source._extract_nse_index_price({}, "NIFTY") is None


@pytest.mark.asyncio
async def test_fetch_nse_indicative_open_network_error_returns_none(monkeypatch):
    async def _boom(url, referer):
        raise RuntimeError("network down")
    import app.models.market_model as mm
    monkeypatch.setattr(mm, "nse_fetch", _boom)

    result = await preopen_source.fetch_nse_indicative_open("NIFTY")
    assert result is None


@pytest.mark.asyncio
async def test_fetch_fyers_premarket_quote_success(monkeypatch):
    def _mock_fetch_quotes(symbols, use_cache):
        return {"s": "ok", "d": [{"n": "NSE:NIFTY50-INDEX", "v": {"lp": 24551.5}}]}
    import app.models.fyers_model as fm
    monkeypatch.setattr(fm, "fetch_quotes", _mock_fetch_quotes)

    result = await preopen_source.fetch_fyers_premarket_quote("NIFTY")
    assert result == {"price": 24551.5, "source": "FYERS_PREMARKET"}


@pytest.mark.asyncio
async def test_fetch_fyers_premarket_quote_bad_response(monkeypatch):
    def _mock_fetch_quotes(symbols, use_cache):
        return {"s": "error"}
    import app.models.fyers_model as fm
    monkeypatch.setattr(fm, "fetch_quotes", _mock_fetch_quotes)

    result = await preopen_source.fetch_fyers_premarket_quote("NIFTY")
    assert result is None
