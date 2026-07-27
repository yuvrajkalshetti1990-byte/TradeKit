"""Context Pack resilience — the pack is a CACHE, not a hard dependency.

Regression cover for the first production session (2026-07-27): the AI
engine produced no intelligence at all because the 15:45 post-close job had
never run, so `ai_context_packs` was empty and BOTH phases terminated with
`SKIPPED_NO_PACK` — despite every underlying input (the previous session's
Strike Selection Master row + stored candles) still being available. A
precomputed artifact was acting as a single point of failure.

These tests pin the corrected contract:
  - an existing pack is used as-is (fast path, zero rebuild work);
  - a MISSING pack is rebuilt from the previous trading day's source data,
    persisted, and the phase continues to a real prediction;
  - the rebuild prefers the freshest usable source day and walks back only
    as far as it must;
  - a phase skips ONLY when the underlying source data is genuinely absent;
  - every rebuild is audited in `ai_run_log`.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from app.ai_intel import context_builder as cb
from app.ai_intel import phases
from app.ai_intel.features import preopen_source

_IST = ZoneInfo("Asia/Kolkata")

# 2026-07-27 is a Monday; its previous trading day is Friday 2026-07-24.
TARGET_DATE = "2026-07-27"
PREV_TRADING_DATE = "2026-07-24"


@pytest_asyncio.fixture
async def ai_db(tmp_path, monkeypatch):
    import db.database as dbase
    import db.ai_models as aim
    from app.services import ai_settings as ais
    from app.ai_intel import safety
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "ai_pack_resilience.db")
    monkeypatch.setattr(ais, "_path", lambda: tmp_path / "ai_settings.json")
    monkeypatch.setattr(safety, "_circuit_store_path", lambda: tmp_path / "circuit.json")
    await dbase.init_db()
    await aim.ensure_ai_tables()
    ais.save_settings({"masterEnabled": True, "indices": ["NIFTY"]})
    return dbase


async def _insert_strike_selection(index_name, trading_date, expiry="2026-07-30"):
    from db.database import get_db_connection
    strikes_json = json.dumps([
        {"label": "S1", "strike": 24300.0}, {"label": "S2", "strike": 24400.0},
        {"label": "S3", "strike": 24500.0}, {"label": "S4", "strike": 24600.0},
        {"label": "S5", "strike": 24700.0},
    ])
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO strike_selection_master
               (trading_date, index_name, source, strikes_json, expiry,
                quote_value, quote_provider, manual_override,
                applied_to_strategy_config, created_at, updated_at)
               VALUES (?, ?, 'AUTO', ?, ?, 24523.0, 'FYERS', 0, 1, ?, ?)""",
            (trading_date, index_name, strikes_json, expiry,
             datetime.now(_IST).isoformat(), datetime.now(_IST).isoformat()),
        )
        await db.commit()


async def _save_pack(index_name, trading_date, atm_strike=24500.0):
    from db.ai_models import save_context_pack
    payload = {
        "schemaVersion": "pack@1", "tradingDate": trading_date, "indexName": index_name,
        "revision": 1,
        "chain": {"atmStrike": atm_strike, "spotPrice": atm_strike, "daysToExpiry": 3,
                  "strikeOi": [], "pcr": {"pcrOi": 1.3}, "maxPainStrike": 24700.0,
                  "atmIv": {"atmIv": 13.0}, "ivRank": {"value": 50.0},
                  "atmStraddlePrice": 200.0},
        "price": {"atrContext": {"atr": 100.0, "period": 14}},
        "regime": {"priceRegime": "BULLISH", "indicatorRegime": "BUY_CE"},
        "window": {}, "selfPerformance": {}, "tradeKitPerformance": {},
        "dataQuality": {"missingComponents": []},
    }
    await save_context_pack({
        "trading_date": trading_date, "index_name": index_name, "revision": 1,
        "schema_version": "pack@1", "atm_strike": atm_strike,
        "window_lo": atm_strike - 500, "window_hi": atm_strike + 500,
        "window_rule": "STATIC", "payload_json": payload,
        "iv_rank_source": "VIX_PROXY", "checksum": "t", "build_ms": 5, "status": "FULL",
    })


def _stub_builder(monkeypatch, record: list):
    """Replace the network-touching pack builder with one that persists a
    pack for whatever trading_date it is handed, recording its inputs."""
    async def _fake_build(**inputs):
        record.append(inputs)
        await _save_pack(inputs["index_name"], inputs["trading_date"], inputs["atm_strike"])
        return {"trading_date": inputs["trading_date"], "status": "FULL"}
    monkeypatch.setattr(cb, "fetch_and_build_context_pack", _fake_build)


# ── fast path: an existing pack is used untouched ───────────────────────────

