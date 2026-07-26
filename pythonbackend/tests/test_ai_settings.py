"""PR-2 (M0) tests — AI settings store + settings API. Offline; no broker call;
no engine control; no LIVE enablement; no execution side effects.

Proves:
  - defaults match design §8.1-B exactly, EXCEPT masterEnabled, which defaults
    False (deployment-safety override, execution-plan §1.1/§10 — engine ships
    dark, operator flips it on after post-deploy verification);
  - every enum/range validator rejects out-of-bounds values;
  - the windowMin <= windowMax cross-field invariant (design §4.5's clamp is
    meaningless otherwise);
  - the phase2MaxRerunsPerDay <= 3 hard ceiling (design §11-R12);
  - a genuine partial PUT preserves previously-persisted fields (a deliberate
    improvement over the automation_settings precedent — see module docstring
    in app/services/ai_settings.py);
  - restart-safety (reload from disk) and corrupt-file fallback;
  - GET/PUT round-trip through the FastAPI router, PUT rejecting invalid input
    with 422.
"""
from __future__ import annotations

import pytest
import pytest_asyncio

from app.services import ai_settings as ais


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    # Point the store at a temp dir so tests never touch real data/.
    monkeypatch.setattr(ais, "_path", lambda: tmp_path / "ai_settings.json")
    yield


# ── defaults (design §8.1-B) ─────────────────────────────────────────────────

def test_defaults_when_missing():
    s = ais.load_settings()
    assert s["masterEnabled"] is False  # deployment-safety override, NOT design's ON
    assert s["phase1Enabled"] is True
    assert s["phase2Enabled"] is True
    assert s["storeHistoryEnabled"] is True
    assert s["retentionDays"] == 180
    assert s["compareVsActualEnabled"] is True
    assert s["compareVsExecutedEnabled"] is True
    assert s["atmWindowMode"] == "STATIC"
    assert s["windowK"] == 1.5
    assert s["windowMin"] == 8
    assert s["windowMax"] == 25
    assert s["phase2BaselineTime"] == "09:18"
    assert s["phase2EventRerunsEnabled"] is True
    assert s["phase2MaxRerunsPerDay"] == 3
    assert s["timelineRescoresEnabled"] is True
    assert s["modelTier"] == "BALANCED"
    assert s["indices"] == ["NIFTY"]
    assert s["confidenceDisplayFloor"] == 0.0


def test_defaults_are_internally_valid():
    # DEFAULTS must pass its own validator (sanity guard against future edits).
    assert ais.validate_settings(dict(ais.DEFAULTS)) == ais.DEFAULTS


# ── boolean flags ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("key", list(ais._BOOL_KEYS))
def test_bool_keys_reject_non_bool(key):
    with pytest.raises(ValueError):
        ais.save_settings({key: "yes"})


@pytest.mark.parametrize("key", list(ais._BOOL_KEYS))
def test_bool_keys_accept_bool(key):
    saved = ais.save_settings({key: False})
    assert saved[key] is False


# ── enums ─────────────────────────────────────────────────────────────────────

def test_atm_window_mode_valid_and_normalized():
    assert ais.save_settings({"atmWindowMode": "adaptive_em"})["atmWindowMode"] == "ADAPTIVE_EM"


def test_atm_window_mode_rejects_unknown():
    with pytest.raises(ValueError):
        ais.save_settings({"atmWindowMode": "DYNAMIC"})


def test_phase2_baseline_time_only_two_values():
    assert ais.save_settings({"phase2BaselineTime": "09:21"})["phase2BaselineTime"] == "09:21"
    with pytest.raises(ValueError):
        ais.save_settings({"phase2BaselineTime": "09:20"})


def test_model_tier_valid_and_normalized():
    assert ais.save_settings({"modelTier": "economy"})["modelTier"] == "ECONOMY"


def test_model_tier_rejects_unknown():
    with pytest.raises(ValueError):
        ais.save_settings({"modelTier": "PREMIUM"})


# ── indices ───────────────────────────────────────────────────────────────────

def test_indices_valid_and_normalized():
    saved = ais.save_settings({"indices": ["nifty", "banknifty", "nifty"]})
    assert saved["indices"] == ["NIFTY", "BANKNIFTY"]  # normalized + de-duped


def test_indices_rejects_empty_list():
    with pytest.raises(ValueError):
        ais.save_settings({"indices": []})


def test_indices_rejects_unknown_member():
    with pytest.raises(ValueError):
        ais.save_settings({"indices": ["NIFTY", "DOWJONES"]})


def test_indices_rejects_non_list():
    with pytest.raises(ValueError):
        ais.save_settings({"indices": "NIFTY"})


# ── numeric ranges ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("val", [0, -1, 3651, "180", True])
def test_retention_days_rejects_out_of_range_or_wrong_type(val):
    with pytest.raises(ValueError):
        ais.save_settings({"retentionDays": val})


def test_retention_days_accepts_boundary_values():
    assert ais.save_settings({"retentionDays": 1})["retentionDays"] == 1
    assert ais.save_settings({"retentionDays": 3650})["retentionDays"] == 3650


@pytest.mark.parametrize("val", [0, -0.5, 10.1, "1.5"])
def test_window_k_rejects_out_of_range_or_wrong_type(val):
    with pytest.raises(ValueError):
        ais.save_settings({"windowK": val})


def test_window_k_accepts_int_and_coerces_to_float():
    assert ais.save_settings({"windowK": 2})["windowK"] == 2.0


@pytest.mark.parametrize("key", ["windowMin", "windowMax"])
@pytest.mark.parametrize("val", [0, 101, "8", True])
def test_window_bounds_reject_out_of_range_or_wrong_type(key, val):
    with pytest.raises(ValueError):
        ais.save_settings({key: val})


