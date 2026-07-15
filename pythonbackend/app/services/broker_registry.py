"""
Broker Account Registry + Role Routing (BA-1).

Configuration/storage foundation only. This module:
  - persists broker ACCOUNTS (FYERS / DHAN / ZERODHA) and their role assignments
  - persists global role ROUTING (which broker owns each role) + execution modes
  - masks all credential fields before they leave this module
  - exposes a read-only role READINESS view

It does NOT and MUST NOT:
  - place broker orders
  - import or call any broker order/execution/fill API
  - mutate StrategyRunner / entry-exit / Paper / Manual / QTP / MTM / DB-trade state
  - enable LIVE execution (LIVE is permanently blocked here)

Persistence: a single JSON file at DATA_DIR / "broker_registry.json".
Secrets are stored with the rest of the config but are NEVER returned in full and
NEVER logged — every read goes through to_public()/mask helpers.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from app.config import DATA_DIR

logger = logging.getLogger(__name__)

_REGISTRY_FILE = DATA_DIR / "broker_registry.json"
_lock = threading.Lock()

# ── Phase 1 validate circuit breaker ────────────────────────────────────────
# The Zerodha profile network call must NEVER (a) run inside _lock, or (b) be
# retried into a hang. After CB_FAIL_THRESHOLD consecutive NETWORK failures for an
# account, the breaker opens for CB_OPEN_SEC: validate returns the last persisted
# status (inconclusive, circuitOpen=True) without touching the network. Conclusive
# results (VALID/INVALID/EXPIRED) reset the breaker.
import time as _time  # noqa: E402

CB_FAIL_THRESHOLD: int = 3
CB_OPEN_SEC: float = 60.0
_validate_cb: dict[str, dict[str, Any]] = {}


def _cb_record_failure(account_id: str) -> None:
    cb = _validate_cb.setdefault(account_id, {"fails": 0, "open_until": None})
    cb["fails"] = int(cb.get("fails", 0)) + 1
    if cb["fails"] >= CB_FAIL_THRESHOLD:
        cb["open_until"] = _time.monotonic() + CB_OPEN_SEC


def _cb_reset(account_id: str) -> None:
    _validate_cb[account_id] = {"fails": 0, "open_until": None}


def _cb_is_open(account_id: str) -> bool:
    cb = _validate_cb.get(account_id)
    if not cb or not cb.get("open_until"):
        return False
    if _time.monotonic() >= cb["open_until"]:
        # window elapsed → half-open: allow one trial, clear the timer
        cb["open_until"] = None
        return False
    return True

# ── Allowed value sets ──────────────────────────────────────────────────────
BROKERS: frozenset[str] = frozenset({"FYERS", "DHAN", "ZERODHA"})

# Role -> brokers permitted for that role
DATA_BROKERS: frozenset[str] = frozenset({"FYERS", "DHAN"})
EXEC_BROKERS_QTP_MANUAL: frozenset[str] = frozenset({"FYERS", "DHAN", "ZERODHA"})
STRATEGY_EXECUTION_BROKER = "ZERODHA"  # fixed — strategy LIVE execution is Zerodha only

EXECUTION_MODES: frozenset[str] = frozenset({"PAPER", "LIVE"})

TOKEN_STATUSES: frozenset[str] = frozenset(
    {"UNKNOWN", "MISSING", "VALID", "EXPIRED", "INVALID"}
)

ROLE_KEYS: tuple[str, ...] = (
    "marketData",
    "historicalData",
    "strategyExecution",
    "qtpExecution",
    "manualExecution",
)

# Sensitive keys never returned in full / never logged.
_SECRET_KEYS: tuple[str, ...] = ("apiKey", "apiSecret", "appId", "tokenRef")

# LIVE is never allowed in BA-1 — no execution adapter exists yet.
LIVE_BLOCKED_REASON = "LIVE execution adapter not implemented yet."


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_routing() -> dict[str, Any]:
    return {
        "marketDataProvider": "FYERS",
        "historicalDataProvider": "FYERS",
        "strategyExecutionBroker": STRATEGY_EXECUTION_BROKER,
        "qtpExecutionBroker": "FYERS",
        "manualExecutionBroker": "FYERS",
        "strategyExecutionMode": "PAPER",
        "qtpExecutionMode": "PAPER",
        "manualExecutionMode": "PAPER",
    }


def _default_registry() -> dict[str, Any]:
    return {"accounts": [], "routing": _default_routing()}


# ── Persistence ─────────────────────────────────────────────────────────────
def _load() -> dict[str, Any]:
    if not _REGISTRY_FILE.exists():
        return _default_registry()
    try:
        with open(_REGISTRY_FILE, "r") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("registry root is not an object")
        data.setdefault("accounts", [])
        # merge defaults so newly-added routing keys are always present
        routing = _default_routing()
        routing.update(data.get("routing") or {})
        data["routing"] = routing
        return data
    except Exception as exc:  # corrupt/unreadable file — fall back to defaults
        logger.error("BROKER_REGISTRY_LOAD_FAILED: %s", exc)
        return _default_registry()


def _save(data: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _REGISTRY_FILE.with_suffix(".json.tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(_REGISTRY_FILE)


# ── Masking ─────────────────────────────────────────────────────────────────
def _mask(value: str | None) -> str | None:
    """Return a masked form of a secret — last 4 chars only, never the full value."""
    if not value:
        return None
    s = str(value)
    if len(s) <= 4:
        return "****"
    return "****" + s[-4:]


def to_public(account: dict[str, Any]) -> dict[str, Any]:
    """Public (API-safe) view of a stored account — secrets masked, never raw."""
    pub: dict[str, Any] = {
        "id": account.get("id"),
        "broker": account.get("broker"),
        "accountName": account.get("accountName"),
        "clientId": account.get("clientId"),
        "enabled": bool(account.get("enabled", False)),
        "roles": _normalize_roles(account.get("roles")),
        "tokenStatus": account.get("tokenStatus", "UNKNOWN"),
        "lastValidatedAt": account.get("lastValidatedAt"),
        "notes": account.get("notes", ""),
        "createdAt": account.get("createdAt"),
        "updatedAt": account.get("updatedAt"),
        # masked credential indicators — never the real secret
        "apiKeyMasked": _mask(account.get("apiKey")),
        "appIdMasked": _mask(account.get("appId")),
        "hasApiSecret": bool(account.get("apiSecret")),
        "maskedToken": _mask(account.get("tokenRef")),
        "tokenFile": account.get("tokenFile"),
        # Sanitized profile metadata from LIVE-5A validation (no secrets).
        "profile": account.get("profile"),
    }
    return pub


# ── Validation helpers ──────────────────────────────────────────────────────
def _normalize_roles(roles: Any) -> dict[str, bool]:
    roles = roles if isinstance(roles, dict) else {}
    return {k: bool(roles.get(k, False)) for k in ROLE_KEYS}


class RegistryError(ValueError):
    """Raised for invalid registry input — mapped to HTTP 400 by the route layer."""


def _validate_account_input(payload: dict[str, Any]) -> None:
    broker = payload.get("broker")
    if broker not in BROKERS:
        raise RegistryError(
            f"Invalid broker '{broker}'. Allowed: {sorted(BROKERS)}"
        )
    name = (payload.get("accountName") or "").strip()
    if not name:
        raise RegistryError("accountName is required.")
    ts = payload.get("tokenStatus", "UNKNOWN")
    if ts not in TOKEN_STATUSES:
        raise RegistryError(
            f"Invalid tokenStatus '{ts}'. Allowed: {sorted(TOKEN_STATUSES)}"
        )
    # Role assignments must respect per-role broker eligibility.
    roles = _normalize_roles(payload.get("roles"))
    if roles["marketData"] and broker not in DATA_BROKERS:
        raise RegistryError(f"{broker} cannot own marketData (allowed: {sorted(DATA_BROKERS)}).")
    if roles["historicalData"] and broker not in DATA_BROKERS:
        raise RegistryError(f"{broker} cannot own historicalData (allowed: {sorted(DATA_BROKERS)}).")
    if roles["strategyExecution"] and broker != STRATEGY_EXECUTION_BROKER:
        raise RegistryError(
            f"strategyExecution is fixed to {STRATEGY_EXECUTION_BROKER}; {broker} not allowed."
        )


def _apply_account_fields(account: dict[str, Any], payload: dict[str, Any]) -> None:
    """Apply mutable fields from payload onto an account dict (in place)."""
    account["broker"] = payload["broker"]
    account["accountName"] = payload["accountName"].strip()
    account["clientId"] = (payload.get("clientId") or "").strip()
    account["enabled"] = bool(payload.get("enabled", False))
    account["roles"] = _normalize_roles(payload.get("roles"))
    account["tokenStatus"] = payload.get("tokenStatus", "UNKNOWN")
    account["lastValidatedAt"] = payload.get("lastValidatedAt")
    account["notes"] = (payload.get("notes") or "").strip()
    account["tokenFile"] = (payload.get("tokenFile") or "").strip() or None

    # Credentials: only overwrite when a non-empty value is provided, so a
    # blank field in an edit form does not wipe a previously stored secret.
    for key in _SECRET_KEYS:
        if key in payload and payload[key]:
            account[key] = str(payload[key])


# ── Public API: accounts ────────────────────────────────────────────────────
def list_accounts() -> list[dict[str, Any]]:
    data = _load()
    return [to_public(a) for a in data.get("accounts", [])]


def create_account(payload: dict[str, Any]) -> dict[str, Any]:
    _validate_account_input(payload)
    with _lock:
        data = _load()
        account: dict[str, Any] = {
            "id": uuid.uuid4().hex,
            "createdAt": _now_iso(),
            "updatedAt": _now_iso(),
        }
        _apply_account_fields(account, payload)
        data["accounts"].append(account)
        _save(data)
        logger.info(
            "BROKER_ACCOUNT_CREATED id=%s broker=%s name=%s",
            account["id"], account["broker"], account["accountName"],
        )
        return to_public(account)


def update_account(account_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    _validate_account_input(payload)
    with _lock:
        data = _load()
        for account in data["accounts"]:
            if account.get("id") == account_id:
                _apply_account_fields(account, payload)
                account["updatedAt"] = _now_iso()
                _save(data)
                logger.info("BROKER_ACCOUNT_UPDATED id=%s", account_id)
                return to_public(account)
    raise RegistryError(f"Account not found: {account_id}")


def delete_account(account_id: str) -> None:
    with _lock:
        data = _load()
        before = len(data["accounts"])
        data["accounts"] = [a for a in data["accounts"] if a.get("id") != account_id]
        if len(data["accounts"]) == before:
            raise RegistryError(f"Account not found: {account_id}")
        _save(data)
        logger.info("BROKER_ACCOUNT_DELETED id=%s", account_id)


def validate_account(account_id: str, *, http_get: Any = None) -> dict[str, Any]:
    """LIVE-5A: validate a ZERODHA account against the read-only profile endpoint,
    then persist tokenStatus + lastValidatedAt + sanitized profile metadata.

    Read-only: no order/trade/position API is called. Secrets are never logged or
    returned. Raises RegistryError for not-found / non-Zerodha accounts.
    Returns {"account": <public>, "validation": <sanitized result>}.
    """
    from app.adapters.zerodha_auth import validate_zerodha_profile

    # 1) Read the account snapshot UNDER the lock, then release it. The network call
    #    must NOT hold _lock (it would serialize every other registry op behind a slow
    #    broker call) and must NOT block the event loop (the route offloads via
    #    asyncio.to_thread).
    with _lock:
        data = _load()
        account = next((a for a in data["accounts"] if a.get("id") == account_id), None)
        if account is None:
            raise RegistryError(f"Account not found: {account_id}")
        if (account.get("broker") or "").upper() != "ZERODHA":
            raise RegistryError(
                f"Profile validation is only supported for ZERODHA accounts "
                f"(account {account_id} is {account.get('broker')})."
            )
        account_snapshot = dict(account)  # shallow copy for the out-of-lock network call

    # 2) Circuit breaker: if open, return the LAST PERSISTED status without any network
    #    call (inconclusive, fail-safe). Never hang on a known-bad endpoint.
    if _cb_is_open(account_id):
        with _lock:
            data = _load()
            account = next((a for a in data["accounts"] if a.get("id") == account_id), None)
            pub = to_public(account) if account else {"id": account_id}
            cached_status = (account or {}).get("tokenStatus", "UNKNOWN")
            cached_at = (account or {}).get("lastValidatedAt")
        logger.warning("BROKER_ACCOUNT_VALIDATE_CIRCUIT_OPEN id=%s cached_status=%s", account_id, cached_status)
        return {
            "account": pub,
            "validation": {
                "status": cached_status,
                "reason": "CIRCUIT_OPEN_CACHED",
                "last_validated_at": cached_at,
                "circuitOpen": True,
            },
        }

    # 3) Network call OUTSIDE the lock (bounded timeout enforced in zerodha_auth).
    result = validate_zerodha_profile(account_snapshot, http_get=http_get)

    # 4) Update the breaker: only NETWORK failures count; conclusive results reset it.
    if result.status == "UNKNOWN" and result.reason == "NETWORK_ERROR":
        _cb_record_failure(account_id)
    else:
        _cb_reset(account_id)

    # 5) Persist the sanitized outcome UNDER the lock (re-find to tolerate a concurrent
    #    edit; never persist raw profile / secrets).
    with _lock:
        data = _load()
        account = next((a for a in data["accounts"] if a.get("id") == account_id), None)
        if account is None:
            raise RegistryError(f"Account not found: {account_id}")
        account["tokenStatus"] = result.status
        account["lastValidatedAt"] = result.last_validated_at
        if result.status == "VALID":
            account["profile"] = result.profile_metadata()
        account["updatedAt"] = _now_iso()
        _save(data)
        pub = to_public(account)
    logger.info("BROKER_ACCOUNT_VALIDATED id=%s status=%s", account_id, result.status)
    return {"account": pub, "validation": result.to_dict()}


def zerodha_connected() -> bool:
    """Phase 1 auth-status authority: True iff a persisted ZERODHA account has
    tokenStatus == VALID. Read-only, NO network call — safe to call from /auth/status
    on every poll. This is the single source of truth for `zerodhaConnected`, replacing
    the legacy module-global token check that diverged from the registry."""
    try:
        with _lock:
            data = _load()
        for a in data.get("accounts", []):
            if (a.get("broker") or "").upper() == "ZERODHA" and a.get("tokenStatus") == "VALID":
                return True
    except Exception:  # never let a status poll raise
        return False
    return False


# ── LIVE-6B-PRE1B: instrument-refresh credential source ─────────────────────
def get_zerodha_instrument_refresh_creds() -> tuple[str, str] | None:
    """Read-only: return (api_key, access_token) for instrument master refresh.

    Finds the best enabled ZERODHA account: prefers strategyExecution=True and
    tokenStatus=VALID. Accounts with tokenStatus EXPIRED or INVALID are excluded
    because a download with a known-bad token wastes a network round-trip.
    UNKNOWN is included (token may be valid but not yet checked).

    Returns (api_key, access_token) or None if nothing usable is found.
    Never raises. Never logs credentials. Caller must not log the returned values.
    """
    try:
        data = _load()
        candidates: list[tuple[int, int, dict]] = []
        for acct in data.get("accounts", []):
            if not acct.get("enabled"):
                continue
            if (acct.get("broker") or "").upper() != "ZERODHA":
                continue
            ts = acct.get("tokenStatus", "UNKNOWN")
            if ts in ("EXPIRED", "INVALID"):
                continue  # known-bad — skip
            api_key = (acct.get("apiKey") or "").strip()
            access_token = (acct.get("accessToken") or acct.get("tokenRef") or "").strip()
            if not api_key or not access_token:
                continue
            # Lower sort key = higher preference
            roles = acct.get("roles") or {}
            prio_role = 0 if roles.get("strategyExecution") else 1
            prio_token = 0 if ts == "VALID" else 1   # VALID before UNKNOWN
            candidates.append((prio_role, prio_token, acct))

        if not candidates:
            return None
        candidates.sort(key=lambda x: (x[0], x[1]))
        best = candidates[0][2]
        api_key = (best.get("apiKey") or "").strip()
        access_token = (best.get("accessToken") or best.get("tokenRef") or "").strip()
        return api_key, access_token
    except Exception:  # defensive — never break the caller
        return None


def get_strategy_execution_zerodha_account() -> dict[str, Any] | None:
    """Read-only (Phase 1E / P1-1): the registry-designated LIVE-6B account.

    Returns the single enabled ZERODHA account with roles.strategyExecution=True
    as {"accountId", "clientId", "apiKey", "accessToken", "tokenStatus"}.

    Fail-closed semantics:
      - zero matching accounts  -> None
      - multiple matching accounts -> None (ambiguous designation is unsafe)

    Never raises. Never logs credentials. Caller must not log the returned
    apiKey/accessToken values.
    """
    try:
        data = _load()
        matches = [
            acct
            for acct in data.get("accounts", [])
            if acct.get("enabled")
            and (acct.get("broker") or "").upper() == "ZERODHA"
            and (acct.get("roles") or {}).get("strategyExecution")
        ]
        if len(matches) != 1:
            return None
        acct = matches[0]
        return {
            "accountId": acct.get("id"),
            "clientId": (acct.get("clientId") or "").strip(),
            "apiKey": (acct.get("apiKey") or "").strip(),
            "accessToken": (acct.get("accessToken") or acct.get("tokenRef") or "").strip(),
            "tokenStatus": acct.get("tokenStatus", "UNKNOWN"),
        }
    except Exception:  # defensive — never break the caller
        return None


# ── BA-ZERODHA-AUTH: login URL + token exchange ─────────────────────────────
_KITE_LOGIN_URL_TPL = "https://kite.zerodha.com/connect/login?v=3&api_key={api_key}"
def get_strategy_execution_session_status() -> dict[str, Any]:
    """LIVE-8C P2 — read-only session truth for the strategyExecution ZERODHA account.

    Sourced from the persisted registry state that ``validate_account`` writes after a
    REAL read-only broker profile call (``validate_zerodha_profile``): tokenStatus,
    lastValidatedAt. Never makes a network call here, never logs secrets. ``connected``
    means a single enabled strategyExecution=ZERODHA account exists with creds AND its
    last broker validation returned VALID and is from the current IST day.

    Returns: {present, connected, tokenStatus, lastValidatedAt, validationStaleHours,
              validationFresh, clientId}. All fields safe to expose."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    out: dict[str, Any] = {
        "present": False, "connected": False, "tokenStatus": "MISSING",
        "lastValidatedAt": None, "validationStaleHours": None,
        "validationFresh": False, "clientId": None,
    }
    try:
        data = _load()
        matches = [
            a for a in data.get("accounts", [])
            if a.get("enabled") and (a.get("broker") or "").upper() == "ZERODHA"
            and (a.get("roles") or {}).get("strategyExecution")
        ]
        if len(matches) != 1:
            out["tokenStatus"] = "MISSING" if not matches else "AMBIGUOUS"
            return out
        acct = matches[0]
        out["present"] = True
        out["clientId"] = (acct.get("clientId") or "").strip() or None
        out["tokenStatus"] = acct.get("tokenStatus", "UNKNOWN")
        lva = acct.get("lastValidatedAt")
        out["lastValidatedAt"] = lva
        has_creds = bool((acct.get("apiKey") or "").strip()
                         and (acct.get("accessToken") or acct.get("tokenRef") or "").strip())
        ist = ZoneInfo("Asia/Kolkata")
        fresh = False
        if lva:
            try:
                dt = datetime.fromisoformat(lva)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                out["validationStaleHours"] = round(
                    (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0, 2)
                # Fresh = validated during the current IST trading day (tokens expire
                # daily ~6am IST, so a prior-day validation is not authoritative).
                fresh = dt.astimezone(ist).date() == datetime.now(ist).date()
            except Exception:
                fresh = False
        out["validationFresh"] = fresh
        out["connected"] = bool(has_creds and out["tokenStatus"] == "VALID" and fresh)
        return out
    except Exception:  # defensive — never break the caller
        return out


_KITE_SESSION_URL = "https://api.kite.trade/session/token"
_KITE_VERSION = "3"

# Injectable: (url, headers, form_data) -> (status_code, json_body)
HttpPost = Callable[[str, dict[str, str], dict[str, str]], tuple[int, dict[str, Any]]]


def _default_kite_post(
    url: str, headers: dict[str, str], form_data: dict[str, str]
) -> tuple[int, dict[str, Any]]:
    import httpx  # lazy — not at module level
    with httpx.Client(timeout=10.0) as client:
        resp = client.post(url, headers=headers, data=form_data)
        try:
            body = resp.json()
        except Exception:
            body = {}
        return resp.status_code, body


def zerodha_login_url(account_id: str) -> dict[str, Any]:
    """Return the Zerodha Kite login URL for a registry account.

    Never returns apiSecret. Never makes a network call.
    Raises RegistryError when account not found, not ZERODHA, or apiKey missing.
    """
    data = _load()
    account = next((a for a in data["accounts"] if a.get("id") == account_id), None)
    if account is None:
        raise RegistryError(f"Account not found: {account_id}")
    if (account.get("broker") or "").upper() != "ZERODHA":
        raise RegistryError(f"Account {account_id} is not a ZERODHA account.")
    api_key = (account.get("apiKey") or "").strip()
    if not api_key:
        raise RegistryError("Account has no API key — save the API key before generating a login URL.")
    return {
        "loginUrl": _KITE_LOGIN_URL_TPL.format(api_key=api_key),
        "apiKeyMasked": _mask(api_key),
        "accountId": account_id,
        "accountName": account.get("accountName"),
    }


def exchange_zerodha_token(
    account_id: str,
    request_token: str,
    *,
    http_post: HttpPost | None = None,
    http_get: Any = None,
) -> dict[str, Any]:
    """BA-ZERODHA-AUTH: exchange a Zerodha request_token for an access_token.

    Computes the Kite checksum (SHA256(api_key + request_token + api_secret)),
    POSTs to /session/token, stores the access_token in the registry account
    (never returned/logged), then runs read-only profile validation.

    Returns a PUBLIC result — no raw token, no apiSecret. LIVE stays blocked.
    Raises RegistryError for missing account, wrong broker, or missing creds.
    """
    from app.adapters.zerodha_auth import validate_zerodha_profile

    poster = http_post or _default_kite_post
    rt = (request_token or "").strip()
    if not rt:
        raise RegistryError("request_token is required.")

    with _lock:
        data = _load()
        account = next((a for a in data["accounts"] if a.get("id") == account_id), None)
        if account is None:
            raise RegistryError(f"Account not found: {account_id}")
        if (account.get("broker") or "").upper() != "ZERODHA":
            raise RegistryError(f"Account {account_id} is not a ZERODHA account.")

        api_key = (account.get("apiKey") or "").strip()
        api_secret = (account.get("apiSecret") or "").strip()
        if not api_key or not api_secret:
            raise RegistryError(
                "Account is missing API key or API secret — save credentials before exchanging token."
            )

        # Kite checksum: SHA256(api_key + request_token + api_secret) — NEVER logged
        checksum = hashlib.sha256(
            f"{api_key}{rt}{api_secret}".encode("utf-8")
        ).hexdigest()

        headers = {"X-Kite-Version": _KITE_VERSION}
        form_data = {"api_key": api_key, "request_token": rt, "checksum": checksum}

        try:
            status_code, body = poster(_KITE_SESSION_URL, headers, form_data)
        except Exception as exc:
            logger.warning("ZERODHA_TOKEN_EXCHANGE_NETWORK_ERROR %s", type(exc).__name__)
            raise RegistryError(f"Network error during token exchange: {type(exc).__name__}")

        if status_code != 200 or (body.get("status") != "success"):
            error_type = (body.get("error_type") or "")
            message = (body.get("message") or f"HTTP {status_code}")
            logger.warning("ZERODHA_TOKEN_EXCHANGE_FAILED status=%s error=%s", status_code, error_type)
            raise RegistryError(f"Token exchange failed: {message} ({error_type or status_code})")

        token_data = body.get("data") or {}
        access_token = (token_data.get("access_token") or "").strip()
        if not access_token:
            raise RegistryError("Token exchange succeeded but access_token was empty in response.")

        # Store access token — NEVER log it
        account["accessToken"] = access_token
        account["tokenRef"] = access_token
        account["tokenSavedAt"] = _now_iso()
        account["tokenStatus"] = "UNKNOWN"  # will be updated by profile validation below
        account["updatedAt"] = _now_iso()

        # Run read-only profile validation immediately
        result = validate_zerodha_profile(account, http_get=http_get)
        account["tokenStatus"] = result.status
        account["lastValidatedAt"] = result.last_validated_at
        if result.status == "VALID":
            account["profile"] = result.profile_metadata()

        account["updatedAt"] = _now_iso()
        _save(data)
        logger.info(
            "ZERODHA_TOKEN_EXCHANGED id=%s tokenStatus=%s", account_id, result.status
        )

        return {
            "accepted": True,
            "accountId": account_id,
            "hasAccessToken": True,
            "tokenStatus": result.status,
            "lastValidatedAt": result.last_validated_at,
            "profileValidated": result.status == "VALID",
            "liveAllowed": False,
            "liveBlockedReason": LIVE_BLOCKED_REASON,
            "account": to_public(account),
        }


# ── Public API: routing ─────────────────────────────────────────────────────
def get_routing() -> dict[str, Any]:
    return _load()["routing"]


def update_routing(payload: dict[str, Any]) -> dict[str, Any]:
    current = get_routing()
    merged = {**current, **{k: v for k, v in payload.items() if k in current}}

    # ── Validate brokers per role ───────────────────────────────────────────
    if merged["marketDataProvider"] not in DATA_BROKERS:
        raise RegistryError(
            f"marketDataProvider must be one of {sorted(DATA_BROKERS)}."
        )
    if merged["historicalDataProvider"] not in DATA_BROKERS:
        raise RegistryError(
            f"historicalDataProvider must be one of {sorted(DATA_BROKERS)}."
        )
    if merged["strategyExecutionBroker"] != STRATEGY_EXECUTION_BROKER:
        raise RegistryError(
            f"strategyExecutionBroker is fixed to {STRATEGY_EXECUTION_BROKER}."
        )
    if merged["qtpExecutionBroker"] not in EXEC_BROKERS_QTP_MANUAL:
        raise RegistryError(
            f"qtpExecutionBroker must be one of {sorted(EXEC_BROKERS_QTP_MANUAL)}."
        )
    if merged["manualExecutionBroker"] not in EXEC_BROKERS_QTP_MANUAL:
        raise RegistryError(
            f"manualExecutionBroker must be one of {sorted(EXEC_BROKERS_QTP_MANUAL)}."
        )

    # ── Validate modes — LIVE is blocked in BA-1 ────────────────────────────
    for mode_key in ("strategyExecutionMode", "qtpExecutionMode", "manualExecutionMode"):
        mode = merged[mode_key]
        if mode not in EXECUTION_MODES:
            raise RegistryError(f"{mode_key} must be PAPER or LIVE.")
        if mode == "LIVE":
            raise RegistryError(f"{mode_key}: {LIVE_BLOCKED_REASON}")

    with _lock:
        data = _load()
        data["routing"] = merged
        _save(data)
        logger.info("BROKER_ROUTING_UPDATED %s", json.dumps(merged))
        return merged


def set_strategy_execution_mode(mode: str) -> dict[str, Any]:
    """LIVE-12 — set ONLY strategyExecutionMode (PAPER or LIVE). The general
    update_routing keeps blocking LIVE for QTP/Manual; the strategy mode is the
    operator-orchestrated LIVE switch and is allowed here. Single state — writes the
    same routing store. Does NOT enable any gate by itself; the full LIVE chain
    (capability, arm, kill switch, readiness, …) still applies before any order."""
    m = str(mode).strip().upper()
    if m not in EXECUTION_MODES:
        raise RegistryError("strategyExecutionMode must be PAPER or LIVE.")
    with _lock:
        data = _load()
        data["routing"]["strategyExecutionMode"] = m
        _save(data)
        logger.warning("STRATEGY_EXECUTION_MODE_SET mode=%s", m)
        return data["routing"]


# ── Public API: PAPER ownership propagation (BA-3, read-only) ───────────────
# Maps a trade-origin role to the routing keys + account role flag it owns.
_ROLE_TO_BROKER_KEY = {
    "STRATEGY": "strategyExecutionBroker",
    "QTP": "qtpExecutionBroker",
    "MANUAL": "manualExecutionBroker",
}
_ROLE_TO_MODE_KEY = {
    "STRATEGY": "strategyExecutionMode",
    "QTP": "qtpExecutionMode",
    "MANUAL": "manualExecutionMode",
}
_ROLE_TO_ACCOUNT_FLAG = {
    "STRATEGY": "strategyExecution",
    "QTP": "qtpExecution",
    "MANUAL": "manualExecution",
}


def _find_execution_account_id(data: dict[str, Any], broker: str, role_flag: str) -> str | None:
    """Return the id of an enabled account that owns this execution role for this
    broker, or None. Read-only; never raises."""
    for acct in data.get("accounts", []):
        if not acct.get("enabled"):
            continue
        if acct.get("broker") != broker:
            continue
        roles = acct.get("roles") or {}
        if roles.get(role_flag):
            return acct.get("id")
    return None


def _selected_execution_mode() -> str:
    """Operator's Selected Mode (PAPER|LIVE) read straight from the execution_orchestrator
    persisted store, WITHOUT importing that high-level module — broker_registry is a
    low-level module (db.models imports it), so a direct import would close a dependency
    cycle. Reads the same JSON the orchestrator writes atomically; mirrors its coercion
    (LIVE only when exactly "LIVE") and its fail-safe (anything unreadable → PAPER).
    A read fault must never stamp LIVE on a trade."""
    try:
        import json as _json
        from pathlib import Path as _Path
        from app.config import DATA_DIR as _DD  # type: ignore
        base = _Path(_DD) if _DD else _Path(__file__).resolve().parents[2] / "data"
        raw = _json.loads((base / "execution_orchestrator.json").read_text(encoding="utf-8"))
        return "LIVE" if str(raw.get("selectedMode")).upper() == "LIVE" else "PAPER"
    except Exception:
        return "PAPER"


def ownership_for_role(role: str) -> dict[str, Any]:
    """Resolve the broker/data ownership metadata to stamp on a PAPER trade.

    BA-3 / read-only. NEVER places an order, NEVER calls a broker API, and NEVER
    blocks a trade. Falls back to safe PAPER defaults if the registry file is
    missing or unreadable (_load() already returns defaults in that case).

    execution_mode is ALWAYS coerced to PAPER — LIVE is blocked system-wide and
    must never slip onto a trade row in BA-3.
    """
    role = (role or "").upper()
    try:
        data = _load()
        routing = data["routing"]
    except Exception:  # defensive — never let metadata resolution break a trade
        data = _default_registry()
        routing = data["routing"]

    if role == "STRATEGY":
        broker = STRATEGY_EXECUTION_BROKER  # fixed to ZERODHA
    else:
        broker = routing.get(_ROLE_TO_BROKER_KEY.get(role, ""), "FYERS")

    account_id = _find_execution_account_id(
        data, broker, _ROLE_TO_ACCOUNT_FLAG.get(role, "")
    )

    # execution_mode reflects the ACTUAL routing authority — the operator's Selected
    # Mode — NOT a hardcode. The old `"PAPER"` coercion dated from BA-3 when LIVE was
    # blocked system-wide; LIVE execution is now wired and a LIVE-selected strategy trade
    # legitimately places a real broker order, so stamping PAPER made the trades row (and
    # every panel that reads it) lie. Read via _selected_execution_mode(), which reads the
    # persisted orchestrator store directly rather than importing execution_orchestrator —
    # broker_registry is a low-level module (db.models imports it) and importing the
    # high-level orchestrator would close a dependency cycle. Fail-safe to PAPER.
    execution_mode = _selected_execution_mode()

    return {
        "market_data_provider": routing.get("marketDataProvider", "FYERS"),
        "historical_data_provider": routing.get("historicalDataProvider", "FYERS"),
        "execution_broker": broker,
        "execution_account_id": account_id,
        "execution_mode": execution_mode,
        "execution_role": role or "STRATEGY",
    }


# ── Public API: readiness (read-only) ───────────────────────────────────────
def _broker_has_token(broker: str) -> bool:
    """Best-effort, read-only token presence check for a broker's runtime model.

    Does NOT make any network call. Used only to surface readiness status.
    """
    try:
        if broker == "FYERS":
            import app.models.fyers_model as fm
            return fm._access_token is not None
        if broker == "ZERODHA":
            # LIVE-13 — Zerodha token presence comes from the registry (single source
            # of truth); the legacy file token (zerodha_model._access_token) was removed.
            return zerodha_connected()
    except Exception:
        return False
    return False  # DHAN has no runtime model yet


def _resolve_role_account(
    data: dict[str, Any], broker: str, role_flag: str
) -> tuple[dict[str, Any] | None, bool]:
    """Find the account that owns a role for a broker.

    Returns (account, role_assigned_anywhere):
      - account: the ENABLED account matching broker+role_flag (preferred); if none
        is enabled, the first DISABLED match; else None.
      - role_assigned_anywhere: True if ANY account (any broker, enabled or not)
        carries this role flag — lets the UI distinguish "role unassigned" from
        "assigned to the wrong broker".
    Read-only; never raises.
    """
    enabled_match: dict[str, Any] | None = None
    disabled_match: dict[str, Any] | None = None
    assigned_anywhere = False
    for acct in data.get("accounts", []):
        roles = acct.get("roles") or {}
        if roles.get(role_flag):
            assigned_anywhere = True
            if acct.get("broker") == broker:
                if acct.get("enabled"):
                    enabled_match = enabled_match or acct
                else:
                    disabled_match = disabled_match or acct
    return (enabled_match or disabled_match), assigned_anywhere


def _account_view(acct: dict[str, Any] | None) -> dict[str, Any]:
    """Read-only account summary for readiness (no secrets, masked only)."""
    if acct is None:
        return {
            "accountId": None,
            "accountName": None,
            "enabled": False,
            "tokenStatus": "MISSING",
            "hasApiKey": False,
            "hasApiSecret": False,
            "lastValidatedAt": None,
        }
    return {
        "accountId": acct.get("id"),
        "accountName": acct.get("accountName"),
        "enabled": bool(acct.get("enabled", False)),
        "tokenStatus": acct.get("tokenStatus", "UNKNOWN"),
        "hasApiKey": bool(acct.get("apiKey")),
        "hasApiSecret": bool(acct.get("apiSecret")),
        "lastValidatedAt": acct.get("lastValidatedAt"),
    }


def _data_role_readiness(
    data: dict[str, Any], role_flag: str, provider: str
) -> dict[str, Any]:
    acct, assigned_anywhere = _resolve_role_account(data, provider, role_flag)
    view = _account_view(acct)
    base = {
        "provider": provider,
        "broker": provider,
        "liveAllowed": False,
        "roleAssignmentValid": acct is not None and view["enabled"],
        **view,
    }

    # Provider must be a valid data broker (FYERS/DHAN).
    if provider not in DATA_BROKERS:
        return {**base, "status": "BLOCKED",
                "reason": f"INVALID_PROVIDER: {provider} not allowed for data."}

    # DHAN data adapter is not implemented yet — honest BLOCKED regardless of config.
    if provider == "DHAN":
        return {**base, "status": "BLOCKED",
                "reason": "Dhan data adapter not implemented yet."}

    # FYERS: config readiness keyed off the assigned account's token status, with a
    # read-only runtime token-presence check (no network call) as a fallback signal.
    if acct is None:
        reason = "ROLE_NOT_ASSIGNED" if not assigned_anywhere else "ACCOUNT_NOT_CONFIGURED"
        # Runtime token may still be present even with no account row configured.
        if _broker_has_token(provider):
            return {**base, "status": "WARN",
                    "reason": f"{reason}: runtime token present but no account assigned."}
        return {**base, "status": "BLOCKED", "reason": reason}

    if not view["enabled"]:
        return {**base, "status": "BLOCKED", "reason": "ACCOUNT_DISABLED"}

    ts = view["tokenStatus"]
    if ts == "VALID":
        return {**base, "status": "READY", "reason": None}
    if ts == "MISSING":
        return {**base, "status": "BLOCKED", "reason": "TOKEN_MISSING"}
    if ts in ("EXPIRED", "INVALID"):
        return {**base, "status": "BLOCKED", "reason": f"TOKEN_{ts}"}
    # UNKNOWN — fall back to runtime presence as a soft signal.
    if _broker_has_token(provider):
        return {**base, "status": "WARN", "reason": "TOKEN_STATUS_UNKNOWN_RUNTIME_PRESENT"}
    return {**base, "status": "UNKNOWN", "reason": "TOKEN_STATUS_UNKNOWN"}


def _exec_role_readiness(
    data: dict[str, Any], role_flag: str, broker: str, mode: str
) -> dict[str, Any]:
    acct, assigned_anywhere = _resolve_role_account(data, broker, role_flag)
    view = _account_view(acct)
    account_configured = acct is not None and view["enabled"]
    base = {
        "broker": broker,
        "mode": "PAPER",            # coerced — LIVE is blocked system-wide
        "liveAllowed": False,
        "accountConfigured": account_configured,
        "roleAssignmentValid": account_configured,
        **view,
    }

    # LIVE is blocked. If routing somehow carries LIVE, surface it explicitly.
    if mode == "LIVE":
        return {**base, "status": "LIVE_BLOCKED", "reason": LIVE_BLOCKED_REASON}

    # PAPER path. PAPER never requires a configured account (BA-3 allows null
    # execution_account_id) — so PAPER is READY, but we flag a missing/disabled
    # account so the UI can show "ACCOUNT MISSING" without overstating readiness.
    if account_configured:
        reason = LIVE_BLOCKED_REASON  # PAPER works; LIVE still blocked
        return {**base, "status": "PAPER_READY", "reason": reason}

    detail = "ROLE_NOT_ASSIGNED" if not assigned_anywhere else "ACCOUNT_NOT_CONFIGURED"
    return {
        **base,
        "status": "PAPER_READY",
        "accountStatus": detail,
        "reason": f"PAPER active ({detail}); {LIVE_BLOCKED_REASON}",
    }


def _zerodha_profile_readiness(account: dict[str, Any] | None) -> dict[str, Any]:
    """LIVE-5A: read-only Zerodha profile/token readiness from the last validation.

    Never calls the broker — it only reads the sanitized profile metadata persisted
    by validate_account(). LIVE stays blocked regardless of the result.
    """
    from app.adapters.zerodha_auth import capability_summary

    token_status = (account or {}).get("tokenStatus", "MISSING")
    last_validated = (account or {}).get("lastValidatedAt")
    profile = (account or {}).get("profile")
    caps = capability_summary(profile)
    profile_validated = token_status == "VALID" and bool(profile)

    return {
        "accountConfigured": account is not None and bool(account.get("enabled")),
        "accountId": (account or {}).get("id"),
        "tokenStatus": token_status,
        "lastValidatedAt": last_validated,
        "profileValidated": profile_validated,
        "exchanges": (profile or {}).get("exchanges", []),
        "products": (profile or {}).get("products", []),
        "orderTypes": (profile or {}).get("orderTypes", []),
        "capabilities": caps,
        # Strategy-relevant capability gates (NFO + a product + both order types).
        "nfoAvailable": caps["nfo"],
        "productAvailable": caps["mis"] or caps["nrml"],
        "orderTypesAvailable": caps["market"] and caps["limit"],
        "liveAllowed": False,                 # never unblocked by profile validation
        "reason": LIVE_BLOCKED_REASON,
    }


def get_readiness() -> dict[str, Any]:
    """Read-only per-role broker readiness (BA-4).

    NEVER mutates the registry, NEVER places an order, NEVER calls a broker order
    or quote API. The only runtime touch is a read of in-memory token presence
    (_broker_has_token) which makes no network call.
    """
    data = _load()
    routing = data["routing"]

    roles = {
        "marketData": _data_role_readiness(
            data, "marketData", routing["marketDataProvider"]
        ),
        "historicalData": _data_role_readiness(
            data, "historicalData", routing["historicalDataProvider"]
        ),
        "strategyExecution": _exec_role_readiness(
            data, "strategyExecution",
            routing["strategyExecutionBroker"], routing["strategyExecutionMode"],
        ),
        "qtpExecution": _exec_role_readiness(
            data, "qtpExecution",
            routing["qtpExecutionBroker"], routing["qtpExecutionMode"],
        ),
        "manualExecution": _exec_role_readiness(
            data, "manualExecution",
            routing["manualExecutionBroker"], routing["manualExecutionMode"],
        ),
    }

    # LIVE-2: attach Zerodha instrument-resolver readiness to strategyExecution.
    # Read-only; LIVE stays blocked regardless of resolver status.
    try:
        from app.adapters.zerodha_resolver import resolver_readiness
        roles["strategyExecution"]["zerodhaInstrumentResolver"] = resolver_readiness()
    except Exception as exc:  # never let resolver readiness break the endpoint
        roles["strategyExecution"]["zerodhaInstrumentResolver"] = {
            "status": "UNKNOWN", "masterPresent": False, "reason": str(exc),
            "niftyOptionResolution": "NOT_TESTED",
        }

    # LIVE-5A: attach Zerodha profile/token readiness (from the last user-triggered
    # validation) to strategyExecution. Read-only; LIVE stays blocked regardless.
    try:
        z_acct, _ = _resolve_role_account(data, STRATEGY_EXECUTION_BROKER, "strategyExecution")
        roles["strategyExecution"]["zerodhaProfile"] = _zerodha_profile_readiness(z_acct)
    except Exception as exc:
        roles["strategyExecution"]["zerodhaProfile"] = {
            "profileValidated": False, "tokenStatus": "UNKNOWN", "reason": str(exc),
            "liveAllowed": False,
        }

    warnings: list[str] = []
    has_blocked = False
    has_warn = False
    for key, r in roles.items():
        st = r["status"]
        if st == "BLOCKED":
            has_blocked = True
            warnings.append(f"{key}: {r.get('reason') or 'BLOCKED'}")
        elif st in ("WARN", "UNKNOWN", "LIVE_BLOCKED"):
            has_warn = True
            if r.get("reason"):
                warnings.append(f"{key}: {r['reason']}")
        elif st == "PAPER_READY" and r.get("accountStatus"):
            has_warn = True
            warnings.append(f"{key}: {r['accountStatus']}")

    if has_blocked:
        overall = "BLOCKED"
    elif has_warn:
        overall = "WARN"
    else:
        overall = "OK"

    return {
        "roles": roles,
        "overallStatus": overall,
        "liveAllowed": False,
        "liveBlockedReason": LIVE_BLOCKED_REASON,
        "warnings": warnings,
    }


def get_constraints() -> dict[str, Any]:
    """Static allowed-value sets — lets the UI build dropdowns from one source."""
    return {
        "brokers": sorted(BROKERS),
        "dataBrokers": sorted(DATA_BROKERS),
        "qtpManualBrokers": sorted(EXEC_BROKERS_QTP_MANUAL),
        "strategyExecutionBroker": STRATEGY_EXECUTION_BROKER,
        "executionModes": sorted(EXECUTION_MODES),
        "tokenStatuses": sorted(TOKEN_STATUSES),
        "roleKeys": list(ROLE_KEYS),
        "liveAllowed": False,
        "liveBlockedReason": LIVE_BLOCKED_REASON,
    }
