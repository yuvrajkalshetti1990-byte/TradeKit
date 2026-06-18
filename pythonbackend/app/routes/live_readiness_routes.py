"""Read-only LIVE readiness endpoint for the UI.

GET /api/v1/live/readiness — calls evaluate_live_readiness() (default NO-GO) and
returns the structured verdict plus top-level convenience flags for the UI panel.

HARD GUARANTEES:
  - READ-ONLY. No state mutation. No broker call (the readiness gate only reads
    DB + in-process code state). No order submit/cancel/modify.
  - There is NO POST/PUT/DELETE here and NO LIVE-activation route — this module
    cannot enable LIVE. The capability backstop + kill switch keep it NO-GO.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/live", tags=["live-readiness"])


@router.get("/readiness")
async def live_readiness() -> dict[str, Any]:
    """Structured LIVE readiness for display. Default NO-GO. Read-only."""
    from app.services.live_readiness import evaluate_live_readiness
    from app.adapters.live_kill_switch import is_engaged, is_broker_mutation_allowed
    from app.adapters.zerodha_live_adapter import (
        LIVE_SEND_CAPABILITY_IMPLEMENTED, _zerodha_live_execution_enabled,
    )

    # Source live-engine facts (fail-closed: any exception leaves None = blocker).
    # market_data_fresh: last_data_received_at within 360s of now.
    # day_open_ok: at least one running strike has day_open confirmed.
    market_data_fresh: bool | None = None
    day_open_ok: bool | None = None
    try:
        import datetime as _dt
        from app.strategy.strategy_runner import get_all_runners
        for _runner in get_all_runners().values():
            if not getattr(_runner.state, "engine_running", False):
                continue
            _ldr = getattr(_runner.state, "last_data_received_at", None)
            if _ldr is not None:
                _age = (_dt.datetime.now(_ldr.tzinfo) - _ldr).total_seconds()
                market_data_fresh = _age < 360
            _strikes = getattr(_runner.state, "strikes", {})
            _with_open = [s for s in _strikes.values()
                          if getattr(s, "day_open", None) is not None]
            if _with_open:
                day_open_ok = any(getattr(s, "day_open_confirmed", False)
                                  for s in _with_open)
            break  # use the first running runner
    except Exception:
        pass  # fail-closed: None = unknown = blocker

    verdict = await evaluate_live_readiness(
        market_data_fresh=market_data_fresh,
        day_open_ok=day_open_ok,
    )
    mutation_allowed, ks_reason = is_broker_mutation_allowed()

    # Top-level convenience flags for the read-only UI panel (also in evidence).
    verdict["killSwitchEngaged"] = is_engaged()
    verdict["killSwitchReason"] = ks_reason
    verdict["capabilityImplemented"] = LIVE_SEND_CAPABILITY_IMPLEMENTED
    verdict["liveEnvEnabled"] = _zerodha_live_execution_enabled()
    # Execution mode is owned per-runner (/strategy/status); LIVE is gate-blocked.
    verdict["executionMode"] = "PAPER"
    return {"status": "success", "data": verdict}
