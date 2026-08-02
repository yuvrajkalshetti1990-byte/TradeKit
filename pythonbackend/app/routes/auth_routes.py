import logging
import threading
import time
import uuid as _uuid
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Body, Query
from fastapi.responses import JSONResponse, RedirectResponse

from app.config import FRONTEND_URL
from app.models import fyers_model

logger = logging.getLogger(__name__)


def _restart_ws_after_token_refresh() -> None:
    """
    A fresh token heals REST instantly (save_token resets the client) but the
    runner's WS would wait for the ≤15-min stale-tick watchdog to resubscribe.
    At market open that latency eats the forced-entry window (2026-07-13 P0) —
    restart the WS now so ticks flow within seconds of a late login.
    Best-effort: any failure is logged and left to the watchdog.
    """
    try:
        from app.runtime.registry import get_all_runners
        runners = get_all_runners().values()
    except Exception as e:
        logger.warning(f"WS_RESTART_AFTER_TOKEN_REFRESH_FAILED | registry: {e}")
        return
    for runner in runners:
        if not getattr(getattr(runner, "state", None), "engine_running", False):
            continue
        try:
            runner._stop_ws()
            runner._ws_last_error = None
            runner._start_ws()
            logger.info(
                f"WS_RESTARTED_AFTER_TOKEN_REFRESH | index={runner.config.index.value}"
            )
        except Exception as e:
            logger.warning(f"WS_RESTART_AFTER_TOKEN_REFRESH_FAILED | {e}")


# ── Zerodha pending-callback store ──────────────────────────────────────────
# Stores request_token server-side for 5 minutes behind an opaque callback_id.
# Raw request_token is never forwarded to the frontend URL.
_CALLBACK_TTL = 300  # seconds
_pending_lock = threading.Lock()
_pending_callbacks: dict[str, tuple[str, float]] = {}  # id → (token, expires_at)


def _purge_expired() -> None:
    """Remove expired entries. Must be called under _pending_lock."""
    now = time.monotonic()
    for k in [k for k, (_, exp) in _pending_callbacks.items() if exp <= now]:
        del _pending_callbacks[k]


def create_pending_callback(request_token: str) -> str:
    """Store request_token and return an opaque one-time callback_id (5-min TTL)."""
    callback_id = str(_uuid.uuid4())
    with _pending_lock:
        _purge_expired()
        _pending_callbacks[callback_id] = (request_token, time.monotonic() + _CALLBACK_TTL)
    return callback_id


def resolve_pending_callback(callback_id: str) -> str | None:
    """Consume a pending callback. Returns request_token, or None if missing/expired."""
    with _pending_lock:
        entry = _pending_callbacks.pop(callback_id, None)
    if entry is None:
        return None
    request_token, expires_at = entry
    return None if time.monotonic() > expires_at else request_token


router = APIRouter()


@router.get("/fyers/login")
async def fyers_login():
    url = fyers_model.get_login_url()
    return RedirectResponse(url)


@router.get("/fyers/auth-url")
async def fyers_auth_url():
    """Return the Fyers OAuth URL as JSON so the frontend can open it in a new tab."""
    try:
        url = fyers_model.get_login_url()
        return {"status": "success", "url": url}
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)


@router.get("/fyers/callback")
async def fyers_callback(auth_code: str | None = Query(None), code: str | None = Query(None)):
    code_to_use = auth_code or code
    if not code_to_use:
        return JSONResponse({"status": "error", "message": "No code provided"}, status_code=400)
    res = fyers_model.handle_callback(code_to_use)
    if res["status"] == "success":
        _restart_ws_after_token_refresh()
        return RedirectResponse(FRONTEND_URL)
    return JSONResponse(res, status_code=400)


# REMOVED: GET /zerodha/login.
#
# It built a Kite login URL from the .env-sourced ZERODHA_API_KEY, while the token
# exchange, order placement, reconciliation and capability probe all read the
# per-account apiKey/apiSecret from the Broker Registry. Two stores, one fact.
#
# A divergence was silent and expensive: Kite checksums
# SHA256(api_key + request_token + api_secret), so a login started with the env key
# and exchanged with the registry key either fails the checksum or stores a token
# that is then sent as `token <registry key>:<env-app token>` — 403 on /orders,
# /trades and /portfolio/positions. That 403 triad is exactly the LIVE-17 condition
# that renders as "logged in but trading not authorized", pointing the operator at
# Kite API permissions instead of at the mismatched key.
#
# The Broker Registry is the single runtime authority (see zerodha_model.py header).
# Use the account-scoped route, which the UI already calls:
#     GET  /api/v1/broker/accounts/{account_id}/zerodha/login-url
#     POST /api/v1/broker/accounts/{account_id}/zerodha/exchange-token
#
# /zerodha/callback below is KEPT — it mints the opaque callback_id that the
# registry exchange consumes. It is shared by that flow, not a duplicate of it.


@router.get("/zerodha/callback")
async def zerodha_callback(
    request_token: str | None = Query(None),
    code: str | None = Query(None),
    status: str | None = Query(None),
):
    """Receive the Kite OAuth callback. Stores request_token server-side behind a
    short-lived opaque callback_id and redirects the frontend with only that ID.
    Raw request_token is never forwarded in a URL query parameter.
    """
    token_to_use = request_token or code
    if not token_to_use:
        return JSONResponse({"status": "error", "message": "No request_token from Zerodha"}, status_code=400)
    callback_id = create_pending_callback(token_to_use)
    return RedirectResponse(f"{FRONTEND_URL}?zerodha_callback={callback_id}")


