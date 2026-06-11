"""API-key authentication middleware (Phase 1B — audit P0-2).

Protects the backend mutation surface from unauthenticated public access.

Policy (fail-closed):
- ALL mutating requests (POST / PUT / PATCH / DELETE) on ANY path require a
  valid ``X-API-Key`` header. There are NO public mutation exceptions.
- ALL methods under the broker-registry prefix (``/api/v1/broker``) require
  the key — even GET, because registry routes expose account structure and
  login URLs.
- Read-only GET/HEAD requests outside the broker prefix stay public
  (table-snapshot, status, mtm summary, manual-trades list, health, auth
  status, OAuth login/callback flow). OPTIONS is always allowed (CORS
  preflight cannot carry custom headers).
- If ``TRADEKIT_API_KEY`` is not configured, protected requests are REJECTED
  (401) — absence of configuration must never mean open access.
- Explicit local-dev bypass ONLY via ``TRADEKIT_AUTH_DISABLED=true``
  (logged loudly at startup).

The provided key is never logged and never echoed in responses.

Deployment model (see pythonbackend/docs/API_AUTH_RUNBOOK.md):
- Production: nginx terminates basic-auth / IP allowlist on port 80 and
  injects ``X-API-Key`` server-side; the key never ships in the JS bundle.
- Local dev: set ``TRADEKIT_AUTH_DISABLED=true`` in pythonbackend/.env.
"""

from __future__ import annotations

import logging
import os
import secrets

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

logger = logging.getLogger(__name__)

API_KEY_HEADER = "X-API-Key"
API_KEY_ENV = "TRADEKIT_API_KEY"
AUTH_DISABLED_ENV = "TRADEKIT_AUTH_DISABLED"

_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# All methods (including GET) under these prefixes require the key.
_PROTECTED_ALL_METHODS_PREFIXES = ("/api/v1/broker",)

_TRUTHY = {"true", "1", "yes", "on"}


def _auth_disabled() -> bool:
    return os.getenv(AUTH_DISABLED_ENV, "").strip().lower() in _TRUTHY


def _configured_key() -> str:
    return os.getenv(API_KEY_ENV, "").strip()


def request_requires_auth(method: str, path: str) -> bool:
    """Pure policy function — unit-testable without an app."""
    method = method.upper()
    if method == "OPTIONS":
        return False  # CORS preflight cannot carry custom headers
    if any(path.startswith(p) for p in _PROTECTED_ALL_METHODS_PREFIXES):
        return True
    return method in _MUTATING_METHODS


def _unauthorized() -> JSONResponse:
    # Generic message — never echo header values or reveal whether a key is
    # configured at all.
    return JSONResponse(
        status_code=401,
        content={
            "status": "error",
            "code": "UNAUTHORIZED",
            "message": "Valid X-API-Key header required.",
        },
    )


class ApiAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if _auth_disabled():
            return await call_next(request)

        if not request_requires_auth(request.method, request.url.path):
            return await call_next(request)

        configured = _configured_key()
        if not configured:
            # Fail closed: no key configured ≠ open access.
            logger.warning(
                "API_AUTH_BLOCKED | no %s configured | %s %s",
                API_KEY_ENV,
                request.method,
                request.url.path,
            )
            return _unauthorized()

        provided = request.headers.get(API_KEY_HEADER, "")
        if not provided or not secrets.compare_digest(provided, configured):
            logger.warning(
                "API_AUTH_REJECTED | %s %s", request.method, request.url.path
            )
            return _unauthorized()

        return await call_next(request)


def log_auth_mode_at_startup() -> None:
    """Called once from main.py so the operator sees the active auth mode."""
    if _auth_disabled():
        logger.warning(
            "API AUTH DISABLED (%s=true) — local development mode only. "
            "NEVER run with this flag on a publicly reachable host.",
            AUTH_DISABLED_ENV,
        )
    elif not _configured_key():
        logger.warning(
            "API AUTH ACTIVE but %s is NOT set — all mutation and broker "
            "routes will return 401 until a key is configured. "
            "See pythonbackend/docs/API_AUTH_RUNBOOK.md.",
            API_KEY_ENV,
        )
    else:
        logger.info("API AUTH ACTIVE — X-API-Key required for protected routes.")
