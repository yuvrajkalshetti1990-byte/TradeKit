"""M2 pre-validation tooling — READ-ONLY helpers used before a supervised LIVE
order. NO broker mutation, NO secrets printed, fail-closed. Logic lives here
(testable); scripts/m2_preflight.py is a thin CLI wrapper.

  - readiness_report()        : structured readiness verdict (no mutation)
  - egress_ip_proof()         : outgoing IP vs expected Zerodha-whitelist IP
  - readonly_broker_proof()   : orderbook/tradebook read-only proof (mockable)

None of these submit/cancel/modify an order or call a broker mutation API.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

# Default static IPv4 whitelisted in the Kite dev console (prod server). Used only
# when no env override is configured — see _expected_egress().
EXPECTED_ZERODHA_WHITELIST_IP = "72.60.202.180"

# Env overrides (LIVE-8C P3 — remove the single hardcoded assumption):
#   LIVE_EXPECTED_EGRESS_IP         single expected egress IPv4
#   LIVE_EXPECTED_EGRESS_ALLOWLIST  comma-separated allowlist (e.g. prod + failover)
# When neither is set we fall back to EXPECTED_ZERODHA_WHITELIST_IP (no behavior
# change vs the previous hardcoded constant).
EXPECTED_EGRESS_IP_VAR = "LIVE_EXPECTED_EGRESS_IP"
EXPECTED_EGRESS_ALLOWLIST_VAR = "LIVE_EXPECTED_EGRESS_ALLOWLIST"


def _is_ipv4(s: str) -> bool:
    parts = s.split(".")
    if len(parts) != 4:
        return False
    try:
        return all(0 <= int(p) <= 255 and p.isdigit() for p in parts)
    except ValueError:
        return False


def validate_egress_config() -> dict[str, Any]:
    """LIVE-10A P4 — validate the configured expected-IP / allowlist (fail-closed).
    Returns {valid, primary, allowlist, invalid, usingDefault, error}. Every allowlist
    entry must be a syntactically valid IPv4; an empty/garbage config is invalid."""
    primary, allow = _expected_egress()
    using_default = (not (os.getenv(EXPECTED_EGRESS_IP_VAR) or "").strip()
                     and not (os.getenv(EXPECTED_EGRESS_ALLOWLIST_VAR) or "").strip())
    invalid = [ip for ip in allow if not _is_ipv4(ip)]
    valid = bool(allow) and not invalid
    return {"valid": valid, "primary": primary, "allowlist": allow,
            "invalid": invalid, "usingDefault": using_default,
            "error": None if valid else ("INVALID_IPV4" if invalid else "EMPTY_CONFIG")}


def _expected_egress() -> tuple[str, list[str]]:
    """Return (primaryExpected, allowlist) from env, defaulting to the prod IP.
    The allowlist is the authority for matching; primary is the first entry (for
    display)."""
    single = (os.getenv(EXPECTED_EGRESS_IP_VAR) or "").strip()
    allow_raw = (os.getenv(EXPECTED_EGRESS_ALLOWLIST_VAR) or "").strip()
    allowlist = [x.strip() for x in allow_raw.split(",") if x.strip()]
    if single:
        allowlist = [single] + [a for a in allowlist if a != single]
    if not allowlist:
        allowlist = [EXPECTED_ZERODHA_WHITELIST_IP]
    return allowlist[0], allowlist


async def readiness_report() -> dict[str, Any]:
    """Read-only readiness verdict (default NO-GO). No mutation, no broker call."""
    from app.services.live_readiness import evaluate_live_readiness
    return await evaluate_live_readiness()


def egress_ip_proof(
    *, fetch_ip: Callable[[], str] | None = None,
    expected_ip: str | None = None,
    allowlist: list[str] | None = None,
) -> dict[str, Any]:
    """Return {egressIp, expectedIp, allowlist, match, error}. Match is True when
    the observed egress IP is in the allowlist. Fail-closed: any error → match=False.
    ``fetch_ip`` is injectable so tests run offline. No secrets.

    Expected IP / allowlist resolution order: explicit args (tests) → env
    (LIVE_EXPECTED_EGRESS_IP / _ALLOWLIST) → default prod IP."""
    if expected_ip is not None:
        primary, allow = expected_ip, (allowlist or [expected_ip])
    elif allowlist is not None:
        allow = allowlist
        primary = allowlist[0] if allowlist else EXPECTED_ZERODHA_WHITELIST_IP
    else:
        primary, allow = _expected_egress()
    getter = fetch_ip or _default_fetch_ip
    try:
        ip = (getter() or "").strip()
    except Exception as exc:
        logger.warning("EGRESS_IP_PROOF_ERROR | %s", type(exc).__name__)
        return {"egressIp": None, "expectedIp": primary, "allowlist": allow,
                "match": False, "error": type(exc).__name__}
    return {"egressIp": ip, "expectedIp": primary, "allowlist": allow,
            "match": ip in allow, "error": None}


def _default_fetch_ip() -> str:
    import httpx  # lazy
    with httpx.Client(timeout=8.0) as c:
        return c.get("https://api.ipify.org").text


def readonly_broker_proof(*, http_get: Any = None) -> dict[str, Any]:
    """Read-only orderbook/tradebook proof via the rate-limited adapter. Prints
    token SOURCE only (never the token). Mockable via http_get. No mutation."""
    from app.services.live_lifecycle_runtime import validate_readonly_broker_access
    return validate_readonly_broker_access(http_get=http_get)


def build_and_write_proof(*, fetch_ip: Callable[[], str] | None = None,
                          http_get: Any = None) -> dict[str, Any]:
    """Run the read-only egress-IP + broker proofs and persist a NO-SECRET proof
    artifact for readiness to consume. Returns the proof status. Read-only — no
    broker mutation, no token stored. Injectors keep tests offline."""
    from app.services import m2_proof
    egress = egress_ip_proof(fetch_ip=fetch_ip)
    broker = readonly_broker_proof(http_get=http_get)
    broker_ok = bool(broker.get("ok"))
    proof = {
        "tokenValid": broker_ok,
        "brokerSessionReady": broker_ok,
        "staticIpv4Ok": bool(egress.get("match")),
        "brokerValidationRecent": broker_ok,
        "source": "m2_preflight",
        "tokenSource": broker.get("tokenSource"),
        "observedIp": egress.get("egressIp"),
        "expectedIp": egress.get("expectedIp"),
        "orderbookRead": ("OK" if broker_ok else "FAIL"),
        "tradebookRead": ("OK" if broker_ok else "FAIL"),
        "orders": broker.get("orders"),
        "trades": broker.get("trades"),
    }
    m2_proof.write_proof(proof)
    return m2_proof.proof_status()
