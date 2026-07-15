"""
Broker Account Registry + Role Routing API (BA-1).

Endpoints (all under /api/v1/broker):
  GET    /accounts            — list accounts (secrets masked)
  POST   /accounts            — create account
  PUT    /accounts/{id}       — update account
  DELETE /accounts/{id}       — delete account
  GET    /routing             — current role routing + modes
  PUT    /routing             — update role routing (validates rules; LIVE blocked)
  GET    /routing/readiness   — read-only per-role readiness view
  GET    /constraints         — allowed value sets for UI dropdowns

This is a configuration/storage layer ONLY. No broker order API is imported or
called. No StrategyRunner / Paper / Manual / QTP / MTM / DB-trade state is touched.
LIVE execution is permanently blocked (see broker_registry.LIVE_BLOCKED_REASON).

Note: /readiness (singular auth/exec readiness for the FYERS data path) is owned
by broker_readiness_routes.py. This module uses /routing/readiness to avoid clash.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Body
from fastapi.exceptions import HTTPException

from app.routes.auth_routes import resolve_pending_callback
from app.services import broker_registry as reg

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/broker", tags=["broker-registry"])


def _ok(data: Any) -> dict[str, Any]:
    return {"status": "success", "data": data}


# ── Accounts ────────────────────────────────────────────────────────────────
@router.get("/accounts")
async def list_accounts() -> dict[str, Any]:
    return _ok(reg.list_accounts())


@router.post("/accounts")
async def create_account(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        return _ok(reg.create_account(payload))
    except reg.RegistryError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.put("/accounts/{account_id}")
async def update_account(account_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        return _ok(reg.update_account(account_id, payload))
    except reg.RegistryError as exc:
        # not-found vs validation both surface as 400/404 with a clear message
        status = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code=status, detail=str(exc))


@router.delete("/accounts/{account_id}")
async def delete_account(account_id: str) -> dict[str, Any]:
    try:
        reg.delete_account(account_id)
        return _ok({"deleted": account_id})
    except reg.RegistryError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/accounts/{account_id}/validate")
async def validate_account(account_id: str) -> dict[str, Any]:
    """LIVE-5A: user-triggered, read-only Zerodha profile/token validation.

    Calls only the Kite read-only /user/profile endpoint — never an order/trade/
    position API. Persists tokenStatus + lastValidatedAt + sanitized profile.
    Returns the masked public account + sanitized validation result. LIVE stays blocked.
    """
    try:
        # Offload the sync validation (which performs a bounded broker network call)
        # to a worker thread so it can NEVER block the event loop. Combined with the
        # registry-side lock-scope fix + circuit breaker, a slow/hung Zerodha endpoint
        # can no longer stall the candle/tick/health loops or trip the watchdog.
        import asyncio
        result = await asyncio.to_thread(reg.validate_account, account_id)
        return _ok(result)
    except reg.RegistryError as exc:
        status = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code=status, detail=str(exc))


# ── Routing ─────────────────────────────────────────────────────────────────
@router.get("/routing")
async def get_routing() -> dict[str, Any]:
    return _ok(reg.get_routing())


@router.put("/routing")
async def update_routing(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        return _ok(reg.update_routing(payload))
    except reg.RegistryError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/routing/readiness")
async def routing_readiness() -> dict[str, Any]:
    return _ok(reg.get_readiness())


@router.get("/constraints")
async def constraints() -> dict[str, Any]:
    return _ok(reg.get_constraints())


# ── BA-ZERODHA-AUTH: login URL + token exchange ─────────────────────────────
@router.get("/accounts/{account_id}/zerodha/login-url")
async def zerodha_login_url(account_id: str) -> dict[str, Any]:
    """Return the Zerodha Kite login URL for a registry account.

    Read-only — never exposes apiSecret. No network call. No order/position API.
    """
    try:
        return _ok(reg.zerodha_login_url(account_id))
    except reg.RegistryError as exc:
        status = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code=status, detail=str(exc))


@router.post("/accounts/{account_id}/zerodha/exchange-token")
async def zerodha_exchange_token(
    account_id: str, payload: dict[str, Any] = Body(...)
) -> dict[str, Any]:
    """BA-ZERODHA-AUTH: exchange a Zerodha request_token for an access_token.

    Accepts either:
      - callback_id  — opaque one-time ID from the OAuth callback redirect (preferred).
                       Backend resolves it to request_token without exposing the token.
      - request_token — raw token (direct API / testing only; never sent from the UI).

    Stores access_token internally (never returned), runs profile validation,
    updates tokenStatus + lastValidatedAt + profile metadata in the registry.
    No order/position/trade API is called. LIVE stays blocked.
    """
    callback_id = (payload.get("callback_id") or "").strip()
    request_token = (payload.get("request_token") or "").strip()

    if callback_id:
        resolved = resolve_pending_callback(callback_id)
        if not resolved:
            raise HTTPException(
                status_code=400,
                detail="Zerodha callback ID not found or expired — please log in again.",
            )
        request_token = resolved
    elif not request_token:
        raise HTTPException(
            status_code=400,
            detail="Either callback_id or request_token is required in request body.",
        )

    try:
        result = _ok(reg.exchange_zerodha_token(account_id, request_token))
    except reg.RegistryError as exc:
        status = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code=status, detail=str(exc))

    # The Zerodha token is now valid → run session reconciliation immediately so a LIVE
    # session unblocks the moment the broker is authenticated. This is the event-driven
    # answer to "reconciliation should happen once both broker tokens are valid": rather
    # than only running at startup (which, pre-login, fails 403 and pins a
    # MANUAL_INTERVENTION_REQUIRED block — the 2026-07-15 late-login incident) and again
    # at 09:08, a fresh login re-runs it and clears any pre-login block automatically.
    # Best-effort + read-only (GET-only broker calls); never fails the token exchange.
    try:
        from app.services.live_lifecycle_runtime import ensure_session_reconciliation_clean
        recon = await ensure_session_reconciliation_clean(reason="ZERODHA_TOKEN_SET")
        logger.info(
            "ZERODHA_TOKEN_SET_RECONCILIATION | account=%s | clean=%s | reason=%s",
            account_id, recon.get("clean"), recon.get("reason"))
    except Exception as exc:  # noqa: BLE001 — never break the token exchange
        logger.warning("ZERODHA_TOKEN_SET_RECONCILIATION_ERROR | account=%s | %s",
                       account_id, type(exc).__name__)

    return result


# ── Zerodha instrument resolution (LIVE-2, read-only) ───────────────────────
@router.get("/zerodha/resolve-option")
async def resolve_zerodha_option(
    underlying: str,
    expiry: str,
    strike: float,
    optionType: str,
    exchange: str = "NSE",
) -> dict[str, Any]:
    """Read-only: resolve a canonical NIFTY/BANKNIFTY/SENSEX option to its Zerodha
    tradingsymbol/instrument_token from the LOCAL instruments master.

    Does NOT place/cancel/query any live order. Returns a clear error code when the
    master is missing/corrupt or the contract is not-found/ambiguous.
    """
    from datetime import date as _date
    from app.adapters.instruments import CanonicalInstrument, Segment
    from app.adapters.zerodha_resolver import (
        resolve_zerodha_instrument, ZerodhaResolutionError,
    )

    try:
        exp = _date.fromisoformat(expiry)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid expiry (want YYYY-MM-DD): {expiry}")
    ot = optionType.upper()
    if ot not in ("CE", "PE"):
        raise HTTPException(status_code=400, detail="optionType must be CE or PE")

    canonical = CanonicalInstrument(
        exchange=exchange.upper(),
        underlying=underlying.upper(),
        segment=Segment.OPTIDX.value,
        expiry=exp,
        strike=strike,
        option_type=ot,
    )
    try:
        ref = resolve_zerodha_instrument(canonical)
    except ZerodhaResolutionError as exc:
        # 404 for not-found/master-missing, 409 for ambiguity, 422 for parse error
        code = exc.code
        status = (
            404 if code in ("ZERODHA_INSTRUMENT_NOT_FOUND", "ZERODHA_INSTRUMENT_MASTER_MISSING")
            else 409 if code == "ZERODHA_INSTRUMENT_AMBIGUOUS"
            else 422
        )
        raise HTTPException(status_code=status, detail={"code": code, "message": str(exc)})

    return _ok({
        "canonical": canonical.to_dict(),
        "zerodha": {
            "tradingsymbol": ref.tradingsymbol,
            "instrumentToken": ref.instrument_token,
            "exchange": ref.exchange_segment,
            "lotSize": ref.lot_size,
            "tickSize": ref.tick_size,
        },
        "liveAllowed": False,
        "liveBlockedReason": reg.LIVE_BLOCKED_REASON,
    })


# ── Zerodha dry-run order builder (LIVE-5B, NO-SEND) ─────────────────────────
@router.post("/zerodha/orders/dry-run")
async def zerodha_order_dry_run(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Build + validate + store a Zerodha STRATEGY order as a DRY RUN.

    NEVER sends an order: no place_order / cancel / modify / order-book /
    trade-book / position call. broker_order_id is always null; the order is
    stored CREATED (never SUBMITTED/FILLED). Every response carries sendOrder=false.
    LIVE stays blocked. Returns 200 with the dry-run payload, or an error code.
    """
    from app.adapters.zerodha_dry_run import build_dry_run_order

    result = await build_dry_run_order(payload)
    return _dry_run_response(result)


