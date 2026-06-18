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
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

# The static IPv4 whitelisted in the Kite dev console (prod server).
EXPECTED_ZERODHA_WHITELIST_IP = "72.60.202.180"


async def readiness_report() -> dict[str, Any]:
    """Read-only readiness verdict (default NO-GO). No mutation, no broker call."""
    from app.services.live_readiness import evaluate_live_readiness
    return await evaluate_live_readiness()


def egress_ip_proof(
    *, fetch_ip: Callable[[], str] | None = None,
    expected_ip: str = EXPECTED_ZERODHA_WHITELIST_IP,
) -> dict[str, Any]:
    """Return {egressIp, expectedIp, match, error}. Fail-closed: any error →
    match=False. ``fetch_ip`` is injectable so tests run offline. No secrets."""
    getter = fetch_ip or _default_fetch_ip
    try:
        ip = (getter() or "").strip()
    except Exception as exc:
        logger.warning("EGRESS_IP_PROOF_ERROR | %s", type(exc).__name__)
        return {"egressIp": None, "expectedIp": expected_ip, "match": False,
                "error": type(exc).__name__}
    return {"egressIp": ip, "expectedIp": expected_ip, "match": ip == expected_ip,
            "error": None}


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
