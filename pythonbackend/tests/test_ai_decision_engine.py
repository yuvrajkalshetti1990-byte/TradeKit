"""AI Decision Engine Phase 3 — compute_decision_score (§4).

Pins: matrix-driven scoring with every term recorded; §4.3 agreement math;
§4.4 confidence chain reproduced independently; NO_TRADE floor + forced
abstention; risk-factor detection incl. skipped-when-inputs-absent; per-
strategy risk sensitivity; determinism; end-to-end presentation via
AIRecommendationResult (zero recomputation).
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ai_intel.contracts import (  # noqa: E402
    STRATEGIES,
    AIRecommendationResult,
    MarketAnalysisResult,
    PremiumForecastResult,
    agreement_band,
)
from app.ai_intel.decision.decision_engine import (  # noqa: E402
    _DEFAULTS,
    compute_decision_score,
)

RULES = {
    "direction": "UP", "confidence_raw": 0.78, "direction_score": 0.56,
    "direction_components": {"maxPainPull": 0.4, "pcrSignal": 1.0, "regimeSignal": 0.3},
    "strategy_rec": "directional CE", "iv_state": "MID",
    "entry_window": "09:15-09:25", "risk_json": {"invalidationLevel": 24400.0},
}


def _ma(direction="UP", confidence=0.82):
    rules = dict(RULES, direction=direction)
    return MarketAnalysisResult.from_rules_output(
        rules, calibrated_confidence=confidence, calibration_source="BINNED")


def _pf(outlook="EXPANSION", confidence=0.76, flags=(), gap=62.0, spot=24512.0):
    return PremiumForecastResult(
        expected_spot_open=spot, spot_source="PREOPEN_INDICATIVE",
        anchor_strike=24500.0, anchor_source="ATM_FROM_STRIKE_MASTER",
        expected_ce_premium=205.1, expected_pe_premium=182.4,
        expected_combined_premium=387.5, reference_combined_premium=380.0,
        premium_change_pts=7.5, premium_change_pct=1.97,
        premium_outlook=outlook, forecast_confidence=confidence,
        drivers={"gap_pts": gap}, confidence_components={"cData": 1.0},
        data_flags=list(flags),
    )


# ── §4.2 scoring ────────────────────────────────────────────────────────────


def test_every_strategy_scored_with_all_terms():
    ds = compute_decision_score(_ma(), _pf())
    assert set(ds.strategy_scores) == set(STRATEGIES)
    for terms in ds.strategy_scores.values():
        assert {"total", "dirFit", "premFit", "agreementTerm", "riskPenalty"} <= set(terms)


def test_score_formula_reproduced_independently():
    """total == w·terms exactly, for every strategy (no hidden adjustments)."""
    ds = compute_decision_score(_ma(), _pf())
    w = _DEFAULTS["weights"]
    for s, t in ds.strategy_scores.items():
        if s == "NO_TRADE":
            assert t["total"] == _DEFAULTS["noTradeFloor"]
            continue
        expected = (w["wDir"] * t["dirFit"] + w["wPrem"] * t["premFit"]
                    + t["agreementTerm"] - w["wRisk"] * t["riskPenalty"])
        assert t["total"] == pytest.approx(expected, abs=1e-3)


def test_up_expansion_selects_buy_ce():
    """Confident UP + EXPANSION: directional CE outscores straddles by matrix."""
    ds = compute_decision_score(_ma("UP"), _pf("EXPANSION"))
    assert ds.winner == "BUY_CE"


def test_flat_contraction_selects_sell_straddle():
    ds = compute_decision_score(_ma("FLAT"), _pf("CONTRACTION"))
    assert ds.winner == "SELL_STRADDLE"


def test_flat_expansion_selects_buy_straddle():
    """The brief's flagship scenario: quiet directional read + premium
    expansion forecast → BUY STRADDLE."""
    ds = compute_decision_score(_ma("FLAT", 0.55), _pf("EXPANSION", 0.76))
    assert ds.winner == "BUY_STRADDLE"


def test_down_selects_buy_pe():
    ds = compute_decision_score(_ma("DOWN"), _pf("NEUTRAL"))
    assert ds.winner == "BUY_PE"


# ── NO_TRADE behavior ───────────────────────────────────────────────────────


def test_no_trade_forced_when_ma_abstains():
    ds = compute_decision_score(_ma("NO_TRADE", 0.0), _pf("NEUTRAL"))
    assert ds.winner == "NO_TRADE"


def test_no_trade_floor_wins_on_weak_signals():
    """Low confidence everywhere: nothing beats doing nothing."""
    ds = compute_decision_score(_ma("FLAT", 0.2), _pf("NEUTRAL", 0.3))
    assert ds.winner == "NO_TRADE"
    assert ds.strategy_scores["NO_TRADE"]["total"] == _DEFAULTS["noTradeFloor"]


# ── §4.3 agreement ──────────────────────────────────────────────────────────


def test_agreement_high_when_stances_align():
    ds = compute_decision_score(_ma("UP", 0.82), _pf("EXPANSION", 0.76))
    proximity = 0.76 / 0.82
    assert ds.agreement_score == pytest.approx(1.0 * proximity, abs=1e-3)
    assert agreement_band(ds.agreement_score) == "HIGH"


def test_agreement_low_when_stances_oppose():
    """Confident FLAT (contraction stance) vs EXPANSION forecast → 0."""
    ds = compute_decision_score(_ma("FLAT", 0.82), _pf("EXPANSION", 0.76))
    assert ds.agreement_score == 0.0
    assert agreement_band(ds.agreement_score) == "LOW"


def test_agreement_neutral_when_ma_below_stance_threshold():
    ds = compute_decision_score(_ma("UP", 0.55), _pf("EXPANSION", 0.76))
    # stance_MA=0 vs stance_PF=+1 → raw 0.5, scaled by 0.55/0.76
    assert ds.agreement_score == pytest.approx(0.5 * (0.55 / 0.76), abs=1e-3)


# ── §4.4 confidence chain ───────────────────────────────────────────────────


def test_confidence_chain_reproduced_independently():
    ds = compute_decision_score(_ma("UP", 0.82), _pf("EXPANSION", 0.76))
    cc = ds.confidence_components
    base = 0.55 * 0.82 + 0.45 * 0.76
    assert cc["weightedBase"] == pytest.approx(base, abs=1e-4)
    assert cc["agreementMultiplier"] == _DEFAULTS["agreementMultipliers"][agreement_band(ds.agreement_score)]
    assert cc["suitabilityMultiplier"] == pytest.approx(0.9 + 0.2 * ds.suitability_score, abs=1e-4)
    assert cc["final"] == pytest.approx(
        min(0.95, max(0.05, base * cc["agreementMultiplier"] * cc["suitabilityMultiplier"])), abs=1e-4)


# ── §4.5 risk factors ───────────────────────────────────────────────────────


def test_risk_factors_detected():
    pf = _pf(flags=["EXPIRY_DAY", "FORECAST_UNCALIBRATED", "GAP_MODEL_FALLBACK"])
    ds = compute_decision_score(_ma(), pf, context={"ivRankValue": 90.0, "atrPts": 30.0})
    labels = {f["label"] for f in ds.triggered_risk_factors}
    # gap 62 > 1.5×30 → GAP_OUTSIZED; invalidation |24512-24400|=112 > 30 → WIDE_INVALIDATION
    assert labels == {"EXPIRY_DAY", "IV_EXTREME", "GAP_OUTSIZED", "DATA_DEGRADED",
                      "FORECAST_UNCALIBRATED", "WIDE_INVALIDATION"}
    assert ds.risk_score == 1.0  # min(1, 0.25×6)


def test_risk_factors_skipped_without_inputs():
    """No context → IV_EXTREME / GAP_OUTSIZED / WIDE_INVALIDATION cannot
    trigger (never fabricated)."""
    ds = compute_decision_score(_ma(), _pf())
    labels = {f["label"] for f in ds.triggered_risk_factors}
    assert not {"IV_EXTREME", "GAP_OUTSIZED", "WIDE_INVALIDATION"} & labels


def test_risk_penalty_is_per_strategy():
    """EXPIRY_DAY hurts SELL_STRADDLE (0.3) more than BUY_STRADDLE (0.1)."""
    pf = _pf(flags=["EXPIRY_DAY"])
    ds = compute_decision_score(_ma("FLAT", 0.7), pf)
    assert ds.strategy_scores["SELL_STRADDLE"]["riskPenalty"] > \
        ds.strategy_scores["BUY_STRADDLE"]["riskPenalty"]


# ── Suitability context ─────────────────────────────────────────────────────


def test_suitability_uses_regime_context():
    ds_side = compute_decision_score(_ma("FLAT", 0.7), _pf("CONTRACTION"),
                                     context={"priceRegime": "SIDEWAYS"})
    ds_none = compute_decision_score(_ma("FLAT", 0.7), _pf("CONTRACTION"))
    assert ds_side.winner == "SELL_STRADDLE"
    assert ds_side.suitability_score > ds_none.suitability_score


# ── Determinism + presentation round-trip ───────────────────────────────────


def test_deterministic():
    a = compute_decision_score(_ma(), _pf(), context={"priceRegime": "BULLISH", "atrPts": 80.0})
    b = compute_decision_score(_ma(), _pf(), context={"priceRegime": "BULLISH", "atrPts": 80.0})
    assert a.to_dict() == b.to_dict()


def test_end_to_end_presentation_copies_engine_numbers():
    ma, pf = _ma("UP", 0.82), _pf("EXPANSION", 0.76)
    ds = compute_decision_score(ma, pf)
    rec = AIRecommendationResult.from_decision_score(ds, ma, pf)
    assert rec.strategy == ds.winner
    assert rec.decision_confidence == round(ds.confidence_components["final"], 4)
    assert rec.derived_from["marketAnalysisConfidence"] == 0.82
    assert rec.derived_from["premiumForecastConfidence"] == 0.76
    assert rec.audit == ds.to_dict()
    assert rec.scores[0]["strategy"] == ds.winner  # ranked
