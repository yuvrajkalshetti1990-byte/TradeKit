"""PR-10 (M3) tests — GET /today, GET /predictions, and the route-level
coverage /status + /run/{phase} never got in PR-9 (a gap: those routes only
had orchestration-layer tests in test_ai_scheduler.py/test_ai_phase1.py, not
an HTTP-layer test through the actual FastAPI router).

Proves (execution plan PR-10 AC):
  - /today renders every lifecycle/degraded state from seeded DB rows;
  - the agreement strip correctly reports per-slot ✓/✗ against the Strike
    Selection Master, and is honest when either side is missing;
  - /predictions returns paged history joined with outcomes;
  - all responses use relative-path-friendly JSON (no embedded absolute
    URLs) — the AC's "relative-path fetches only" is a frontend-side
    property, verified here only in the sense that these routes never emit
    a URL themselves.
"""
from __future__ import annotations

import json

import pytest
import pytest_asyncio


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    import db.database as dbase
    import db.ai_models as aim
    from app.services import ai_settings as ais
    from app.ai_intel import safety
    from app.routes import ai_intel_routes as routes_module

    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "ai_routes.db")
    monkeypatch.setattr(ais, "_path", lambda: tmp_path / "ai_settings.json")
    monkeypatch.setattr(safety, "_circuit_store_path", lambda: tmp_path / "circuit.json")
    # _last_manual_run is module-level state in the route file — without
    # resetting it, an earlier test's manual-run call leaves this test's
    # "first" call already inside the 60s rate-limit window (found via a
    # real failure: two tests each expecting a fresh 200 got 429 because a
    # PRIOR test in the same session had already touched the same key).
    monkeypatch.setattr(routes_module, "_last_manual_run", {})
    await dbase.init_db()
    await aim.ensure_ai_tables()
    ais.save_settings({"masterEnabled": True, "indices": ["NIFTY"]})

    from fastapi.testclient import TestClient
    from app.routes.ai_intel_routes import router
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


# ── /status ───────────────────────────────────────────────────────────────

def test_status_reflects_settings_and_circuit(client):
    r = client.get("/api/v1/ai-intel/status")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["masterEnabled"] is True
    assert d["indices"] == ["NIFTY"]
    assert d["circuitBreaker"]["open"] is False
    assert d["rulesVersion"] == "rules@1"
    assert d["promptVersions"] == {"phase1": "p1@v1", "phase2": "p2@v1", "phase0": "p0@v1"}
    assert "scheduler" in d
    assert d["recentRunLog"] == []


def test_status_includes_todays_run_log_rows(client):
    import asyncio
    from db.ai_models import write_run_log
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")
    asyncio.run(write_run_log({"run_date": today, "job": "POST_CLOSE",
                               "index_name": "NIFTY", "status": "OK"}))
    r = client.get("/api/v1/ai-intel/status")
    jobs = {row["job"] for row in r.json()["data"]["recentRunLog"]}
    assert "POST_CLOSE" in jobs


# ── /run/{phase} ──────────────────────────────────────────────────────────

def test_run_unknown_phase_404(client):
    r = client.post("/api/v1/ai-intel/run/phase99", json={"index": "NIFTY"})
    assert r.status_code == 404
    assert r.json()["code"] == "UNKNOWN_PHASE"


def test_run_not_yet_implemented_phase_501(client):
    # phase0 remains the only unimplemented phase as of PR-12 (phase2 landed).
    r = client.post("/api/v1/ai-intel/run/phase0", json={"index": "NIFTY"})
    assert r.status_code == 501
    assert r.json()["code"] == "PHASE_NOT_YET_IMPLEMENTED"


def test_run_phase2_triggers_and_degrades_gracefully_with_no_data(client):
    """No pack seeded — run_phase2 degrades to SKIPPED_NO_PACK, but the ROUTE
    itself must still respond 200 (design: a degraded result is a valid
    outcome, not an HTTP error) — mirrors phase1's own such test below."""
    r = client.post("/api/v1/ai-intel/run/phase2", json={"index": "NIFTY"})
    assert r.status_code == 200
    assert r.json()["data"]["status"] == "SKIPPED_NO_PACK"


def test_run_phase1_triggers_and_degrades_gracefully_with_no_data(client):
    """No pack/selection seeded — run_phase1 degrades to SKIPPED_NO_PACK, but
    the ROUTE itself must still respond 200 (the job ran; it just found
    nothing to do — that's a valid outcome, not an HTTP error)."""
    r = client.post("/api/v1/ai-intel/run/phase1", json={"index": "NIFTY"})
    assert r.status_code == 200
    assert r.json()["data"]["status"] == "SKIPPED_NO_PACK"


def test_run_phase1_rate_limited_on_second_call(client):
    r1 = client.post("/api/v1/ai-intel/run/phase1", json={"index": "NIFTY"})
    assert r1.status_code == 200
    r2 = client.post("/api/v1/ai-intel/run/phase1", json={"index": "NIFTY"})
    assert r2.status_code == 429
    assert r2.json()["code"] == "RATE_LIMITED"


