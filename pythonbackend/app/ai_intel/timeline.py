"""Confidence-evolution timeline (PR-13 / M4) — design §4.6.

"An append-only row for every stance-relevant event — prediction READY,
supersession, Phase-2 verdict, event-trigger firing (logged even when the
debounce suppresses a re-run), and 15-minute deterministic re-scores
(09:18-15:15) in which the rules engine recomputes direction score and
confidence against live VWAP/ΔOI/price with no LLM call."

Advisory telemetry only (design §12 safety invariant, restated verbatim in
§4.6): "no timeline event may trigger any action; re-runs remain governed
solely by §4.3's debounced triggers." Every function here only WRITES rows —
nothing here reads its own output to decide anything.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_IST = ZoneInfo("Asia/Kolkata")

KIND_READY = "READY"
KIND_SUPERSEDED = "SUPERSEDED"
KIND_VERDICT = "VERDICT"
KIND_EVENT_TRIGGER = "EVENT_TRIGGER"
KIND_RESCORE_15M = "RESCORE_15M"

RESCORE_START_TIME_IST = "09:18:00"
RESCORE_END_TIME_IST = "15:15:00"
RESCORE_INTERVAL_SECONDS = 15 * 60


async def _append(
    trading_date: str, index_name: str, prediction_id: int | None, kind: str,
    direction: str | None, confidence_calibrated: float | None,
    index_price: float | None, drivers_json: dict[str, Any] | None = None,
) -> None:
    from db.ai_models import append_timeline_event
    try:
        await append_timeline_event({
            "trading_date": trading_date, "index_name": index_name,
            "prediction_id": prediction_id, "kind": kind,
            "direction": direction, "confidence_calibrated": confidence_calibrated,
            "index_price": index_price, "drivers_json": drivers_json,
        })
    except Exception as exc:
        # Telemetry must never break the run it's recording — a failed
        # timeline write is logged and swallowed, exactly like every other
        # AI job's own "never raises" contract.
        logger.warning("AI_TIMELINE_WRITE_FAILED | kind=%s | error=%s", kind, exc)


async def record_ready(prediction: dict[str, Any], index_price: float | None = None) -> None:
    """A prediction transitioned CREATED -> READY (Phase 1 or Phase 2)."""
    await _append(
        prediction["trading_date"], prediction["index_name"], prediction["id"],
        KIND_READY, prediction.get("direction"), prediction.get("confidence_calibrated"),
        index_price,
    )


async def record_supersession(
    trading_date: str, index_name: str, old_prediction_id: int, new_prediction_id: int,
    reason: str, direction: str | None = None, confidence_calibrated: float | None = None,
    index_price: float | None = None,
) -> None:
    """The standing call changed — either same-phase (a newer run_seq) or
    cross-phase (a Phase-2 verdict). `direction`/`confidence_calibrated`
    describe the NEW standing prediction."""
    await _append(
        trading_date, index_name, new_prediction_id, KIND_SUPERSEDED,
        direction, confidence_calibrated, index_price,
        drivers_json={"supersededPredictionId": old_prediction_id, "reason": reason},
    )


async def record_verdict(
    trading_date: str, index_name: str, prediction_id: int, verdict: str,
    verdict_reason: str | None, direction: str | None, confidence_calibrated: float | None,
    index_price: float | None = None,
) -> None:
    """A Phase-2 run computed a phase1_verdict (CONFIRMED/REVISED/WITHDRAWN)
    — a separate mark from the supersession row (a CONFIRMED verdict never
    supersedes anything but is still a stance-relevant event worth marking)."""
    await _append(
        trading_date, index_name, prediction_id, KIND_VERDICT,
        direction, confidence_calibrated, index_price,
        drivers_json={"verdict": verdict, "reason": verdict_reason},
    )


async def record_event_trigger(
    trading_date: str, index_name: str, trigger_type: str, reason: str | None,
    rerun_fired: bool, prediction_id: int | None = None,
) -> None:
    """Fires even when `can_fire()` debounces the actual re-run (design:
    'logged even when the debounce suppresses a re-run') — `rerun_fired`
    records which case this was."""
    await _append(
        trading_date, index_name, prediction_id, KIND_EVENT_TRIGGER,
        None, None, None,
        drivers_json={"triggerType": trigger_type, "reason": reason, "rerunFired": rerun_fired},
    )


# ── 15-min deterministic re-scores (design §4.6) ────────────────────────────

def is_within_rescore_window(now: datetime) -> bool:
    now_sec = now.hour * 3600 + now.minute * 60 + now.second

    def _to_sec(hhmmss: str) -> int:
        h, m, s = hhmmss.split(":")
        return int(h) * 3600 + int(m) * 60 + int(s)
    return _to_sec(RESCORE_START_TIME_IST) <= now_sec <= _to_sec(RESCORE_END_TIME_IST)


async def run_periodic_rescore(index_name: str, trading_date: str) -> dict[str, Any]:
    """Recompute direction + calibrated confidence against LIVE evidence at
    zero LLM cost, and append ONE `RESCORE_15M` timeline row against the
    CURRENT standing prediction (Phase 2's latest if it exists, else Phase
    1's) — no new `ai_predictions` row, no LLM call (design §4.6). Never
    raises; returns {"status": ...} for the scheduler's own logging."""
    from db.ai_models import get_latest_prediction

    standing = await get_latest_prediction(index_name, 2, trading_date)
    if standing is None:
        standing = await get_latest_prediction(index_name, 1, trading_date)
    if standing is None:
        return {"status": "SKIPPED_NO_STANDING_PREDICTION"}

    from app.ai_intel.phases import gather_phase2_evidence
    evidence = await gather_phase2_evidence(index_name, trading_date)
    if evidence is None:
        return {"status": "SKIPPED_NO_EVIDENCE"}

    # Pack is a cache, not a dependency (see context_builder's "Lazy pack
    # resolution") — a re-score can rebuild it on demand like any other phase.
    from app.ai_intel.context_builder import ensure_context_pack
    import json
    resolution = await ensure_context_pack(index_name, trading_date)
    if resolution.pack is None:
        return {"status": "SKIPPED_NO_PACK", "reason": resolution.reason}
    pack = json.loads(resolution.pack["payload_json"])
    chain_section = pack.get("chain") or {}
    price_section = pack.get("price") or {}

    from app.ai_intel.rules.direction_rules import decide
    from app.ai_intel.phases import _expected_move_pts, _trend_probability
    rules_output = decide(
        spot_price=evidence["spot_price"], atm_strike=evidence["atm_strike"],
        max_pain_strike=evidence["max_pain_strike"], pcr_oi=evidence["pcr_oi"],
        price_regime=evidence["price_regime"], indicator_regime=evidence["indicator_regime"],
        iv_rank_value=((chain_section.get("ivRank") or {}).get("value")),
        atr=((price_section.get("atrContext") or {}).get("atr")),
        expected_move_pts=_expected_move_pts(chain_section),
    )

    from app.ai_intel.calibration import get_calibrated_confidence
    calibrated, _source = await get_calibrated_confidence(index_name, rules_output["confidence_raw"])

    drivers = {
        "directionComponents": rules_output.get("direction_components"),
        "priceRegime": evidence.get("price_regime"),
        "trendProbability": _trend_probability(evidence.get("regime")),
    }
    await _append(
        trading_date, index_name, standing["id"], KIND_RESCORE_15M,
        rules_output["direction"], calibrated, evidence.get("current_price"),
        drivers_json=drivers,
    )
    return {"status": "RECORDED", "direction": rules_output["direction"]}
