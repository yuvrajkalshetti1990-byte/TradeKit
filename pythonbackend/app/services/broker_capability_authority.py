"""LIVE-17 — Single Broker Capability Authority.

The ONE service that decides broker authentication readiness for LIVE trading.
Every LIVE component — the Broker Session / Broker Readiness UI (`/auth/status`),
runtime reconciliation, LIVE preparation, LIVE readiness, and execution submit —
MUST derive broker readiness from here. No component may independently decide
whether the broker session is authenticated for trading.

WHY THIS EXISTS (LIVE-17 production divergence):
    Production proved the old design validated *different capabilities* in two
    places, at the same time, on the same token:
        08:24  GET /user/profile             -> HTTP 200   (login session exists)
        08:23  GET /orders /trades /positions -> HTTP 403   (no trading capability)
    `/auth/status` reported "Connected" from the profile-only check, while runtime
    reconciliation (which exercises the protected trading endpoints) failed closed.
    Login-valid is NOT trading-authorized. This authority validates BOTH and makes
    the protected trading capabilities the thing that determines LIVE readiness.

CAPABILITY MODEL (never a bare boolean):
    loginSession -> GET /user/profile          (proves login ONLY)
    orderBook    -> GET /orders                (protected trading capability)
    tradeBook    -> GET /trades                (protected trading capability)
    positions    -> GET /portfolio/positions   (protected trading capability)
    Each capability: {status, httpCode, error, timestamp}.
    liveReady = loginSession AND orderBook AND tradeBook AND positions.

GUARANTEES:
    - READ-ONLY: reuses the existing read-only primitives only
      (`validate_zerodha_profile` + `fetch_kite_orderbook/tradebook/positions`).
      No new token logic, no new endpoints, no order mutation.
    - SINGLE TOKEN SOURCE: the registry-designated strategyExecution account
      (`get_strategy_execution_zerodha_account`) — same source the order path uses.
    - FAIL-CLOSED: missing creds / any non-200 / any exception => that capability
      FAILED and liveReady=False. Ambiguity is never treated as ready.
    - POLL-SAFE: results are cached per broker for CACHE_TTL_SECONDS so a hot
      `/auth/status` poll never hammers Kite; the underlying fetchers are also
      rate-limited. `force_refresh=True` bypasses the cache (startup / recon).
    - PROCESS-SHARED: the UI HTTP handler and the runtime loop live in the same
      backend process and read this same cache, so they cannot disagree.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable

logger = logging.getLogger(__name__)

# Injectable HTTP seam (url, headers) -> (status_code, json_body); default = real Kite GET.
HttpGet = Callable[[str, dict[str, str]], tuple[int, dict[str, Any]]]

CAPABILITY_KEYS: tuple[str, ...] = ("loginSession", "orderBook", "tradeBook", "positions")
# The three protected trading capabilities LIVE execution actually needs.
PROTECTED_KEYS: tuple[str, ...] = ("orderBook", "tradeBook", "positions")

# Poll-safe cache window. Long enough that /auth/status polling stays cheap,
# short enough that a token going bad surfaces quickly.
CACHE_TTL_SECONDS: float = 45.0

# Process-wide shared cache: broker -> (monotonic_ts, report).
_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _http_code(err: str | None) -> int | None:
    """Extract the numeric code from a fetcher error like 'HTTP_403:TokenException'."""
    if not err:
        return None
    m = re.match(r"HTTP_(\d{3})", err)
    return int(m.group(1)) if m else None


def _cap(status: str, http_code: int | None = None, error: str | None = None) -> dict[str, Any]:
    return {"status": status, "httpCode": http_code, "error": error, "timestamp": _now_iso()}


def _failed_all(reason: str, http_code: int | None = None) -> dict[str, dict[str, Any]]:
    return {k: _cap("FAILED", http_code, reason) for k in CAPABILITY_KEYS}


def _assemble(broker: str, caps: dict[str, dict[str, Any]],
              payloads: dict[str, Any]) -> dict[str, Any]:
    login_ok = caps["loginSession"]["status"] == "OK"
    trading_ok = all(caps[k]["status"] == "OK" for k in PROTECTED_KEYS)
    live_ready = login_ok and trading_ok
    return {
        "broker": broker,
        "capabilities": caps,
        "loginOk": login_ok,
        "tradingOk": trading_ok,   # all protected trading endpoints authorized
        "liveReady": live_ready,   # login AND trading — the ONLY thing that gates LIVE
        "checkedAt": _now_iso(),
        "payloads": payloads,      # raw broker data, so recon reuses this one fetch
    }


def _classify(r: dict[str, Any]) -> dict[str, Any]:
    """{ok,data,error} fetch result -> capability {status,httpCode,error,timestamp}.
    The ONE place broker HTTP/TokenException outcomes become a capability verdict."""
    if r.get("ok"):
        return _cap("OK", 200, None)
    return _cap("FAILED", _http_code(r.get("error")), r.get("error"))


def _safe_fetch(fn: Any, api_key: str, access_token: str) -> dict[str, Any]:
    """Call a read-only fetcher (real or injected) without ever raising — an
    injected/real fetcher that throws is treated as a FAILED capability (fail-closed).
    Injected fetchers follow the reconciliation contract: (api_key=, access_token=)."""
    try:
        return fn(api_key=api_key, access_token=access_token)
    except Exception as exc:
        return {"ok": False, "data": None, "error": f"FETCH_ERROR:{type(exc).__name__}"}


def evaluate_trading_capabilities(
    *, api_key: str, access_token: str,
    fetch_orderbook: Any = None, fetch_tradebook: Any = None,
    fetch_positions: Any = None,
) -> dict[str, Any]:
    """SINGLE OWNER of protected trading-capability evaluation — orderBook, tradeBook,
    positions. The only place these endpoints are called, their HTTP/TokenException
    outcomes are classified, and their raw payloads are captured. Consumed BOTH by the
    full authority (`evaluate_broker_capabilities`) AND by runtime position
    reconciliation, so there is exactly one implementation. `fetch_*` are optional
    injected read-only fetchers (default = the real Kite GET fetchers); this preserves
    reconciliation's dependency injection and offline tests. Fail-closed."""
    from app.adapters.zerodha_readonly import (
        fetch_kite_orderbook, fetch_kite_tradebook, fetch_kite_positions,
    )
    ob = _safe_fetch(fetch_orderbook or fetch_kite_orderbook, api_key, access_token)
    tb = _safe_fetch(fetch_tradebook or fetch_kite_tradebook, api_key, access_token)
    ps = _safe_fetch(fetch_positions or fetch_kite_positions, api_key, access_token)
    caps = {
        "orderBook": _classify(ob),
        "tradeBook": _classify(tb),
        "positions": _classify(ps),
    }
    trading_ok = all(caps[k]["status"] == "OK" for k in PROTECTED_KEYS)
    payloads = {
        "orders": ob.get("data"), "fills": tb.get("data"), "positions": ps.get("data"),
        "ok": {"orders": ob.get("ok", False), "fills": tb.get("ok", False),
               "positions": ps.get("ok", False)},
        "errors": {"orders": ob.get("error"), "fills": tb.get("error"),
                   "positions": ps.get("error")},
    }
    return {"capabilities": caps, "tradingOk": trading_ok, "payloads": payloads}


