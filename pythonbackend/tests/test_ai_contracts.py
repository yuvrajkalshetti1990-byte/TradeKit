"""AI Decision Engine Phase 1 — typed contracts (app/ai_intel/contracts.py).

Pins: adapter fidelity over the EXISTING rules output; PremiumForecastResult
cannot express a recommendation; AIRecommendationResult performs ZERO
computation (every number is a verbatim copy of DecisionScore/input values);
friendly names only; band boundaries; embedded audit round-trip; the plan's
§4.4 worked example presents as 83% (HIGH).
"""

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ai_intel.contracts import (  # noqa: E402
    STRATEGIES,
    STRATEGY_DISPLAY_NAMES,
    AIRecommendationResult,
    DecisionScore,
    MarketAnalysisResult,
    PremiumForecastResult,
    agreement_band,
    confidence_band,
    risk_band,
    suitability_band,
)

# ── Fixtures ────────────────────────────────────────────────────────────────

RULES_OUTPUT = {
    "direction": "UP",
    "confidence_raw": 0.78,
    "direction_score": 0.56,
    "direction_components": {"maxPainPull": 0.4, "pcrSignal": 1.0, "regimeSignal": 0.3},
    "direction_reason": None,
    "strategy_rec": "directional CE",
    "iv_state": "MID",
    "strategy_reason": "trend day",
    "strikes_json": [],
    "entry_window": "09:15-09:25",
    "risk_json": {"invalidationLevel": 24310.0},
}

FACTORS = [{"label": "PCR", "verdict": "BULLISH", "displayValue": "1.31", "agree": True}]


def _ma(confidence=0.82) -> MarketAnalysisResult:
    return MarketAnalysisResult.from_rules_output(
        RULES_OUTPUT, calibrated_confidence=confidence,
        calibration_source="BINNED", factors=FACTORS,
    )


def _pf(confidence=0.76, outlook="EXPANSION") -> PremiumForecastResult:
    return PremiumForecastResult(
        expected_spot_open=24512.0, spot_source="PREOPEN_INDICATIVE",
        anchor_strike=24500.0, anchor_source="ATM_FROM_STRIKE_MASTER",
        expected_ce_premium=205.1, expected_pe_premium=182.4,
        expected_combined_premium=387.5, reference_combined_premium=380.0,
        premium_change_pts=7.5, premium_change_pct=1.97,
        premium_outlook=outlook, forecast_confidence=confidence,
        drivers={"gap_pts": 62.0, "delta_effect_pts": 3.1, "gamma_effect_pts": 1.4,
                 "theta_effect_pts": -4.2, "vega_effect_pts": 0.0,
                 "iv_used_ce": 14.2, "iv_used_pe": 13.8, "dte_used": 3},
        confidence_components={"cSpot": 1.0, "cIv": 1.0, "cData": 1.0, "cHist": 0.7,
                               "weights": {"wSpot": 0.4, "wIv": 0.25, "wData": 0.2, "wHist": 0.15}},
        data_flags=[],
    )


def _ds(final=0.833, winner="BUY_STRADDLE") -> DecisionScore:
    scores = {
        s: {"total": 0.2, "dirFit": 0.1, "premFit": 0.05, "agreementTerm": 0.1, "riskPenalty": 0.05}
        for s in STRATEGIES
    }
    scores[winner] = {"total": 0.71, "dirFit": 0.287, "premFit": 0.228,
                      "agreementTerm": 0.166, "riskPenalty": 0.0}
    return DecisionScore(
        strategy_scores=scores, winner=winner,
        agreement_score=0.83, suitability_score=0.5, risk_score=0.0,
        triggered_risk_factors=[],
        confidence_components={"maConfidence": 0.82, "pfConfidence": 0.76,
                               "weightedBase": 0.793, "agreementMultiplier": 1.05,
                               "suitabilityMultiplier": 1.0, "final": final},
    )


# ── MarketAnalysisResult adapter fidelity ───────────────────────────────────


def test_ma_adapter_maps_every_field():
    ma = _ma()
    assert ma.direction == "UP"
    assert ma.confidence == 0.82 and ma.confidence_source == "BINNED"
    assert ma.direction_score == 0.56
    assert ma.components["pcrSignal"] == 1.0
    assert ma.iv_state == "MID"
    assert ma.legacy_posture == "directional CE"
    assert ma.factors == FACTORS
    assert ma.entry_window == "09:15-09:25"
    assert ma.invalidation_level == 24310.0


def test_ma_adapter_raw_fallback():
    ma = MarketAnalysisResult.from_rules_output(RULES_OUTPUT)
    assert ma.confidence == 0.78 and ma.confidence_source == "RAW"


def test_ma_to_dict_camel_case():
    d = _ma().to_dict()
    assert d["confidenceSource"] == "BINNED" and d["legacyPosture"] == "directional CE"


# ── PremiumForecastResult cannot recommend ──────────────────────────────────


