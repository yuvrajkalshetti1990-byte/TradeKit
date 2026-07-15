"""
Read-only broker readiness endpoint.

GET /api/v1/broker/readiness?index=NIFTY

Does NOT call validate_token() — that is a live network call owned by auth flows.
Token validity is inferred from _last_validated_at (set by validate_token() in auth).

executionMode reflects the operator's SELECTED mode (execution_orchestrator routing
authority), not config.execution_mode. LIVE execution is wired; the execution-eligibility
section reports capability only and defers the full per-signal go/no-go to the dedicated
LIVE Readiness endpoint (GET /api/v1/live/readiness) — this panel never re-derives that
gate (no dual pipeline).

Status values:
  OK      — token present + validated (PAPER readiness)
  EXPIRED — token present but validation failed or never succeeded
  STALE   — token present, validated long ago (> 8 hours)
  UNKNOWN — token present but never validated
  MISSING — no token
  BLOCKED — only emitted for LIVE eligibility section
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter
from fastapi.exceptions import HTTPException

from app.strategy.types import IndexType

router = APIRouter(prefix="/api/v1/broker", tags=["broker-readiness"])

IST = ZoneInfo("Asia/Kolkata")
_STALE_VALIDATED_HOURS = 8   # token considered stale if not validated within this window


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def _elapsed_hours(dt: datetime | None) -> float | None:
    if dt is None:
        return None
    now = datetime.now(IST)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    return round((now - dt).total_seconds() / 3600, 2)


def _next_token_expiry_iso() -> str:
    """Next 06:00 IST — the fixed daily Fyers access-token expiry boundary. If it is
    already past 06:00 today, the token expires at 06:00 tomorrow; otherwise today."""
    now = datetime.now(IST)
    expiry = now.replace(hour=6, minute=0, second=0, microsecond=0)
    if now >= expiry:
        expiry = expiry + timedelta(days=1)
    return expiry.isoformat()


@router.get("/readiness")
async def broker_readiness(index: str = "NIFTY") -> dict[str, Any]:
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    from app.strategy.strategy_runner import get_runner
    from app.strategy.config import StrategyConfig
    import app.models.fyers_model as fm

    runner = get_runner(idx)
    warnings: list[str] = []

    # ── Execution mode ────────────────────────────────────────────────────────
    # execution_mode is the operator's SELECTED mode (execution_orchestrator routing
    # authority) — NOT config.execution_mode, which is a demoted, non-authoritative
    # compat field that always reads PAPER and made this panel report PAPER during a
    # LIVE session. cfg is still loaded for the config snapshot below. Fail-safe to PAPER.
    if runner is not None:
        cfg = runner.config
    else:
        try:
            cfg = StrategyConfig.load_from_disk(idx)
        except Exception:
            cfg = None
    try:
        from app.services.execution_orchestrator import get_selected_mode
        execution_mode = "LIVE" if str(get_selected_mode()).upper() == "LIVE" else "PAPER"
    except Exception:
        execution_mode = "PAPER"

    # ── Auth section ──────────────────────────────────────────────────────────
    token_present = fm._access_token is not None
    last_validated_at = fm._last_validated_at
    last_validation_error = fm._last_validation_error
    try:
        _refresh_cap = fm.refresh_capability()
    except Exception:
        _refresh_cap = {}

    # token_file path (read-only exposure)
    try:
        token_file_path = str(fm.TOKEN_FILE)
    except Exception:
        token_file_path = "UNKNOWN"

    # tokenValid status string
    if not token_present:
        token_valid_status = "MISSING"
        warnings.append("TOKEN_MISSING")
    elif last_validated_at is None:
        token_valid_status = "UNKNOWN"
        warnings.append("TOKEN_EXPIRY_UNKNOWN")
    elif last_validation_error:
        token_valid_status = "ERROR"
        warnings.append("TOKEN_INVALID")
    else:
        hours_since = _elapsed_hours(last_validated_at)
        if hours_since is not None and hours_since > _STALE_VALIDATED_HOURS:
            token_valid_status = "STALE"
        else:
            token_valid_status = "OK"

    # ── Market data permission ────────────────────────────────────────────────
    # No live probe here — infer from token state only
    # Quotes and WS permission cannot be confirmed without a live call
    if not token_present:
        quotes_status = "BLOCKED"
        ws_perm_status = "BLOCKED"
    elif token_valid_status in ("OK", "STALE"):
        quotes_status = "UNKNOWN"   # token valid but permission not probed
        ws_perm_status = "UNKNOWN"
    else:
        quotes_status = "UNKNOWN"
        ws_perm_status = "UNKNOWN"

    warnings.append("MARKET_DATA_PERMISSION_UNKNOWN")

    # ── Execution eligibility ─────────────────────────────────────────────────
    # LIVE execution IS wired (place_order/status/fills/reconciliation exist). This
    # section reports capability truthfully; the full per-signal go/no-go (arm, kill
    # switch, day-open, risk, static IP, reconciliation) lives in the dedicated LIVE
    # Readiness panel (GET /api/v1/live/readiness) — this panel defers to it rather
    # than re-deriving the gate (no dual pipeline).
    from app.adapters.zerodha_live_adapter import is_live_execution_available
    capability_wired = is_live_execution_available()
    if not capability_wired:
        warnings.append("LIVE_EXECUTION_CAPABILITY_UNAVAILABLE")

    if execution_mode == "PAPER":
        exec_status = "OK" if token_present else "BLOCKED"
        exec_reason = "PAPER mode — simulated execution, no broker order placed"
    elif capability_wired:
        # LIVE selected and the pipeline is present. Whether the NEXT signal actually
        # sends depends on the full readiness gate — deferred to the LIVE Readiness panel.
        exec_status = "OK"
        exec_reason = "LIVE selected — see LIVE Readiness for the full execution gate"
    else:
        exec_status = "BLOCKED"
        exec_reason = "LIVE selected but the execution pipeline is unavailable"

    # Capability is wired; the authoritative send-gate is /api/v1/live/readiness.
    live_allowed = capability_wired

    # ── Symbol master ─────────────────────────────────────────────────────────
    from app.models.symbol_master import find_master_file
    _sm_present, _sm_path = find_master_file()
    if not _sm_present:
        warnings.append("FYERS_SYMBOL_MASTER_MISSING")

    # ── Config snapshot ───────────────────────────────────────────────────────
    config_section: dict[str, Any] = {"index": idx.value}
    if cfg is not None:
        expiry = (
            f"{cfg.expiry_yy:02d}-{cfg.expiry_mm:02d}-{cfg.expiry_dd:02d}"
            if hasattr(cfg, "expiry_yy") else "UNKNOWN"
        )
        config_section = {
            "index": idx.value,
            "expiry": expiry,
            "strikes": [
                {"label": s.label, "price": s.price, "enabled": s.enabled}
                for s in cfg.strikes
            ],
            "shortLots": cfg.short.lots if cfg else None,
            "longLots": cfg.long.lots if cfg else None,
        }

    # ── Static IP note ────────────────────────────────────────────────────────
    warnings.append("STATIC_IP_READINESS_UNKNOWN")

    # ── Overall status ────────────────────────────────────────────────────────
    if not token_present:
        overall_status = "MISSING"
    elif token_valid_status in ("ERROR",):
        overall_status = "EXPIRED"
    elif token_valid_status == "STALE":
        overall_status = "STALE"
    elif token_valid_status == "UNKNOWN":
        overall_status = "UNKNOWN"
    else:
        overall_status = "OK"

    return {
        "status": "success",
        "data": {
            "index": idx.value,
            "overallStatus": overall_status,
            "auth": {
                "tokenPresent": token_present,
                "tokenValid": token_valid_status,
                "tokenFile": token_file_path,
                "tokenSavedAt": "UNKNOWN",      # fyers_model does not persist save timestamp
                # Fyers access tokens expire at 06:00 IST daily (fixed, documented). The
                # token file carries no expiry, but the boundary is deterministic — report
                # the next 06:00 IST rather than a misleading "UNKNOWN".
                "tokenExpiry": _next_token_expiry_iso() if token_present else None,
                "refreshTokenPresent": _refresh_cap.get("refreshTokenPresent", False),
                "pinConfigured": _refresh_cap.get("pinConfigured", False),
                "lastAutoRefreshAt": _refresh_cap.get("lastAutoRefreshAt"),
                "lastValidatedAt": _iso(last_validated_at),
                "lastValidationError": last_validation_error,
            },
            "marketDataPermission": {
                "quotes": quotes_status,
                "websocket": ws_perm_status,
                "lastError": None,
            },
            "executionEligibility": {
                "executionMode": execution_mode,
                "liveAllowed": live_allowed,
                "status": exec_status,
                "reason": exec_reason,
            },
            "symbolMaster": {
                "fyersMasterPresent": _sm_present,
                "masterPath": _sm_path,
                "status": "PRESENT" if _sm_present else "MISSING",
                "validateEndpoint": f"/api/v1/broker/symbols/validate?index={idx.value}",
            },
            "config": config_section,
            "warnings": warnings,
        },
    }