@pytest.mark.asyncio
async def test_existing_pack_is_returned_without_rebuilding(ai_db, monkeypatch):
    await _save_pack("NIFTY", TARGET_DATE)
    built: list = []
    _stub_builder(monkeypatch, built)

    res = await cb.ensure_context_pack("NIFTY", TARGET_DATE)

    assert res.source == "EXISTING"
    assert res.pack is not None
    assert built == []  # no rebuild work performed at all


@pytest.mark.asyncio
async def test_existing_pack_returned_even_with_zero_rebuild_budget(ai_db, monkeypatch):
    """A zero/negative time budget must suppress only a REBUILD — it must
    never block the fast path (Phase 1 near its deadline still gets its pack)."""
    await _save_pack("NIFTY", TARGET_DATE)
    built: list = []
    _stub_builder(monkeypatch, built)

    res = await cb.ensure_context_pack("NIFTY", TARGET_DATE, timeout=-5.0)

    assert res.source == "EXISTING"
    assert res.pack is not None
    assert built == []


# ── the SPOF fix: a missing pack is rebuilt from the prior session ──────────

@pytest.mark.asyncio
async def test_missing_pack_is_rebuilt_from_previous_trading_day(ai_db, monkeypatch):
    await _insert_strike_selection("NIFTY", PREV_TRADING_DATE)
    built: list = []
    _stub_builder(monkeypatch, built)

    res = await cb.ensure_context_pack("NIFTY", TARGET_DATE)

    assert res.source == "REBUILT"
    assert res.pack is not None
    assert res.reason == f"REBUILT_FROM:{PREV_TRADING_DATE}"
    # Built for the TARGET date, from the PREVIOUS trading day's inputs —
    # i.e. exactly what the missed post-close job would have produced.
    assert len(built) == 1
    assert built[0]["trading_date"] == TARGET_DATE

    # ...and it is persisted, so the next caller takes the fast path.
    from db.ai_models import get_latest_context_pack
    assert await get_latest_context_pack(TARGET_DATE, "NIFTY") is not None


@pytest.mark.asyncio
async def test_rebuild_returns_db_row_shape_not_builder_shape(ai_db, monkeypatch):
    """The rebuilt result must be shape-identical to the fast path, so callers
    can `json.loads(pack["payload_json"])` regardless of which path ran."""
    await _insert_strike_selection("NIFTY", PREV_TRADING_DATE)
    _stub_builder(monkeypatch, [])

    res = await cb.ensure_context_pack("NIFTY", TARGET_DATE)

    assert isinstance(res.pack["payload_json"], str)  # stored TEXT, not a dict
    assert json.loads(res.pack["payload_json"])["indexName"] == "NIFTY"
    assert "id" in res.pack


@pytest.mark.asyncio
async def test_rebuild_walks_back_to_an_older_usable_session(ai_db, monkeypatch):
    """Friday has no selection, Thursday does — the rebuild must keep looking
    rather than giving up at the first empty day."""
    await _insert_strike_selection("NIFTY", "2026-07-23")  # Thursday
    built: list = []
    _stub_builder(monkeypatch, built)

    res = await cb.ensure_context_pack("NIFTY", TARGET_DATE)

    assert res.source == "REBUILT"
    assert res.reason == "REBUILT_FROM:2026-07-23"


@pytest.mark.asyncio
async def test_rebuild_prefers_the_freshest_usable_session(ai_db, monkeypatch):
    """Both Thursday and Friday are usable — Friday (the most recent) wins."""
    await _insert_strike_selection("NIFTY", "2026-07-23")
    await _insert_strike_selection("NIFTY", PREV_TRADING_DATE)
    _stub_builder(monkeypatch, [])

    res = await cb.ensure_context_pack("NIFTY", TARGET_DATE)

    assert res.reason == f"REBUILT_FROM:{PREV_TRADING_DATE}"


# ── skip ONLY when the source data is genuinely unavailable ────────────────

@pytest.mark.asyncio
async def test_unavailable_when_no_source_session_has_inputs(ai_db, monkeypatch):
    built: list = []
    _stub_builder(monkeypatch, built)

    res = await cb.ensure_context_pack("NIFTY", TARGET_DATE)

    assert res.source == "UNAVAILABLE"
    assert res.pack is None
    assert res.reason.startswith("NO_SOURCE_DATA")
    assert built == []  # never attempted a build with no inputs


@pytest.mark.asyncio
async def test_no_rebuild_attempted_when_budget_exhausted(ai_db, monkeypatch):
    await _insert_strike_selection("NIFTY", PREV_TRADING_DATE)
    built: list = []
    _stub_builder(monkeypatch, built)

    res = await cb.ensure_context_pack("NIFTY", TARGET_DATE, timeout=0)

    assert res.source == "UNAVAILABLE"
    assert res.reason == "NO_TIME_BUDGET_FOR_REBUILD"
    assert built == []


