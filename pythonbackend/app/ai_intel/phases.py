"""Phase 1 — Pre-Open Intelligence (PR-9 / M2) — design §4.2.

09:08:15 -> hard deadline 09:11:00. Explicit non-goal: predicting the
opening price — Phase 1 CONSUMES an already-published indicative value
(preopen_source.py); it never predicts one.

Process (design §4.2), each step persisted in order so a mid-run crash never
loses the publishable rules output:
  1. Read Phase 0's Context Pack (one SQLite read — "Phase 1 needs zero
     heavy work" because Phase 0 already did it, design §9).
  2. Assemble the indicative-open snapshot + gap stats vs the pack's own
     prevDay close.
  3. Rules engine decides and is persisted FIRST as a CREATED row
     (rules_output_json) — publishable on its own, before any LLM call.
  4. One LLM review call, bounded by the ABSOLUTE REMAINING time to the
     09:11:00 deadline (not a fixed internal timeout — a late-starting
     Phase 1 must not let the LLM's own 20s+12s budget blow past the
     watchdog). Past the deadline, the rules output publishes with
     template text, degraded=True (design §12.8).
  5. Merge bounded adjustments, calibrate (passthrough + UNCALIBRATED tag
     until PR-13's real calibration layer exists — design §12.7), persist,
     transition CREATED -> READY.

Coexistence with the EXISTING 09:08 auto-selection (design §4.2): this
module never imports or calls auto_schedule/strategy_runner — it only reads
`strike_selection_master` (already-allowlisted, read-only) for today's S1-S5
selection, which `auto_schedule._fire_select` will have already written by
the time this runs at 09:08:15 (15 seconds after auto_schedule's own 09:08
fire). Coincidence of timing, not a dependency — if that row is missing,
Phase 1 degrades (SKIPPED_NO_SELECTION), it does not wait or retry against it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_IST = ZoneInfo("Asia/Kolkata")
PHASE1_DEADLINE_HHMM = (9, 13, 0)  # 09:13:00 IST — hard watchdog (moved from
# 09:11:00 when the Phase 1 fire shifted 09:08:15 → 09:10:00 so the pre-open
# prediction anchors to today's ~09:08 Strike Selection Master; keeps ~3 min of
# budget and still lands before the 09:14 pre-open late-cutoff).

# Lazy-pack-rebuild budgeting (see context_builder's "Lazy pack resolution").
# Phase 1 must never let a rebuild consume the LLM's own 20s + 12s retry
# budget, so the rebuild gets at most (time-to-deadline - this reserve).
PHASE1_LLM_BUDGET_RESERVE_SEC = 40.0
PACK_REBUILD_MAX_BUDGET_SEC = 90.0


def default_phase1_deadline(trading_date: str) -> datetime:
    d = date.fromisoformat(trading_date)
    return datetime(d.year, d.month, d.day, *PHASE1_DEADLINE_HHMM, tzinfo=_IST)


def _expected_move_pts(chain: dict[str, Any]) -> float | None:
    """design §4.5: 'expected_move_pts = ATM_straddle_price(nearest expiry)'
    — the raw straddle premium itself IS the expected-move estimate, no
    conversion needed. Reads the field PR-9 added to the pack payload."""
    return chain.get("atmStraddlePrice")


async def _gather_selected_strikes(index_name: str, trading_date: str) -> list[float] | None:
    """Today's S1-S5 from the Strike Selection Master (already-allowlisted,
    read-only) — None if auto-selection hasn't run/saved yet."""
    from app.services import strike_selection_master as sm
    current = await sm.get_current(index_name, trading_date)
    if not current or not current.get("strikes"):
        return None
    return [float(s["strike"]) for s in current["strikes"] if s.get("strike")]