def test_run_phase1_rate_limit_is_per_index(client):
    client.post("/api/v1/ai-intel/run/phase1", json={"index": "NIFTY"})
    r = client.post("/api/v1/ai-intel/run/phase1", json={"index": "BANKNIFTY"})
    assert r.status_code == 200  # a different index's own rate-limit bucket


def test_run_phase1_defaults_to_nifty_when_index_omitted(client):
    r = client.post("/api/v1/ai-intel/run/phase1", json={})
    assert r.status_code == 200


# ── /today ────────────────────────────────────────────────────────────────

def test_today_empty_database_all_none(client):
    r = client.get("/api/v1/ai-intel/today?index=NIFTY")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["predictions"]["phase1"] is None
    assert d["predictions"]["phase2"] is None
    assert d["packMeta"] is None
    assert d["agreement"]["available"] is False
    assert d["agreement"]["reason"] == "NO_MASTER_SELECTION"


@pytest.mark.asyncio
async def test_today_renders_ready_prediction(client):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import db.ai_models as aim

    today = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")
    pid = await aim.insert_prediction({
        "trading_date": today, "index_name": "NIFTY", "phase": 1, "run_seq": 1,
        "trigger_type": "SCHEDULED", "direction": "UP", "confidence_raw": 0.7,
        "confidence_calibrated": 0.65, "calibration_source": "UNCALIBRATED",
        "strategy_rec": "directional CE",
        "strikes_json": [{"label": "S4", "role": "OTM1", "strike": 24600.0}],
        "entry_window": "09:15-09:25, or after first 3-min close confirms direction",
        "reasoning": "PCR supports the call.", "degraded": 0,
        "factors_json": [{"label": "PCR", "verdict": "BULLISH", "displayValue": "1.30", "agree": True}],
    })
    await aim.mark_prediction_ready(pid)

    r = client.get("/api/v1/ai-intel/today?index=NIFTY")
    d = r.json()["data"]
    p1 = d["predictions"]["phase1"]
    assert p1["status"] == "READY"
    assert p1["direction"] == "UP"
    assert p1["strategyRec"] == "directional CE"
    assert p1["strikesJson"] == [{"label": "S4", "role": "OTM1", "strike": 24600.0}]
    assert p1["degraded"] is False
    assert p1["calibrationSource"] == "UNCALIBRATED"
    assert p1["factorsJson"] == [
        {"label": "PCR", "verdict": "BULLISH", "displayValue": "1.30", "agree": True}
    ]


@pytest.mark.asyncio
async def test_today_renders_degraded_prediction(client):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import db.ai_models as aim

    today = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")
    pid = await aim.insert_prediction({
        "trading_date": today, "index_name": "NIFTY", "phase": 1, "run_seq": 1,
        "trigger_type": "SCHEDULED", "direction": "NO_TRADE",
        "reasoning": "Rules-only recommendation (LLM review unavailable this run).",
        "degraded": 1, "late_open_mode": 1,
    })
    await aim.mark_prediction_ready(pid)

    r = client.get("/api/v1/ai-intel/today?index=NIFTY")
    p1 = r.json()["data"]["predictions"]["phase1"]
    assert p1["degraded"] is True
    assert p1["lateOpenMode"] is True
    assert p1["direction"] == "NO_TRADE"


@pytest.mark.asyncio
async def test_today_agreement_strip_hand_verified(client):
    """5-strike ladder from a known ATM=24500 (design: ATM ends in 00 ->
    offsets [-200,-100,0,100,200]) vs a Strike Master selection that agrees
    on 3 slots and disagrees on 2 (a manual override drifted S1/S5)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from db.ai_models import save_context_pack
    from db.database import get_db_connection
    import json as _json

    today = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")
    await save_context_pack({
        "trading_date": today, "index_name": "NIFTY", "revision": 1,
        "schema_version": "pack@1", "atm_strike": 24500.0,
        "window_lo": 24000.0, "window_hi": 25000.0, "window_rule": "STATIC",
        "payload_json": {"chain": {}}, "iv_rank_source": "VIX_PROXY",
        "checksum": "x", "build_ms": 1, "status": "FULL",
    })

    strikes = [
        {"label": "S1", "strike": 24250.0},  # disagrees (AI ladder = 24300)
        {"label": "S2", "strike": 24400.0},  # agrees
        {"label": "S3", "strike": 24500.0},  # agrees
        {"label": "S4", "strike": 24600.0},  # agrees
        {"label": "S5", "strike": 24750.0},  # disagrees (AI ladder = 24700)
    ]
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO strike_selection_master
               (trading_date, index_name, source, strikes_json, expiry,
                quote_value, manual_override, applied_to_strategy_config)
               VALUES (?, 'NIFTY', 'MANUAL', ?, '2026-07-30', 24523.0, 1, 1)""",
            (today, _json.dumps(strikes)),
        )
        await db.commit()

    r = client.get("/api/v1/ai-intel/today?index=NIFTY")
    agreement = r.json()["data"]["agreement"]
    assert agreement["available"] is True
    by_label = {s["label"]: s for s in agreement["slots"]}
    assert by_label["S1"]["agrees"] is False
    assert by_label["S1"]["aiStrike"] == 24300.0
    assert by_label["S2"]["agrees"] is True
    assert by_label["S3"]["agrees"] is True
    assert by_label["S4"]["agrees"] is True
    assert by_label["S5"]["agrees"] is False
    assert by_label["S5"]["aiStrike"] == 24700.0
    assert agreement["masterSource"] == "MANUAL"


