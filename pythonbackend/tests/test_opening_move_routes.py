"""Opening Move Strike routes — HTTP-layer tests against a throwaway DB."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

_IST = ZoneInfo("Asia/Kolkata")
_TODAY = datetime.now(_IST).strftime("%Y-%m-%d")


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    import db.database as dbase
    from db.opening_move_models import ensure_opening_move_tables
    from app.routes import opening_move_routes as routes_module

    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "om_routes.db")
    monkeypatch.setattr(routes_module, "_last_manual_run", {})
    await ensure_opening_move_tables()

    from fastapi.testclient import TestClient
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(routes_module.router)
    return TestClient(app)


def _seed_prediction(**over):
    base = {
        "tradingDate": _TODAY, "index": "NIFTY", "status": "TRADE",
        "noTradeReason": None, "triggerType": "SCHEDULED",
        "direction": "UP", "confidence": 0.68, "optionSide": "CE",
        "maxMoveWinner": "S2", "riskAdjWinner": "S3",
        "probabilityBasis": "MODEL_UNCALIBRATED",
        "candidates": [
            {"label": "S2", "p10": 0.41, "p15": 0.22, "viable": True},
            {"label": "S3", "p10": 0.36, "p15": 0.18, "viable": True},
        ],
    }
    base.update(over)
    return base


def _seed_outcome(label, hit10, trading_date=_TODAY, horizon=60, option_type="CE"):
    return {
        "tradingDate": trading_date, "index": "NIFTY", "label": label,
        "optionType": option_type, "symbol": f"NSE:X{label}", "horizonS": horizon,
        "openPremium": 100.0, "premiumAt": 111.0 if hit10 else 103.0,
        "movePts": 11.0 if hit10 else 3.0, "mfePts": 12.0 if hit10 else 4.0,
        "maePts": -2.0, "hit10": hit10, "hit15": False,
        "tt10S": 40 if hit10 else None, "tt15S": None, "samples": 60,
        "captureSource": "SAMPLER_1S",
    }


def test_today_empty_state(client):
    r = client.get("/api/v1/opening-move/today?index=NIFTY")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["prediction"] is None
    assert d["outcomes"] == []
    assert d["observationMode"] is True
    assert d["outcomeSessions"] == 0


@pytest.mark.asyncio
async def test_today_with_seeded_row_and_outcomes(client):
    from db.opening_move_models import upsert_outcomes, upsert_prediction
    await upsert_prediction(_seed_prediction())
    await upsert_outcomes([_seed_outcome("S2", True), _seed_outcome("S3", False)])
    r = client.get("/api/v1/opening-move/today")
    d = r.json()["data"]
    assert d["prediction"]["maxMoveWinner"] == "S2"
    assert d["prediction"]["probabilityBasis"] == "MODEL_UNCALIBRATED"
    assert len(d["outcomes"]) == 2
    assert d["outcomeSessions"] == 1
    assert d["observationMode"] is True  # 1 < observationSessions


@pytest.mark.asyncio
async def test_history_paging(client):
    from db.opening_move_models import upsert_prediction
    for i in range(5):
        await upsert_prediction(_seed_prediction(tradingDate=f"2026-08-{10 + i:02d}"))
    r = client.get("/api/v1/opening-move/history?index=NIFTY&page=1&pageSize=2")
    d = r.json()["data"]
    assert d["total"] == 5 and len(d["rows"]) == 2
    assert d["rows"][0]["tradingDate"] == "2026-08-14"  # newest first
    r2 = client.get("/api/v1/opening-move/history?page=3&pageSize=2")
    assert len(r2.json()["data"]["rows"]) == 1


@pytest.mark.asyncio
async def test_scorecard_hit_rates(client):
    from db.opening_move_models import upsert_outcomes, upsert_prediction
    # Two sessions; MAX winner S2 hits +10 both days, RISK winner S3 once.
    for day, s3_hit in (("2026-08-10", False), ("2026-08-11", True)):
        await upsert_prediction(_seed_prediction(tradingDate=day))
        await upsert_outcomes([
            _seed_outcome("S2", True, trading_date=day),
            _seed_outcome("S3", s3_hit, trading_date=day),
        ])
    r = client.get("/api/v1/opening-move/scorecard")
    d = r.json()["data"]
    methods = {m["method"]: m for m in d["methods"]}
    assert methods["MAX_MOVEMENT"]["sessions"] == 2
    assert methods["MAX_MOVEMENT"]["hit10Rate"] == 1.0
    assert methods["RISK_ADJUSTED"]["hit10Rate"] == 0.5
    assert methods["MAX_MOVEMENT"]["avgPredictedP10"] == 0.41
    assert d["probabilityBasis"] == "MODEL_UNCALIBRATED"
    assert d["observationMode"] is True


@pytest.mark.asyncio
async def test_scorecard_excludes_candle_fallback_rows(client):
    """The two capture paths define a 'hit' differently (discrete samples vs
    bar-high touch). Mixing them would bias hit rates by capture method — the
    variable the scorecard exists to hold constant."""
    from db.opening_move_models import upsert_outcomes, upsert_prediction
    await upsert_prediction(_seed_prediction(tradingDate="2026-08-10"))
    await upsert_outcomes([_seed_outcome("S2", True, trading_date="2026-08-10")])
    # A fallback-captured session must not count toward the rates.
    await upsert_prediction(_seed_prediction(tradingDate="2026-08-11"))
    fb = _seed_outcome("S2", True, trading_date="2026-08-11")
    fb["captureSource"] = "CANDLES_FALLBACK"
    await upsert_outcomes([fb])

    d = client.get("/api/v1/opening-move/scorecard").json()["data"]
    methods = {m["method"]: m for m in d["methods"]}
    assert methods["MAX_MOVEMENT"]["sessions"] == 1  # not 2
    assert d["scoredCaptureSource"] == "SAMPLER_1S"
    assert d["excludedFallbackSessions"] == 1


def test_run_rate_limit(client, monkeypatch):
    async def fake_run(index, date, now, **kw):
        return {"tradingDate": date, "index": index, "status": "NO_TRADE",
                "noTradeReason": "NO_DIRECTION", "flags": []}
    import app.services.opening_move_service as svc
    monkeypatch.setattr(svc, "run_prediction", fake_run)
    r1 = client.post("/api/v1/opening-move/run?index=NIFTY")
    assert r1.status_code == 200
    r2 = client.post("/api/v1/opening-move/run?index=NIFTY")
    assert r2.status_code == 429
    assert r2.json()["code"] == "RATE_LIMITED"
