"""Deterministic strategy selection (docs/IMPL_PLAN_AI_DECISION_ENGINE.md §4).

score(s) = w_dir·DirFit(s) + w_prem·PremFit(s) + w_agree·Agreement − w_risk·RiskPenalty(s)

  DirFit(s)   = dirFitMatrix[s][ma.direction] × ma.confidence
  PremFit(s)  = premFitMatrix[s][pf.premium_outlook] × pf.forecast_confidence
  Agreement   = (1 − 0.5·|stance_MA − stance_PF|) × min(conf)/max(conf)   (§4.3)
  RiskPenalty = Σ riskSensitivity[factor][s] over triggered risk factors  (§4.5)
  NO_TRADE    = fixed noTradeFloor — a recommendation must beat doing nothing.

decision_confidence (§4.4) =
  clamp( (w_ma·conf_MA + w_pf·conf_PF) · M_agree(band) · (0.9 + 0.2·Suitability(winner)),
         0.05, 0.95 )

Every matrix/weight/threshold lives in the decision@1 params (in-code defaults
below, file-overridable via data/ai_rule_params.json "decision@1" section) —
reviewable numbers, never magic constants in logic.

`context` carries pack-derived scalars the contracts deliberately don't hold
(caller = phases.py resolves them): {"priceRegime", "ivRankValue", "atrPts"}.
A risk factor whose inputs are absent is SKIPPED, never fabricated.

Pure function: same inputs ⇒ identical DecisionScore. No LLM, no I/O.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.ai_intel.contracts import (
    STRATEGIES,
    DecisionScore,
    MarketAnalysisResult,
    PremiumForecastResult,
    agreement_band,
)

PARAMS_VERSION = "decision@1"

_DEFAULTS: dict[str, Any] = {
    "weights": {"wDir": 0.35, "wPrem": 0.30, "wAgree": 0.20, "wRisk": 0.15},
    "confidenceWeights": {"wMa": 0.55, "wPf": 0.45},
    "agreementMultipliers": {"HIGH": 1.05, "MEDIUM": 1.0, "LOW": 0.85},
    "confidenceClamp": [0.05, 0.95],
    "noTradeFloor": 0.25,
    "maExpansionStanceMinConfidence": 0.6,        # §4.3 stance rule
    "dirFitMatrix": {
        "BUY_CE":        {"UP": 1.0,  "DOWN": -1.0, "FLAT": -0.3, "NO_TRADE": 0.0},
        "BUY_PE":        {"UP": -1.0, "DOWN": 1.0,  "FLAT": -0.3, "NO_TRADE": 0.0},
        "BUY_STRADDLE":  {"UP": 0.2,  "DOWN": 0.2,  "FLAT": 0.6,  "NO_TRADE": 0.0},
        "SELL_STRADDLE": {"UP": -0.4, "DOWN": -0.4, "FLAT": 1.0,  "NO_TRADE": 0.0},
        "NO_TRADE":      {"UP": 0.0,  "DOWN": 0.0,  "FLAT": 0.0,  "NO_TRADE": 0.0},
    },
    "premFitMatrix": {
        "BUY_STRADDLE":  {"EXPANSION": 1.0,  "CONTRACTION": -1.0, "NEUTRAL": 0.0},
        "SELL_STRADDLE": {"EXPANSION": -1.0, "CONTRACTION": 1.0,  "NEUTRAL": 0.3},
        "BUY_CE":        {"EXPANSION": 0.5,  "CONTRACTION": -0.5, "NEUTRAL": 0.0},
        "BUY_PE":        {"EXPANSION": 0.5,  "CONTRACTION": -0.5, "NEUTRAL": 0.0},
        "NO_TRADE":      {"EXPANSION": 0.0,  "CONTRACTION": 0.0,  "NEUTRAL": 0.0},
    },
    # §4.5 risk factors: thresholds + per-strategy penalty sensitivity.
    "risk": {
        "ivExtremeHigh": 85.0,
        "ivExtremeLow": 10.0,
        "gapOutsizedAtrMult": 1.5,
        "wideInvalidationAtrMult": 1.0,
        "sensitivity": {
            "EXPIRY_DAY":            {"SELL_STRADDLE": 0.3, "BUY_STRADDLE": 0.1, "BUY_CE": 0.15, "BUY_PE": 0.15, "NO_TRADE": 0.0},
            "IV_EXTREME":            {"SELL_STRADDLE": 0.25, "BUY_STRADDLE": 0.25, "BUY_CE": 0.15, "BUY_PE": 0.15, "NO_TRADE": 0.0},
            "GAP_OUTSIZED":          {"SELL_STRADDLE": 0.3, "BUY_STRADDLE": 0.1, "BUY_CE": 0.2, "BUY_PE": 0.2, "NO_TRADE": 0.0},
            "DATA_DEGRADED":         {"SELL_STRADDLE": 0.2, "BUY_STRADDLE": 0.2, "BUY_CE": 0.2, "BUY_PE": 0.2, "NO_TRADE": 0.0},
            "FORECAST_UNCALIBRATED": {"SELL_STRADDLE": 0.1, "BUY_STRADDLE": 0.1, "BUY_CE": 0.1, "BUY_PE": 0.1, "NO_TRADE": 0.0},
            "WIDE_INVALIDATION":     {"SELL_STRADDLE": 0.15, "BUY_STRADDLE": 0.1, "BUY_CE": 0.2, "BUY_PE": 0.2, "NO_TRADE": 0.0},
        },
        "riskScorePerFactor": 0.25,   # aggregate risk_score = min(1, n·this)
    },
    # §4.5 suitability: regime base + outlook bonus, clamped [0,1].
    "suitability": {
        "regimeBase": {
            "BUY_STRADDLE":  {"BULLISH": 0.4, "BEARISH": 0.4, "SIDEWAYS": 0.6},
            "SELL_STRADDLE": {"BULLISH": 0.35, "BEARISH": 0.35, "SIDEWAYS": 0.7},
            "BUY_CE":        {"BULLISH": 0.7, "BEARISH": 0.2, "SIDEWAYS": 0.4},
            "BUY_PE":        {"BULLISH": 0.2, "BEARISH": 0.7, "SIDEWAYS": 0.4},
            "NO_TRADE":      {"BULLISH": 0.5, "BEARISH": 0.5, "SIDEWAYS": 0.5},
        },
        "regimeDefault": 0.5,
        "outlookBonus": {
            "BUY_STRADDLE":  {"EXPANSION": 0.2, "CONTRACTION": -0.2, "NEUTRAL": 0.0},
            "SELL_STRADDLE": {"EXPANSION": -0.2, "CONTRACTION": 0.2, "NEUTRAL": 0.1},
            "BUY_CE":        {"EXPANSION": 0.1, "CONTRACTION": -0.1, "NEUTRAL": 0.0},
            "BUY_PE":        {"EXPANSION": 0.1, "CONTRACTION": -0.1, "NEUTRAL": 0.0},
            "NO_TRADE":      {"EXPANSION": 0.0, "CONTRACTION": 0.0, "NEUTRAL": 0.0},
        },
    },
}

_cached_file_params: dict[str, Any] | None = None


def _params_path() -> Path:
    return Path(__file__).resolve().parents[3] / "data" / "ai_rule_params.json"


def load_decision_params(force_reload: bool = False) -> dict[str, Any]:
    global _cached_file_params
    if _cached_file_params is None or force_reload:
        try:
            raw = json.loads(_params_path().read_text(encoding="utf-8"))
            _cached_file_params = raw.get(PARAMS_VERSION, {}) or {}
        except Exception:
            _cached_file_params = {}
    merged = dict(_DEFAULTS)
    merged.update(_cached_file_params)
    return merged


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _stance_ma(ma: MarketAnalysisResult, min_conf: float) -> int:
    """§4.3: a confident directional call implies premium EXPANSION (+1);
    a confident FLAT implies contraction pressure (−1); otherwise neutral."""
    if ma.direction in ("UP", "DOWN") and ma.confidence >= min_conf:
        return 1
    if ma.direction == "FLAT" and ma.confidence >= min_conf:
        return -1
    return 0


def _stance_pf(pf: PremiumForecastResult) -> int:
    return {"EXPANSION": 1, "CONTRACTION": -1}.get(pf.premium_outlook, 0)


def _detect_risk_factors(
    ma: MarketAnalysisResult, pf: PremiumForecastResult,
    context: dict[str, Any], p: dict[str, Any],
) -> list[dict[str, Any]]:
    """§4.5 — each factor deterministic, skipped (never fabricated) when its
    inputs are unavailable."""
    r = p["risk"]
    out: list[dict[str, Any]] = []
    if "EXPIRY_DAY" in pf.data_flags:
        out.append({"label": "EXPIRY_DAY", "severity": "HIGH",
                    "detail": "days-to-expiry <= 1 — gamma/pin risk"})
    iv_rank = context.get("ivRankValue")
    if iv_rank is not None and (float(iv_rank) >= r["ivExtremeHigh"] or float(iv_rank) <= r["ivExtremeLow"]):
        out.append({"label": "IV_EXTREME", "severity": "MEDIUM",
                    "detail": f"IV rank {float(iv_rank):.0f} outside [{r['ivExtremeLow']:.0f}, {r['ivExtremeHigh']:.0f}]"})
    atr = context.get("atrPts")
    gap = pf.drivers.get("gap_pts")
    if atr and gap is not None and abs(float(gap)) > r["gapOutsizedAtrMult"] * float(atr):
        out.append({"label": "GAP_OUTSIZED", "severity": "MEDIUM",
                    "detail": f"gap {float(gap):+.0f} pts > {r['gapOutsizedAtrMult']}×ATR({float(atr):.0f})"})
    if "GAP_MODEL_FALLBACK" in pf.data_flags or float(pf.confidence_components.get("cData", 1.0)) < 0.85:
        out.append({"label": "DATA_DEGRADED", "severity": "MEDIUM",
                    "detail": "gap-model spot fallback and/or missing pack components"})
    if "FORECAST_UNCALIBRATED" in pf.data_flags:
        out.append({"label": "FORECAST_UNCALIBRATED", "severity": "LOW",
                    "detail": "forecast self-accuracy history < 20 scored sessions"})
    if atr and ma.invalidation_level is not None:
        dist = abs(pf.expected_spot_open - float(ma.invalidation_level))
        if dist > r["wideInvalidationAtrMult"] * float(atr):
            out.append({"label": "WIDE_INVALIDATION", "severity": "LOW",
                        "detail": f"invalidation {dist:.0f} pts away > {r['wideInvalidationAtrMult']}×ATR"})
    return out


def _suitability(strategy: str, context: dict[str, Any], pf: PremiumForecastResult,
                 p: dict[str, Any]) -> float:
    s = p["suitability"]
    regime = context.get("priceRegime")
    base = s["regimeBase"].get(strategy, {}).get(regime, s["regimeDefault"]) \
        if regime else s["regimeDefault"]
    bonus = s["outlookBonus"].get(strategy, {}).get(pf.premium_outlook, 0.0)
    return _clamp(float(base) + float(bonus), 0.0, 1.0)


def compute_decision_score(
    ma: MarketAnalysisResult,
    pf: PremiumForecastResult,
    context: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> DecisionScore:
    """Pure deterministic evaluation of the five-strategy universe."""
    p = dict(load_decision_params())
    if params:
        p.update(params)
    ctx = dict(context or {})
    w = p["weights"]

    # §4.3 agreement
    s_ma = _stance_ma(ma, float(p["maExpansionStanceMinConfidence"]))
    s_pf = _stance_pf(pf)
    raw_agreement = 1.0 - 0.5 * abs(s_ma - s_pf)
    confs = sorted([max(ma.confidence, 0.0), max(pf.forecast_confidence, 0.0)])
    proximity = (confs[0] / confs[1]) if confs[1] > 0 else 0.0
    agreement = round(_clamp(raw_agreement * proximity, 0.0, 1.0), 4)

    # §4.5 risk
    triggered = _detect_risk_factors(ma, pf, ctx, p)
    risk_score = round(min(1.0, p["risk"]["riskScorePerFactor"] * len(triggered)), 4)
    sens = p["risk"]["sensitivity"]

    # §4.2 per-strategy scores — every term recorded
    scores: dict[str, dict[str, float]] = {}
    for s in STRATEGIES:
        if s == "NO_TRADE":
            scores[s] = {"total": round(float(p["noTradeFloor"]), 4),
                         "dirFit": 0.0, "premFit": 0.0, "agreementTerm": 0.0,
                         "riskPenalty": 0.0}
            continue
        dir_fit = p["dirFitMatrix"][s].get(ma.direction, 0.0) * ma.confidence
        prem_fit = p["premFitMatrix"][s].get(pf.premium_outlook, 0.0) * pf.forecast_confidence
        risk_pen = sum(sens.get(f["label"], {}).get(s, 0.0) for f in triggered)
        total = (w["wDir"] * dir_fit + w["wPrem"] * prem_fit
                 + w["wAgree"] * agreement - w["wRisk"] * risk_pen)
        scores[s] = {"total": round(total, 4), "dirFit": round(dir_fit, 4),
                     "premFit": round(prem_fit, 4),
                     "agreementTerm": round(w["wAgree"] * agreement, 4),
                     "riskPenalty": round(risk_pen, 4)}

    # Winner — argmax; NO_TRADE forced when Market Analysis itself abstained.
    if ma.direction == "NO_TRADE":
        winner = "NO_TRADE"
    else:
        winner = max(STRATEGIES, key=lambda s: (scores[s]["total"], -STRATEGIES.index(s)))

    suitability = round(_suitability(winner, ctx, pf, p), 4)

    # §4.4 decision confidence — every term recorded in derivation order.
    cw = p["confidenceWeights"]
    weighted_base = cw["wMa"] * ma.confidence + cw["wPf"] * pf.forecast_confidence
    m_agree = float(p["agreementMultipliers"][agreement_band(agreement)])
    m_suit = 0.9 + 0.2 * suitability
    lo, hi = p["confidenceClamp"]
    final = _clamp(weighted_base * m_agree * m_suit, float(lo), float(hi))

    return DecisionScore(
        strategy_scores=scores,
        winner=winner,
        agreement_score=agreement,
        suitability_score=suitability,
        risk_score=risk_score,
        triggered_risk_factors=triggered,
        confidence_components={
            "maConfidence": round(ma.confidence, 4),
            "pfConfidence": round(pf.forecast_confidence, 4),
            "weightedBase": round(weighted_base, 4),
            "agreementMultiplier": m_agree,
            "suitabilityMultiplier": round(m_suit, 4),
            "final": round(final, 4),
        },
        params_version=PARAMS_VERSION,
    )