@pytest.mark.asyncio
async def test_today_agreement_unavailable_without_pack(client):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from db.database import get_db_connection
    import json as _json

    today = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")
    async with get_db_connection() as db:
        await db.execute(
            """INSERT INTO strike_selection_master
               (trading_date, index_name, source, strikes_json, expiry, quote_value)
               VALUES (?, 'NIFTY', 'AUTO', ?, '2026-07-30', 24523.0)""",
            (today, _json.dumps([{"label": "S3", "strike": 24500.0}])),
        )
        await db.commit()

    r = client.get("/api/v1/ai-intel/today?index=NIFTY")
    agreement = r.json()["data"]["agreement"]
    assert agreement["available"] is False
    assert agreement["reason"] == "NO_AI_LADDER"


# ── /predictions ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_predictions_paged_response_shape(client):
    import db.ai_models as aim
    for d in ["2026-07-20", "2026-07-21", "2026-07-22"]:
        pid = await aim.insert_prediction({
            "trading_date": d, "index_name": "NIFTY", "phase": 1, "run_seq": 1,
            "trigger_type": "SCHEDULED", "direction": "UP",
        })
        await aim.mark_prediction_ready(pid)

    r = client.get("/api/v1/ai-intel/predictions?index=NIFTY&page=1&page_size=2")
    d = r.json()["data"]
    assert d["total"] == 3
    assert d["page"] == 1 and d["pageSize"] == 2
    assert len(d["predictions"]) == 2
    assert d["predictions"][0]["tradingDate"] == "2026-07-22"  # newest first


@pytest.mark.asyncio
async def test_predictions_page_size_clamped(client):
    r = client.get("/api/v1/ai-intel/predictions?page_size=99999")
    assert r.json()["data"]["pageSize"] == 100


@pytest.mark.asyncio
async def test_predictions_shows_lifecycle_status_and_outcome(client):
    import db.ai_models as aim
    pid = await aim.insert_prediction({
        "trading_date": "2026-07-20", "index_name": "NIFTY", "phase": 1,
        "run_seq": 1, "trigger_type": "SCHEDULED", "direction": "UP",
    })
    await aim.mark_prediction_ready(pid)
    await aim.transition_prediction(pid, "EVALUATED", reason="STAGE_E")
    await aim.save_prediction_outcome({"prediction_id": pid, "direction_hit": 1, "brier": 0.1})

    r = client.get("/api/v1/ai-intel/predictions")
    row = r.json()["data"]["predictions"][0]
    assert row["status"] == "EVALUATED"
    assert row["directionHit"] == 1
    assert row["brier"] == 0.1


def test_predictions_empty_is_valid_response(client):
    r = client.get("/api/v1/ai-intel/predictions")
    d = r.json()["data"]
    assert d["predictions"] == [] and d["total"] == 0


# ── /timeline, /scoreboard (PR-13) ───────────────────────────────────────────

def test_timeline_empty_is_valid_response(client):
    r = client.get("/api/v1/ai-intel/timeline?index=NIFTY&date=2026-07-27")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["tradingDate"] == "2026-07-27"
    assert d["timeline"] == []


def test_timeline_returns_serialized_rows(client):
    import asyncio
    import db.ai_models as aim

    async def _seed():
        await aim.append_timeline_event({
            "trading_date": "2026-07-27", "index_name": "NIFTY", "prediction_id": 1,
            "kind": "READY", "direction": "UP", "confidence_calibrated": 0.7,
            "index_price": 24550.0, "drivers_json": {"note": "test"},
        })
    asyncio.get_event_loop().run_until_complete(_seed())

    r = client.get("/api/v1/ai-intel/timeline?index=NIFTY&date=2026-07-27")
    rows = r.json()["data"]["timeline"]
    assert len(rows) == 1
    assert rows[0]["kind"] == "READY"
    assert rows[0]["drivers"] == {"note": "test"}


def test_scoreboard_cold_start_is_valid_response(client):
    r = client.get("/api/v1/ai-intel/scoreboard?index=NIFTY")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["calibration"]["source"] == "UNCALIBRATED"
    assert d["hitRates"]["7d"]["n"] == 0
    assert d["tradeLinkPnl"]["FOLLOWED"]["n"] == 0
    assert d["windowAdoptionGate"]["eligible"] is False
    assert d["baselineTimingSegmentation"] is None
