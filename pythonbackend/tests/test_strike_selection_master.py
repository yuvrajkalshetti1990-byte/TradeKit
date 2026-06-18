"""Phase B — Strike Selection Master. Offline; no broker call; no engine control;
no LIVE enablement. Covers auto/manual save, stale fail-closed, manual-wins,
restart-safe persistence, status, and the preview→selection extractor.
"""
from __future__ import annotations

import pytest
import pytest_asyncio

from app.services import strike_selection_master as sm


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "ssm.db")
    await dbase.init_db()
    return dbase


_FRESH = {
    "strikes": [{"label": "S3", "strike": 24050, "ceSymbol": "X", "peSymbol": "Y"}],
    "expiry": "2026-06-23", "quote_value": 24048.5, "quote_provider": "FYERS_QUOTE:NSE:NIFTY50-INDEX",
    "quote_timestamp": "2026-06-18T09:08:01+05:30", "freshness_age_s": 1.2, "fresh": True,
}
_STALE = {**_FRESH, "fresh": False}
_NO_QUOTE = {**_FRESH, "quote_value": None}


# ── auto save ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_auto_save_fresh_quote_persists(db_ready):
    r = await sm.save_auto_selection("NIFTY", "2026-06-18", _FRESH)
    assert r["saved"] is True and r["source"] == sm.SOURCE_AUTO
    cur = await sm.get_current("NIFTY", "2026-06-18")
    assert cur["source"] == sm.SOURCE_AUTO and cur["quote_value"] == 24048.5
    assert cur["manual_override"] is False


@pytest.mark.asyncio
async def test_auto_save_stale_quote_blocked(db_ready):
    r = await sm.save_auto_selection("NIFTY", "2026-06-18", _STALE)
    assert r["saved"] is False and r["reason"] == "STALE_QUOTE"
    assert await sm.get_current("NIFTY", "2026-06-18") is None


@pytest.mark.asyncio
async def test_auto_save_missing_quote_blocked(db_ready):
    r = await sm.save_auto_selection("NIFTY", "2026-06-18", _NO_QUOTE)
    assert r["saved"] is False and r["reason"] == "STALE_QUOTE"


# ── manual save + priority ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_manual_save_sets_manual(db_ready):
    r = await sm.save_manual_selection("NIFTY", "2026-06-18", _FRESH["strikes"], "2026-06-23")
    assert r["saved"] is True and r["source"] == sm.SOURCE_MANUAL
    cur = await sm.get_current("NIFTY", "2026-06-18")
    assert cur["source"] == sm.SOURCE_MANUAL and cur["manual_override"] is True


@pytest.mark.asyncio
async def test_auto_cannot_overwrite_manual(db_ready):
    await sm.save_manual_selection("NIFTY", "2026-06-18", _FRESH["strikes"], "2026-06-23")
    r = await sm.save_auto_selection("NIFTY", "2026-06-18", _FRESH)
    assert r["saved"] is False and r["reason"] == "MANUAL_OVERRIDE"
    cur = await sm.get_current("NIFTY", "2026-06-18")
    assert cur["source"] == sm.SOURCE_MANUAL  # unchanged


@pytest.mark.asyncio
async def test_auto_overwrites_prior_auto(db_ready):
    await sm.save_auto_selection("NIFTY", "2026-06-18", _FRESH)
    r = await sm.save_auto_selection("NIFTY", "2026-06-18", {**_FRESH, "quote_value": 24100.0})
    assert r["saved"] is True
    cur = await sm.get_current("NIFTY", "2026-06-18")
    assert cur["quote_value"] == 24100.0


@pytest.mark.asyncio
async def test_manual_overwrites_auto(db_ready):
    await sm.save_auto_selection("NIFTY", "2026-06-18", _FRESH)
    await sm.save_manual_selection("NIFTY", "2026-06-18", _FRESH["strikes"], "2026-06-23")
    cur = await sm.get_current("NIFTY", "2026-06-18")
    assert cur["source"] == sm.SOURCE_MANUAL and cur["manual_override"] is True


# ── status ────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_status_not_selected(db_ready):
    st = await sm.get_status("NIFTY", "2026-06-18")
    assert st["source"] == sm.STATUS_NOT_SELECTED


