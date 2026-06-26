"""Phase 3 — Read-only Zerodha (Kite) orderbook / tradebook / order-history.

HARD GUARANTEES:
  - READ-ONLY: this module can only perform HTTP GET. It contains no POST,
    no DELETE, no PUT — no order can be placed, modified, or cancelled from
    here, by construction.
  - No SDK import. No module-level network state. Injectable ``http_get``
    (mirrors the LIVE-6B HttpPost seam) so all tests run offline.
  - CLI-only consumer (scripts/live_reconcile.py). Not imported by
    StrategyRunner, routes, or any runtime path.
  - Credentials: the registry-designated strategyExecution account only —
    the same single account authority as Phase 1E. Never logged.

Translators map Kite payloads onto the LIVE-9 reconciliation input shapes
(SimulatedBrokerOrder / SimulatedBrokerFill) so the existing pure-report
engine can consume REAL broker state without modification.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from app.adapters.live_reconciliation import (
    SimulatedBrokerFill,
    SimulatedBrokerOrder,
    SimulatedBrokerPosition,
)

logger = logging.getLogger(__name__)

# Read-only Kite endpoints (GET only — see module guarantees).
KITE_ORDERS_URL = "https://api.kite.trade/orders"
KITE_TRADES_URL = "https://api.kite.trade/trades"
KITE_ORDER_HISTORY_URL_TPL = "https://api.kite.trade/orders/{order_id}"
KITE_POSITIONS_URL = "https://api.kite.trade/portfolio/positions"
_KITE_VERSION_HEADER = "3"

# Injectable: (url, headers) -> (status_code, json_body)
HttpGet = Callable[[str, dict[str, str]], tuple[int, dict[str, Any]]]


def _default_kite_get(url: str, headers: dict[str, str]) -> tuple[int, dict[str, Any]]:
    import httpx  # lazy — not at module level
    with httpx.Client(timeout=10.0) as client:
        resp = client.get(url, headers=headers)
        try:
            body = resp.json()
        except Exception:
            body = {}
        return resp.status_code, body


def _headers(api_key: str, access_token: str) -> dict[str, str]:
    return {
        "Authorization": f"token {api_key}:{access_token}",
        "X-Kite-Version": _KITE_VERSION_HEADER,
    }


def _fetch(url: str, api_key: str, access_token: str,
           http_get: HttpGet | None) -> dict[str, Any]:
    """GET one Kite endpoint. Returns {"ok", "data"|None, "error"|None}.
    Ambiguity (non-200 / bad body / exception) is reported, never retried.

    Rate-limited (Phase 11): if the per-broker token bucket is empty the GET is
    NOT made — we fail closed with a RATE_LIMITED error (no sleep, no retry).
    Callers (poller/reconciler) already treat a non-ok fetch as AMBIGUOUS → no
    DB change. Tests can disable the gate via reset_all_limiters / configure."""
    from app.adapters.broker_rate_limit import get_rate_limiter
    if not get_rate_limiter("ZERODHA").allow():
        return {"ok": False, "data": None, "error": "RATE_LIMITED"}
    getter = http_get if http_get is not None else _default_kite_get
    try:
        status_code, body = getter(url, _headers(api_key, access_token))
    except Exception as exc:
        return {"ok": False, "data": None,
                "error": f"NETWORK_ERROR:{type(exc).__name__}"}
    if status_code != 200 or (body or {}).get("status") != "success":
        return {"ok": False, "data": None,
                "error": f"HTTP_{status_code}:{(body or {}).get('error_type') or (body or {}).get('message') or 'unknown'}"}
    return {"ok": True, "data": body.get("data"), "error": None}


def fetch_kite_orderbook(*, api_key: str, access_token: str,
                         http_get: HttpGet | None = None) -> dict[str, Any]:
    """Read-only GET /orders → full orderbook for the day."""
    return _fetch(KITE_ORDERS_URL, api_key, access_token, http_get)


def fetch_kite_tradebook(*, api_key: str, access_token: str,
                         http_get: HttpGet | None = None) -> dict[str, Any]:
    """Read-only GET /trades → all fills for the day."""
    return _fetch(KITE_TRADES_URL, api_key, access_token, http_get)


def fetch_kite_order_history(order_id: str, *, api_key: str, access_token: str,
                             http_get: HttpGet | None = None) -> dict[str, Any]:
    """Read-only GET /orders/:order_id → state-transition history for one order."""
    return _fetch(KITE_ORDER_HISTORY_URL_TPL.format(order_id=order_id),
                  api_key, access_token, http_get)


def fetch_kite_positions(*, api_key: str, access_token: str,
                         http_get: HttpGet | None = None) -> dict[str, Any]:
    """Read-only GET /portfolio/positions. Kite returns
    ``data = {"net": [...], "day": [...]}`` — ``net`` is the day-end netted
    position book this reconciler compares against. Returns the standard
    ``{"ok", "data"|None, "error"|None}`` shape; ``data`` is the raw dict, so
    callers pick ``data["net"]``. GET only — by construction no mutation."""
    return _fetch(KITE_POSITIONS_URL, api_key, access_token, http_get)


# ── Kite → reconciliation-shape translators ──────────────────────────────────

# Kite order `status` → live_orders state. Anything unmapped (pending/
# transitional variants) is treated as still-working → ACKNOWLEDGED.
KITE_TERMINAL_STATUS_MAP = {
    "COMPLETE": "FILLED",
    "REJECTED": "REJECTED",
    "CANCELLED": "CANCELLED",
}


def map_kite_order_status(kite_status: str | None,
                          filled_qty: int | None = None) -> str:
    s = (kite_status or "").strip().upper()
    if s in KITE_TERMINAL_STATUS_MAP:
        return KITE_TERMINAL_STATUS_MAP[s]
    if filled_qty and int(filled_qty) > 0:
        return "PARTIALLY_FILLED"
    return "ACKNOWLEDGED"


def kite_order_to_simulated(o: dict[str, Any]) -> SimulatedBrokerOrder:
    # Kite reports average_price=0 when nothing has filled — that is "no
    # fill price", not a price of zero.
    avg = o.get("average_price")
    return SimulatedBrokerOrder(
        broker_order_id=str(o.get("order_id")),
        broker_symbol=o.get("tradingsymbol"),
        transaction_type=o.get("transaction_type"),
        status=map_kite_order_status(o.get("status"), o.get("filled_quantity")),
        requested_qty=o.get("quantity"),
        filled_qty=o.get("filled_quantity"),
        pending_qty=o.get("pending_quantity"),
        avg_fill_price=avg if avg else None,
        raw=o,
    )


def kite_trade_to_simulated_fill(t: dict[str, Any]) -> SimulatedBrokerFill:
    return SimulatedBrokerFill(
        broker_order_id=str(t.get("order_id")),
        broker_fill_id=str(t.get("trade_id")),
        broker_symbol=t.get("tradingsymbol"),
        transaction_type=t.get("transaction_type"),
        fill_qty=t.get("quantity"),
        # Broker-reported fill price ONLY — this is the trade's own price
        # from the tradebook, never a quote/LTP.
        fill_price=t.get("average_price"),
        fill_time=str(t.get("fill_timestamp") or t.get("exchange_timestamp") or ""),
        raw=t,
    )


def kite_position_to_simulated(p: dict[str, Any]) -> SimulatedBrokerPosition:
    """Map a Kite ``net`` position row onto the LIVE-9 reconciliation input shape.
    ``quantity`` is the signed net qty (positive=long, negative=short). Kite reports
    ``average_price=0`` when flat — that is "no price", not a price of zero."""
    avg = p.get("average_price")
    return SimulatedBrokerPosition(
        broker_symbol=str(p.get("tradingsymbol")),
        net_qty=p.get("quantity"),
        avg_price=avg if avg else None,
        product_type=p.get("product"),
        raw=p,
    )


def get_readonly_zerodha_creds() -> tuple[str, str] | None:
    """Registry-designated strategyExecution account creds (Phase 1E authority).
    Returns (api_key, access_token) or None. Never logs values."""
    from app.services.broker_registry import get_strategy_execution_zerodha_account
    acct = get_strategy_execution_zerodha_account()
    if not acct or not acct.get("apiKey") or not acct.get("accessToken"):
        return None
    return acct["apiKey"], acct["accessToken"]
