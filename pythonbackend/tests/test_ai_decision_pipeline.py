"""AI Decision Engine Phase 4 — pipeline, persistence, API, LLM isolation.

Pins: idempotent additive columns; insert/update/serialize round-trip of
premium_forecast_json + decision_json; the phases hook is fail-open (any
internal failure ⇒ {} ⇒ prediction persists without the new fields); the
forecast/decision modules are provably LLM-free (AST import scan).
"""

import ast
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

REPO_PB = Path(__file__).resolve().parents[1]


# ── LLM isolation (I2): no llm imports anywhere in the new modules ──────────


@pytest.mark.parametrize("module_path", [
    "app/ai_intel/contracts.py",
    "app/ai_intel/forecast/greeks.py",
    "app/ai_intel/forecast/premium_forecast.py",
    "app/ai_intel/decision/decision_engine.py",
])
def test_no_llm_imports(module_path):
    tree = ast.parse((REPO_PB / module_path).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        for name in names:
            assert ".llm" not in name and not name.startswith("llm"), \
                f"{module_path} imports LLM module {name!r} — forbidden (no-LLM invariant)"


def test_hook_receives_only_rules_output():
    """The phases hook signature takes rules_output + calibration scalars —
    nothing produced by the LLM can reach the Decision Engine."""
    import inspect
    from app.ai_intel.phases import _build_forecast_and_decision
    params = set(inspect.signature(_build_forecast_and_decision).parameters)
    assert params == {"pack", "rules_output", "calibrated_confidence",
                      "calibration_source", "indicative_open", "opening_atm"}


# ── The fail-open hook ──────────────────────────────────────────────────────


def _pack():
    return {
        "chain": {"atmStrike": 24450.0, "spotPrice": 24450.0, "daysToExpiry": 3.0,
                  "atmIv": {"ceIv": 14.2, "peIv": 13.8, "atmIv": 14.0},
                  "ivRank": {"value": 42.0, "source": "HISTORY"},
                  "atmStraddlePrice": 380.0},
        "price": {"prevDay": {"close": 24450.0},
                  "gapHistory": [{"gapPts": 10.0}, {"gapPts": -20.0}],
                  "atrContext": {"atr": 80.0}},
        "regime": {"priceRegime": "SIDEWAYS"},
        "dataQuality": {"missingComponents": []},
    }


RULES = {
    "direction": "UP", "confidence_raw": 0.78, "direction_score": 0.56,
    "direction_components": {"pcrSignal": 1.0}, "strategy_rec": "directional CE",
    "iv_state": "MID", "entry_window": "09:15-09:25",
    "risk_json": {"invalidationLevel": 24400.0},
    "strikes_json": [],
}


def test_hook_happy_path_returns_both_fields():
    from app.ai_intel.phases import _build_forecast_and_decision
    out = _build_forecast_and_decision(
        pack=_pack(), rules_output=RULES,
        calibrated_confidence=0.82, calibration_source="BINNED",
        indicative_open=24512.0, opening_atm=24500.0,
    )
    assert set(out) == {"premium_forecast_json", "decision_json"}
    assert out["premium_forecast_json"]["anchorSource"] == "ATM_FROM_STRIKE_MASTER"
    assert out["decision_json"]["strategyDisplay"] in (
        "BUY STRADDLE", "SELL STRADDLE", "BUY CE", "BUY PE", "NO TRADE")
    # Traceability: the audit chain is embedded.
    assert "confidenceComponents" in out["decision_json"]["audit"]


def test_hook_fail_open_on_unusable_forecast():
    """Missing IV ⇒ forecast None ⇒ {} — the prediction persists unchanged."""
    from app.ai_intel.phases import _build_forecast_and_decision
    pack = _pack()
    pack["chain"]["atmIv"] = {"ceIv": None, "peIv": None, "atmIv": None}
    out = _build_forecast_and_decision(
        pack=pack, rules_output=RULES,
        calibrated_confidence=0.82, calibration_source="BINNED",
        indicative_open=24512.0, opening_atm=24500.0,
    )
    assert out == {}


def test_hook_fail_open_on_exception():
    """A malformed pack (exception inside) must return {}, never raise."""
    from app.ai_intel.phases import _build_forecast_and_decision
    out = _build_forecast_and_decision(
        pack={"chain": "NOT_A_DICT"}, rules_output=RULES,
        calibrated_confidence=0.82, calibration_source="BINNED",
        indicative_open=24512.0, opening_atm=24500.0,
    )
    assert out == {}


def test_median_strike():
    from app.ai_intel.phases import _median_strike
    assert _median_strike([24350.0, 24400.0, 24450.0, 24500.0, 24600.0]) == 24450.0
    assert _median_strike([24500.0, 24350.0, 24450.0, 24600.0, 24400.0]) == 24450.0  # order-proof
    assert _median_strike(None) is None
    assert _median_strike([24450.0]) is None


# ── Persistence round-trip (idempotent schema + DAO whitelists) ─────────────


@pytest.mark.asyncio
async def test_schema_and_persistence_round_trip(monkeypatch, tmp_path):
    import db.ai_models as m
    import db.database as dbase

    db_path = tmp_path / "ai_pipeline_test.db"
    monkeypatch.setattr(dbase, "DB_PATH", db_path)

    import aiosqlite

    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        await m.apply_ai_schema(db)
        await m.apply_ai_schema(db)  # idempotent double-apply
        await db.commit()
        cur = await db.execute("PRAGMA table_info(ai_predictions)")
        cols = {row[1] for row in await cur.fetchall()}
    assert {"premium_forecast_json", "decision_json"} <= cols

    prediction_id = await m.insert_prediction({
        "trading_date": "2026-07-30", "index_name": "NIFTY", "phase": 1,
        "run_seq": 1, "trigger_type": "SCHEDULED", "direction": "UP",
        "confidence_raw": 0.78, "prompt_version": "p1@v1",
    })
    await m.update_prediction_fields(prediction_id, {
        "premium_forecast_json": {"premiumOutlook": "EXPANSION", "forecastConfidence": 0.76},
        "decision_json": {"strategyDisplay": "BUY STRADDLE", "decisionConfidence": 0.833},
    })

    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT premium_forecast_json, decision_json FROM ai_predictions WHERE id = ?",
            (prediction_id,),
        )
        row = dict(await cur.fetchone())
    assert json.loads(row["premium_forecast_json"])["premiumOutlook"] == "EXPANSION"
    assert json.loads(row["decision_json"])["strategyDisplay"] == "BUY STRADDLE"


# ── API serialization (additive keys) ───────────────────────────────────────


def test_serialize_prediction_includes_new_keys():
    from app.routes.ai_intel_routes import _serialize_prediction
    row = {
        "id": 1, "trading_date": "2026-07-30", "index_name": "NIFTY", "phase": 1,
        "run_seq": 1, "status": "READY", "is_latest": 1, "direction": "UP",
        "premium_forecast_json": json.dumps({"premiumOutlook": "EXPANSION"}),
        "decision_json": json.dumps({"strategyDisplay": "BUY STRADDLE",
                                     "derivedFrom": {"modelAgreement": "HIGH"}}),
    }
    out = _serialize_prediction(row)
    assert out["premiumForecast"] == {"premiumOutlook": "EXPANSION"}
    assert out["decision"]["strategyDisplay"] == "BUY STRADDLE"
    assert out["decision"]["derivedFrom"]["modelAgreement"] == "HIGH"


def test_serialize_prediction_none_on_pre_feature_rows():
    from app.routes.ai_intel_routes import _serialize_prediction
    out = _serialize_prediction({"id": 1, "direction": "UP"})
    assert out["premiumForecast"] is None
    assert out["decision"] is None