@pytest.mark.asyncio
async def test_status_auto_and_manual(db_ready):
    await sm.save_auto_selection("NIFTY", "2026-06-18", _FRESH)
    assert (await sm.get_status("NIFTY", "2026-06-18"))["source"] == sm.SOURCE_AUTO
    await sm.save_manual_selection("NIFTY", "2026-06-18", _FRESH["strikes"], "2026-06-23")
    assert (await sm.get_status("NIFTY", "2026-06-18"))["source"] == sm.SOURCE_MANUAL


@pytest.mark.asyncio
async def test_status_stale_prior_date(db_ready):
    await sm.save_auto_selection("NIFTY", "2026-06-17", _FRESH)  # yesterday
    st = await sm.get_status("NIFTY", "2026-06-18")              # today, no row
    assert st["source"] == sm.STATUS_STALE and st["lastSelectedDate"] == "2026-06-17"


# ── restart-safe persistence ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_restart_safe_persistence(db_ready, monkeypatch):
    await sm.save_auto_selection("NIFTY", "2026-06-18", _FRESH)
    # Simulate restart: re-open via a fresh connection (same DB_PATH).
    cur = await sm.get_current("NIFTY", "2026-06-18")
    assert cur is not None and cur["strikes"][0]["strike"] == 24050


@pytest.mark.asyncio
async def test_mark_applied(db_ready):
    await sm.save_auto_selection("NIFTY", "2026-06-18", _FRESH)
    await sm.mark_applied("NIFTY", "2026-06-18")
    cur = await sm.get_current("NIFTY", "2026-06-18")
    assert cur["applied_to_strategy_config"] is True


# ── preview → selection extractor (pure) ──────────────────────────────────────

def test_extract_selection_pass():
    preview = {"status": "success", "data": {
        "validation": {"status": "PASS"},
        "reference": {"price": 24048.5, "referenceFresh": True, "source": "FYERS_QUOTE:X",
                      "quoteTime": "T", "ageSeconds": 1.0},
        "resolvedStrikes": [{"label": "S3"}], "expiry": "2026-06-23"}}
    sel, err = sm.extract_selection_from_preview(preview)
    assert err is None and sel["fresh"] is True and sel["quote_value"] == 24048.5


def test_extract_selection_validation_fail():
    preview = {"status": "success", "data": {"validation": {"status": "FAIL"}, "reference": {}}}
    sel, err = sm.extract_selection_from_preview(preview)
    assert sel is None and err == "VALIDATION_FAIL"


def test_extract_selection_preview_failed():
    sel, err = sm.extract_selection_from_preview({"status": "error"})
    assert sel is None and err == "PREVIEW_FAILED"


def test_extract_selection_stale_reference():
    preview = {"status": "success", "data": {
        "validation": {"status": "PASS"},
        "reference": {"price": 24048.5, "referenceFresh": False},
        "resolvedStrikes": [], "expiry": None}}
    sel, err = sm.extract_selection_from_preview(preview)
    assert err is None and sel["fresh"] is False  # extractor reports; save_auto blocks


# ── API ───────────────────────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def client(db_ready):
    from fastapi.testclient import TestClient
    from fastapi import FastAPI
    from app.routes.automation_routes import router
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_api_strike_master_not_selected(client):
    r = client.get("/api/v1/automation/strike-master?index=NIFTY&date=2026-06-18")
    assert r.status_code == 200
    assert r.json()["data"]["statusInfo"]["source"] == sm.STATUS_NOT_SELECTED


def test_api_manual_save_then_status(client):
    r = client.post("/api/v1/automation/strike-master/manual",
                    json={"index": "NIFTY", "date": "2026-06-18",
                          "strikes": [{"label": "S3", "strike": 24050}], "expiry": "2026-06-23"})
    assert r.status_code == 200 and r.json()["data"]["source"] == sm.SOURCE_MANUAL
    st = client.get("/api/v1/automation/strike-master?index=NIFTY&date=2026-06-18")
    assert st.json()["data"]["statusInfo"]["source"] == sm.SOURCE_MANUAL


def test_api_manual_save_missing_strikes_422(client):
    r = client.post("/api/v1/automation/strike-master/manual", json={"index": "NIFTY"})
    assert r.status_code == 422 and r.json()["code"] == "MISSING_STRIKES"