def _evaluate_now(broker: str, profile_http_get: HttpGet | None,
                  fetch_orderbook: Any, fetch_tradebook: Any,
                  fetch_positions: Any) -> dict[str, Any]:
    """Live evaluation of the full four-capability report. Login is checked here;
    the three protected capabilities are delegated to `evaluate_trading_capabilities`
    (the single owner) so this path and reconciliation share one implementation."""
    from app.services.broker_registry import get_strategy_execution_zerodha_account
    from app.adapters.zerodha_auth import validate_zerodha_profile, VALID

    acct = get_strategy_execution_zerodha_account()
    if not acct or not acct.get("apiKey") or not acct.get("accessToken"):
        # Fail-closed: no usable single-source creds -> nothing is authorized.
        return _assemble(broker, _failed_all("CREDENTIALS_MISSING"),
                         {"ok": {"orders": False, "fills": False, "positions": False}})

    api_key = acct["apiKey"]
    access_token = acct["accessToken"]

    # Login capability — GET /user/profile (proves login ONLY). Errors from Kite
    # 401/403 map to TokenException/EXPIRED/INVALID; the validator does not surface the
    # exact code, so carry the reason. The protected fetchers carry the exact 403.
    prof = validate_zerodha_profile({**acct, "broker": "ZERODHA"}, http_get=profile_http_get)
    login = _cap("OK", 200, None) if prof.status == VALID else _cap("FAILED", None, prof.reason or prof.status)

    # Protected trading capabilities — delegated to the single owner.
    trading = evaluate_trading_capabilities(
        api_key=api_key, access_token=access_token,
        fetch_orderbook=fetch_orderbook, fetch_tradebook=fetch_tradebook,
        fetch_positions=fetch_positions)
    caps = {"loginSession": login, **trading["capabilities"]}
    return _assemble(broker, caps, trading["payloads"])


def evaluate_broker_capabilities(
    broker: str = "ZERODHA", *, force_refresh: bool = False,
    profile_http_get: HttpGet | None = None,
    fetch_orderbook: Any = None, fetch_tradebook: Any = None,
    fetch_positions: Any = None,
) -> dict[str, Any]:
    """The single broker-capability authority. Returns the full capability report
    (see module docstring). Poll-safe (cached CACHE_TTL_SECONDS); fail-closed.
    `fetch_*` inject read-only fetchers (default = real Kite GET) for offline tests."""
    broker = (broker or "ZERODHA").upper()
    injected = fetch_orderbook or fetch_tradebook or fetch_positions or profile_http_get
    if not force_refresh and not injected:
        hit = _cache.get(broker)
        if hit and (time.monotonic() - hit[0]) < CACHE_TTL_SECONDS:
            return hit[1]
    try:
        report = _evaluate_now(broker, profile_http_get, fetch_orderbook,
                               fetch_tradebook, fetch_positions)
    except Exception as exc:  # never let the authority raise into a caller — fail closed
        logger.warning("BROKER_CAPABILITY_EVAL_ERROR | %s", type(exc).__name__)
        report = _assemble(broker, _failed_all(f"EVAL_ERROR:{type(exc).__name__}"),
                           {"ok": {"orders": False, "fills": False, "positions": False}})
    # Do not poison the shared cache with injected-fetcher (test) results.
    if not injected:
        _cache[broker] = (time.monotonic(), report)
    return report


def public_capability_report(broker: str = "ZERODHA", *,
                             force_refresh: bool = False) -> dict[str, Any]:
    """UI/API-facing view — full report minus the raw broker payloads."""
    r = evaluate_broker_capabilities(broker, force_refresh=force_refresh)
    return {k: r[k] for k in ("broker", "capabilities", "loginOk", "tradingOk",
                              "liveReady", "checkedAt")}


def is_broker_live_ready(broker: str = "ZERODHA", *, force_refresh: bool = False) -> bool:
    """Convenience boolean for readiness aggregators. True only when login AND all
    three protected trading capabilities are authorized. Fail-closed."""
    return bool(evaluate_broker_capabilities(broker, force_refresh=force_refresh).get("liveReady"))


def reset_cache() -> None:
    """Test hook — clear the shared capability cache."""
    _cache.clear()