def _median_strike(strikes: list[float] | None) -> float | None:
    """Opening ATM from the Strike Selection Master's S1–S5: the median of the
    ladder IS the ATM by construction (ATM±offsets), and taking the median is
    order-proof. None when the selection is absent/short."""
    if not strikes or len(strikes) < 3:
        return None
    return sorted(strikes)[len(strikes) // 2]


def _build_forecast_and_decision(
    *,
    pack: dict[str, Any],
    rules_output: dict[str, Any],
    calibrated_confidence: float | None,
    calibration_source: str | None,
    indicative_open: float | None,
    opening_atm: float | None,
) -> dict[str, Any]:
    """Premium Forecast + Decision Engine hook (docs/IMPL_PLAN_AI_DECISION_ENGINE.md §5).

    FAIL-OPEN by contract: any problem returns {} and the prediction persists
    without the new fields — this hook can never break Phase 1's 09:11
    deadline (pure math, no I/O) nor the existing pipeline. Deterministic and
    LLM-free: inputs are the pack + the RULES output (+ calibration scalars),
    never anything the LLM produced.
    """
    try:
        from app.ai_intel.contracts import AIRecommendationResult, MarketAnalysisResult
        from app.ai_intel.decision.decision_engine import compute_decision_score
        from app.ai_intel.forecast.premium_forecast import build_premium_forecast

        ma = MarketAnalysisResult.from_rules_output(
            rules_output, calibrated_confidence, calibration_source,
        )
        pf = build_premium_forecast(
            pack=pack, indicative_open=indicative_open, opening_atm=opening_atm,
        )
        if pf is None:
            logger.info("AI_DECISION_SKIPPED_NO_FORECAST | forecast inputs unusable (fail-open)")
            return {}
        chain = pack.get("chain") or {}
        price_section = pack.get("price") or {}
        context = {
            "priceRegime": (pack.get("regime") or {}).get("priceRegime"),
            "ivRankValue": (chain.get("ivRank") or {}).get("value"),
            "atrPts": (price_section.get("atrContext") or {}).get("atr"),
        }
        ds = compute_decision_score(ma, pf, context=context)
        rec = AIRecommendationResult.from_decision_score(ds, ma, pf)
        return {
            "premium_forecast_json": pf.to_dict(),
            "decision_json": rec.to_dict(),
        }
    except Exception as exc:  # noqa: BLE001 — advisory extra, never blocks the prediction
        logger.warning(
            "AI_DECISION_ENGINE_FAILED_OPEN | %s: %s", type(exc).__name__, exc,
        )
        return {}


async def _next_phase2_run_seq(index_name: str, trading_date: str) -> int:
    """1 if Phase 2 hasn't run today yet, else (max existing run_seq) + 1.
    Shared by the scheduler's event-fire path and the manual re-run route —
    unlike Phase 1 (which only ever uses run_seq 1 and 2), Phase 2's
    event-driven re-runs need a real incrementing sequence."""
    from db.ai_models import get_predictions_for_date
    preds = await get_predictions_for_date(trading_date, index_name)
    phase2_seqs = [p["run_seq"] for p in preds if p["phase"] == 2]
    return (max(phase2_seqs) + 1) if phase2_seqs else 1


def _phase1_verdict(
    phase1_direction: str | None, phase2_direction: str,
) -> tuple[str | None, str | None]:
    """Deterministic RULES-layer verdict (design §4.3 output contract) —
    compares THIS run's fresh direction call against the standing Phase-1
    thesis. This is computed at the rules layer, not by the LLM: PR-12 does
    not extend llm/schemas.py's LlmReviewResponse contract (the execution
    plan's own PR-12 file list has no llm/ entry), so the LLM's bounded
    authority stays exactly what Phase 1 already established (confidence
    down-only / NO_TRADE veto / strike re-rank) — design's "the LLM is asked
    to update — confirm/revise/withdraw" describes what the SYSTEM does as a
    whole (rules re-decide with fresh evidence; a veto can itself cause a
    withdrawal), not a new LLM output field.

    Returns (verdict, reason). (None, None) when there is no Phase-1
    prediction to compare against — Phase 2 can run standalone."""
    if phase1_direction is None:
        return None, None
    directional = ("UP", "DOWN")
    if phase1_direction in directional and phase2_direction == phase1_direction:
        return "CONFIRMED", None
    if phase1_direction not in directional and phase2_direction not in directional:
        return "CONFIRMED", None
    if phase1_direction in directional and phase2_direction in directional:
        return "REVISED", "DIRECTION_FLIP"
    if phase1_direction in directional and phase2_direction not in directional:
        return "WITHDRAWN", f"DOWNGRADED_TO_{phase2_direction}"
    return "REVISED", "NEW_DIRECTIONAL_CALL"  # phase1 was FLAT/NO_TRADE, phase2 found a direction


def _trend_probability(regime) -> float | None:
    """Provisional deterministic proxy for design §4.3's 'trend vs chop for
    the remainder of the day' — documented as such, mirroring
    direction_rules.py's own 'hand-set, not fitted' precedent (design §10-R13
    applies here identically): the Choppiness Index this SAME regime-features
    call already computes is bounded [0, 100], higher = choppier, so
    1 - chop/100 reads directly as a trend-likelihood. None when regime
    features aren't available yet (too few intraday bars — expected during
    the first ~42 minutes of the session, INDICATOR_LENGTH=14 * 3-min bars)."""
    if regime is None:
        return None
    chop = regime.indicator_snapshot.chop
    if chop is None:
        return None
    return max(0.0, min(1.0, 1.0 - chop / 100.0))


async def gather_phase2_evidence(
    index_name: str, trading_date: str,
) -> dict[str, Any] | None:
    """Live post-open evidence (design §4.3): a fresh windowed chain
    snapshot, today's opening-range H/L + live VWAP from the straddle
    candles the runner has already written this session, and live regime
    features recomputed over that SAME intraday series (the sanctioned reuse
    pattern regime_features.py's own docstring documents: "recomputing from
    the same stored candle series via the canonical function is reuse, not
    reimplementation" — here applied intraday instead of Phase 0's daily
    scale, since this needs live TODAY conviction, not the multi-day
    self-referential read Phase 0 uses it for).

    Returns None if today's S1-S5 selection is unavailable yet (mirrors
    Phase 1's SKIPPED_NO_SELECTION degrade — there is no ATM strike/expiry
    to build symbols from without it).

    NSE's option-chain endpoint has no server-side cache of its own (unlike
    Fyers' chain fetch, which caches for 30s) — this function is deliberately
    NOT called on every 20s scheduler tick; the scheduler throttles it to
    PHASE2_EVENT_CHECK_INTERVAL_SECONDS to avoid hammering NSE (a documented
    engineering choice, not stated verbatim in the design doc, made necessary
    by the exact data-source finding chain_features.py's own docstring
    already records)."""
    from app.services import strike_selection_master as sm

    current = await sm.get_current(index_name, trading_date)
    if not current or not current.get("strikes"):
        return None
    by_label = {s.get("label"): s for s in current["strikes"] if s.get("label")}
    atm = by_label.get("S3")
    if not atm or not atm.get("strike"):
        return None
    atm_strike = float(atm["strike"])

    from app.models.fyers_model import fetch_fyers_option_chain
    from app.models.market_model import fetch_nifty_chain
    from app.ai_intel.features import chain_features as cf
    from app.ai_intel import context_builder as cb

    fyers_raw = await cb._safe_call(
        "phase2_fyers_chain", cb._to_thread_call(fetch_fyers_option_chain, atm_strike),
    )
    nse_raw = await cb._safe_call("phase2_nse_chain", fetch_nifty_chain())
    chain = cf.merge_chain_sources(cf.normalize_fyers_chain(fyers_raw), cf.normalize_nse_chain(nse_raw))

    pcr = cf.compute_pcr(chain)
    max_pain_strike = cf.compute_max_pain(chain)
    # IV Rank is a carryover from Phase 0's pack (design lists live ADDITIONS
    # as chain snapshot/OI/premium/VWAP/range/regime — IV isn't among them,
    # and recomputing it here would need days_to_expiry plumbed through for
    # no real intraday benefit) — run_phase2 reads it straight off the pack,
    # exactly like Phase 1 does.

    from app.ai_intel import window as win
    strike_step = win.strike_step_for_index(index_name)
    window_result = win.compute_static_window(atm_strike, strike_step, None, False)
    in_window = win.strikes_within_window(window_result, [row["strike"] for row in chain])
    atm_window_abs_oi = sum(
        (row["ce"].get("oi") or 0) + (row["pe"].get("oi") or 0)
        for row in chain if row["strike"] in in_window
    ) if chain else None

    expiry_raw = current.get("expiry")
    straddle_bars: list[dict[str, Any]] = []
    regime = None
    if expiry_raw:
        from datetime import date as _date
        expiry_date = _date.fromisoformat(str(expiry_raw)[:10])
        expiry_yy, expiry_mm, expiry_dd = expiry_date.year % 100, expiry_date.month, expiry_date.day

        from db.ai_models import get_stored_candles_for_symbol_date
        straddle_sym = f"STRADDLE:{index_name}:{int(atm_strike)}"
        straddle_bars = await get_stored_candles_for_symbol_date(straddle_sym, trading_date)

        if straddle_bars:
            from app.ai_intel.scheduler import _derive_today_gains
            combined_ltp, combined_open, ce_gain, pe_gain = await _derive_today_gains(
                index_name, atm_strike, expiry_yy, expiry_mm, expiry_dd, trading_date,
            )
            from app.ai_intel.features.regime_features import compute_regime_features
            regime = compute_regime_features(straddle_bars, combined_ltp, combined_open, ce_gain, pe_gain)

    open_price = straddle_bars[0]["open"] if straddle_bars else None
    current_price = straddle_bars[-1]["close"] if straddle_bars else None

    live_vwap = None
    if straddle_bars:
        from app.models.indicator_model import compute_vwap_series, get_last_finite_value
        highs = [b["high"] for b in straddle_bars]
        lows = [b["low"] for b in straddle_bars]
        closes = [b["close"] for b in straddle_bars]
        volumes = [b.get("volume", 0) or 0 for b in straddle_bars]
        live_vwap = get_last_finite_value(compute_vwap_series(highs, lows, closes, volumes))

    from db.models import load_market_data
    live_spot_str = await cb._safe_call("phase2_live_spot", load_market_data("last_nifty_spot"))
    live_spot_price = float(live_spot_str) if live_spot_str else None

    return {
        "atm_strike": atm_strike,
        "spot_price": live_spot_price if live_spot_price is not None else atm_strike,
        "max_pain_strike": max_pain_strike,
        "pcr_oi": pcr.pcr_oi,
        "atm_window_abs_oi": atm_window_abs_oi,
        "open_price": open_price,
        "current_price": current_price,
        "live_vwap": live_vwap,
        "regime": regime,
        "price_regime": regime.price_regime.value if regime else None,
        "indicator_regime": regime.indicator_regime.value if regime else None,
    }


async def run_phase2(
    index_name: str,
    trading_date: str,
    run_seq: int | None = None,
    trigger_type: str = "SCHEDULED",
    job_name: str = "PHASE2",
) -> dict[str, Any]:
    """Phase 2 — Early-Session Intelligence (design §4.3). Never raises.
    Returns {status, prediction_id, degraded, phase1_verdict}.

    Unlike Phase 1, there is no hard external deadline to bound the LLM call
    against — client.review()'s own internal 20s+12s timeout budget is the
    only bound needed (design does not specify a Phase-2 analogue of the
    09:11:00 watchdog)."""
    from db.ai_models import (
        get_latest_prediction, insert_prediction,
        mark_prediction_ready, transition_prediction, update_prediction_fields,
        write_run_log,
    )
    from app.ai_intel import safety

    t0 = time.monotonic()

    async def _log_and_return(status: str, prediction_id: int | None = None,
                               degraded: bool | None = None,
                               phase1_verdict: str | None = None,
                               error: str | None = None) -> dict[str, Any]:
        await write_run_log({
            "run_date": trading_date, "job": job_name, "index_name": index_name,
            "status": status, "error": error,
            "duration_ms": int((time.monotonic() - t0) * 1000),
        })
        return {"status": status, "prediction_id": prediction_id,
                "degraded": degraded, "phase1_verdict": phase1_verdict}

    if not safety.is_master_enabled():
        logger.info("AI_PHASE2_SKIPPED_KILL_SWITCH | index=%s | date=%s", index_name, trading_date)
        return await _log_and_return("SKIPPED_KILL_SWITCH")

    # Pack is a cache, not a dependency — rebuild on demand (no external
    # deadline bounds Phase 2, so it gets the full default budget).
    from app.ai_intel.context_builder import ensure_context_pack
    resolution = await ensure_context_pack(index_name, trading_date)
    if resolution.pack is None:
        logger.warning(
            "AI_PHASE2_NO_PACK | index=%s | date=%s | reason=%s",
            index_name, trading_date, resolution.reason,
        )
        return await _log_and_return("SKIPPED_NO_PACK", error=resolution.reason)
    if resolution.source == "REBUILT":
        logger.info(
            "AI_PHASE2_PACK_REBUILT | index=%s | date=%s | %s",
            index_name, trading_date, resolution.reason,
        )
    pack_row = resolution.pack
    pack = json.loads(pack_row["payload_json"])

    if run_seq is None:
        run_seq = await _next_phase2_run_seq(index_name, trading_date)

    evidence = await gather_phase2_evidence(index_name, trading_date)
    if evidence is None:
        logger.warning("AI_PHASE2_NO_SELECTION | index=%s | date=%s", index_name, trading_date)
        return await _log_and_return("SKIPPED_NO_SELECTION")

    chain_section = pack.get("chain") or {}
    price_section = pack.get("price") or {}
    atr = ((price_section.get("atrContext") or {}).get("atr"))
    iv_rank_value = ((chain_section.get("ivRank") or {}).get("value"))

    from app.ai_intel.rules.direction_rules import decide
    rules_output = decide(
        spot_price=evidence["spot_price"],
        atm_strike=evidence["atm_strike"],
        max_pain_strike=evidence["max_pain_strike"],
        pcr_oi=evidence["pcr_oi"],
        price_regime=evidence["price_regime"],
        indicator_regime=evidence["indicator_regime"],
        iv_rank_value=iv_rank_value,
        atr=atr,
        expected_move_pts=_expected_move_pts(chain_section),
    )

    phase1_row = await get_latest_prediction(index_name, 1, trading_date)
    phase1_direction = phase1_row.get("direction") if phase1_row else None
    verdict, verdict_reason = _phase1_verdict(phase1_direction, rules_output["direction"])
    trend_probability = _trend_probability(evidence["regime"])
    # design §4.3: bias_whole_day is a distinct output field, but no separate
    # whole-day-bias computation exists in the rules engine yet — setting it
    # equal to this run's direction is the honest choice (never fabricating a
    # differentiated number the system doesn't actually compute).
    bias_whole_day = rules_output["direction"]

    from app.ai_intel.llm.narrative import build_direction_factors
    prediction_id = await insert_prediction({
        "trading_date": trading_date, "index_name": index_name, "phase": 2,
        "run_seq": run_seq, "trigger_type": trigger_type,
        "context_pack_id": pack_row["id"], "prompt_version": "p2@v1",
        "direction": rules_output["direction"],
        "confidence_raw": rules_output["confidence_raw"],
        "strategy_rec": rules_output["strategy_rec"],
        "strikes_json": rules_output["strikes_json"],
        "entry_window": rules_output["entry_window"],
        "bias_whole_day": bias_whole_day,
        "trend_probability": trend_probability,
        "phase1_verdict": verdict,
        "rules_output_json": rules_output,
        "risk_json": rules_output["risk_json"],
        "factors_json": build_direction_factors(rules_output, pack),
    })
    logger.info(
        "AI_PHASE2_RULES_PERSISTED | index=%s | date=%s | prediction_id=%s | direction=%s | "
        "verdict=%s | verdict_reason=%s | trigger=%s",
        index_name, trading_date, prediction_id, rules_output["direction"],
        verdict, verdict_reason, trigger_type,
    )

    from app.ai_intel.llm.client import review as llm_review
    llm_outcome = await llm_review(rules_output, pack, phase="phase2", prompt_version="p2@v1")

    from app.ai_intel.calibration import get_calibrated_confidence
    calibrated_confidence, calibration_source = await get_calibrated_confidence(
        index_name, llm_outcome.confidence_calibrated_input,
    )
    merge_fields = {
        "direction": llm_outcome.direction,
        "confidence_calibrated": calibrated_confidence,
        "calibration_source": calibration_source,
        "strikes_json": llm_outcome.strikes_json,
        "llm_disagreement": 1 if llm_outcome.llm_disagreement else 0,
        "reasoning": llm_outcome.reasoning,
        "evidence_json": llm_outcome.evidence_json,
        "degraded": 1 if llm_outcome.degraded else 0,
        "raw_response_json": llm_outcome.raw_response_json,
        "latency_ms": llm_outcome.latency_ms,
        "model": llm_outcome.model,
    }
    risk_json = dict(rules_output.get("risk_json") or {})
    if llm_outcome.risk_narrative:
        risk_json["narrative"] = llm_outcome.risk_narrative
    merge_fields["risk_json"] = risk_json

    # ── Premium Forecast + Decision Engine (deterministic, fail-open) ────────
    # Phase 2 runs after the open: the ACTUAL spot is the forecast input and
    # the selection's ATM (evidence) is the anchor — the contracts actually
    # being traded (review Q3).
    merge_fields.update(_build_forecast_and_decision(
        pack=pack, rules_output=rules_output,
        calibrated_confidence=merge_fields.get("confidence_calibrated"),
        calibration_source=merge_fields.get("calibration_source"),
        indicative_open=evidence.get("spot_price"),
        opening_atm=evidence.get("atm_strike"),
    ))

    await update_prediction_fields(prediction_id, merge_fields)
    superseded_same_phase = await mark_prediction_ready(prediction_id)

    from app.ai_intel import timeline
    final_direction = merge_fields.get("direction", rules_output["direction"])
    await timeline.record_ready(
        {"trading_date": trading_date, "index_name": index_name, "id": prediction_id,
         "direction": final_direction, "confidence_calibrated": merge_fields.get("confidence_calibrated")},
        index_price=evidence.get("current_price"),
    )
    for superseded_id in superseded_same_phase:
        await timeline.record_supersession(
            trading_date, index_name, superseded_id, prediction_id, "NEWER_RUN_SEQ",
            final_direction, merge_fields.get("confidence_calibrated"),
            index_price=evidence.get("current_price"),
        )
    await timeline.record_verdict(
        trading_date, index_name, prediction_id, verdict, verdict_reason,
        final_direction, merge_fields.get("confidence_calibrated"),
        index_price=evidence.get("current_price"),
    )

    # Cross-phase supersession (design §6.5): a REVISED/WITHDRAWN verdict
    # supersedes the standing Phase-1 row — but ONLY if it is still READY (a
    # later Phase-1 run_seq, or a prior Phase-2 verdict, may have already
    # moved it on; superseding an already-non-READY row would violate the
    # state machine and is simply skipped, not an error).
    if verdict in ("REVISED", "WITHDRAWN") and phase1_row and phase1_row.get("status") == "READY":
        await transition_prediction(
            phase1_row["id"], "SUPERSEDED", reason="PHASE2_VERDICT",
            actor="ENGINE", superseded_by=prediction_id,
        )
        logger.info(
            "AI_PHASE1_SUPERSEDED_BY_PHASE2_VERDICT | index=%s | date=%s | "
            "phase1_id=%s | phase2_id=%s | verdict=%s",
            index_name, trading_date, phase1_row["id"], prediction_id, verdict,
        )
        await timeline.record_supersession(
            trading_date, index_name, phase1_row["id"], prediction_id, "PHASE2_VERDICT",
            final_direction, merge_fields.get("confidence_calibrated"),
            index_price=evidence.get("current_price"),
        )

    degraded = bool(llm_outcome.degraded)
    logger.info(
        "AI_PHASE2_READY | index=%s | date=%s | prediction_id=%s | degraded=%s | verdict=%s",
        index_name, trading_date, prediction_id, degraded, verdict,
    )
    return await _log_and_return(
        "READY", prediction_id=prediction_id, degraded=degraded, phase1_verdict=verdict,
    )


async def run_phase1(
    index_name: str,
    trading_date: str,
    run_seq: int = 1,
    trigger_type: str = "SCHEDULED",
    deadline: datetime | None = None,
    now: datetime | None = None,
    job_name: str = "PRE_OPEN",
) -> dict[str, Any]:
    """Never raises. Returns {status, prediction_id, degraded, late_open_mode}.
    `deadline`/`now` are injectable for the watchdog test (simulated clock,
    per the AC) — production callers omit both and get the real 09:11:00 IST
    cutoff. `job_name` lets the scheduler tag the 09:15:30 late_open_mode
    re-arm run distinctly in `ai_run_log` (PRE_OPEN_REARM) from the initial
    09:08:15 fire (PRE_OPEN) — the same underlying logic, a different
    run-log identity so restart reconstruction can tell them apart."""
    from db.ai_models import (
        insert_prediction, mark_prediction_ready,
        update_prediction_fields, write_run_log,
    )
    from app.ai_intel import safety

    t0 = time.monotonic()
    now = now or datetime.now(_IST)
    deadline = deadline or default_phase1_deadline(trading_date)

    async def _log_and_return(status: str, prediction_id: int | None = None,
                               degraded: bool | None = None,
                               late_open_mode: bool | None = None,
                               error: str | None = None) -> dict[str, Any]:
        await write_run_log({
            "run_date": trading_date, "job": job_name, "index_name": index_name,
            "status": status, "error": error,
            "duration_ms": int((time.monotonic() - t0) * 1000),
        })
        return {"status": status, "prediction_id": prediction_id,
                "degraded": degraded, "late_open_mode": late_open_mode}

    if not safety.is_master_enabled():
        logger.info("AI_PHASE1_SKIPPED_KILL_SWITCH | index=%s | date=%s", index_name, trading_date)
        return await _log_and_return("SKIPPED_KILL_SWITCH")

    # The pack is a cache, not a hard dependency: rebuild it on demand if the
    # post-close job never ran (design correction — see context_builder's
    # "Lazy pack resolution" note). The rebuild budget is bounded by the
    # ABSOLUTE remaining time to the 09:11:00 deadline minus a reserve for
    # the LLM call, so a slow rebuild can never eat Phase 1's own watchdog.
    from app.ai_intel.context_builder import ensure_context_pack
    pack_budget = min(
        PACK_REBUILD_MAX_BUDGET_SEC,
        (deadline - datetime.now(_IST)).total_seconds() - PHASE1_LLM_BUDGET_RESERVE_SEC,
    )
    resolution = await ensure_context_pack(index_name, trading_date, timeout=pack_budget)
    if resolution.pack is None:
        logger.warning(
            "AI_PHASE1_NO_PACK | index=%s | date=%s | reason=%s",
            index_name, trading_date, resolution.reason,
        )
        return await _log_and_return("SKIPPED_NO_PACK", error=resolution.reason)
    if resolution.source == "REBUILT":
        logger.info(
            "AI_PHASE1_PACK_REBUILT | index=%s | date=%s | %s",
            index_name, trading_date, resolution.reason,
        )
    pack_row = resolution.pack
    pack = json.loads(pack_row["payload_json"])

    selected_strikes = await _gather_selected_strikes(index_name, trading_date)
    if selected_strikes is None:
        logger.warning("AI_PHASE1_NO_SELECTION | index=%s | date=%s", index_name, trading_date)
        return await _log_and_return("SKIPPED_NO_SELECTION")

    # Re-anchor the pack's ATM to today's Strike Selection Master S3 (the strike
    # we will actually trade) so the pre-open prediction AND the AI-vs-Master
    # agreement strip predict on that strike. The pack was built at 15:45 the
    # prior day, anchored to that day's S3; today's master (written ~09:08) can
    # differ. Phase 2 already uses master S3 — this closes the pre-open gap.
    # Surgical (only ATM-anchored fields move); fail-open (keeps the stored pack).
    master_atm = _median_strike(selected_strikes)
    pack_atm = (pack.get("chain") or {}).get("atmStrike")
    if (master_atm is not None and pack_atm is not None
            and float(master_atm) != float(pack_atm)):
        from app.ai_intel.context_builder import reanchor_pack_to_master_atm
        reanchored = await reanchor_pack_to_master_atm(
            pack, index_name, trading_date, float(master_atm),
            selected_strikes, new_revision=int(pack_row.get("revision") or 1) + 1,
        )
        if reanchored is not None:
            pack_row = reanchored
            pack = reanchored["payload_json"]

    from app.ai_intel.features.preopen_source import fetch_indicative_open
    open_snapshot = await fetch_indicative_open(index_name)
    late_open_mode = open_snapshot is None

    chain = pack.get("chain") or {}
    price_section = pack.get("price") or {}
    regime = pack.get("regime") or {}

    spot_price = open_snapshot["price"] if open_snapshot else chain.get("spotPrice")

    from app.ai_intel.rules.direction_rules import decide
    rules_output = decide(
        spot_price=spot_price,
        atm_strike=chain.get("atmStrike"),
        max_pain_strike=chain.get("maxPainStrike"),
        pcr_oi=((chain.get("pcr") or {}).get("pcrOi")),
        price_regime=regime.get("priceRegime"),
        indicator_regime=regime.get("indicatorRegime"),
        iv_rank_value=((chain.get("ivRank") or {}).get("value")),
        atr=((price_section.get("atrContext") or {}).get("atr")),
        expected_move_pts=_expected_move_pts(chain),
    )

    from app.ai_intel.llm.narrative import build_direction_factors
    prediction_id = await insert_prediction({
        "trading_date": trading_date, "index_name": index_name, "phase": 1,
        "run_seq": run_seq, "trigger_type": trigger_type,
        "context_pack_id": pack_row["id"], "prompt_version": "p1@v1",
        "direction": rules_output["direction"],
        "confidence_raw": rules_output["confidence_raw"],
        "strategy_rec": rules_output["strategy_rec"],
        "strikes_json": rules_output["strikes_json"],
        "entry_window": rules_output["entry_window"],
        "rules_output_json": rules_output,
        "risk_json": rules_output["risk_json"],
        "late_open_mode": 1 if late_open_mode else 0,
        "factors_json": build_direction_factors(rules_output, pack),
    })
    logger.info(
        "AI_PHASE1_RULES_PERSISTED | index=%s | date=%s | prediction_id=%s | direction=%s",
        index_name, trading_date, prediction_id, rules_output["direction"],
    )

    remaining = (deadline - datetime.now(_IST)).total_seconds()
    llm_outcome = None
    if remaining <= 0:
        logger.warning(
            "AI_PHASE1_DEADLINE_ALREADY_PASSED | index=%s | date=%s | remaining=%.1fs",
            index_name, trading_date, remaining,
        )
    else:
        from app.ai_intel.llm.client import review as llm_review
        try:
            llm_outcome = await asyncio.wait_for(
                llm_review(rules_output, pack, phase="phase1", prompt_version="p1@v1"),
                timeout=remaining,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "AI_PHASE1_WATCHDOG_TRIPPED | index=%s | date=%s | budget=%.1fs",
                index_name, trading_date, remaining,
            )
            llm_outcome = None

    if llm_outcome is not None:
        from app.ai_intel.calibration import get_calibrated_confidence
        calibrated_confidence, calibration_source = await get_calibrated_confidence(
            index_name, llm_outcome.confidence_calibrated_input,
        )
        merge_fields = {
            "direction": llm_outcome.direction,
            "confidence_calibrated": calibrated_confidence,
            "calibration_source": calibration_source,
            "strikes_json": llm_outcome.strikes_json,
            "llm_disagreement": 1 if llm_outcome.llm_disagreement else 0,
            "reasoning": llm_outcome.reasoning,
            "evidence_json": llm_outcome.evidence_json,
            "degraded": 1 if llm_outcome.degraded else 0,
            "raw_response_json": llm_outcome.raw_response_json,
            "latency_ms": llm_outcome.latency_ms,
            "model": llm_outcome.model,
        }
        risk_json = dict(rules_output.get("risk_json") or {})
        if llm_outcome.risk_narrative:
            risk_json["narrative"] = llm_outcome.risk_narrative
        merge_fields["risk_json"] = risk_json
        degraded = llm_outcome.degraded
    else:
        # Watchdog tripped BEFORE even attempting the call — no LLMReviewOutcome
        # exists to merge; publish the rules output with the same structured,
        # non-LLM narrative client.py's own degraded path uses (design §12.8;
        # "LLM optional" — narrative.py cites real pack numbers, never a bare
        # placeholder sentence).
        from app.ai_intel.llm.narrative import build_rules_only_evidence, build_rules_only_reasoning
        from app.ai_intel.calibration import get_calibrated_confidence
        calibrated_confidence, calibration_source = await get_calibrated_confidence(
            index_name, rules_output["confidence_raw"],
        )
        merge_fields = {
            "direction": rules_output["direction"],
            "confidence_calibrated": calibrated_confidence,
            "calibration_source": calibration_source,
            "strikes_json": rules_output["strikes_json"],
            "llm_disagreement": 0,
            "reasoning": build_rules_only_reasoning(rules_output, pack),
            "evidence_json": build_rules_only_evidence(rules_output, pack),
            "degraded": 1,
            "risk_json": rules_output.get("risk_json") or {},
        }
        degraded = True

    # ── Premium Forecast + Decision Engine (deterministic, fail-open) ────────
    merge_fields.update(_build_forecast_and_decision(
        pack=pack, rules_output=rules_output,
        calibrated_confidence=merge_fields.get("confidence_calibrated"),
        calibration_source=merge_fields.get("calibration_source"),
        indicative_open=(open_snapshot["price"] if open_snapshot else None),
        opening_atm=_median_strike(selected_strikes),
    ))

    await update_prediction_fields(prediction_id, merge_fields)
    superseded_same_phase = await mark_prediction_ready(prediction_id)

    from app.ai_intel import timeline
    final_direction = merge_fields.get("direction", rules_output["direction"])
    await timeline.record_ready(
        {"trading_date": trading_date, "index_name": index_name, "id": prediction_id,
         "direction": final_direction, "confidence_calibrated": merge_fields.get("confidence_calibrated")},
        index_price=spot_price,
    )
    for superseded_id in superseded_same_phase:
        await timeline.record_supersession(
            trading_date, index_name, superseded_id, prediction_id, "LATE_OPEN_REARM",
            final_direction, merge_fields.get("confidence_calibrated"), index_price=spot_price,
        )

    logger.info(
        "AI_PHASE1_READY | index=%s | date=%s | prediction_id=%s | degraded=%s | late_open_mode=%s",
        index_name, trading_date, prediction_id, degraded, late_open_mode,
    )
    return await _log_and_return(
        "READY", prediction_id=prediction_id, degraded=degraded,
        late_open_mode=late_open_mode,
    )
