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

import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

from app.config import DATA_DIR

logger = logging.getLogger(__name__)

_REGISTRY_FILE = DATA_DIR / "broker_registry.json"
_lock = threading.Lock()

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

        result = validate_zerodha_profile(account, http_get=http_get)

        # Persist sanitized outcome only — never the raw profile / secrets.
        account["tokenStatus"] = result.status
        account["lastValidatedAt"] = result.last_validated_at
        if result.status == "VALID":
            account["profile"] = result.profile_metadata()
        account["updatedAt"] = _now_iso()
        _save(data)
        logger.info(
            "BROKER_ACCOUNT_VALIDATED id=%s status=%s", account_id, result.status
        )
        return {"account": to_public(account), "validation": result.to_dict()}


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

    return {
        "market_data_provider": routing.get("marketDataProvider", "FYERS"),
        "historical_data_provider": routing.get("historicalDataProvider", "FYERS"),
        "execution_broker": broker,
        "execution_account_id": account_id,
        "execution_mode": "PAPER",   # coerced — LIVE blocked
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
            import app.models.zerodha_model as zm
            return getattr(zm, "_access_token", None) is not None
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
