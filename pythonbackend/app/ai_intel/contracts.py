"""Typed contracts for the Premium Forecast Builder + AI Decision Engine.

Four models (docs/IMPL_PLAN_AI_DECISION_ENGINE.md v1.1, approved):

  * MarketAnalysisResult   — typed FORMALIZATION of the existing rules output
                             (rules/direction_rules.decide()); no new computation.
  * PremiumForecastResult  — analytical forecast only; CANNOT express a strategy
                             or BUY/SELL recommendation (no such field exists).
  * DecisionScore          — the Decision Engine's internal computation model;
                             pure numbers, no labels/bands/display strings.
  * AIRecommendationResult — presentation/serialization model built EXCLUSIVELY
                             by from_decision_score(); performs NO computation —
                             every number is a verbatim copy of a DecisionScore /
                             input value — and embeds the full DecisionScore as
                             an `audit` object so persisted JSON is self-auditing.

No LLM involvement anywhere in these models or their producers (enforced by
tests/test_ai_import_boundary.py extensions).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ── Strategy universe (v1 — five, per review Q1/Q2) ─────────────────────────
STRATEGIES = ("BUY_STRADDLE", "SELL_STRADDLE", "BUY_CE", "BUY_PE", "NO_TRADE")
STRATEGY_DISPLAY_NAMES: dict[str, str] = {
    "BUY_STRADDLE": "BUY STRADDLE",
    "SELL_STRADDLE": "SELL STRADDLE",
    "BUY_CE": "BUY CE",
    "BUY_PE": "BUY PE",
    "NO_TRADE": "NO TRADE",
}

# ── Presentation bands (labels only — thresholds are part of the display
#    contract, applied to numbers computed elsewhere) ────────────────────────


def confidence_band(value: float) -> str:
    return "HIGH" if value >= 0.75 else ("MEDIUM" if value >= 0.55 else "LOW")


def agreement_band(score: float) -> str:
    return "HIGH" if score >= 0.75 else ("MEDIUM" if score >= 0.5 else "LOW")


def suitability_band(score: float) -> str:
    return "HIGH" if score >= 0.6 else ("MEDIUM" if score >= 0.35 else "LOW")


def risk_band(triggered_count: int) -> str:
    return "LOW" if triggered_count == 0 else ("MEDIUM" if triggered_count <= 2 else "HIGH")


# ── MarketAnalysisResult ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class MarketAnalysisResult:
    """Typed adapter over the EXISTING rules output — see direction_rules.decide()."""
    direction: str                       # UP | DOWN | FLAT | NO_TRADE
    confidence: float                    # calibrated when available, else raw
    confidence_source: str               # UNCALIBRATED | BINNED | ISOTONIC | RAW
    direction_score: float | None        # raw weighted score in [-1, 1]
    components: dict[str, float | None]  # maxPainPull / pcrSignal / regimeSignal
    iv_state: str                        # HIGH | LOW | MID | UNKNOWN
    legacy_posture: str                  # existing strategy_rec (telemetry only)
    factors: list[dict[str, Any]]        # PR-140 factors checklist
    entry_window: str
    invalidation_level: float | None

    @classmethod
    def from_rules_output(
        cls,
        rules_output: dict[str, Any],
        calibrated_confidence: float | None = None,
        calibration_source: str | None = None,
        factors: list[dict[str, Any]] | None = None,
    ) -> "MarketAnalysisResult":
        raw_conf = rules_output.get("confidence_raw")
        if calibrated_confidence is not None:
            conf, source = float(calibrated_confidence), (calibration_source or "UNCALIBRATED")
        else:
            conf, source = float(raw_conf if raw_conf is not None else 0.0), "RAW"
        risk = rules_output.get("risk_json") or {}
        return cls(
            direction=str(rules_output.get("direction", "NO_TRADE")),
            confidence=conf,
            confidence_source=source,
            direction_score=rules_output.get("direction_score"),
            components=dict(rules_output.get("direction_components") or {}),
            iv_state=str(rules_output.get("iv_state", "UNKNOWN")),
            legacy_posture=str(rules_output.get("strategy_rec", "stay-out")),
            factors=list(factors or []),
            entry_window=str(rules_output.get("entry_window", "NONE")),
            invalidation_level=risk.get("invalidationLevel"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "direction": self.direction,
            "confidence": self.confidence,
            "confidenceSource": self.confidence_source,
            "directionScore": self.direction_score,
            "components": self.components,
            "ivState": self.iv_state,
            "legacyPosture": self.legacy_posture,
            "factors": self.factors,
            "entryWindow": self.entry_window,
            "invalidationLevel": self.invalidation_level,
        }


# ── PremiumForecastResult (analytical only — NO strategy field exists) ──────


@dataclass(frozen=True)
class PremiumForecastResult:
    expected_spot_open: float
    spot_source: str                     # PREOPEN_INDICATIVE | GAP_MODEL
    anchor_strike: float                 # OPENING ATM (review Q3), per §3.2a chain
    anchor_source: str                   # ATM_FROM_STRIKE_MASTER | ATM_DERIVED_FROM_PREOPEN | ATM_STALE_EVENING
    expected_ce_premium: float
    expected_pe_premium: float
    expected_combined_premium: float
    reference_combined_premium: float | None
    premium_change_pts: float | None
    premium_change_pct: float | None
    premium_outlook: str                 # EXPANSION | CONTRACTION | NEUTRAL
    forecast_confidence: float           # 0-1, computed (§3.4), never hardcoded
    drivers: dict[str, Any]              # gap/delta/gamma/theta/vega effects + iv/dte used
    confidence_components: dict[str, Any]  # every §3.4 term — full traceability
    data_flags: list[str] = field(default_factory=list)
    params_version: str = "forecast@1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "expectedSpotOpen": self.expected_spot_open,
            "spotSource": self.spot_source,
            "anchorStrike": self.anchor_strike,
            "anchorSource": self.anchor_source,
            "expectedCePremium": self.expected_ce_premium,
            "expectedPePremium": self.expected_pe_premium,
            "expectedCombinedPremium": self.expected_combined_premium,
            "referenceCombinedPremium": self.reference_combined_premium,
            "premiumChangePts": self.premium_change_pts,
            "premiumChangePct": self.premium_change_pct,
            "premiumOutlook": self.premium_outlook,
            "forecastConfidence": self.forecast_confidence,
            "drivers": self.drivers,
            "confidenceComponents": self.confidence_components,
            "dataFlags": self.data_flags,
            "paramsVersion": self.params_version,
        }


# ── DecisionScore (internal computation model — pure numbers) ────────────────


@dataclass(frozen=True)
class DecisionScore:
    """The Decision Engine's ONLY return type. Every term of every strategy's
    score, the §4.4 confidence chain, and the raw agreement/suitability/risk
    numbers — nothing presentational."""
    strategy_scores: dict[str, dict[str, float]]  # strategy -> {total, dirFit, premFit, agreementTerm, riskPenalty}
    winner: str
    agreement_score: float               # 0-1 raw (pre-banding)
    suitability_score: float             # 0-1 (winner's regime x strategy score)
    risk_score: float                    # 0-1 aggregate
    triggered_risk_factors: list[dict[str, Any]]  # [{label, severity, detail}]
    confidence_components: dict[str, float]
    # keys: maConfidence, pfConfidence, weightedBase, agreementMultiplier,
    #       suitabilityMultiplier, final  — in derivation order (§4.4)
    params_version: str = "decision@1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategyScores": self.strategy_scores,
            "winner": self.winner,
            "agreementScore": self.agreement_score,
            "suitabilityScore": self.suitability_score,
            "riskScore": self.risk_score,
            "triggeredRiskFactors": self.triggered_risk_factors,
            "confidenceComponents": self.confidence_components,
            "paramsVersion": self.params_version,
        }


# ── AIRecommendationResult (presentation model — zero computation) ───────────


@dataclass(frozen=True)
class AIRecommendationResult:
    strategy: str                        # internal enum (persisted)
    strategy_display: str                # friendly name — the ONLY name the panel shows
    decision_confidence: float
    confidence_band: str                 # HIGH | MEDIUM | LOW
    derived_from: dict[str, Any]
    agreement_level: str
    scores: list[dict[str, Any]]         # ranked, every strategy, every term
    decision_factors: list[dict[str, Any]]
    risk_factors: list[dict[str, Any]]
    reason: str
    audit: dict[str, Any]                # the FULL embedded DecisionScore
    params_version: str = "decision@1"

    @classmethod
    def from_decision_score(
        cls,
        ds: DecisionScore,
        ma: MarketAnalysisResult,
        pf: PremiumForecastResult,
    ) -> "AIRecommendationResult":
        """Presentation mapping ONLY: labels, bands, ordering, templates.
        Every number below is a verbatim copy (or display rounding) of a
        DecisionScore / input value — pinned by tests."""
        final_conf = float(ds.confidence_components["final"])
        winner_terms = ds.strategy_scores[ds.winner]
        ranked = sorted(
            (
                {"strategy": s, "display": STRATEGY_DISPLAY_NAMES.get(s, s), **terms}
                for s, terms in ds.strategy_scores.items()
            ),
            key=lambda r: r["total"],
            reverse=True,
        )
        decision_factors = [
            {
                "label": "Direction Fit",
                "verdict": _fit_verdict(winner_terms.get("dirFit", 0.0)),
                "displayValue": f"{ma.direction} @ {round(ma.confidence * 100)}%",
                "contribution": winner_terms.get("dirFit", 0.0),
            },
            {
                "label": "Premium Outlook Fit",
                "verdict": _fit_verdict(winner_terms.get("premFit", 0.0)),
                "displayValue": f"{pf.premium_outlook} @ {round(pf.forecast_confidence * 100)}%",
                "contribution": winner_terms.get("premFit", 0.0),
            },
            {
                "label": "Model Agreement",
                "verdict": agreement_band(ds.agreement_score),
                "displayValue": f"{round(ds.agreement_score * 100)}%",
                "contribution": winner_terms.get("agreementTerm", 0.0),
            },
            {
                "label": "Risk Penalty",
                "verdict": risk_band(len(ds.triggered_risk_factors)),
                "displayValue": f"{len(ds.triggered_risk_factors)} factor(s)",
                "contribution": -winner_terms.get("riskPenalty", 0.0),
            },
        ]
        display = STRATEGY_DISPLAY_NAMES.get(ds.winner, ds.winner)
        reason = (
            f"{display} achieved the highest deterministic score "
            f"({round(winner_terms['total'], 2)}) after evaluating "
            f"{len(ds.strategy_scores)} strategies using Market Analysis "
            f"({round(ma.confidence * 100)}%) and Premium Forecast "
            f"({round(pf.forecast_confidence * 100)}%)."
        )
        return cls(
            strategy=ds.winner,
            strategy_display=display,
            decision_confidence=round(final_conf, 4),
            confidence_band=confidence_band(final_conf),
            derived_from={
                "marketAnalysisConfidence": ma.confidence,
                "premiumForecastConfidence": pf.forecast_confidence,
                "modelAgreement": agreement_band(ds.agreement_score),
                "riskAssessment": risk_band(len(ds.triggered_risk_factors)),
                "strategySuitability": suitability_band(ds.suitability_score),
            },
            agreement_level=agreement_band(ds.agreement_score),
            scores=ranked,
            decision_factors=decision_factors,
            risk_factors=list(ds.triggered_risk_factors),
            reason=reason,
            audit=ds.to_dict(),
            params_version=ds.params_version,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "strategyDisplay": self.strategy_display,
            "decisionConfidence": self.decision_confidence,
            "confidenceBand": self.confidence_band,
            "derivedFrom": self.derived_from,
            "agreementLevel": self.agreement_level,
            "scores": self.scores,
            "decisionFactors": self.decision_factors,
            "riskFactors": self.risk_factors,
            "reason": self.reason,
            "audit": self.audit,
            "paramsVersion": self.params_version,
        }


def _fit_verdict(value: float) -> str:
    if value > 0.05:
        return "SUPPORTIVE"
    if value < -0.05:
        return "OPPOSED"
    return "NEUTRAL"
