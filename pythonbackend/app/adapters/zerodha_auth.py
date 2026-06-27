"""
LIVE-5A — Zerodha read-only token / profile validation.

Validates a Zerodha account's credentials against the Kite Connect READ-ONLY
profile endpoint (GET /user/profile). This is the ONLY broker network call in the
LIVE-* series so far, and it is strictly read-only identity/capability info.

HARD GUARANTEES:
  - Read-only profile endpoint only. NO order / cancel / modify / order-book /
    trade-book / position / square-off call is made or imported.
  - Secrets (api_key, api_secret, access_token) are NEVER returned or logged.
  - LIVE stays blocked regardless of the result (this only informs readiness).

Auth per Kite Connect v3 (server-side; not browser/CORS):
    Authorization: token <api_key>:<access_token>
    X-Kite-Version: 3

The HTTP call is injectable (`http_get`) so tests run fully mocked with no network.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

logger = logging.getLogger(__name__)

KITE_PROFILE_URL = "https://api.kite.trade/user/profile"
KITE_VERSION = "3"

# Status values (subset of registry TOKEN_STATUSES).
VALID = "VALID"
INVALID = "INVALID"
EXPIRED = "EXPIRED"
MISSING = "MISSING"
UNKNOWN = "UNKNOWN"

# (status_code:int, json:dict) tuple
HttpGet = Callable[[str, dict[str, str]], tuple[int, dict[str, Any]]]


@dataclass
class ZerodhaProfileValidationResult:
    status: str = UNKNOWN
    user_id: str | None = None
    user_name: str | None = None
    broker: str | None = None
    exchanges: list[str] = field(default_factory=list)
    products: list[str] = field(default_factory=list)
    order_types: list[str] = field(default_factory=list)
    last_validated_at: str | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def profile_metadata(self) -> dict[str, Any]:
        """Sanitized subset to persist on the account (NO secrets)."""
        return {
            "userId": self.user_id,
            "broker": self.broker,
            "exchanges": self.exchanges,
            "products": self.products,
            "orderTypes": self.order_types,
            "validatedAt": self.last_validated_at,
        }


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_http_get(url: str, headers: dict[str, str]) -> tuple[int, dict[str, Any]]:
    """Real read-only GET via httpx. Imported lazily so the module stays import-light.

    Explicit, bounded per-phase timeouts (connect 3s / read 5s / write 3s / pool 3s)
    instead of a single 10s blanket — a hung connect or slow read can never stall the
    caller for an unbounded period. Phase 1 validate-safety fix.
    """
    import httpx

    timeout = httpx.Timeout(connect=3.0, read=5.0, write=3.0, pool=3.0)
    with httpx.Client(timeout=timeout) as client:
        resp = client.get(url, headers=headers)
        try:
            body = resp.json()
        except Exception:
            body = {}
        return resp.status_code, body


def _extract_creds(account: dict[str, Any]) -> tuple[str | None, str | None]:
    """api_key + access_token from the Broker Registry account ONLY.

    LIVE-13 (Finding 5) — token-source convergence. The legacy fallback to
    ``zerodha_model._access_token`` (the ``zerodha-token.json`` file) was REMOVED:
    it allowed the preflight/readiness validator to certify a session on the legacy
    file token while the order-submit path (``ZerodhaSendCapableAdapter`` →
    ``get_readonly_zerodha_creds`` → the registry account's stored token) would NOT
    use that token — a token-source divergence (preflight VALID, order would not run
    on the same credential). Preflight now validates ONLY the registry account's own
    token, so preflight and order share a single source of truth (the registry).
    """
    api_key = account.get("apiKey")
    access_token = account.get("accessToken") or account.get("tokenRef")
    return api_key, access_token


def validate_zerodha_profile(
    account: dict[str, Any], *, http_get: HttpGet | None = None
) -> ZerodhaProfileValidationResult:
    """Validate a Zerodha account against the read-only profile endpoint.

    Returns a sanitized result. Never raises for auth/network problems — those map
    to INVALID/EXPIRED/UNKNOWN. Makes NO HTTP call when credentials are absent.
    """
    res = ZerodhaProfileValidationResult(last_validated_at=_now_iso())

    if (account.get("broker") or "").upper() != "ZERODHA":
        res.status = UNKNOWN
        res.reason = "NOT_A_ZERODHA_ACCOUNT"
        return res

    api_key, access_token = _extract_creds(account)
    if not api_key or not access_token:
        res.status = MISSING
        res.reason = "CREDENTIALS_MISSING"
        return res  # no HTTP call without credentials

    headers = {
        "Authorization": f"token {api_key}:{access_token}",
        "X-Kite-Version": KITE_VERSION,
    }
    getter = http_get or _default_http_get

    try:
        status_code, body = getter(KITE_PROFILE_URL, headers)
    except Exception as exc:  # network/transport — never leak details into reason
        logger.warning("ZERODHA_PROFILE_NETWORK_ERROR %s", type(exc).__name__)
        res.status = UNKNOWN
        res.reason = "NETWORK_ERROR"
        return res

    if status_code == 200 and (body.get("status") == "success"):
        data = body.get("data") or {}
        res.status = VALID
        res.user_id = data.get("user_id")
        res.user_name = data.get("user_name")
        res.broker = data.get("broker")
        res.exchanges = list(data.get("exchanges") or [])
        res.products = list(data.get("products") or [])
        res.order_types = list(data.get("order_types") or [])
        res.reason = None
        return res

    # Error path — distinguish expired vs invalid where Kite makes it possible.
    error_type = (body.get("error_type") or "").strip()
    message = (body.get("message") or "").lower()
    if status_code in (401, 403) or error_type == "TokenException":
        if "expire" in message:
            res.status = EXPIRED
            res.reason = "TOKEN_EXPIRED"
        else:
            res.status = INVALID
            res.reason = error_type or "TOKEN_INVALID"
    else:
        res.status = UNKNOWN
        res.reason = f"HTTP_{status_code}"
    return res


# ── capability helpers (read-only, used by readiness) ───────────────────────
def capability_summary(profile_meta: dict[str, Any] | None) -> dict[str, bool]:
    """Derive the strategy-relevant capability flags from stored profile metadata."""
    meta = profile_meta or {}
    exch = {str(x).upper() for x in (meta.get("exchanges") or [])}
    prod = {str(x).upper() for x in (meta.get("products") or [])}
    otyp = {str(x).upper() for x in (meta.get("orderTypes") or [])}
    return {
        "nfo": "NFO" in exch,          # required for NIFTY/BANKNIFTY options
        "bfo": "BFO" in exch,          # SENSEX options
        "mis": "MIS" in prod,
        "nrml": "NRML" in prod,
        "market": "MARKET" in otyp,
        "limit": "LIMIT" in otyp,
    }
