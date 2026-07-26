"""Strategy posture matrix (PR-7 / M2): regime x direction x IV-state ->
posture — design §2.2, §4.2.

Inputs:
  - `indicator_regime`: the DAILY-series indicator regime from
    regime_features.py (PR-5) — WAIT | SHORT | BUY_CE | BUY_PE | LONG_STR.
    This is a DIFFERENT read from the live 3-min regime the runner tracks
    intraday (design §4.1 point 5: "run existing regime_engine classifiers
    over the daily series") — it exists so Phase 1 (pre-open, before any
    live indicator exists) has a regime signal to combine with.
  - `direction`: THIS PR's own direction_rules.py call — UP | DOWN | FLAT |
    NO_TRADE.
  - `iv_rank_value`: chain.ivRank.value from the Context Pack (0-100), or
    None.

Posture vocabulary (design §4.2, "aligned to existing StrategyConfig
semantics"): "short-straddle" (config.short), "directional CE" / "directional
PE" (config.long, CE- or PE-leaning), "stay-out" (NO_TRADE — no posture is
recommended). This module never invents a posture outside that vocabulary.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

POSTURE_SHORT_STRADDLE = "short-straddle"
POSTURE_DIRECTIONAL_CE = "directional CE"
POSTURE_DIRECTIONAL_PE = "directional PE"
POSTURE_STAY_OUT = "stay-out"

_DIRECTIONAL_REGIMES_UP = {"BUY_CE", "LONG_STR"}     # regimes consistent with a CE lean
_DIRECTIONAL_REGIMES_DOWN = {"BUY_PE", "LONG_STR"}   # regimes consistent with a PE lean
IV_STATE_HIGH_THRESHOLD = 70.0
IV_STATE_LOW_THRESHOLD = 30.0


@dataclass(frozen=True)
class StrategyPosture:
    posture: str
    ivState: str          # "HIGH" | "LOW" | "MID" | "UNKNOWN"
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"posture": self.posture, "ivState": self.ivState, "reason": self.reason}


def _iv_state(iv_rank_value: float | None) -> str:
    if iv_rank_value is None:
        return "UNKNOWN"
    if iv_rank_value >= IV_STATE_HIGH_THRESHOLD:
        return "HIGH"
    if iv_rank_value <= IV_STATE_LOW_THRESHOLD:
        return "LOW"
    return "MID"


def compute_strategy_posture(
    indicator_regime: str | None,
    direction: str,
    iv_rank_value: float | None,
) -> StrategyPosture:
    """Decision order (documented, not arbitrary — see the AC's scenario
    matrix in tests/test_ai_rules.py for every cell this covers):

    1. NO_TRADE direction -> always stay-out; nothing downstream rescues it.
    2. WAIT regime (daily indicators not ready) -> stay-out (no reliable
       regime read at all — conservative default).
    3. FLAT direction + SHORT regime (both agree: quiet day) ->
       short-straddle, but IV-state refines it: LOW IV downgrades to
       stay-out (selling cheap premium is a worse risk/reward — a
       documented, provisional judgment call, see ai_rule_params.json).
    4. Directional call agreeing with a directional regime -> directional
       CE/PE (both signals point the same way).
    5. Anything else (conflicting direction vs regime, or a directional call
       against a SHORT/WAIT regime) -> stay-out (conservative default —
       design §10-R1: NO_TRADE conservatism is a stated design goal, not a
       gap to fill later).
    """
    iv_state = _iv_state(iv_rank_value)

    if direction == "NO_TRADE":
        return StrategyPosture(POSTURE_STAY_OUT, iv_state, "NO_DIRECTIONAL_SIGNAL")

    if indicator_regime == "WAIT" or indicator_regime is None:
        return StrategyPosture(POSTURE_STAY_OUT, iv_state, "REGIME_NOT_READY")

    if direction == "FLAT" and indicator_regime == "SHORT":
        if iv_state == "LOW":
            return StrategyPosture(POSTURE_STAY_OUT, iv_state, "LOW_IV_DOWNGRADES_SHORT_STRADDLE")
        return StrategyPosture(POSTURE_SHORT_STRADDLE, iv_state, "FLAT_DIRECTION_AGREES_WITH_NO_TREND_REGIME")

    if direction == "UP" and indicator_regime in _DIRECTIONAL_REGIMES_UP:
        return StrategyPosture(POSTURE_DIRECTIONAL_CE, iv_state, "UP_DIRECTION_AGREES_WITH_BULLISH_REGIME")

    if direction == "DOWN" and indicator_regime in _DIRECTIONAL_REGIMES_DOWN:
        return StrategyPosture(POSTURE_DIRECTIONAL_PE, iv_state, "DOWN_DIRECTION_AGREES_WITH_BEARISH_REGIME")

    return StrategyPosture(POSTURE_STAY_OUT, iv_state, "DIRECTION_REGIME_CONFLICT")