@pytest.mark.asyncio
async def test_rebuild_timeout_degrades_without_raising(ai_db, monkeypatch):
    await _insert_strike_selection("NIFTY", PREV_TRADING_DATE)

    async def _slow_build(**inputs):
        import asyncio
        await asyncio.sleep(5)
    monkeypatch.setattr(cb, "fetch_and_build_context_pack", _slow_build)

    res = await cb.ensure_context_pack("NIFTY", TARGET_DATE, timeout=0.2)

    assert res.source == "UNAVAILABLE"
    assert res.reason == "REBUILD_TIMEOUT"


@pytest.mark.asyncio
async def test_rebuild_build_error_degrades_without_raising(ai_db, monkeypatch):
    await _insert_strike_selection("NIFTY", PREV_TRADING_DATE)

    async def _boom(**inputs):
        raise RuntimeError("chain fetch exploded")
    monkeypatch.setattr(cb, "fetch_and_build_context_pack", _boom)

    res = await cb.ensure_context_pack("NIFTY", TARGET_DATE)

    assert res.source == "UNAVAILABLE"
    assert "REBUILD_FAILED" in res.reason


# ── auditability ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_rebuild_is_audited_in_run_log(ai_db, monkeypatch):
    await _insert_strike_selection("NIFTY", PREV_TRADING_DATE)
    _stub_builder(monkeypatch, [])

    await cb.ensure_context_pack("NIFTY", TARGET_DATE)

    from db.ai_models import get_run_log
    rows = await get_run_log(TARGET_DATE, "NIFTY")
    rebuilds = [r for r in rows if r["job"] == cb.JOB_PACK_LAZY_REBUILD]
    assert len(rebuilds) == 1
    assert PREV_TRADING_DATE in rebuilds[0]["error"]  # records the source day


# ── end-to-end: the exact production failure now produces a prediction ─────

@pytest.mark.asyncio
async def test_phase1_produces_a_prediction_with_no_preexisting_pack(ai_db, monkeypatch):
    """THE regression test for 2026-07-27: no pack at all, but the previous
    session's data exists -> Phase 1 must rebuild and publish, not skip."""
    await _insert_strike_selection("NIFTY", PREV_TRADING_DATE)
    await _insert_strike_selection("NIFTY", TARGET_DATE)
    _stub_builder(monkeypatch, [])

    async def _fake_open(index_name):
        return {"price": 24550.0, "source": "NSE_PREOPEN"}
    monkeypatch.setattr(preopen_source, "fetch_indicative_open", _fake_open)

    from app.ai_intel.llm import client
    monkeypatch.setattr("app.config.ANTHROPIC_API_KEY", "")  # rules-only, no network

    result = await phases.run_phase1(
        "NIFTY", TARGET_DATE, deadline=datetime.now(_IST) + timedelta(seconds=120),
    )

    assert result["status"] == "READY", result
    assert result["prediction_id"] is not None

    from db.ai_models import get_latest_prediction
    pred = await get_latest_prediction("NIFTY", 1, TARGET_DATE)
    assert pred["status"] == "READY"
    assert pred["direction"] in ("UP", "DOWN", "FLAT", "NO_TRADE")


@pytest.mark.asyncio
async def test_phase1_still_skips_when_source_data_genuinely_absent(ai_db, monkeypatch):
    """The honest-degradation half of the contract: nothing to rebuild FROM
    still skips rather than fabricating a pack."""
    await _insert_strike_selection("NIFTY", TARGET_DATE)  # today only, no prior session
    built: list = []
    _stub_builder(monkeypatch, built)

    result = await phases.run_phase1(
        "NIFTY", TARGET_DATE, deadline=datetime.now(_IST) + timedelta(seconds=120),
    )

    assert result["status"] == "SKIPPED_NO_PACK"
    assert built == []


@pytest.mark.asyncio
async def test_phase2_rebuilds_missing_pack_too(ai_db, monkeypatch):
    await _insert_strike_selection("NIFTY", PREV_TRADING_DATE)
    _stub_builder(monkeypatch, [])

    async def _evidence(*a, **kw):
        return {
            "atm_strike": 24500.0, "spot_price": 24600.0, "max_pain_strike": 24700.0,
            "pcr_oi": 1.2, "atm_window_abs_oi": 1_000_000.0, "open_price": 24500.0,
            "current_price": 24580.0, "live_vwap": 24540.0, "regime": None,
            "price_regime": "BULLISH", "indicator_regime": "BUY_CE",
        }
    monkeypatch.setattr(phases, "gather_phase2_evidence", _evidence)
    from app.ai_intel.llm import client
    monkeypatch.setattr("app.config.ANTHROPIC_API_KEY", "")

    result = await phases.run_phase2("NIFTY", TARGET_DATE)

    assert result["status"] == "READY", result
