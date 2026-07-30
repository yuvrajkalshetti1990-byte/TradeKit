"""AI Market Intelligence Engine API (PR-2+ / M0+).

  GET  /api/v1/ai-intel/settings   — current persisted AI settings
  PUT  /api/v1/ai-intel/settings   — validate + persist AI settings
  GET  /api/v1/ai-intel/status     — engine state, circuit breaker, run log (PR-9)
  POST /api/v1/ai-intel/run/{phase} — manual re-run, rate-limited 1/min (PR-9)
  GET  /api/v1/ai-intel/today       — latest READY prediction per phase + agreement (PR-10)
  GET  /api/v1/ai-intel/predictions — paged history joined with outcomes (PR-10)
  GET  /api/v1/ai-intel/timeline    — confidence-evolution timeline for a session (PR-13)
  GET  /api/v1/ai-intel/scoreboard  — accuracy/calibration/adoption-gate report (PR-13)

Advisory-only. No broker calls, no engine control, no LIVE enablement, no
execution side effects. This module grows with later PRs (today/predictions/
timeline/scoreboard) — see execution plan §7 for the full endpoint table.

Auth: covered automatically by the app-wide ApiAuthMiddleware once mounted —
PUT/POST (mutating methods) require X-API-Key on every path; GET stays
public like every other read-only status endpoint in this codebase.
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Body
from fastapi.responses import JSONResponse

from app.services import ai_settings as ais

router = APIRouter(prefix="/api/v1/ai-intel", tags=["ai-intel"])

_IST = ZoneInfo("Asia/Kolkata")


@router.get("/settings")
async def get_settings() -> dict[str, Any]:
    return {"status": "success", "data": ais.load_settings()}


@router.put("/settings")
async def put_settings(payload: dict[str, Any] = Body(...)) -> Any:
    try:
        saved = ais.save_settings(payload or {})
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={"status": "error", "code": "INVALID_AI_SETTINGS",
                     "message": str(exc)},
        )
    return {"status": "success", "data": saved}


@router.get("/status")
async def get_status() -> dict[str, Any]:
    """Engine on/off, circuit-breaker state, scheduler timing, today's
    ai_run_log rows, and every stamped version (design §6.3 — "a prompt
    change never silently pollutes a track record")."""
    from app.ai_intel import safety
    from app.ai_intel.scheduler import scheduler_status
    from app.ai_intel.rules.direction_rules import load_rule_params
    from db.ai_models import get_run_log

    settings = ais.load_settings()
    today = datetime.now(_IST).strftime("%Y-%m-%d")
    recent_runs = await get_run_log(today)
    params = load_rule_params()

    # Readiness must validate the SELECTED provider against what is actually
    # configured — a green engine with an unconfigured provider silently
    # publishes rules-only, which is exactly the failure this surfaces.
    from app.ai_intel.llm import providers as llm_providers
    from app.services import ai_credentials as creds
    selected_provider = llm_providers.normalize_provider(settings.get("llmProvider"))
    provider_status = creds.get_status(selected_provider).to_dict()
    llm_ready = llm_providers.is_provider_configured(selected_provider)

    return {
        "status": "success",
        "data": {
            "masterEnabled": settings.get("masterEnabled", False),
            "indices": settings.get("indices", []),
            "llmProvider": selected_provider,
            "llmReady": llm_ready,
            "llmCredential": provider_status,
            # Honest single-line reason the UI can render verbatim.
            "llmReadyReason": (
                None if llm_ready else
                f"{selected_provider} is selected but has no credential configured — "
                f"predictions will publish rules-only (degraded)."
            ),
            "circuitBreaker": safety.get_circuit_state(),
            "scheduler": scheduler_status(),
            "recentRunLog": recent_runs,
            "rulesVersion": params.get("version"),
            "promptVersions": {"phase1": "p1@v1", "phase2": "p2@v1", "phase0": "p0@v1"},
        },
    }


# Manual re-run rate limiting — 1/min/phase/index (design §7.2, execution
# plan §7). In-module timestamp store, matching the plan's own "in-module
# timestamp" wording — not persisted, resets on restart (a restart-caused
# early re-run is harmless; this exists to stop rapid clicking, not to
# survive a process bounce).
_last_manual_run: dict[str, float] = {}
_RATE_LIMIT_SECONDS = 60.0

_KNOWN_PHASES = frozenset({"phase0", "phase1", "phase2"})
_IMPLEMENTED_PHASES = frozenset({"phase1", "phase2"})  # phase0 remains a PR-9 follow-on


@router.post("/run/{phase}")
async def post_run_phase(phase: str, payload: dict[str, Any] = Body(...)) -> Any:
    """Manual re-run trigger. The kill switch is NOT checked here separately
    — phases.run_phase1 already checks it itself (every AI job does) and
    returns a SKIPPED_KILL_SWITCH result rather than an error, consistent
    with every other AI job's behavior when disabled."""
    if phase not in _KNOWN_PHASES:
        return JSONResponse(status_code=404, content={
            "status": "error", "code": "UNKNOWN_PHASE",
            "message": f"Unsupported phase: {phase}",
        })
    if phase not in _IMPLEMENTED_PHASES:
        return JSONResponse(status_code=501, content={
            "status": "error", "code": "PHASE_NOT_YET_IMPLEMENTED",
            "message": f"Manual re-run for {phase} is not implemented yet.",
        })

    index = (payload or {}).get("index", "NIFTY")
    key = f"{phase}:{index}"
    now_monotonic = time.monotonic()
    last = _last_manual_run.get(key)
    if last is not None and (now_monotonic - last) < _RATE_LIMIT_SECONDS:
        wait_s = _RATE_LIMIT_SECONDS - (now_monotonic - last)
        return JSONResponse(status_code=429, content={
            "status": "error", "code": "RATE_LIMITED",
            "message": f"Manual re-run rate-limited; retry in {wait_s:.0f}s",
        })
    _last_manual_run[key] = now_monotonic

    from app.ai_intel import phases
    trading_date = datetime.now(_IST).strftime("%Y-%m-%d")
    if phase == "phase2":
        next_seq = await phases._next_phase2_run_seq(index, trading_date)
        result = await phases.run_phase2(index, trading_date, run_seq=next_seq, trigger_type="MANUAL")
    else:
        result = await phases.run_phase1(index, trading_date, trigger_type="MANUAL")
    return {"status": "success", "data": result}


_JSON_PREDICTION_FIELDS = (
    "strikes_json", "rules_output_json", "llm_adjustments_json", "risk_json",
    "evidence_json", "factors_json",
    "premium_forecast_json", "decision_json",
)


def _serialize_prediction(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """Parse the JSON-string columns; camelCase the response (frontend
    convention throughout this codebase — see ai_settings' own responses)."""
    if row is None:
        return None
    import json
    parsed = dict(row)
    for field in _JSON_PREDICTION_FIELDS:
        raw = parsed.get(field)
        if isinstance(raw, str):
            try:
                parsed[field] = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                parsed[field] = None
    return {
        "id": parsed.get("id"), "tradingDate": parsed.get("trading_date"),
        "indexName": parsed.get("index_name"), "phase": parsed.get("phase"),
        "runSeq": parsed.get("run_seq"), "triggerType": parsed.get("trigger_type"),
        "status": parsed.get("status"), "isLatest": bool(parsed.get("is_latest")),
        "direction": parsed.get("direction"),
        "confidenceRaw": parsed.get("confidence_raw"),
        "confidenceCalibrated": parsed.get("confidence_calibrated"),
        "calibrationSource": parsed.get("calibration_source"),
        "strategyRec": parsed.get("strategy_rec"),
        "strikesJson": parsed.get("strikes_json"),
        "entryWindow": parsed.get("entry_window"),
        "riskJson": parsed.get("risk_json"),
        "reasoning": parsed.get("reasoning"),
        "evidenceJson": parsed.get("evidence_json"),
        "factorsJson": parsed.get("factors_json"),
        # AI Decision Engine (additive — None on pre-feature rows).
        "premiumForecast": parsed.get("premium_forecast_json"),
        "decision": parsed.get("decision_json"),
        "degraded": bool(parsed.get("degraded")),
        "lateOpenMode": bool(parsed.get("late_open_mode")),
        "llmDisagreement": bool(parsed.get("llm_disagreement")),
        "model": parsed.get("model"), "promptVersion": parsed.get("prompt_version"),
        "latencyMs": parsed.get("latency_ms"), "createdAt": parsed.get("created_at"),
        # Outcome fields — present only via get_predictions_paged's LEFT JOIN;
        # None on /today's per-phase reads (mark_prediction_ready rows only).
        "actualOpenDirection": parsed.get("actual_open_direction"),
        "actualOpenMovePct": parsed.get("actual_open_move_pct"),
        "actualDayDirection": parsed.get("actual_day_direction"),
        "actualDayMovePct": parsed.get("actual_day_move_pct"),
        "directionHit": parsed.get("direction_hit"),
        "brier": parsed.get("brier"),
        "evaluatedAt": parsed.get("evaluated_at"),
    }


def _build_agreement(
    ai_strikes_json: list[dict[str, Any]] | None,
    master_current: dict[str, Any] | None,
    full_ladder: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Per-slot (S1-S5) agreement between the AI's own ladder read (rebuilt
    from the SAME atm_strike the pack used, via strike_rules — never the
    windowed strikes_json subset, which only has the top-3) and what the
    Strike Selection Master actually selected today. design §4.2/§8.1:
    'displayed next to the Strike Selection Master's choice with an
    agreement/disagreement badge — it does not modify it.'"""
    if not master_current or not master_current.get("strikes"):
        return {"available": False, "reason": "NO_MASTER_SELECTION", "slots": []}
    if not full_ladder:
        return {"available": False, "reason": "NO_AI_LADDER", "slots": []}

    master_by_label = {s.get("label"): s.get("strike") for s in master_current["strikes"]}
    slots = []
    for entry in full_ladder:
        label = entry["label"]
        master_strike = master_by_label.get(label)
        ai_strike = entry["strike"]
        agrees = master_strike is not None and float(master_strike) == float(ai_strike)
        slots.append({
            "label": label, "role": entry["role"], "aiStrike": ai_strike,
            "masterStrike": master_strike, "agrees": agrees,
        })
    recommended_labels = {row["label"] for row in (ai_strikes_json or [])}
    return {
        "available": True, "reason": None, "slots": slots,
        "masterSource": master_current.get("source"),
        "aiRecommendedLabels": sorted(recommended_labels),
    }


@router.get("/today")
async def get_today(index: str = "NIFTY") -> dict[str, Any]:
    """Latest READY prediction per phase, the pack this session used, and the
    AI-vs-Strike-Master agreement strip (design §4.2/§8.1). Read-only; never
    mutates strike_selection_master."""
    from db.ai_models import get_latest_prediction, get_latest_context_pack
    from app.services import strike_selection_master as sm
    from app.ai_intel.rules.strike_rules import build_full_ladder

    today = datetime.now(_IST).strftime("%Y-%m-%d")

    predictions: dict[str, Any] = {}
    for phase in (1, 2):
        row = await get_latest_prediction(index, phase, today)
        predictions[f"phase{phase}"] = _serialize_prediction(row)

    pack_row = await get_latest_context_pack(today, index)
    pack_meta = None
    full_ladder = None
    if pack_row:
        pack_meta = {
            "revision": pack_row.get("revision"), "schemaVersion": pack_row.get("schema_version"),
            "status": pack_row.get("status"), "checksum": pack_row.get("checksum"),
            "createdAt": pack_row.get("created_at"), "atmStrike": pack_row.get("atm_strike"),
        }
        if pack_row.get("atm_strike") is not None:
            full_ladder = build_full_ladder(pack_row["atm_strike"])

    master_current = await sm.get_current(index, today)
    phase1_strikes = (predictions.get("phase1") or {}).get("strikesJson")
    agreement = _build_agreement(phase1_strikes, master_current, full_ladder)

    return {
        "status": "success",
        "data": {
            "tradingDate": today, "index": index,
            "predictions": predictions, "packMeta": pack_meta,
            "agreement": agreement,
        },
    }


@router.get("/predictions")
async def get_predictions(
    index: str = "NIFTY",
    from_: str | None = None,
    to: str | None = None,
    phase: int | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    """Paged prediction history joined with outcomes — the history table's
    data source (design §8.1 'lifecycle status chip')."""
    from db.ai_models import get_predictions_paged

    page_size = min(max(page_size, 1), 100)  # a client can't request unbounded pages
    rows, total = await get_predictions_paged(
        index, from_date=from_, to_date=to, phase=phase, page=page, page_size=page_size,
    )
    return {
        "status": "success",
        "data": {
            "predictions": [_serialize_prediction(r) for r in rows],
            "page": page, "pageSize": page_size, "total": total,
        },
    }


@router.get("/credentials")
async def get_credentials() -> dict[str, Any]:
    """Per-provider credential STATUS. Deliberately returns no secret values —
    only configured yes/no, where it came from (STORE/ENV), and a masked hint
    so an operator can tell WHICH key is set without it being readable."""
    from app.services import ai_credentials as creds

    settings = ais.load_settings()
    selected = str(settings.get("llmProvider") or "ANTHROPIC").upper()
    statuses = creds.get_all_statuses()
    selected_status = next((s for s in statuses if s["provider"] == selected), None)
    return {
        "status": "success",
        "data": {
            "selectedProvider": selected,
            "selectedProviderConfigured": bool(selected_status and selected_status["configured"]),
            "providers": statuses,
        },
    }


@router.put("/credentials/{provider}")
async def put_credential(provider: str, payload: dict[str, Any] = Body(...)) -> Any:
    """Add or update one provider's credential (or Ollama's base URL).

    The value is written to the server-side store and is never echoed back —
    the response is the same masked status shape as GET."""
    from app.services import ai_credentials as creds
    try:
        status = creds.set_secret(provider, str((payload or {}).get("value", "")))
    except creds.InvalidCredential as exc:
        return JSONResponse(status_code=422, content={
            "status": "error", "code": "INVALID_CREDENTIAL", "message": str(exc),
        })
    return {"status": "success", "data": status.to_dict()}


@router.delete("/credentials/{provider}")
async def delete_credential(provider: str) -> Any:
    """Remove the STORED credential. Cannot unset an environment variable — if
    the provider is also configured via .env the response will honestly report
    source=ENV and configured=true rather than implying it was fully cleared."""
    from app.services import ai_credentials as creds
    try:
        status = creds.remove_secret(provider)
    except creds.InvalidCredential as exc:
        return JSONResponse(status_code=422, content={
            "status": "error", "code": "INVALID_CREDENTIAL", "message": str(exc),
        })
    return {"status": "success", "data": status.to_dict()}


@router.get("/timeline")
async def get_timeline_route(index: str = "NIFTY", date: str | None = None) -> dict[str, Any]:
    """Confidence-evolution timeline for one session (design §4.6, §8.1-A3's
    'confidence timeline' chart data source). Advisory telemetry only — this
    read never triggers anything (design §12 safety invariant)."""
    from db.ai_models import get_timeline

    trading_date = date or datetime.now(_IST).strftime("%Y-%m-%d")
    rows = await get_timeline(trading_date, index)
    import json as _json
    serialized = []
    for r in rows:
        drivers = r.get("drivers_json")
        if isinstance(drivers, str):
            try:
                drivers = _json.loads(drivers)
            except (_json.JSONDecodeError, TypeError):
                drivers = None
        serialized.append({
            "id": r.get("id"), "ts": r.get("ts"), "predictionId": r.get("prediction_id"),
            "kind": r.get("kind"), "direction": r.get("direction"),
            "confidenceCalibrated": r.get("confidence_calibrated"),
            "indexPrice": r.get("index_price"), "drivers": drivers,
        })
    return {
        "status": "success",
        "data": {"tradingDate": trading_date, "index": index, "timeline": serialized},
    }


@router.get("/scoreboard")
async def get_scoreboard(index: str = "NIFTY") -> dict[str, Any]:
    """Accuracy/calibration/adoption-gate report (design §4.0 point 5, §12.7,
    §4.5's adoption gate, §8.1's scoreboard surface). Read-only aggregation
    over already-computed Stage E / calibration / trade-link data — this
    endpoint computes nothing new, it only assembles."""
    from app.ai_intel import calibration as cal, evaluator as ev
    from db.ai_models import get_trade_link_pnl_summary

    calibration_report = await cal.get_calibration_report(index)
    hit_rates = await ev.compute_segmented_hit_rates(index)
    trade_link_pnl = await get_trade_link_pnl_summary(index)
    adoption_gate = await ev.compute_window_adoption_gate_report(index)

    return {
        "status": "success",
        "data": {
            "index": index,
            "calibration": calibration_report,
            "hitRates": hit_rates,
            "tradeLinkPnl": trade_link_pnl,
            "windowAdoptionGate": adoption_gate,
            # design §4.3/§13: "accuracy segmented 09:18 vs 09:21 baselines"
            # is deferred — inferring which baseline setting produced a given
            # historical Phase-2 prediction from created_at alone is fragile,
            # and the design text itself frames this as data-driven future
            # analysis ("the default gets revisited with data"), not a
            # required v1 field. Kept visible/honest rather than faked.
            "baselineTimingSegmentation": None,
        },
    }
