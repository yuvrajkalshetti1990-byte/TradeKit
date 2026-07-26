"""Direction Rules Engine (PR-7 / M2): weighted feature score -> direction
call + raw probability, plus entry window + invalidation level — design §2.2,
§4.2.

This is the deterministic decision-maker: "its output alone is a complete,
publishable recommendation" (design §2.2). No LLM. Weights live in the
versioned `data/ai_rule_params.json` (`rules@1`) — every prediction stamps
this version so a future weight change never silently pollutes a track
record (design §6.3).

PROVISIONAL MODEL, documented as such (design §10-R13): the weights below
are hand-set, not fitted — Stage E (PR-6) tracks rules-only accuracy
separately from published accuracy from day one specifically so this can be
judged and revised with evidence, not intuition, once sessions accumulate.

Feature sourcing: every input here comes from the Context Pack (PR-5) —
chain.pcr, chain.maxPainStrike, regime.priceRegime. IV Rank is deliberately
NOT part of the direction score — design frames the matrix as "regime x
direction x IV-state" (strategy_matrix.py), i.e. IV-state informs POSTURE,
not direction.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_PARAMS_FILE = "ai_rule_params.json"
_cached_params: dict[str, Any] | None = None


def _params_path() -> Path:
    from app.config import DATA_DIR
    base = Path(DATA_DIR) if DATA_DIR else Path(__file__).resolve().parents[3] / "data"
    return base / _PARAMS_FILE


def load_rule_params(force_reload: bool = False) -> dict[str, Any]:
    """Load the versioned rule parameters. Cached after first read (this is a
    static, ops-edited file, not a live settings API — restart to pick up a
    change, matching the versioned-file precedent for prompts/params)."""
    global _cached_params
    if _cached_params is not None and not force_reload:
        return _cached_params
    raw = json.loads(_params_path().read_text(encoding="utf-8"))
    _cached_params = raw
    return raw


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


@dataclass(frozen=True)
class DirectionCall:
    direction: str              # "UP" | "DOWN" | "FLAT" | "NO_TRADE"
    confidence_raw: float | None  # 0-1, None only for NO_TRADE
    score: float | None         # raw weighted score in [-1, 1], for audit/debug
    components: dict[str, float | None]
    reason: str | None          # non-None only for NO_TRADE

    def to_dict(self) -> dict[str, Any]:
        return {
            "direction": self.direction, "confidenceRaw": self.confidence_raw,
            "score": self.score, "components": self.components, "reason": self.reason,
        }


def _pcr_component(pcr_oi: float | None, params: dict[str, Any]) -> float | None:
    if pcr_oi is None:
        return None
    bull_t = params["pcrBullishThreshold"]
    bear_t = params["pcrBearishThreshold"]
    if pcr_oi >= bull_t:
        return 1.0
    if pcr_oi <= bear_t:
        return -1.0
    # Linear interpolation between the two thresholds -> [-1, 1].
    span = bull_t - bear_t
    return -1.0 + 2.0 * (pcr_oi - bear_t) / span if span > 0 else 0.0


def _max_pain_component(
    spot_price: float | None, max_pain_strike: float | None, params: dict[str, Any],
) -> float | None:
    if spot_price is None or max_pain_strike is None:
        return None
    normalizer = params["maxPainNormalizerPts"]
    return _clamp((max_pain_strike - spot_price) / normalizer, -1.0, 1.0)


def _regime_component(price_regime: str | None, params: dict[str, Any]) -> float | None:
    if price_regime is None:
        return None
    return params["priceRegimeScores"].get(price_regime)


def compute_direction(
    spot_price: float | None,
    max_pain_strike: float | None,
    pcr_oi: float | None,
    price_regime: str | None,
    params: dict[str, Any] | None = None,
) -> DirectionCall:
    """PURE weighted-score direction call. NO_TRADE only when EVERY component
    is unavailable (no signal at all, not a vague confidence heuristic) —
    the LLM's separate NO_TRADE veto authority (design §2.2) is additive to
    this, not a replacement for it."""
    params = params or load_rule_params()
    weights = params["directionWeights"]

    max_pain_c = _max_pain_component(spot_price, max_pain_strike, params)
    pcr_c = _pcr_component(pcr_oi, params)
    regime_c = _regime_component(price_regime, params)
    components = {"maxPainPull": max_pain_c, "pcrSignal": pcr_c, "regimeSignal": regime_c}

    available = {k: v for k, v in components.items() if v is not None}
    if not available:
        return DirectionCall(
            direction="NO_TRADE", confidence_raw=None, score=None,
            components=components, reason="NO_FEATURE_SIGNAL_AVAILABLE",
        )

    # Renormalize weights over only the available components so a missing
    # feature doesn't silently bias the score toward zero.
    weight_map = {"maxPainPull": weights["maxPainPull"], "pcrSignal": weights["pcrSignal"],
                  "regimeSignal": weights["regimeSignal"]}
    total_weight = sum(weight_map[k] for k in available)
    score = sum(available[k] * weight_map[k] for k in available) / total_weight

    prob_up = (score + 1.0) / 2.0
    band = params["flatBandProbability"] / 2.0
    if prob_up > 0.5 + band:
        direction = "UP"
    elif prob_up < 0.5 - band:
        direction = "DOWN"
    else:
        direction = "FLAT"

    confidence_raw = _clamp(0.5 + abs(score) / 2.0, 0.5, params["confidenceMax"])
    return DirectionCall(
        direction=direction, confidence_raw=confidence_raw, score=score,
        components=components, reason=None,
    )


# ── Entry window + invalidation level (design §4.2 output contract) ────────

def build_entry_window(direction: str, baseline_label: str = "09:15") -> str:
    """design §4.2 example: '09:15-09:25, or after first 3-min close confirms
    direction'. A directional call gets the tighter opening window; FLAT/
    NO_TRADE gets no actionable window at all (there is no trade to enter)."""
    if direction in ("UP", "DOWN"):
        return f"{baseline_label}-09:25, or after first 3-min close confirms direction"
    return "NONE"


def build_invalidation_level(
    direction: str, spot_price: float | None, atr: float | None,
    invalidation_atr_multiple: float = 0.5,
) -> float | None:
    """A price level that would invalidate the call — spot -/+ a fraction of
    daily ATR, oriented against the predicted direction. None when there's no
    directional call or the inputs are unavailable (never a fabricated
    number)."""
    if direction not in ("UP", "DOWN") or spot_price is None or atr is None:
        return None
    delta = atr * invalidation_atr_multiple
    return spot_price - delta if direction == "UP" else spot_price + delta


# ── Top-level orchestration — "the rules engine's output alone is a
# complete, publishable recommendation" (design §2.2) ──────────────────────

def decide(
    spot_price: float | None,
    atm_strike: float,
    max_pain_strike: float | None,
    pcr_oi: float | None,
    price_regime: str | None,
    indicator_regime: str | None,
    iv_rank_value: float | None,
    atr: float | None,
    expected_move_pts: float | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Ties direction_rules + strategy_matrix + strike_rules into one
    recommendation dict matching the design §4.2 output contract's rules-
    owned fields (direction/confidence/strategy_rec/strike_recs/entry_window/
    risk). `reasoning`/`evidence` (LLM-authored prose) are NOT here — PR-8."""
    from app.ai_intel.rules.strategy_matrix import compute_strategy_posture
    from app.ai_intel.rules.strike_rules import rank_strike_candidates

    call = compute_direction(spot_price, max_pain_strike, pcr_oi, price_regime, params)
    posture = compute_strategy_posture(indicator_regime, call.direction, iv_rank_value)
    strikes = rank_strike_candidates(atm_strike, call.direction, expected_move_pts)
    entry_window = build_entry_window(call.direction)
    invalidation = build_invalidation_level(call.direction, spot_price, atr)

    return {
        "direction": call.direction,
        "confidence_raw": call.confidence_raw,
        "direction_score": call.score,
        "direction_components": call.components,
        "direction_reason": call.reason,
        "strategy_rec": posture.posture,
        "iv_state": posture.ivState,
        "strategy_reason": posture.reason,
        "strikes_json": [s.to_dict() for s in strikes],
        "entry_window": entry_window,
        "risk_json": {"invalidationLevel": invalidation},
    }