def test_window_min_must_not_exceed_window_max():
    """design §4.5: clamp(half_width_strikes, min=8, max=25) is meaningless if
    min > max is allowed to persist."""
    with pytest.raises(ValueError):
        ais.save_settings({"windowMin": 30, "windowMax": 25})


def test_window_min_max_boundary_equal_is_allowed():
    saved = ais.save_settings({"windowMin": 15, "windowMax": 15})
    assert saved["windowMin"] == saved["windowMax"] == 15


def test_window_min_violates_invariant_against_previously_persisted_max():
    """Cross-field validation must see PERSISTED state, not just this payload —
    otherwise a two-step partial update could silently create min > max."""
    ais.save_settings({"windowMax": 10})
    with pytest.raises(ValueError):
        ais.save_settings({"windowMin": 15})
    # the invalid partial update must not have been persisted
    assert ais.load_settings()["windowMin"] == 8  # untouched, still default


@pytest.mark.parametrize("val", [0, 4, "3", True])
def test_phase2_max_reruns_rejects_out_of_range_or_wrong_type(val):
    with pytest.raises(ValueError):
        ais.save_settings({"phase2MaxRerunsPerDay": val})


def test_phase2_max_reruns_accepts_up_to_hard_ceiling():
    assert ais.save_settings({"phase2MaxRerunsPerDay": 3})["phase2MaxRerunsPerDay"] == 3
    assert ais.save_settings({"phase2MaxRerunsPerDay": 1})["phase2MaxRerunsPerDay"] == 1


@pytest.mark.parametrize("val", [-0.01, 1.01, "0.5"])
def test_confidence_floor_rejects_out_of_range_or_wrong_type(val):
    with pytest.raises(ValueError):
        ais.save_settings({"confidenceDisplayFloor": val})


def test_confidence_floor_accepts_boundary_values():
    assert ais.save_settings({"confidenceDisplayFloor": 0})["confidenceDisplayFloor"] == 0.0
    assert ais.save_settings({"confidenceDisplayFloor": 1})["confidenceDisplayFloor"] == 1.0


# ── unknown keys / persistence / restart-safety ──────────────────────────────

def test_unknown_keys_dropped():
    saved = ais.save_settings({"retentionDays": 90, "bogus": 1})
    assert "bogus" not in saved
    assert saved["retentionDays"] == 90


def test_save_then_load_roundtrip():
    ais.save_settings({"masterEnabled": True, "phase1Enabled": False,
                       "modelTier": "economy", "indices": ["banknifty"]})
    s = ais.load_settings()  # simulates restart (fresh read from disk)
    assert s["masterEnabled"] is True
    assert s["phase1Enabled"] is False
    assert s["modelTier"] == "ECONOMY"
    assert s["indices"] == ["BANKNIFTY"]


def test_partial_put_preserves_previously_persisted_fields():
    """The key behavioral improvement over the automation_settings precedent:
    a genuine partial update must not silently reset unrelated fields back to
    DEFAULTS (see app/services/ai_settings.py::save_settings docstring)."""
    ais.save_settings({"masterEnabled": True, "retentionDays": 90})
    ais.save_settings({"modelTier": "economy"})  # touches only modelTier
    s = ais.load_settings()
    assert s["masterEnabled"] is True       # preserved from step 1
    assert s["retentionDays"] == 90         # preserved from step 1
    assert s["modelTier"] == "ECONOMY"      # set in step 2


def test_corrupt_file_falls_back_to_defaults(tmp_path):
    ais._path().write_text("{not json", encoding="utf-8")
    s = ais.load_settings()
    assert s == ais.DEFAULTS


def test_corrupt_single_field_falls_back_for_that_field_only(tmp_path):
    import json
    good = dict(ais.DEFAULTS)
    good["retentionDays"] = 45
    good["modelTier"] = "NONSENSE"  # hand-edited to an invalid value
    ais._path().write_text(json.dumps(good), encoding="utf-8")
    s = ais.load_settings()
    assert s["retentionDays"] == 45          # good field preserved
    assert s["modelTier"] == "BALANCED"      # bad field falls back to default


# ── API ───────────────────────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr(ais, "_path", lambda: tmp_path / "ai_settings_api.json")
    from fastapi.testclient import TestClient
    from app.routes.ai_intel_routes import router
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_get_settings_defaults(client):
    r = client.get("/api/v1/ai-intel/settings")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["masterEnabled"] is False
    assert d["indices"] == ["NIFTY"]


def test_put_settings_valid(client):
    r = client.put("/api/v1/ai-intel/settings", json={"masterEnabled": True})
    assert r.status_code == 200
    assert r.json()["data"]["masterEnabled"] is True
    # persisted
    assert client.get("/api/v1/ai-intel/settings").json()["data"]["masterEnabled"] is True


def test_put_settings_invalid_422(client):
    r = client.put("/api/v1/ai-intel/settings", json={"modelTier": "PREMIUM"})
    assert r.status_code == 422
    assert r.json()["code"] == "INVALID_AI_SETTINGS"
    # rejected value must not have been persisted
    assert client.get("/api/v1/ai-intel/settings").json()["data"]["modelTier"] == "BALANCED"


def test_put_settings_partial_preserves_other_fields_via_api(client):
    client.put("/api/v1/ai-intel/settings", json={"retentionDays": 90})
    client.put("/api/v1/ai-intel/settings", json={"phase1Enabled": False})
    d = client.get("/api/v1/ai-intel/settings").json()["data"]
    assert d["retentionDays"] == 90
    assert d["phase1Enabled"] is False
