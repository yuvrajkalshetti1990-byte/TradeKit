"""Rules-only narrative + evidence generator ("LLM optional" architecture).

The rules engine (app/ai_intel/rules/direction_rules.py) already produces a
complete, publishable recommendation with zero LLM involvement — direction,
confidence, strategy posture, strikes, entry window, risk. That part of the
"make the LLM optional" design was already true before this file existed.

The gap this file closes: when the LLM is unavailable (no credential,
provider down, circuit open, kill switch off) the only human-readable output
was one generic sentence with no cited numbers —
`"Rules-only recommendation (LLM review unavailable this run): direction=UP,
posture=long-straddle."` — which is honest but not useful. This module builds
the same kind of structured explanation an LLM narrative would have added,
directly from the pack + rules_output, with no model call and no risk of
hallucination: every number here was already computed by the rules engine or
the context pack, never invented.

Contract with the rest of the LLM-degraded path: never raise, never fabricate
a number that isn't in rules_output/pack_summary (missing -> omitted, never a
placeholder 0/None), and keep the literal lead phrase "Rules-only
recommendation" so existing assertions
(tests/test_ai_phase1.py, test_ai_intel_routes.py, test_ai_llm_providers.py,
test_ai_llm_contract.py) keep passing — the sentence is being extended, not
replaced.
"""
from __future__ import annotations

from typing import Any

_COMPONENT_LABEL = {
    "maxPainPull": "Max Pain pull",
    "pcrSignal": "PCR",
    "regimeSignal": "regime",
}


def _fmt(value: Any, digits: int = 2) -> str | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return f"{value:,.{digits}f}"
    return str(value)


def _direction_drivers(components: dict[str, float | None] | None) -> str | None:
    """`{"maxPainPull": 0.4, "pcrSignal": None, "regimeSignal": -0.2}` ->
    "Max Pain pull +0.40, regime -0.20" — only components the rules engine
    actually had a signal for, signed so the reader sees which way each
    pushed rather than just its magnitude."""
    if not components:
        return None
    parts = []
    for key, label in _COMPONENT_LABEL.items():
        v = components.get(key)
        if v is None:
            continue
        parts.append(f"{label} {v:+.2f}")
    return ", ".join(parts) if parts else None


def build_rules_only_reasoning(
    rules_output: dict[str, Any], pack_summary: dict[str, Any] | None = None,
) -> str:
    """A deterministic, non-LLM paragraph. Never claims to be AI-authored —
    every clause is traceable to a rules_output/pack_summary field."""
    pack_summary = pack_summary or {}
    direction = rules_output.get("direction", "NO_TRADE")
    posture = rules_output.get("strategy_rec", "stay-out")
    confidence = rules_output.get("confidence_raw")
    reason = rules_output.get("direction_reason")
    strategy_reason = rules_output.get("strategy_reason")

    lead = (
        f"Rules-only recommendation (LLM review unavailable this run): "
        f"direction={direction}, posture={posture}."
    )
    sentences = [lead]

    if reason == "NO_FEATURE_SIGNAL_AVAILABLE":
        sentences.append(
            "No direction signal was available this run (Max Pain, PCR and "
            "regime were all unresolved), so no directional call was made."
        )
    else:
        conf_str = _fmt(confidence)
        if conf_str is not None:
            sentences.append(f"Confidence {conf_str}.")
        drivers = _direction_drivers(rules_output.get("direction_components"))
        if drivers:
            sentences.append(f"Drivers: {drivers}.")

    if strategy_reason:
        sentences.append(f"Strategy posture rationale: {strategy_reason}.")

    chain = pack_summary.get("chain") or {}
    spot = chain.get("spotPrice")
    max_pain = chain.get("maxPainStrike")
    pcr_oi = (chain.get("pcr") or {}).get("pcrOi")
    iv_rank = (chain.get("ivRank") or {}).get("value")
    regime = pack_summary.get("regime") or {}
    price_regime = regime.get("priceRegime")
    indicator_regime = regime.get("indicatorRegime")

    facts = []
    if spot is not None and max_pain is not None:
        facts.append(f"spot {_fmt(spot, 0)} vs Max Pain {_fmt(max_pain, 0)}")
    if pcr_oi is not None:
        facts.append(f"PCR(OI) {_fmt(pcr_oi, 2)}")
    if iv_rank is not None:
        facts.append(f"IV rank {_fmt(iv_rank, 0)}")
    if price_regime or indicator_regime:
        facts.append(
            f"regime {price_regime or '—'}/{indicator_regime or '—'}"
        )
    if facts:
        sentences.append("Pack: " + "; ".join(facts) + ".")

    entry_window = rules_output.get("entry_window")
    if entry_window and entry_window != "NONE":
        sentences.append(f"Entry window: {entry_window}.")

    invalidation = (rules_output.get("risk_json") or {}).get("invalidationLevel")
    inv_str = _fmt(invalidation, 1)
    if inv_str is not None:
        sentences.append(f"Invalidation near {inv_str}.")

    return " ".join(sentences)


