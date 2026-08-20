"""Opening Move Strike scheduler — tick tests with injected `now`.

All against a throwaway DB; no broker calls (service functions monkeypatched)."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

import app.services.opening_move_scheduler as oms
from db.opening_move_models import (
    ensure_opening_move_tables,
    get_prediction,
    upsert_outcomes,
    upsert_prediction,
)

_IST = ZoneInfo("Asia/Kolkata")
# 2026-08-19 is a Wednesday.
_DAY = "2026-08-19"


def _at(hms: str) -> datetime:
    h, m, s = (int(x) for x in hms.split(":"))
    return datetime(2026, 8, 19, h, m, s, tzinfo=_IST)


@pytest.fixture()
def throwaway_db(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "om.db")
    return dbase


@pytest_asyncio.fixture()
async def om_env(throwaway_db, monkeypatch):
    await ensure_opening_move_tables()
    # Fresh scheduler state; market day forced True; broker-touching bits stubbed.
    monkeypatch.setattr(oms, "_state", oms._OpeningMoveState())
    monkeypatch.setattr(oms, "_is_market_day", lambda now: True)

    calls = {"prep": 0, "predict": 0, "sampler": 0, "fallback": 0}

    async def fake_levels(index, date):
        calls["prep"] += 1
        return {"prevClose": 24000.0}

    predict_results = {"value": {"status": "RETRY", "reason": "NO_DIRECTION"}}

    async def fake_predict(index, date, now=None, **kw):
        calls["predict"] += 1
        res = predict_results["value"]
        if res.get("status") != "RETRY":
            await upsert_prediction({"tradingDate": date, "index": index, **res})
        return res

    import app.services.opening_move_service as svc
    monkeypatch.setattr(svc, "fetch_prev_day_levels", fake_levels)
    monkeypatch.setattr(svc, "run_prediction", fake_predict)

    async def fake_capture(index, date):
        calls["sampler"] += 1
        return {"status": "OK"}

    async def fake_fallback(index, date):
        calls["fallback"] += 1
        return {"status": "OK"}

    monkeypatch.setattr(svc, "capture_outcomes", fake_capture)
    monkeypatch.setattr(svc, "capture_outcomes_fallback", fake_fallback)
    return calls, predict_results


@pytest.mark.asyncio
async def test_nothing_fires_before_times(om_env):
    calls, _ = om_env
    await oms.run_tick(_at("09:04:40"))
    assert calls == {"prep": 0, "predict": 0, "sampler": 0, "fallback": 0}
    await oms.run_tick(_at("09:11:20"))
    assert calls["predict"] == 0 and calls["prep"] == 1


@pytest.mark.asyncio
async def test_retry_does_not_consume_fired(om_env):
    calls, predict_results = om_env
    await oms.run_tick(_at("09:11:30"))
    await oms.run_tick(_at("09:11:50"))
    assert calls["predict"] == 2
    assert "predict" not in oms._state.fired
    predict_results["value"] = {"status": "TRADE", "candidates": [{"label": "S3"}]}
    await oms.run_tick(_at("09:12:10"))
    assert "predict" in oms._state.fired
    await oms.run_tick(_at("09:12:30"))
    assert calls["predict"] == 3  # no re-fire


@pytest.mark.asyncio
async def test_skipped_late_row_written_after_deadline(om_env):
    calls, _ = om_env
    await oms.run_tick(_at("09:12:55"))  # RETRY inside window
    await oms.run_tick(_at("09:13:10"))  # first tick past deadline
    assert "predict" in oms._state.fired
    row = await get_prediction(_DAY, "NIFTY")
    assert row["status"] == "SKIPPED_LATE"
    assert row["noTradeReason"] == "NO_DIRECTION"  # last retry reason preserved


@pytest.mark.asyncio
async def test_skipped_late_never_overwrites_an_existing_prediction(om_env):
    """Operator runs POST /run at 09:14; the deadline tick must not replace that
    real prediction with an empty SKIPPED_LATE row (which would also leave
    arm_sampler with no candidates and lose the whole session's capture)."""
    calls, _ = om_env
    await upsert_prediction({
        "tradingDate": _DAY, "index": "NIFTY", "status": "TRADE",
        "triggerType": "MANUAL", "maxMoveWinner": "S2",
        "candidates": [{"label": "S2"}],
    })
    await oms.run_tick(_at("09:13:20"))
    row = await get_prediction(_DAY, "NIFTY")
    assert row["status"] == "TRADE"
    assert row["triggerType"] == "MANUAL"
    assert row["candidates"] == [{"label": "S2"}]
    assert "predict" in oms._state.fired


@pytest.mark.asyncio
async def test_sampler_armed_once_only_with_candidates(om_env):
    calls, predict_results = om_env
    predict_results["value"] = {"status": "TRADE", "candidates": [{"label": "S3"}]}
    await oms.run_tick(_at("09:11:35"))
    await oms.run_tick(_at("09:14:35"))
    await oms.run_tick(_at("09:14:55"))
    assert "arm_sampler" in oms._state.fired
    assert oms._state.sampler_task is not None
    await oms._state.sampler_task  # let the spawned task actually run
    assert calls["sampler"] == 1


@pytest.mark.asyncio
async def test_sampler_not_armed_without_candidates(om_env):
    calls, predict_results = om_env
    predict_results["value"] = {"status": "NO_TRADE", "noTradeReason": "DIRECTION_FLAT",
                                "candidates": []}
    await oms.run_tick(_at("09:11:35"))
    await oms.run_tick(_at("09:14:35"))
    assert calls["sampler"] == 0
    assert "arm_sampler" in oms._state.fired  # job consumed, honestly skipped


@pytest.mark.asyncio
async def test_fallback_fires_only_when_sampler_left_no_rows(om_env):
    calls, predict_results = om_env
    predict_results["value"] = {"status": "TRADE", "candidates": [{"label": "S3"}]}
    await oms.run_tick(_at("09:11:35"))
    await oms.run_tick(_at("09:21:35"))
    assert calls["fallback"] == 1
    # Second scenario: SAMPLER_1S rows exist → no fallback.
    oms._state.fired.discard("outcome_fallback")
    await upsert_outcomes([{
        "tradingDate": _DAY, "index": "NIFTY", "label": "S3", "optionType": "CE",
        "symbol": "X", "horizonS": 60, "openPremium": 100.0, "premiumAt": 105.0,
        "movePts": 5.0, "mfePts": 6.0, "maePts": -1.0, "hit10": False,
        "hit15": False, "tt10S": None, "tt15S": None, "samples": 60,
        "captureSource": "SAMPLER_1S",
    }])
    await oms.run_tick(_at("09:21:55"))
    assert calls["fallback"] == 1


@pytest.mark.asyncio
async def test_non_market_day_is_inert(om_env, monkeypatch):
    calls, _ = om_env
    monkeypatch.setattr(oms, "_is_market_day", lambda now: False)
    await oms.run_tick(_at("09:12:00"))
    assert calls == {"prep": 0, "predict": 0, "sampler": 0, "fallback": 0}


@pytest.mark.asyncio
async def test_reconstruct_prevents_double_fire_after_restart(om_env):
    calls, _ = om_env
    await upsert_prediction({"tradingDate": _DAY, "index": "NIFTY", "status": "TRADE",
                             "candidates": [{"label": "S3"}]})
    # Simulated restart: brand-new state.
    oms._state = oms._OpeningMoveState()
    await oms.run_tick(_at("09:12:30"))
    assert calls["predict"] == 0
    assert {"prep", "predict"} <= oms._state.fired