def test_pf_has_no_recommendation_vocabulary():
    """No key (at any depth) may contain strategy/recommend/buy/sell — the
    analytical model is unable to express a recommendation by construction."""
    blob = json.dumps(_pf().to_dict()).lower()
    for token in ("strategy", "recommend", '"buy', '"sell'):
        assert token not in blob, f"forbidden token {token!r} in PremiumForecastResult"


def test_pf_round_trip_fields():
    d = _pf().to_dict()
    assert d["anchorStrike"] == 24500.0
    assert d["anchorSource"] == "ATM_FROM_STRIKE_MASTER"
    assert d["premiumOutlook"] == "EXPANSION"
    assert d["confidenceComponents"]["weights"]["wSpot"] == 0.4
    assert d["paramsVersion"] == "forecast@1"


# ── Bands (display contract) ────────────────────────────────────────────────


@pytest.mark.parametrize("v,band", [(0.75, "HIGH"), (0.7499, "MEDIUM"), (0.55, "MEDIUM"), (0.5499, "LOW")])
def test_confidence_bands(v, band):
    assert confidence_band(v) == band


@pytest.mark.parametrize("v,band", [(0.75, "HIGH"), (0.5, "MEDIUM"), (0.49, "LOW")])
def test_agreement_bands(v, band):
    assert agreement_band(v) == band


@pytest.mark.parametrize("n,band", [(0, "LOW"), (1, "MEDIUM"), (2, "MEDIUM"), (3, "HIGH")])
def test_risk_bands(n, band):
    assert risk_band(n) == band


@pytest.mark.parametrize("v,band", [(0.6, "HIGH"), (0.35, "MEDIUM"), (0.34, "LOW")])
def test_suitability_bands(v, band):
    assert suitability_band(v) == band


# ── AIRecommendationResult: presentation-only, zero computation ─────────────


def test_worked_example_presents_83_high():
    """The plan's §4.4 worked example: 0.82/0.76 → ×1.05 → 0.833 → 83% (HIGH)."""
    rec = AIRecommendationResult.from_decision_score(_ds(), _ma(), _pf())
    assert rec.strategy_display == "BUY STRADDLE"
    assert rec.decision_confidence == pytest.approx(0.833)
    assert rec.confidence_band == "HIGH"
    assert rec.derived_from == {
        "marketAnalysisConfidence": 0.82,
        "premiumForecastConfidence": 0.76,
        "modelAgreement": "HIGH",
        "riskAssessment": "LOW",
        "strategySuitability": "MEDIUM",
    }
    assert "BUY STRADDLE achieved the highest deterministic score" in rec.reason
    assert "(82%)" in rec.reason and "(76%)" in rec.reason


def test_every_number_copied_verbatim():
    """Zero-computation proof: each presented number equals its DecisionScore/
    input source exactly."""
    ds, ma, pf = _ds(), _ma(), _pf()
    rec = AIRecommendationResult.from_decision_score(ds, ma, pf)
    assert rec.decision_confidence == round(ds.confidence_components["final"], 4)
    assert rec.derived_from["marketAnalysisConfidence"] == ma.confidence
    assert rec.derived_from["premiumForecastConfidence"] == pf.forecast_confidence
    assert rec.audit == ds.to_dict()  # full embedded audit
    ranked_totals = [r["total"] for r in rec.scores]
    assert ranked_totals == sorted(ranked_totals, reverse=True)
    assert {r["strategy"] for r in rec.scores} == set(STRATEGIES)
    winner_row = rec.scores[0]
    assert winner_row["strategy"] == ds.winner
    assert winner_row["total"] == ds.strategy_scores[ds.winner]["total"]


def test_panel_shows_friendly_names_only():
    """Review Q1: no internal enums / legacy posture names in display fields."""
    rec = AIRecommendationResult.from_decision_score(_ds(), _ma(), _pf())
    assert rec.strategy_display in STRATEGY_DISPLAY_NAMES.values()
    assert "_" not in rec.strategy_display
    assert not re.search(r"short-straddle|directional|stay-out", rec.reason)
    for row in rec.scores:
        assert row["display"] in STRATEGY_DISPLAY_NAMES.values()


def test_universe_is_exactly_five():
    assert STRATEGIES == ("BUY_STRADDLE", "SELL_STRADDLE", "BUY_CE", "BUY_PE", "NO_TRADE")
    assert "SELL_STRANGLE_LIGHT" not in STRATEGIES


def test_decision_factors_traceable():
    rec = AIRecommendationResult.from_decision_score(_ds(), _ma(), _pf())
    labels = [f["label"] for f in rec.decision_factors]
    assert labels == ["Direction Fit", "Premium Outlook Fit", "Model Agreement", "Risk Penalty"]
    ds = _ds()
    assert rec.decision_factors[0]["contribution"] == ds.strategy_scores[ds.winner]["dirFit"]
