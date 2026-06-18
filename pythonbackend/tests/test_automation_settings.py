"""Phase A — automation settings store + API. Offline; no broker call; no engine
control; no LIVE enablement. Validates defaults, HH:mm validation, persistence,
and restart-safety (reload from disk).
"""
from __future__ import annotations

import pytest
import pytest_asyncio

from app.services import automation_settings as au


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    # Point the store at a temp dir so tests never touch real data/.
    monkeypatch.setattr(au, "_path", lambda: tmp_path / "automation_settings.json")
    yield


# ── defaults ──────────────────────────────────────────────────────────────────

def test_defaults_when_missing():
    s = au.load_settings()
    assert s["autoStartPaperEngineEnabled"] is True
    assert s["autoStartPaperEngineTimeIst"] == "09:01"
    assert s["autoStrikeSelectionEnabled"] is True
    assert s["autoStrikeSelectionTimeIst"] == "09:08"
    assert s["autoStrikeSelectionSource"] == "LIVE_QUOTE"
    assert s["autoStrikeManualOverrideAllowed"] is True
    assert s["defaultIndex"] == "NIFTY"


# ── time validation ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("t", ["09:01", "09:08", "00:00", "23:59", "14:30"])
def test_valid_times(t):
    assert au.is_valid_time(t) is True


@pytest.mark.parametrize("t", ["9:01", "24:00", "09:60", "0901", "9.1", "", "09:1", "25:10", None, 901])
def test_invalid_times(t):
    assert au.is_valid_time(t) is False


def test_save_rejects_invalid_time():
    with pytest.raises(ValueError):
        au.save_settings({"autoStartPaperEngineTimeIst": "9.1"})


def test_save_rejects_invalid_source():
    with pytest.raises(ValueError):
        au.save_settings({"autoStrikeSelectionSource": "CACHED"})


def test_save_rejects_invalid_index():
    with pytest.raises(ValueError):
        au.save_settings({"defaultIndex": "DOWJONES"})


def test_save_rejects_non_bool_flag():
    with pytest.raises(ValueError):
        au.save_settings({"autoStartPaperEngineEnabled": "yes"})


# ── persistence / restart-safety ──────────────────────────────────────────────

def test_save_then_load_roundtrip():
    au.save_settings({"autoStartPaperEngineEnabled": False,
                      "autoStartPaperEngineTimeIst": "09:05",
                      "autoStrikeSelectionTimeIst": "09:10",
                      "defaultIndex": "banknifty"})
    s = au.load_settings()  # simulates restart (fresh read from disk)
    assert s["autoStartPaperEngineEnabled"] is False
    assert s["autoStartPaperEngineTimeIst"] == "09:05"
    assert s["autoStrikeSelectionTimeIst"] == "09:10"
    assert s["defaultIndex"] == "BANKNIFTY"  # normalized upper


def test_unknown_keys_dropped():
    saved = au.save_settings({"autoStartPaperEngineTimeIst": "09:02", "bogus": 1})
    assert "bogus" not in saved
    assert saved["autoStartPaperEngineTimeIst"] == "09:02"


def test_corrupt_file_falls_back_to_defaults(tmp_path):
    au._path().write_text("{not json", encoding="utf-8")
    s = au.load_settings()
    assert s == au.DEFAULTS


# ── API ───────────────────────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    # /status now reads the Strike Selection Master, so the DB must exist.
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "auto_api.db")
    await dbase.init_db()
    from fastapi.testclient import TestClient
    from app.routes.automation_routes import router
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_get_settings_defaults(client):
    r = client.get("/api/v1/automation/settings")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["autoStartPaperEngineTimeIst"] == "09:01"
    assert d["autoStrikeSelectionTimeIst"] == "09:08"


def test_put_settings_valid(client):
    r = client.put("/api/v1/automation/settings",
                   json={"autoStartPaperEngineTimeIst": "09:03"})
    assert r.status_code == 200
    assert r.json()["data"]["autoStartPaperEngineTimeIst"] == "09:03"
    # persisted
    assert client.get("/api/v1/automation/settings").json()["data"]["autoStartPaperEngineTimeIst"] == "09:03"


def test_put_settings_invalid_time_422(client):
    r = client.put("/api/v1/automation/settings",
                   json={"autoStartPaperEngineTimeIst": "9.1"})
    assert r.status_code == 422
    assert r.json()["code"] == "INVALID_AUTOMATION_SETTINGS"


def test_status_phase_a_placeholders(client):
    r = client.get("/api/v1/automation/status")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["autoStartEnabled"] is True
    assert d["autoStartTimeIst"] == "09:01"
    assert d["autoStrikeTimeIst"] == "09:08"
    assert d["schedulerWired"] is False
    assert d["strikeSelectionSource"] == "NOT_SELECTED"