async def status_payload():
    # HDFC Sky removed (2026-06-11) — Fyers/Zerodha are the only brokers.
    #
    # Phase 1 auth-status alignment: `zerodhaConnected` is now sourced from the broker
    # REGISTRY (single authority, read-only, no network call) — a VALID persisted
    # Zerodha account. The legacy module-global `zerodha_model._access_token` diverged
    # from the registry (registry token VALID while the global was None → false
    # "disconnected"). The legacy flag is retained only as a diagnostic field.
    import asyncio
    from app.services import broker_registry as reg
    from app.services import broker_capability_authority as cap_auth

    # LIVE-13 — the legacy file token (zerodha_model._access_token / zerodha-token.json)
    # was removed; the Broker Registry is the sole authority. Retained as a False
    # diagnostic so the /auth/status response shape is unchanged.
    legacy_zerodha_token = False

    # LIVE-17 — Zerodha connectivity is CAPABILITY-BASED. A valid login session
    # (GET /user/profile) alone can NEVER report Connected: production proved the
    # profile endpoint can return 200 while the protected trading endpoints
    # (orders/trades/positions) return 403. `zerodhaConnected` now requires the
    # protected trading capabilities, evaluated by the SINGLE Broker Capability
    # Authority — the same authority runtime reconciliation and LIVE readiness use,
    # so the UI and the runtime cannot disagree. Fail-closed on any error.
    broker_caps = None
    try:
        broker_caps = await asyncio.to_thread(cap_auth.public_capability_report, "ZERODHA")
        zerodha_connected = bool(broker_caps.get("liveReady"))
    except Exception:
        zerodha_connected = False  # fail-closed if capability evaluation fails

    # Diagnostic only: does the login/profile session exist? This is retained so the
    # UI can show "login OK but trading not authorized" — it must NEVER gate Connected.
    try:
        zerodha_login_session_valid = reg.zerodha_connected()
    except Exception:
        zerodha_login_session_valid = False

    fyers_connected = fyers_model._access_token is not None
    connected = fyers_connected or zerodha_connected

    broker = None
    if fyers_connected:
        broker = "Fyers"
    elif zerodha_connected:
        broker = "Zerodha"

    return {
        "status": "success",
        "connected": connected,
        "broker": broker if connected else None,
        "fyersConnected": fyers_connected,
        "zerodhaConnected": zerodha_connected,
        # LIVE-17 capability report {capabilities{loginSession,orderBook,tradeBook,
        # positions:{status,httpCode,error,timestamp}}, loginOk, tradingOk, liveReady}.
        "brokerCapabilities": broker_caps,
        # Diagnostic only — login/profile session exists but is NOT sufficient for LIVE.
        "zerodhaLoginSessionValid": zerodha_login_session_valid,
        # Diagnostic only — legacy module-global token presence (not the authority).
        "zerodhaLegacyTokenPresent": legacy_zerodha_token,
    }


@router.get("/status")
async def status():
    return await status_payload()


@router.post("/fyers/set-token")
async def fyers_set_token(payload: dict[str, Any] = Body(...)):
    """Accept a manually-pasted Fyers access token, save it, and validate it."""
    token = (payload.get("access_token") or "").strip()
    if not token:
        return JSONResponse({"status": "error", "message": "access_token is required"}, status_code=400)
    fyers_model.save_token(token)
    try:
        valid = await fyers_model.validate_token()
    except Exception as e:
        return JSONResponse({"status": "error", "message": f"Validation error: {e}"}, status_code=500)
    if valid:
        _restart_ws_after_token_refresh()
        return {"status": "success", "message": "Fyers connected successfully"}
    return JSONResponse(
        {"status": "error", "message": "Token saved but Fyers rejected it — may be expired or wrong format"},
        status_code=400,
    )


@router.get("/fyers/token-status")
async def fyers_token_status():
    """Check whether the current Fyers access token is present and valid."""
    has_token = bool(fyers_model._access_token)
    if not has_token:
        return {"status": "success", "valid": False, "has_token": False}
    try:
        valid = await fyers_model.validate_token()
    except Exception:
        valid = False
    return {"status": "success", "valid": valid, "has_token": True}


@router.post("/credentials")
async def update_credentials(payload: dict[str, Any] = Body(...)):
    broker = payload.get("brokerName")
    api_key = payload.get("brokerApiKey", "")
    api_secret = payload.get("brokerSecret", "")
    
    updates = {}
    if broker == "Fyers":
        updates = {
            "FYERS_CLIENT_ID": api_key,
            "FYERS_SECRET_KEY": api_secret
        }
    # NOTE: the "Zerodha" branch was removed. It wrote ZERODHA_API_KEY/SECRET to
    # .env, but no runtime reader consumes those — order placement, reconciliation,
    # the capability probe, the login URL and the token exchange all read the
    # per-account credentials from the Broker Registry. Accepting a write here
    # produced a second store that could silently disagree with the authoritative
    # one (see the removed /zerodha/login above for the concrete failure).
    #
    # ZERODHA_API_KEY/SECRET still exist in .env for the CLI scripts
    # (scripts/refresh_zerodha_instruments.py, scripts/live6b_manual_submit.py),
    # which read them via os.getenv directly. They are deliberately NOT imported by
    # any runtime module.

    if updates:
        from app.config import update_env_file
        update_env_file(updates)
        return {"status": "success", "message": f"{broker} credentials updated!"}

    if broker == "Zerodha":
        return JSONResponse({
            "status": "error",
            "message": (
                "Zerodha credentials are managed per account in the Broker Registry, "
                "not via .env. Set the API key and secret in "
                "Settings → Broker Routing, which writes the account record used by "
                "the login URL, token exchange, order placement and reconciliation."
            ),
        }, status_code=400)

    return JSONResponse({"status": "error", "message": "Invalid broker name"}, status_code=400)