_FACTOR_LABEL = {
    "pcrSignal": "PCR",
    "maxPainPull": "Max Pain",
    "regimeSignal": "Regime",
}

_FACTOR_DISPLAY_VALUE = {
    "pcrSignal": lambda chain, regime: _fmt((chain.get("pcr") or {}).get("pcrOi")),
    "maxPainPull": lambda chain, regime: _fmt(chain.get("maxPainStrike"), 0),
    "regimeSignal": lambda chain, regime: regime.get("priceRegime"),
}

_IV_STATE_LABEL = {"LOW": "Low", "MID": "Mid", "HIGH": "High"}


def build_direction_factors(
    rules_output: dict[str, Any], pack_summary: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """The always-visible "Factors" checklist (design follow-up to the
    rules-only narrative). Independent of `degraded` — these are rules-engine
    facts, not an LLM-absence fallback, so they're computed for EVERY
    prediction (rules-only or LLM-reviewed alike).

    Three directional factors come straight from `direction_components`'
    SIGN (already-computed, already-weighted scores — this only labels
    them, it doesn't recompute anything): positive -> BULLISH, negative ->
    BEARISH, zero -> NEUTRAL. `agree` says whether that factor's lean
    matches the FINAL direction — deliberately allowed to be False: the
    components can and do conflict with each other (the direction is a
    weighted average, not a unanimous vote), so showing every factor as
    agreeing would misrepresent a genuinely mixed read.

    IV Rank is a fourth, INFORMATIONAL-ONLY factor (`agree` always None) —
    it drives strategy POSTURE (straddle sizing), not direction, so it has
    no direction to agree or disagree with (strategy_matrix.py).

    A factor is omitted entirely when its underlying input was never
    available (component is None / iv_state is UNKNOWN) — never a
    fabricated NEUTRAL standing in for "no data".
    """
    pack_summary = pack_summary or {}
    chain = pack_summary.get("chain") or {}
    regime = pack_summary.get("regime") or {}
    direction = rules_output.get("direction", "NO_TRADE")
    components = rules_output.get("direction_components") or {}

    factors: list[dict[str, Any]] = []
    for key, label in _FACTOR_LABEL.items():
        component = components.get(key)
        if component is None:
            continue
        if component > 0:
            verdict, lean = "BULLISH", "UP"
        elif component < 0:
            verdict, lean = "BEARISH", "DOWN"
        else:
            verdict, lean = "NEUTRAL", None
        agree = (lean == direction) if (lean and direction in ("UP", "DOWN")) else None
        factors.append({
            "label": label, "verdict": verdict,
            "displayValue": _FACTOR_DISPLAY_VALUE[key](chain, regime),
            "agree": agree,
        })

    iv_state = rules_output.get("iv_state")
    if iv_state in _IV_STATE_LABEL:
        iv_rank_value = (chain.get("ivRank") or {}).get("value")
        factors.append({
            "label": "IV Rank", "verdict": _IV_STATE_LABEL[iv_state].upper(),
            "displayValue": _fmt(iv_rank_value, 0), "agree": None,
        })

    return factors


def build_rules_only_evidence(
    rules_output: dict[str, Any], pack_summary: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Evidence chips in the SAME shape the LLM path publishes
    (schemas.LlmEvidenceClaim / AiTodayCard.tsx both key on `metric` +
    `claimedValue` — this must match or the frontend chip renders blank).
    Built directly from already-computed numbers, so unlike the LLM path
    nothing here needs `_clean_evidence`'s cross-check against the pack —
    every entry already came from the pack or the rules engine itself."""
    pack_summary = pack_summary or {}
    chain = pack_summary.get("chain") or {}
    regime = pack_summary.get("regime") or {}
    pcr = chain.get("pcr") or {}
    iv_rank = chain.get("ivRank") or {}

    candidates: list[tuple[str, Any]] = [
        ("spotPrice", chain.get("spotPrice")),
        ("maxPainStrike", chain.get("maxPainStrike")),
        ("pcrOi", pcr.get("pcrOi")),
        ("ivRank", iv_rank.get("value")),
        ("priceRegime", regime.get("priceRegime")),
        ("indicatorRegime", regime.get("indicatorRegime")),
    ]
    components = rules_output.get("direction_components") or {}
    for key in _COMPONENT_LABEL:
        v = components.get(key)
        if v is not None:
            candidates.append((key, v))

    return [
        {"metric": metric, "claimedValue": value, "note": None}
        for metric, value in candidates
        if value is not None
    ]