@router.post("/zerodha/orders/strategy-intent/dry-run")
async def zerodha_strategy_intent_dry_run(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """LIVE-5C: accept a StrategyRunner-shaped ENTRY/EXIT intent and run it through
    the LIVE-5B dry-run builder (NO-SEND). Validates action/side/transaction
    consistency, stores a CREATED live_orders row + events, broker_order_id null,
    sendOrder=false. Does not touch StrategyRunner; LIVE stays blocked."""
    from app.adapters.zerodha_dry_run import build_strategy_intent_dry_run

    result = await build_strategy_intent_dry_run(payload)
    return _dry_run_response(result)


def _dry_run_response(result: dict[str, Any]) -> dict[str, Any]:
    """Map a dry-run builder result to an HTTP response (errors → 4xx, sendOrder
    preserved)."""
    if result.get("status") == "error":
        code = result.get("errorCode", "")
        status = (
            404 if code in ("ZERODHA_INSTRUMENT_NOT_FOUND", "ZERODHA_INSTRUMENT_MASTER_MISSING")
            else 409 if code == "ZERODHA_INSTRUMENT_AMBIGUOUS"
            else 422 if code == "ZERODHA_INSTRUMENT_MASTER_PARSE_ERROR"
            else 400
        )
        raise HTTPException(status_code=status, detail=result)
    return result
