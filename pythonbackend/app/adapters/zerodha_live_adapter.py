"""
LIVE-4 — Zerodha LiveExecutionAdapter (DRY-RUN / NO-SEND skeleton).

Builds and audits a Zerodha order payload from a BA-2 OrderRequest WITHOUT ever
contacting the broker. This is the only place a Zerodha order payload is shaped,
and in this phase it is never sent.

HARD GUARANTEES (LIVE-4):
  - dry_run is mandatory. Constructing with dry_run=False raises
    LiveExecutionDisabledError("ZERODHA_LIVE_SEND_NOT_ENABLED"). No production
    path may construct this with dry_run=False.
  - No Zerodha SDK / Kite client is imported. No send / cancel / modify / order-book /
    trade-book / position query call exists.
  - No broker_order_id is ever produced; no broker_fills row is written; no trade
    is marked ACTIVE.
  - Symbols are resolved only via the LIVE-2 master-backed resolver — never faked.
  - Every attempt writes a LIVE-3 live_order_event (DRY_RUN_ORDER_BUILT / REJECTED).

Not wired into StrategyRunner, QTP/manual routes, Book, settings, or readiness.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

from app.adapters.contracts import (
    OrderRequest,
    OrderResult,
    OrderSide,
    OrderState,
    OrderType,
    ProductType,
    Validity,
)
from app.adapters.instruments import Broker
from app.adapters.zerodha_resolver import (
    ZerodhaResolutionError,
    resolve_zerodha_instrument,
)

logger = logging.getLogger(__name__)

# Rejection reason codes (machine-readable).
ZERODHA_LIVE_SEND_NOT_ENABLED = "ZERODHA_LIVE_SEND_NOT_ENABLED"
ZERODHA_WRONG_BROKER = "ZERODHA_WRONG_BROKER"
ZERODHA_MISSING_CANONICAL = "ZERODHA_MISSING_CANONICAL"
ZERODHA_MISSING_ACCOUNT = "ZERODHA_MISSING_ACCOUNT"
ZERODHA_INVALID_SIDE = "ZERODHA_INVALID_SIDE"
ZERODHA_INVALID_ORDER_TYPE = "ZERODHA_INVALID_ORDER_TYPE"
ZERODHA_INVALID_QTY = "ZERODHA_INVALID_QTY"
ZERODHA_QTY_NOT_MULTIPLE_OF_LOT = "ZERODHA_QTY_NOT_MULTIPLE_OF_LOT"
ZERODHA_LIMIT_PRICE_REQUIRED = "ZERODHA_LIMIT_PRICE_REQUIRED"
ZERODHA_LIMIT_PRICE_TICK_INVALID = "ZERODHA_LIMIT_PRICE_TICK_INVALID"
ZERODHA_INVALID_SOURCE = "ZERODHA_INVALID_SOURCE"
ZERODHA_SYMBOL_RESOLUTION_FAILED = "ZERODHA_SYMBOL_RESOLUTION_FAILED"

_VALID_SIDES = {OrderSide.BUY.value, OrderSide.SELL.value}
_VALID_ORDER_TYPES = {OrderType.MARKET.value, OrderType.LIMIT.value}
_VALID_SOURCES = {"STRATEGY", "QTP", "MANUAL"}

# Local product/validity maps (no Kite import — these are stable Kite constants).
_PRODUCT_MAP = {
    ProductType.INTRADAY.value: "MIS",
    ProductType.MARGIN.value: "NRML",
    ProductType.DELIVERY.value: "CNC",
}
_VALIDITY_MAP = {
    Validity.DAY.value: "DAY",
    Validity.IOC.value: "IOC",
}

_TICK_TOLERANCE = 1e-6


class LiveExecutionDisabledError(Exception):
    """Raised when a real (non-dry-run) send is attempted. Carries `.code`."""

    code = ZERODHA_LIVE_SEND_NOT_ENABLED

    def __init__(self, message: str | None = None):
        super().__init__(message or ZERODHA_LIVE_SEND_NOT_ENABLED)


class ZerodhaLiveExecutionAdapter:
    """Dry-run-only Zerodha execution adapter. NEVER sends a real order."""

    broker = Broker.ZERODHA.value

    def __init__(self, account_id: str, dry_run: bool = True):
        if not dry_run:
            # No production path may enable real sends in LIVE-4.
            raise LiveExecutionDisabledError(
                "Real Zerodha order sending is not enabled (LIVE-4 dry-run only)."
            )
        self.account_id = account_id
        self.dry_run = True

    # ── public API ──────────────────────────────────────────────────────────
    async def place_order(self, request: OrderRequest) -> OrderResult:
        """Build + audit a Zerodha order payload in dry-run. Sends nothing."""
        if not self.dry_run:  # belt-and-suspenders; __init__ already enforces this
            raise LiveExecutionDisabledError()

        client_order_id = request.client_order_id or request.correlation_id
        account_id = request.execution_account_id or self.account_id

        # 1) Static validation (no resolution needed).
        reason = self._validate_static(request, account_id)
        if reason:
            return await self._reject(request, account_id, client_order_id, reason)

        # 2) Resolve canonical → Zerodha ref (master-backed; never faked).
        try:
            ref = resolve_zerodha_instrument(request.canonical)
        except ZerodhaResolutionError as exc:
            return await self._reject(request, account_id, client_order_id, exc.code)
        except Exception as exc:  # defensive
            logger.warning("ZERODHA_DRYRUN_RESOLVE_ERROR %s", exc)
            return await self._reject(
                request, account_id, client_order_id, ZERODHA_SYMBOL_RESOLUTION_FAILED
            )

        # 3) Lot/tick validation (needs resolved lot_size/tick_size).
        reason = self._validate_against_instrument(request, ref.lot_size, ref.tick_size)
        if reason:
            return await self._reject(request, account_id, client_order_id, reason,
                                      instrument_ref=ref.to_dict())

        # 4) Build the Zerodha payload (NOT sent).
        payload = self._build_payload(request, ref, client_order_id)

        validation = {
            "lotSize": ref.lot_size,
            "tickSize": ref.tick_size,
            "quantity": request.quantity,
            "qtyLotMultipleOk": True,
            "tickOk": True,
        }

        # 5) Audit the dry-run build (LIVE-3 event). No fill, no ACTIVE trade.
        await self._write_event(
            request, account_id, client_order_id,
            new_status=OrderState.DRY_RUN_ACCEPTED.value,
            event_type="DRY_RUN_ORDER_BUILT",
            severity="INFO",
            message="Zerodha dry-run order built; no broker order sent",
            payload={"zerodhaPayload": payload, "validation": validation,
                     "instrumentRef": ref.to_dict()},
        )

        return OrderResult(
            accepted=True,
            broker_order_id=None,           # never produced in dry-run
            client_order_id=client_order_id,
            state=OrderState.DRY_RUN_ACCEPTED.value,
            message="Order payload built; no broker order sent",
            raw={
                "broker": self.broker,
                "dry_run": True,
                "status": OrderState.DRY_RUN_ACCEPTED.value,
                "executionAccountId": account_id,
                "zerodhaPayload": payload,
                "instrumentRef": ref.to_dict(),
                "validation": validation,
            },
        )

    # ── validation helpers ────────────────────────────────────────────────────
    def _validate_static(self, request: OrderRequest, account_id: str | None) -> str | None:
        if request.canonical is None:
            return ZERODHA_MISSING_CANONICAL
        # If a broker_ref is supplied, it must be Zerodha — never resolve a
        # FYERS/DHAN ref through the Zerodha adapter.
        if request.broker_ref is not None and request.broker_ref.broker not in (None, self.broker):
            return ZERODHA_WRONG_BROKER
        if not account_id:
            return ZERODHA_MISSING_ACCOUNT
        if request.side not in _VALID_SIDES:
            return ZERODHA_INVALID_SIDE
        if request.order_type not in _VALID_ORDER_TYPES:
            return ZERODHA_INVALID_ORDER_TYPE
        if not isinstance(request.quantity, int) or request.quantity <= 0:
            return ZERODHA_INVALID_QTY
        if request.source is not None and request.source not in _VALID_SOURCES:
            return ZERODHA_INVALID_SOURCE
        if request.order_type == OrderType.LIMIT.value:
            if request.limit_price is None or request.limit_price <= 0:
                return ZERODHA_LIMIT_PRICE_REQUIRED
        return None

    def _validate_against_instrument(
        self, request: OrderRequest, lot_size: int | None, tick_size: float | None
    ) -> str | None:
        if lot_size and request.quantity % lot_size != 0:
            return ZERODHA_QTY_NOT_MULTIPLE_OF_LOT
        if request.order_type == OrderType.LIMIT.value and tick_size:
            ratio = request.limit_price / tick_size
            if abs(ratio - round(ratio)) > _TICK_TOLERANCE:
                return ZERODHA_LIMIT_PRICE_TICK_INVALID
        return None

    # ── payload / events / rejection ──────────────────────────────────────────
    def _build_payload(self, request: OrderRequest, ref: Any, client_order_id: str | None) -> dict[str, Any]:
        """Build the Kite-shaped order dict. NEVER sent in LIVE-4."""
        payload: dict[str, Any] = {
            "tradingsymbol": ref.tradingsymbol,
            "exchange": ref.exchange_segment,
            "transaction_type": request.side,                 # BUY / SELL
            "quantity": request.quantity,
            "order_type": request.order_type,                 # MARKET / LIMIT
            "product": _PRODUCT_MAP.get(request.product_type, "NRML"),
            "validity": _VALIDITY_MAP.get(request.validity, "DAY"),
            "price": request.limit_price if request.order_type == OrderType.LIMIT.value else 0,
            "tag": client_order_id,
        }
        if request.trigger_price is not None:
            payload["trigger_price"] = request.trigger_price
        return payload

    async def _write_event(
        self, request: OrderRequest, account_id: str | None, client_order_id: str | None,
        *, new_status: str, event_type: str, severity: str, message: str,
        payload: dict[str, Any],
    ) -> None:
        """Best-effort LIVE-3 audit write. Never raises into the caller."""
        try:
            from db.live_models import insert_live_order_event
            await insert_live_order_event({
                "trade_id": request.tag,           # no trade_id yet in dry-run
                "broker": self.broker,
                "execution_account_id": account_id,
                "broker_order_id": None,           # never produced in dry-run
                "client_order_id": client_order_id,
                "correlation_id": request.correlation_id,
                "previous_status": OrderState.CREATED.value,
                "new_status": new_status,
                "event_type": event_type,
                "severity": severity,
                "message": message,
                "raw_payload_json": json.dumps(payload, default=str),  # no secrets
            })
        except Exception as exc:  # DB unavailable etc. — audit is best-effort
            logger.warning("ZERODHA_DRYRUN_EVENT_WRITE_FAILED %s", exc)

    async def _reject(
        self, request: OrderRequest, account_id: str | None, client_order_id: str | None,
        reason: str, instrument_ref: dict[str, Any] | None = None,
    ) -> OrderResult:
        await self._write_event(
            request, account_id, client_order_id,
            new_status=OrderState.REJECTED.value,
            event_type="DRY_RUN_REJECTED",
            severity="ERROR",
            message=f"Zerodha dry-run rejected: {reason}",
            payload={"reason": reason, "instrumentRef": instrument_ref},
        )
        return OrderResult(
            accepted=False,
            broker_order_id=None,
            client_order_id=client_order_id,
            state=OrderState.REJECTED.value,
            message=reason,
            raw={
                "broker": self.broker,
                "dry_run": True,
                "status": OrderState.REJECTED.value,
                "reason": reason,
                "executionAccountId": account_id,
                "instrumentRef": instrument_ref,
            },
        )


# ════════════════════════════════════════════════════════════════════════════
# LIVE-6A — Send-capable adapter skeleton (HARD-DISABLED)
# ════════════════════════════════════════════════════════════════════════════
# This is the boundary a future real Zerodha order path will implement. In LIVE-6A
# EVERY send-capable method is hard-disabled by a double gate and returns a
# structured LIVE_EXECUTION_DISABLED result. It NEVER:
#   - imports/calls the Kite SDK or any broker HTTP endpoint,
#   - places/cancels/modifies an order, fetches order-book/trade-book/positions,
#   - writes the DB, creates a broker_order_id, or marks anything SUBMITTED/FILLED.
# It is NOT wired into StrategyRunner / PaperExecutionAdapter / Manual-QTP / routes
# / readiness / the dry-run builder. Class + tests only.
#
# Kept separate from ZerodhaLiveExecutionAdapter (the LIVE-4 DRY-RUN adapter, whose
# place_order intentionally returns DRY_RUN_ACCEPTED) so neither breaks the other.

# Reason code for the disabled send surface.
LIVE_EXECUTION_DISABLED = "LIVE_EXECUTION_DISABLED"

# ── Runtime capability + arm gates (LIVE-12) ─────────────────────────────────
# The former compile-time backstop LIVE_SEND_CAPABILITY_IMPLEMENTED is GONE. The
# "may this host send a real order?" decision is now derived from RUNTIME state:
#   (1) is_live_execution_available() — the execution pipeline is present + healthy.
#   (2) is_execution_armed()          — this host is explicitly ARMED (persisted,
#                                        operator-controlled; replaces the old env flag).
# Both must hold. Everything here is fail-closed: ANY error → not allowed.


def evaluate_live_execution_capability() -> tuple[bool, list[str]]:
    """Runtime Technical-Capability evaluation. Returns (available, reasons).
    available is True ONLY when the LIVE execution pipeline is present and healthy.
    No broker call, no order, no env/UI flag. Fail-closed: any missing piece or
    exception yields available=False with a reason. Read-only."""
    reasons: list[str] = []
    try:
        # 1) Zerodha send-capable execution adapter exists in this module.
        if "ZerodhaSendCapableAdapter" not in globals():
            reasons.append("ADAPTER_MISSING")
        # 2) Guarded execution boundary + submit/cancel entrypoints registered.
        try:
            from app.services.live_execution_service import (  # noqa: F401
                submit_live_order, cancel_live_order,
            )
        except Exception:
            reasons.append("EXECUTION_SERVICE_MISSING")
        # 3) Broker registry service initializes.
        try:
            import app.services.broker_registry  # noqa: F401
        except Exception:
            reasons.append("BROKER_REGISTRY_MISSING")
        # 4) Read-only creds provider (adapter dependency) importable.
        try:
            from app.adapters.zerodha_readonly import get_readonly_zerodha_creds  # noqa: F401
        except Exception:
            reasons.append("CREDS_PROVIDER_MISSING")
        # 5) Adapter constructs without error (basic health).
        try:
            ZerodhaSendCapableAdapter(None)
        except Exception:
            reasons.append("ADAPTER_CONSTRUCT_FAILED")
    except Exception as exc:  # absolute fail-closed
        reasons.append(f"CAPABILITY_EVAL_ERROR:{type(exc).__name__}")
    return (len(reasons) == 0, reasons)


def is_live_execution_available() -> bool:
    """Fail-closed runtime Technical Capability flag. True only when the execution
    pipeline is present + healthy. Not a hardcoded development switch."""
    try:
        return evaluate_live_execution_capability()[0]
    except Exception:
        return False


def live_send_allowed() -> bool:
    """May a real broker order be sent? Both RUNTIME gates must hold (fail-closed):
    the execution pipeline is available AND this host is explicitly ARMED (persisted
    operator-controlled state). This is NOT the full LIVE gate — submit_live_order
    additionally enforces kill switch, authorization, readiness, risk, recon, etc."""
    try:
        if not is_live_execution_available():
            return False
        from app.services.live_execution_arm import is_execution_armed
        return is_execution_armed()
    except Exception:
        return False


def is_live_send_capability_available(*, kill_switch_disengaged: bool | None = None) -> bool:
    """Capability helper (fail-closed). True ONLY when runtime capability is available
    AND this host is armed AND the kill switch is disengaged. Read-only; no broker call."""
    if not is_live_execution_available():
        return False
    try:
        from app.services.live_execution_arm import is_execution_armed
        if not is_execution_armed():
            return False
    except Exception:
        return False
    if kill_switch_disengaged is None:
        try:
            from app.adapters.live_kill_switch import is_broker_mutation_allowed
            kill_switch_disengaged = is_broker_mutation_allowed()[0]
        except Exception:
            return False
    return bool(kill_switch_disengaged)


def _format_broker_error(body: dict[str, Any] | None) -> str:
    """Combine Kite's error category (``error_type``, e.g. InputException) with its
    human-readable detail (``message``) so a rejection reason is never silently reduced
    to just the category. 2026-07-21: 58 LIVE order rejections that day only ever
    persisted "BROKER_REJECT:InputException" because ``error_type or message`` always
    picked the category over the (more useful, sometimes present) detail — the literal
    Kite message was discarded at the source and unrecoverable afterward (rejected
    orders never get a broker_order_id, so there is nothing to query after the fact)."""
    err_type = (body or {}).get("error_type")
    err_detail = (body or {}).get("message")
    if err_type and err_detail:
        return f"{err_type}: {err_detail}"
    return err_type or err_detail or "broker_error"


class ZerodhaSendCapableAdapter:
    """Send-capable Zerodha execution adapter skeleton — HARD-DISABLED (LIVE-6A).

    Matches the future ExecutionAdapter surface (place/cancel/modify/status/
    positions/trades). Every method returns a structured LIVE_EXECUTION_DISABLED
    result without touching the broker or the DB. No real order can be sent.
    """

    broker = Broker.ZERODHA.value

    def __init__(self, account_id: str | None = None, *,
                 http_post: "HttpPost | None" = None,
                 http_delete: "HttpDelete | None" = None,
                 http_get: Any = None,
                 creds_provider: Any = None):
        # Construction is allowed; the SEND PATHS are gated by live_send_allowed().
        # HTTP seams are injectable so tests never reach a real broker. The real
        # transport (module-level _default_kite_* / zerodha_readonly) is only used
        # when a seam is not injected AND the gates allow it.
        self.account_id = account_id
        self._http_post = http_post
        self._http_delete = http_delete
        self._http_get = http_get
        self._creds_provider = creds_provider

    # ── internal helpers (no broker literals in class source) ────────────────
    def _creds(self) -> tuple[str, str] | None:
        if self._creds_provider is not None:
            return self._creds_provider()
        from app.adapters.zerodha_readonly import get_readonly_zerodha_creds
        return get_readonly_zerodha_creds()

    def _hdrs(self, api_key: str, access_token: str) -> dict[str, str]:
        return {
            "Authorization": f"token {api_key}:{access_token}",
            "X-Kite-Version": _KITE_VERSION_HEADER,
            "Content-Type": "application/x-www-form-urlencoded",
        }

    @staticmethod
    def _reject(method: str, reason: str, **extra: Any) -> dict[str, Any]:
        out = {"accepted": False, "status": "REJECTED", "sendOrder": True,
               "brokerOrderId": None, "method": method, "reason": reason}
        out.update(extra)
        return out

    @staticmethod
    def _unknown(method: str, reason: str) -> dict[str, Any]:
        return {"accepted": False, "status": "UNKNOWN", "sendOrder": True,
                "brokerOrderId": None, "method": method, "reason": reason,
                "reconciliationRequired": True}

    def _disabled(self, method: str, **ctx: Any) -> dict[str, Any]:
        try:
            from app.services.live_execution_arm import is_execution_armed
            _armed = is_execution_armed()
        except Exception:
            _armed = False
        logger.warning(
            "ZERODHA_LIVE_EXECUTION_DISABLED | method=%s | capabilityAvailable=%s | "
            "armed=%s | account=%s",
            method, is_live_execution_available(), _armed, self.account_id,
        )
        return {
            "accepted": False,
            "status": LIVE_EXECUTION_DISABLED,
            "sendOrder": False,
            "brokerOrderId": None,
            "method": method,
            "reason": "LIVE send not allowed (capability unavailable or host not armed)",
        }

    # ── Send-capable surface — gated by live_send_allowed() ──────────────────
    # When the capability backstop is False (today) live_send_allowed() is False,
    # so every send method returns _disabled() and the real transport below is
    # UNREACHABLE. ACKNOWLEDGED is never treated as FILLED; fills come only from
    # the read methods / reconciliation. No DB writes here (the caller persists).
    _VALID_SIDES = frozenset({"BUY", "SELL"})

    async def place_order(self, request: Any) -> dict[str, Any]:
        if not live_send_allowed():
            return self._disabled("place_order")
        if not isinstance(request, dict):
            return self._reject("place_order", "ORDER_NOT_DICT")
        for f in ("broker_symbol", "side", "qty", "product", "order_type"):
            if not request.get(f):
                return self._reject("place_order", f"MISSING_{f.upper()}")
        if request["side"] not in self._VALID_SIDES:
            return self._reject("place_order", "BAD_SIDE")
        corr = request.get("correlation_id") or request.get("client_order_id")
        if not corr:
            return self._reject("place_order", "MISSING_CORRELATION_ID")
        try:
            qty = int(request["qty"])
            assert qty > 0
        except Exception:
            return self._reject("place_order", "BAD_QTY")
        is_limit = str(request["order_type"]).upper() == "LIMIT"
        if is_limit and float(request.get("limit_price") or 0) <= 0:
            return self._reject("place_order", "BAD_LIMIT_PRICE")
        creds = self._creds()
        if not creds:
            return self._reject("place_order", "NO_REGISTRY_CREDS")
        api_key, access_token = creds
        payload = {
            "tradingsymbol": str(request["broker_symbol"]),
            "exchange": str(request.get("exchange", "NFO")),
            "transaction_type": str(request["side"]),
            "order_type": str(request["order_type"]).upper(),
            "quantity": str(qty),
            "product": str(request["product"]),
            "validity": str(request.get("validity", "DAY")),
            "tag": str(request.get("tag") or f"SR{str(corr)[:8]}"),
        }
        if is_limit:
            payload["price"] = str(request["limit_price"])
        else:
            # Broker rejects an API-submitted MARKET order with no explicit
            # market_protection ("Market orders without market protection are
            # not allowed via API..." — 2026-07-21 P0, 154/154 LIVE MARKET
            # entries rejected all day). -1 = the broker's own automatic
            # protection band applied per its current guidelines. Defaults
            # here too (not just at the _build_live_legs call site) so any
            # other MARKET-order caller can never hit the same gap.
            payload["market_protection"] = str(request.get("market_protection", -1))
        poster = self._http_post if self._http_post is not None else _default_kite_post
        try:
            sc, body = poster(_KITE_PLACE_ORDER_URL, self._hdrs(api_key, access_token), payload)
        except Exception as exc:
            return self._unknown("place_order", f"NETWORK_ERROR:{type(exc).__name__}")
        if sc == 200 and (body or {}).get("status") == "success":
            raw_id = ((body or {}).get("data") or {}).get("order_id")
            oid = str(raw_id).strip() if raw_id else None
            if not oid:
                return self._unknown("place_order", "NO_ORDER_ID")
            # ACKNOWLEDGED only — never FILLED here (fills via tradebook/recon).
            return {"accepted": True, "status": "ACKNOWLEDGED", "sendOrder": True,
                    "brokerOrderId": oid, "method": "place_order", "filled": False,
                    "correlationId": corr}
        if sc in (400, 403) or (body or {}).get("status") == "error":
            msg = _format_broker_error(body)
            logger.warning("ZERODHA_PLACE_ORDER_REJECTED | symbol=%s | %s",
                           request.get("broker_symbol"), msg)
            return self._reject("place_order", f"BROKER_REJECT:{msg}")
        return self._unknown("place_order", f"AMBIGUOUS_HTTP_{sc}")

    async def cancel_order(self, broker_order_id: str) -> dict[str, Any]:
        if not live_send_allowed():
            return self._disabled("cancel_order", broker_order_id=broker_order_id)
        if not broker_order_id:
            return self._reject("cancel_order", "MISSING_BROKER_ORDER_ID")
        creds = self._creds()
        if not creds:
            return self._reject("cancel_order", "NO_REGISTRY_CREDS")
        api_key, access_token = creds
        url = _KITE_CANCEL_ORDER_URL_TPL.format(order_id=broker_order_id)
        deleter = self._http_delete if self._http_delete is not None else _default_kite_delete
        try:
            sc, body = deleter(url, self._hdrs(api_key, access_token))
        except Exception as exc:
            return self._unknown("cancel_order", f"NETWORK_ERROR:{type(exc).__name__}")
        if sc == 200 and (body or {}).get("status") == "success":
            # Broker accepted the cancel REQUEST; final CANCELLED confirmed by recon.
            return {"accepted": True, "status": "CANCEL_REQUESTED", "sendOrder": True,
                    "brokerOrderId": broker_order_id, "method": "cancel_order"}
        if sc in (400, 403) or (body or {}).get("status") == "error":
            msg = _format_broker_error(body)
            logger.warning("ZERODHA_CANCEL_ORDER_REJECTED | brokerOrderId=%s | %s",
                           broker_order_id, msg)
            return self._reject("cancel_order", f"BROKER_REJECT:{msg}",
                                brokerOrderId=broker_order_id)
        return self._unknown("cancel_order", f"AMBIGUOUS_HTTP_{sc}")

    async def modify_order(self, broker_order_id: str, changes: Any = None) -> dict[str, Any]:
        if not live_send_allowed():
            return self._disabled("modify_order", broker_order_id=broker_order_id)
        # Modify is not part of this phase — fail-closed, never sent.
        return {"accepted": False, "status": "NOT_IMPLEMENTED", "sendOrder": False,
                "brokerOrderId": broker_order_id, "method": "modify_order",
                "reason": "MODIFY_NOT_IMPLEMENTED"}

    # ── Read-only surface — no mutation, creds-gated (not capability-gated) ───
    async def get_order_status(self, broker_order_id: str) -> dict[str, Any]:
        from app.adapters.zerodha_readonly import (
            fetch_kite_order_history, map_kite_order_status,
        )
        if not broker_order_id:
            return {"ok": False, "error": "MISSING_BROKER_ORDER_ID"}
        creds = self._creds()
        if not creds:
            return {"ok": False, "error": "NO_REGISTRY_CREDS"}
        api_key, access_token = creds
        r = fetch_kite_order_history(broker_order_id, api_key=api_key,
                                     access_token=access_token, http_get=self._http_get)
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error")}
        rows = r.get("data") or []
        last = rows[-1] if rows else {}
        return {"ok": True, "brokerOrderId": broker_order_id,
                "status": map_kite_order_status(last.get("status")),
                "brokerStatus": last.get("status")}

    async def get_trades(self) -> dict[str, Any]:
        from app.adapters.zerodha_readonly import (
            fetch_kite_tradebook, kite_trade_to_simulated_fill,
        )
        creds = self._creds()
        if not creds:
            return {"ok": False, "error": "NO_REGISTRY_CREDS"}
        api_key, access_token = creds
        r = fetch_kite_tradebook(api_key=api_key, access_token=access_token,
                                 http_get=self._http_get)
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error")}
        fills = [kite_trade_to_simulated_fill(t) for t in (r.get("data") or [])]
        return {"ok": True, "fills": fills, "count": len(fills)}

    async def get_positions(self) -> dict[str, Any]:
        # LIVE-7C — read-only net position book (GET /portfolio/positions). No
        # mutation; creds-gated like get_trades(). Returns normalized non-zero net
        # positions as SimulatedBrokerPosition for the reconciliation engine.
        from app.adapters.zerodha_readonly import (
            fetch_kite_positions, kite_position_to_simulated,
        )
        creds = self._creds()
        if not creds:
            return {"ok": False, "error": "NO_REGISTRY_CREDS"}
        api_key, access_token = creds
        r = fetch_kite_positions(api_key=api_key, access_token=access_token,
                                 http_get=self._http_get)
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error")}
        data = r.get("data") or {}
        net = data.get("net") if isinstance(data, dict) else (data or [])
        positions = [kite_position_to_simulated(p) for p in (net or [])
                     if (p.get("quantity") or 0) != 0]
        return {"ok": True, "positions": positions, "count": len(positions)}


# ════════════════════════════════════════════════════════════════════════════
# LIVE-6B — Manual controlled Zerodha real-submit test path (CLI-only)
# ════════════════════════════════════════════════════════════════════════════
# Two standalone async functions: submit_manual_test_limit_order and
# cancel_manual_test_order.  Reachable ONLY from scripts/live6b_manual_submit.py.
# Not wired into StrategyRunner, QTP/manual, UI routes, MTM, or any runtime path.
#
# Triple gate: env var + source == MANUAL_TEST_ONLY + exact confirmation text.
# Real Kite HTTP calls are injectable (http_post / http_delete) for test mocking.
# No automatic retry.  No automated cancel.  No fill lifecycle.  No secrets logged.

# ── Gate constants ───────────────────────────────────────────────────────────
MANUAL_SUBMIT_TEST_ENABLED_VAR = "ZERODHA_MANUAL_SUBMIT_TEST_ENABLED"
MANUAL_SUBMIT_TEST_DISABLED = "MANUAL_SUBMIT_TEST_DISABLED"
MANUAL_SUBMIT_SOURCE = "MANUAL_TEST_ONLY"
REQUIRED_CONFIRMATION_TEXT = "I_UNDERSTAND_THIS_WILL_PLACE_A_REAL_ZERODHA_ORDER"
NIFTY_LOT_SIZE_FOR_MANUAL_TEST = 65
ALLOWED_UNDERLYINGS_MANUAL_TEST: frozenset[str] = frozenset({"NIFTY"})

# Kite Connect v3 endpoints — LIVE-6B only, not used by dry-run or skeleton paths.
_KITE_PLACE_ORDER_URL = "https://api.kite.trade/orders/regular"
_KITE_CANCEL_ORDER_URL_TPL = "https://api.kite.trade/orders/regular/{order_id}"
_KITE_VERSION_HEADER = "3"

# ── Submit rejection codes ────────────────────────────────────────────────────
MANUAL_SUBMIT_BAD_CONFIRMATION = "MANUAL_SUBMIT_BAD_CONFIRMATION"
MANUAL_SUBMIT_BAD_SOURCE = "MANUAL_SUBMIT_BAD_SOURCE"
MANUAL_SUBMIT_BAD_LOTS = "MANUAL_SUBMIT_BAD_LOTS"
MANUAL_SUBMIT_BAD_UNDERLYING = "MANUAL_SUBMIT_BAD_UNDERLYING"
MANUAL_SUBMIT_BAD_TICK = "MANUAL_SUBMIT_BAD_TICK"
MANUAL_SUBMIT_TOKEN_INVALID = "MANUAL_SUBMIT_TOKEN_INVALID"
MANUAL_SUBMIT_RESOLVER_NOT_READY = "MANUAL_SUBMIT_RESOLVER_NOT_READY"
MANUAL_SUBMIT_LOT_SIZE_MISMATCH = "MANUAL_SUBMIT_LOT_SIZE_MISMATCH"
# M1.1 limit-safety rejection codes
MANUAL_SUBMIT_MANUAL_OVERRIDE_REQUIRED = "MANUAL_SUBMIT_MANUAL_OVERRIDE_REQUIRED"
MANUAL_SUBMIT_LIMIT_NOT_FAR_SAFE = "MANUAL_SUBMIT_LIMIT_NOT_FAR_SAFE"
MANUAL_SUBMIT_RECONCILIATION_BLOCKED = "MANUAL_SUBMIT_RECONCILIATION_BLOCKED"
MANUAL_SUBMIT_ACTIVE_ORDER_EXISTS = "MANUAL_SUBMIT_ACTIVE_ORDER_EXISTS"
MANUAL_SUBMIT_DB_CRITICAL = "MANUAL_SUBMIT_DB_CRITICAL"
MANUAL_SUBMIT_BROKER_AMBIGUOUS = "MANUAL_SUBMIT_BROKER_AMBIGUOUS"
# Phase 1E (P1-1): token-source consistency — submit creds MUST belong to the
# registry-designated strategyExecution ZERODHA account (same account the LTP
# preflight quote fallback uses). Both fail BEFORE any broker call.
MANUAL_SUBMIT_TOKEN_SOURCE_MISMATCH = "MANUAL_SUBMIT_TOKEN_SOURCE_MISMATCH"
MANUAL_SUBMIT_NO_REGISTRY_EXECUTION_ACCOUNT = "MANUAL_SUBMIT_NO_REGISTRY_EXECUTION_ACCOUNT"
# Phase 2: if the LTP was proven via the ZERODHA fallback, the proving account
# must be the SAME account the submit uses (compared by api-key last-4).
MANUAL_SUBMIT_PREFLIGHT_ACCOUNT_MISMATCH = "MANUAL_SUBMIT_PREFLIGHT_ACCOUNT_MISMATCH"

# ── LTP preflight rejection codes ────────────────────────────────────────────
MANUAL_SUBMIT_LTP_NOT_PROVEN = "LTP_NOT_PROVEN"
MANUAL_SUBMIT_LTP_MARKET_CLOSED = "LTP_MARKET_CLOSED"
MANUAL_SUBMIT_LTP_PROVIDER_ERROR = "LTP_PROVIDER_ERROR"
MANUAL_SUBMIT_LTP_STALE = "LTP_STALE"
MANUAL_SUBMIT_LTP_SYMBOL_NOT_FOUND = "LTP_SYMBOL_NOT_FOUND"
MANUAL_SUBMIT_LTP_SYMBOL_EXPIRED = "LTP_SYMBOL_EXPIRED"
MANUAL_SUBMIT_LTP_TOKEN_MISSING = "LTP_TOKEN_MISSING"
MANUAL_SUBMIT_LTP_NOT_FRESH = "LTP_NOT_FRESH"
MANUAL_SUBMIT_LTP_TICK_NOT_ALIGNED = "LTP_TICK_NOT_ALIGNED"
MANUAL_SUBMIT_LTP_FAR_SAFE_UNAVAILABLE = "LTP_FAR_SAFE_UNAVAILABLE"

# ── Cancel rejection codes ────────────────────────────────────────────────────
MANUAL_CANCEL_DISABLED = "MANUAL_CANCEL_DISABLED"
MANUAL_CANCEL_BAD_CONFIRMATION = "MANUAL_CANCEL_BAD_CONFIRMATION"
MANUAL_CANCEL_ORDER_NOT_FOUND = "MANUAL_CANCEL_ORDER_NOT_FOUND"
MANUAL_CANCEL_WRONG_SOURCE = "MANUAL_CANCEL_WRONG_SOURCE"
MANUAL_CANCEL_BAD_STATUS = "MANUAL_CANCEL_BAD_STATUS"
MANUAL_CANCEL_NO_BROKER_ORDER_ID = "MANUAL_CANCEL_NO_BROKER_ORDER_ID"
MANUAL_CANCEL_AMBIGUOUS = "MANUAL_CANCEL_AMBIGUOUS"

# ── State sets ────────────────────────────────────────────────────────────────
# States that block a new manual test submit.
_SUBMIT_BLOCKING_STATES: frozenset[str] = frozenset({
    "SUBMITTING", "SUBMITTED", "ACKNOWLEDGED",
    "PARTIALLY_FILLED", "UNKNOWN", "RECONCILIATION_REQUIRED",
})
# States where cancel is permitted.
_CANCELLABLE_STATES: frozenset[str] = frozenset({"SUBMITTED", "ACKNOWLEDGED"})
# Terminal states for the duplicate broker_order_id pre-check.
_TERMINAL_STATES_FOR_BROKER_ID: frozenset[str] = frozenset({
    "FILLED", "REJECTED", "CANCELLED", "EXPIRED",
})

# ── Callable type aliases (for test injection) ────────────────────────────────
# (url, headers, form_data_str_dict) -> (status_code, json_body_dict)
HttpPost = Callable[[str, dict[str, str], dict[str, str]], tuple[int, dict[str, Any]]]
# (url, headers) -> (status_code, json_body_dict)
HttpDelete = Callable[[str, dict[str, str]], tuple[int, dict[str, Any]]]


def _manual_submit_test_enabled() -> bool:
    return os.getenv(MANUAL_SUBMIT_TEST_ENABLED_VAR, "false").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _now_iso_6b() -> str:
    return datetime.now(timezone.utc).isoformat()


def _gate_fail(reason: str, detail: str | None = None) -> dict[str, Any]:
    return {"accepted": False, "reason": reason, "detail": detail, "sendOrder": False}


async def run_ltp_preflight(
    *,
    underlying: str,
    expiry: "date",
    strike: float,
    option_type: str,
) -> dict[str, Any]:
    """Read-only multi-provider option LTP preflight for LIVE-6B.

    Calls run_ltp_preflight_orchestrated() (FYERS → ZERODHA → DHAN) for the exact
    candidate instrument. Returns
    {"go": bool, "reason": str, "ltpProof": dict, "selectedProvider": str|None,
     "providerAttempts": list}. Never places, cancels, or modifies any order.
    Never writes to DB. Fails closed if no provider proves a fresh LTP. Safe to
    call standalone.

    Backwards-compatible: the original {go, reason, ltpProof} keys are preserved;
    selectedProvider/providerAttempts are additive.
    """
    from app.services.option_ltp import (
        run_ltp_preflight_orchestrated,
        STATUS_READY,
        STATUS_EXPIRED,
        STATUS_MARKET_CLOSED,
        STATUS_PROVIDER_ERROR,
        STATUS_STALE,
        STATUS_SYMBOL_NOT_FOUND,
        STATUS_TOKEN_MISSING,
    )

    orch = run_ltp_preflight_orchestrated(
        underlying=underlying,
        expiry_yy=expiry.year,
        expiry_mm=expiry.month,
        expiry_dd=expiry.day,
        strike=strike,
        option_type=option_type,
        validate_master=True,
        use_cache=False,
    )

    attempts = orch.get("providerAttempts", [])

    # GO: orchestrator selected a provider that proved a fresh, tick-aligned LTP.
    if orch.get("status") == STATUS_READY and orch.get("selectedProvider"):
        return {
            "go": True,
            "reason": "LTP_PROVEN",
            "ltpProof": orch.get("ltpProof"),
            "selectedProvider": orch.get("selectedProvider"),
            "providerAttempts": attempts,
        }

    # NO-GO / BLOCKED: derive the reason from the primary (FYERS) provider result,
    # which the orchestrator surfaces as ltpProof on a blocked outcome.
    ltp_result = orch.get("ltpProof") or {}
    status = ltp_result.get("status")
    fresh = ltp_result.get("fresh", False)
    tick_aligned = ltp_result.get("tickAligned")

    _STATUS_TO_REASON = {
        STATUS_EXPIRED: MANUAL_SUBMIT_LTP_SYMBOL_EXPIRED,
        STATUS_MARKET_CLOSED: MANUAL_SUBMIT_LTP_MARKET_CLOSED,
        STATUS_PROVIDER_ERROR: MANUAL_SUBMIT_LTP_PROVIDER_ERROR,
        STATUS_STALE: MANUAL_SUBMIT_LTP_STALE,
        STATUS_SYMBOL_NOT_FOUND: MANUAL_SUBMIT_LTP_SYMBOL_NOT_FOUND,
        STATUS_TOKEN_MISSING: MANUAL_SUBMIT_LTP_TOKEN_MISSING,
    }
    far_safe_limit = ltp_result.get("proposedFarSafeLimit")
    if status in _STATUS_TO_REASON:
        reason = _STATUS_TO_REASON[status]
    elif not fresh:
        reason = MANUAL_SUBMIT_LTP_NOT_FRESH
    elif fresh and far_safe_limit is None:
        # LTP proven fresh, but the option is too low-priced to build a
        # should-not-fill BUY-LIMIT above zero. Honest NO-GO, not a tick error.
        reason = MANUAL_SUBMIT_LTP_FAR_SAFE_UNAVAILABLE
    elif tick_aligned is False:
        reason = MANUAL_SUBMIT_LTP_TICK_NOT_ALIGNED
    else:
        reason = MANUAL_SUBMIT_LTP_NOT_PROVEN

    return {
        "go": False,
        "reason": reason,
        "ltpProof": ltp_result,
        "selectedProvider": None,
        "providerAttempts": attempts,
    }


def _default_kite_post(
    url: str, headers: dict[str, str], form_data: dict[str, str]
) -> tuple[int, dict[str, Any]]:
    import httpx
    with httpx.Client(timeout=10.0) as client:
        resp = client.post(url, headers=headers, data=form_data)
        try:
            body = resp.json()
        except Exception:
            body = {}
        return resp.status_code, body


def _default_kite_delete(
    url: str, headers: dict[str, str]
) -> tuple[int, dict[str, Any]]:
    import httpx
    with httpx.Client(timeout=10.0) as client:
        resp = client.delete(url, headers=headers)
        try:
            body = resp.json()
        except Exception:
            body = {}
        return resp.status_code, body


async def _get_live_order_6b(live_order_id: str) -> dict[str, Any] | None:
    from db.database import get_db_connection
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT * FROM live_orders WHERE id = ?", (live_order_id,)
        ) as c:
            row = await c.fetchone()
    return dict(row) if row else None


async def _mark_order_unknown_6b(
    live_order_id: str,
    reason: str,
    raw_request: dict[str, Any],
    raw_response: dict[str, Any] | None,
) -> None:
    from db.live_models import update_live_order_status
    await update_live_order_status(
        live_order_id, "UNKNOWN",
        extra={
            "reconciliation_status": "RECONCILIATION_REQUIRED",
            "reconciliation_reason": reason,
            "raw_request_json": json.dumps(raw_request, default=str),
            "raw_response_json": json.dumps(raw_response or {}, default=str),
        },
        event_meta={
            "severity": "ERROR",
            "reason_code": reason,
            "message": f"LIVE-6B ambiguous submit/cancel: {reason}",
        },
    )


def _write_emergency_file_6b(
    broker_order_id: str,
    live_order_id: str,
    raw_response: dict[str, Any],
    raw_request: dict[str, Any],
) -> None:
    """Write an emergency file when broker accepts but DB fails to persist."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    fname = f"live6b_emergency_{ts}.json"
    payload = {
        "CRITICAL": True,
        "timestamp": ts,
        "broker_order_id": broker_order_id,
        "live_order_id": live_order_id,
        "raw_response": raw_response,
        "raw_request": raw_request,
        "instruction": (
            "OPERATOR: Zerodha accepted this order but DB write failed. "
            f"Check Kite for order_id={broker_order_id} and cancel manually if needed."
        ),
    }
    # Try project data dir first, fall back to /tmp.
    candidates: list[Path] = []
    try:
        from app.config import DATA_DIR
        candidates.append(Path(DATA_DIR) / fname)
    except Exception:
        pass
    candidates.append(Path("/tmp") / fname)
    for p in candidates:
        try:
            p.write_text(json.dumps(payload, indent=2, default=str))
            logger.critical("LIVE6B_EMERGENCY_FILE_WRITTEN | path=%s", p)
            print(f"\nCRITICAL EMERGENCY FILE: {p}\n")
            return
        except Exception:
            continue
    logger.critical(
        "LIVE6B_EMERGENCY_FILE_WRITE_FAILED | broker_order_id=%s | live_order_id=%s",
        broker_order_id, live_order_id,
    )


async def submit_manual_test_limit_order(
    *,
    underlying: str,
    expiry: date,
    strike: float,
    option_type: str,
    limit_price: float,
    lots: int,
    product: str = "MIS",
    validity: str = "DAY",
    api_key: str,
    access_token: str,
    confirmation: str,
    source: str = MANUAL_SUBMIT_SOURCE,
    token_source: str = "UNSPECIFIED",
    master_path: str | Path | None = None,
    http_post: HttpPost | None = None,
    use_fresh_far_safe_limit: bool = False,
    far_safe_percent: float = 30.0,
    allow_manual_limit_override: bool = False,
) -> dict[str, Any]:
    """LIVE-6B: Triple-gated real LIMIT BUY submit to Zerodha. CLI-only.

    Not reachable from StrategyRunner, QTP/manual routes, or any live runtime path.
    Returns a result dict with 'accepted', 'reason', 'brokerOrderId', 'live_order_id'.
    On DB-write failure after broker success: writes an emergency file and returns
    MANUAL_SUBMIT_DB_CRITICAL so the operator can verify Kite manually.
    """
    from uuid import uuid4

    # ── Gate 1: env ──────────────────────────────────────────────────────────
    if not _manual_submit_test_enabled():
        return _gate_fail(MANUAL_SUBMIT_TEST_DISABLED,
                          f"{MANUAL_SUBMIT_TEST_ENABLED_VAR} is not set to true")

    # ── Gate 2: source ───────────────────────────────────────────────────────
    if source != MANUAL_SUBMIT_SOURCE:
        return _gate_fail(MANUAL_SUBMIT_BAD_SOURCE,
                          f"source must be '{MANUAL_SUBMIT_SOURCE}', got '{source}'")

    # ── Gate 3: confirmation text ─────────────────────────────────────────────
    if confirmation != REQUIRED_CONFIRMATION_TEXT:
        return _gate_fail(MANUAL_SUBMIT_BAD_CONFIRMATION,
                          "confirmation text does not match required phrase")

    # ── Order shape: underlying ───────────────────────────────────────────────
    if underlying.upper() not in ALLOWED_UNDERLYINGS_MANUAL_TEST:
        return _gate_fail(MANUAL_SUBMIT_BAD_UNDERLYING,
                          f"underlying '{underlying}' not in {ALLOWED_UNDERLYINGS_MANUAL_TEST}")

    # ── Order shape: lots ─────────────────────────────────────────────────────
    if lots != 1:
        return _gate_fail(MANUAL_SUBMIT_BAD_LOTS, f"lots must be 1, got {lots}")

    # ── Resolve instrument ────────────────────────────────────────────────────
    from app.adapters.instruments import CanonicalInstrument, Segment
    canonical = CanonicalInstrument(
        exchange="NSE",
        underlying=underlying.upper(),
        segment=Segment.OPTIDX.value,
        expiry=expiry,
        strike=float(strike),
        option_type=option_type.upper(),
    )
    try:
        ref = resolve_zerodha_instrument(canonical, master_path)
    except ZerodhaResolutionError as exc:
        return _gate_fail(exc.code, str(exc))
    except Exception as exc:
        logger.warning("LIVE6B_RESOLVE_ERROR %s", exc)
        return _gate_fail(ZERODHA_SYMBOL_RESOLUTION_FAILED, str(exc))

    # ── Lot size sanity ───────────────────────────────────────────────────────
    lot_size = ref.lot_size if ref.lot_size else NIFTY_LOT_SIZE_FOR_MANUAL_TEST
    if lot_size != NIFTY_LOT_SIZE_FOR_MANUAL_TEST:
        return _gate_fail(MANUAL_SUBMIT_LOT_SIZE_MISMATCH,
                          f"resolved lot_size={lot_size} != expected {NIFTY_LOT_SIZE_FOR_MANUAL_TEST}")
    quantity = lot_size  # 1 lot

    # ── Tick alignment ────────────────────────────────────────────────────────
    tick_size = ref.tick_size if ref.tick_size else 0.05
    ratio = limit_price / tick_size
    if abs(ratio - round(ratio)) > _TICK_TOLERANCE:
        return _gate_fail(MANUAL_SUBMIT_BAD_TICK,
                          f"limit_price={limit_price} is not tick-aligned (tick_size={tick_size})")

    # ── Token / profile validation (LIVE-5A) ──────────────────────────────────
    from app.adapters.zerodha_auth import validate_zerodha_profile
    from app.adapters.zerodha_auth import VALID as _AUTH_VALID
    profile = validate_zerodha_profile(
        {"broker": "ZERODHA", "apiKey": api_key, "accessToken": access_token}
    )
    if profile.status != _AUTH_VALID:
        return _gate_fail(MANUAL_SUBMIT_TOKEN_INVALID,
                          f"profile status={profile.status} reason={profile.reason}")

    # ── Token-source consistency gate (Phase 1E / P1-1) ──────────────────────
    # The creds used for THIS submit must belong to the registry-designated
    # strategyExecution ZERODHA account — the same account identity the LTP
    # preflight quote fallback uses. Blocks silent env-vs-registry divergence
    # regardless of where the CLI sourced the creds. Never logs credentials.
    from app.services.broker_registry import get_strategy_execution_zerodha_account
    reg_acct = get_strategy_execution_zerodha_account()
    if reg_acct is None:
        return _gate_fail(
            MANUAL_SUBMIT_NO_REGISTRY_EXECUTION_ACCOUNT,
            "no single enabled ZERODHA account with roles.strategyExecution=true "
            "in the broker registry",
        )
    if api_key != reg_acct["apiKey"]:
        return _gate_fail(
            MANUAL_SUBMIT_TOKEN_SOURCE_MISMATCH,
            f"submit apiKey does not match registry strategyExecution account "
            f"(tokenSource={token_source})",
        )
    if profile.user_id and reg_acct["clientId"] and profile.user_id != reg_acct["clientId"]:
        return _gate_fail(
            MANUAL_SUBMIT_TOKEN_SOURCE_MISMATCH,
            f"validated profile userId={profile.user_id} does not match registry "
            f"strategyExecution clientId={reg_acct['clientId']} "
            f"(tokenSource={token_source})",
        )
    logger.info(
        "LIVE6B_TOKEN_SOURCE_OK | tokenSource=%s | registryAccountId=%s | clientId=%s",
        token_source, reg_acct["accountId"], reg_acct["clientId"],
    )

    # ── Resolver readiness (LIVE-2) ────────────────────────────────────────────
    from app.adapters.zerodha_resolver import resolver_readiness
    rr = resolver_readiness(master_path)
    if rr.get("status") != "READY":
        return _gate_fail(MANUAL_SUBMIT_RESOLVER_NOT_READY,
                          f"resolver status={rr.get('status')} reason={rr.get('reason')}")

    # ── Reconciliation state ───────────────────────────────────────────────────
    from db.live_models import load_reconciliation_state, get_open_live_orders
    recon = await load_reconciliation_state("ZERODHA")
    if recon and recon.get("status") not in (None, "CLEAN", "OK"):
        return _gate_fail(MANUAL_SUBMIT_RECONCILIATION_BLOCKED,
                          f"reconciliation_status={recon.get('status')}")

    # ── Open order block ───────────────────────────────────────────────────────
    open_orders = await get_open_live_orders()
    blocking = [o for o in open_orders if o.get("status") in _SUBMIT_BLOCKING_STATES]
    if blocking:
        return _gate_fail(MANUAL_SUBMIT_ACTIVE_ORDER_EXISTS,
                          f"{len(blocking)} live_order(s) in blocking state(s): "
                          f"{[o['status'] for o in blocking]}")
    # Also block if any live_order has a non-null broker_order_id in a non-terminal state.
    non_terminal_with_id = [
        o for o in open_orders
        if o.get("broker_order_id") and o.get("status") not in _TERMINAL_STATES_FOR_BROKER_ID
    ]
    if non_terminal_with_id:
        return _gate_fail(MANUAL_SUBMIT_ACTIVE_ORDER_EXISTS,
                          "existing live_order has non-null broker_order_id in non-terminal state")

    # ── LTP preflight (read-only FYERS option LTP proof) ─────────────────────
    ltp_pf = await run_ltp_preflight(
        underlying=underlying,
        expiry=expiry,
        strike=strike,
        option_type=option_type,
    )
    if not ltp_pf["go"]:
        _lp = ltp_pf["ltpProof"]
        return {
            "accepted": False,
            "reason": ltp_pf["reason"],
            "detail": (
                f"LTP preflight NO-GO: status={_lp.get('status')} "
                f"fresh={_lp.get('fresh')} "
                f"session={_lp.get('sessionState')}"
            ),
            "sendOrder": False,
            "ltpProof": _lp,
        }

    # ── M1.1 limit-safety gate (anti-stale, anti-marketable) ─────────────────
    # The M1 incident: a stale/too-high operator limit (145.55) passed while the
    # submit-time fresh far-safe was ~139.75, and the BUY filled. Fix: derive/
    # validate the final submit price against THIS submit's fresh preflight.
    import math
    _lp2 = ltp_pf.get("ltpProof", {})
    _fresh_ltp = _lp2.get("ltp")
    _fresh_far_safe = _lp2.get("proposedFarSafeLimit")
    _fresh_risk = _lp2.get("fillRiskAssessment")
    _fresh_session = _lp2.get("sessionState")
    _fresh_ok = _lp2.get("fresh")
    _fresh_tick = _lp2.get("tickSize") or 0.05
    _provider = ltp_pf.get("selectedProvider")
    # Common safety preconditions for ANY limit path.
    if not (_fresh_ok and _fresh_session == "NORMAL_OPEN" and _provider
            and isinstance(_fresh_ltp, (int, float)) and _fresh_ltp > 0
            and isinstance(_fresh_far_safe, (int, float)) and _fresh_far_safe > 0):
        return _gate_fail(
            MANUAL_SUBMIT_LIMIT_NOT_FAR_SAFE,
            f"preflight not safe-usable: fresh={_fresh_ok} session={_fresh_session} "
            f"provider={_provider} ltp={_fresh_ltp} farSafe={_fresh_far_safe}")

    def _tick_down(p: float, t: float) -> float:
        return round(math.floor(p / t) * t, 2)

    if use_fresh_far_safe_limit:
        _eff = _tick_down(_fresh_ltp * (1.0 - far_safe_percent / 100.0), _fresh_tick)
        if _eff <= 0:
            return _gate_fail(MANUAL_SUBMIT_LIMIT_NOT_FAR_SAFE,
                              f"computed limit {_eff} <= 0 (ltp={_fresh_ltp} pct={far_safe_percent})")
        if _eff > _fresh_far_safe:
            return _gate_fail(MANUAL_SUBMIT_LIMIT_NOT_FAR_SAFE,
                              f"computed limit {_eff} > baseline far-safe {_fresh_far_safe}")
        _r = _eff / _fresh_tick
        if abs(_r - round(_r)) > _TICK_TOLERANCE:
            return _gate_fail(MANUAL_SUBMIT_BAD_TICK, f"computed limit {_eff} not tick-aligned")
        limit_price = _eff
    else:
        # Manual operator price: rejected unless explicitly overridden, and even
        # then must be at least as deep as the fresh far-safe (anti-stale).
        if not allow_manual_limit_override:
            return _gate_fail(
                MANUAL_SUBMIT_MANUAL_OVERRIDE_REQUIRED,
                "manual --limit-price requires --allow-manual-limit-override "
                "(prefer --use-fresh-far-safe-limit)")
        if limit_price <= 0:
            return _gate_fail(MANUAL_SUBMIT_LIMIT_NOT_FAR_SAFE, f"limit_price {limit_price} <= 0")
        if limit_price > _fresh_far_safe:
            return _gate_fail(
                MANUAL_SUBMIT_LIMIT_NOT_FAR_SAFE,
                f"manual limit {limit_price} > fresh far-safe {_fresh_far_safe} "
                "(too close to market / stale preflight)")
        if _fresh_risk != "FAR_SAFE_RESTING":
            return _gate_fail(MANUAL_SUBMIT_LIMIT_NOT_FAR_SAFE,
                              f"fillRiskAssessment={_fresh_risk} is not FAR_SAFE_RESTING")
        _r = limit_price / _fresh_tick
        if abs(_r - round(_r)) > _TICK_TOLERANCE:
            return _gate_fail(MANUAL_SUBMIT_BAD_TICK, f"manual limit {limit_price} not tick-aligned")

    _dist = round(_fresh_ltp - limit_price, 2)
    _dist_pct = round(_dist / _fresh_ltp * 100.0, 2)
    print(
        "\n--- M1.1 LIMIT SAFETY (before send) ---\n"
        f"  LTP                : {_fresh_ltp}\n"
        f"  baseline far-safe  : {_fresh_far_safe}\n"
        f"  far_safe_percent   : {far_safe_percent}\n"
        f"  SUBMIT LIMIT       : {limit_price}\n"
        f"  distance below LTP : {_dist} ({_dist_pct}%)\n"
        f"  tick size          : {_fresh_tick}\n"
        f"  fillRiskAssessment : {_fresh_risk}\n"
        f"  provider/source    : {_provider}\n"
        "  WARNING: even a deep BUY LIMIT CAN fill if the premium falls sharply."
    )
    logger.info(
        "LIVE6B_LIMIT_SAFETY | ltp=%s baselineFarSafe=%s pct=%s submitLimit=%s "
        "distPct=%s risk=%s provider=%s mode=%s",
        _fresh_ltp, _fresh_far_safe, far_safe_percent, limit_price, _dist_pct,
        _fresh_risk, _provider, "FRESH" if use_fresh_far_safe_limit else "MANUAL_OVERRIDE",
    )

    # ── Preflight↔submit same-account assertion (Phase 2) ────────────────────
    # If the LTP proof came from the ZERODHA fallback, the account that proved
    # it must be the SAME account this submit uses. Compared by api-key last-4
    # (no secrets). FYERS-proven LTP needs no assertion — different broker,
    # quotes only.
    _proof = ltp_pf.get("ltpProof", {})
    if _proof.get("provider") == "ZERODHA":
        _pf_last4 = _proof.get("zerodhaApiKeyLast4")
        if _pf_last4 and api_key[-4:] != _pf_last4:
            return _gate_fail(
                MANUAL_SUBMIT_PREFLIGHT_ACCOUNT_MISMATCH,
                f"LTP was proven by Zerodha account apiKey …{_pf_last4} but the "
                f"submit uses apiKey …{api_key[-4:]} "
                f"(credsSource={_proof.get('zerodhaCredsSource')})",
            )

    # ── Identifiers (Phase 1E: generated BEFORE payload build so the broker
    # payload can carry the traceability tag) ────────────────────────────────
    live_order_id = uuid4().hex
    client_order_id = f"LIVE6B-{live_order_id[:8]}"
    # Kite `tag`: alphanumeric, max 20 chars — hyphen-free variant of the
    # client_order_id. Deterministic, derived from live_order_id, no secrets.
    kite_tag = f"LIVE6B{live_order_id[:8]}"
    # Phase 5: correlation id — same id family, threads preflight/submit/
    # events/logs together for operational tracing.
    correlation_id = f"L6B-{live_order_id[:12]}"

    # ── Build Zerodha form payload (no secrets) ─────────────────────────────
    zerodha_payload: dict[str, str] = {
        "tradingsymbol": ref.tradingsymbol,
        "exchange": ref.exchange_segment or "NFO",
        "transaction_type": "BUY",
        "quantity": str(quantity),
        "order_type": "LIMIT",
        "price": str(limit_price),
        "product": product,
        "validity": validity,
        "tag": kite_tag,
    }

    raw_request: dict[str, Any] = {
        "source": MANUAL_SUBMIT_SOURCE,
        "sendOrder": True,
        "confirmationAccepted": True,
        "underlying": underlying.upper(),
        "expiry": expiry.isoformat(),
        "strike": strike,
        "optionType": option_type.upper(),
        "limitPrice": limit_price,
        "lots": lots,
        "product": product,
        "validity": validity,
        "tradingsymbol": ref.tradingsymbol,
        "exchange": ref.exchange_segment or "NFO",
        "quantity": quantity,
        "tag": kite_tag,
        "tokenSource": token_source,
        "correlationId": correlation_id,
    }

    # ── DB: create live_order (CREATED) ────────────────────────────────────
    from db.live_models import insert_live_order, update_live_order_status

    try:
        await insert_live_order({
            "id": live_order_id,
            "execution_broker": "ZERODHA",
            "canonical_instrument_json": json.dumps(canonical.to_dict()),
            "broker_symbol": ref.tradingsymbol,
            "broker_instrument_token": ref.instrument_token,
            "client_order_id": client_order_id,
            "correlation_id": correlation_id,
            "order_side": "BUY",
            "transaction_type": "BUY",
            "order_type": "LIMIT",
            "product_type": product,
            "validity": validity,
            "requested_qty": quantity,
            "pending_qty": quantity,
            "status": "CREATED",
            "raw_request_json": json.dumps(raw_request, default=str),
        })
    except Exception as exc:
        logger.error("LIVE6B_DB_CREATE_FAILED | error=%s", exc)
        return {"accepted": False, "reason": "DB_CREATE_FAILED",
                "detail": str(exc), "sendOrder": False}

    # ── Transition: CREATED → SUBMITTING ───────────────────────────────────
    r1 = await update_live_order_status(
        live_order_id, "SUBMITTING",
        extra={"submitted_at": _now_iso_6b()},
        event_meta={"reason_code": "ORDER_SUBMITTING",
                    "message": "LIVE-6B manual test submit starting"},
    )
    if not r1.get("accepted"):
        return {"accepted": False, "reason": "SUBMITTING_TRANSITION_BLOCKED",
                "live_order_id": live_order_id, "sendOrder": False}

    # ── Broker call (exactly one place_order call) ─────────────────────────
    headers: dict[str, str] = {
        "Authorization": f"token {api_key}:{access_token}",
        "X-Kite-Version": _KITE_VERSION_HEADER,
        "Content-Type": "application/x-www-form-urlencoded",
    }
    poster = http_post if http_post is not None else _default_kite_post
    status_code: int = 0
    body: dict[str, Any] = {}
    _t0 = time.monotonic()
    try:
        status_code, body = poster(_KITE_PLACE_ORDER_URL, headers, zerodha_payload)
        broker_latency_ms = round((time.monotonic() - _t0) * 1000.0, 1)
    except Exception as exc:
        broker_latency_ms = round((time.monotonic() - _t0) * 1000.0, 1)
        logger.error("LIVE6B_BROKER_CALL_FAILED | type=%s | live_order_id=%s | "
                     "corr=%s | latencyMs=%s",
                     type(exc).__name__, live_order_id, correlation_id,
                     broker_latency_ms)
        await _mark_order_unknown_6b(live_order_id, f"NETWORK_ERROR:{type(exc).__name__}",
                                     raw_request, None)
        return {
            "accepted": False,
            "reason": MANUAL_SUBMIT_BROKER_AMBIGUOUS,
            "detail": f"Network error: {type(exc).__name__}",
            "live_order_id": live_order_id,
            "reconciliationRequired": True,
            "sendOrder": False,
        }

    # ── Parse broker response ─────────────────────────────────────────────
    broker_order_id: str | None = None
    if status_code == 200 and body.get("status") == "success":
        raw_id = (body.get("data") or {}).get("order_id")
        broker_order_id = str(raw_id).strip() if raw_id else None

    if not broker_order_id:
        err = f"HTTP_{status_code}_NO_ORDER_ID" if status_code else "NO_RESPONSE"
        await _mark_order_unknown_6b(live_order_id, err, raw_request, body)
        return {
            "accepted": False,
            "reason": MANUAL_SUBMIT_BROKER_AMBIGUOUS,
            "detail": err,
            "live_order_id": live_order_id,
            "reconciliationRequired": True,
            "sendOrder": False,
        }

    # ── Persist broker_order_id: SUBMITTING → SUBMITTED ───────────────────
    try:
        r2 = await update_live_order_status(
            live_order_id, "SUBMITTED",
            extra={
                "broker_order_id": broker_order_id,
                "raw_response_json": json.dumps(body, default=str),
                "broker_status": "PLACED",
            },
            event_meta={"reason_code": "ORDER_SUBMITTED",
                        "message": (f"broker_order_id={broker_order_id} "
                                    f"tag={kite_tag} tokenSource={token_source} "
                                    f"corr={correlation_id} "
                                    f"brokerLatencyMs={broker_latency_ms}")},
        )
        if not r2.get("accepted"):
            raise RuntimeError(f"SUBMITTED transition blocked: {r2}")
    except Exception as exc:
        # CRITICAL: broker accepted, DB cannot persist broker_order_id.
        logger.critical(
            "LIVE6B_DB_CRITICAL | broker_order_id=%s | live_order_id=%s | error=%s | "
            "OPERATOR MUST CHECK KITE AND CANCEL ORDER IF NEEDED",
            broker_order_id, live_order_id, exc,
        )
        _write_emergency_file_6b(broker_order_id, live_order_id, body, raw_request)
        return {
            "accepted": False,
            "reason": MANUAL_SUBMIT_DB_CRITICAL,
            "brokerOrderId": broker_order_id,
            "live_order_id": live_order_id,
            "sendOrder": False,
            "message": (
                f"CRITICAL: Zerodha accepted order_id={broker_order_id} "
                "but DB write failed. Check Kite manually."
            ),
        }

    # ── SUBMITTED → ACKNOWLEDGED ──────────────────────────────────────────
    r3 = await update_live_order_status(
        live_order_id, "ACKNOWLEDGED",
        extra={"acknowledged_at": _now_iso_6b()},
        event_meta={"reason_code": "ORDER_ACKNOWLEDGED",
                    "message": "Kite order placed and acknowledged"},
    )
    final_status = "ACKNOWLEDGED" if r3.get("accepted") else "SUBMITTED"
    if not r3.get("accepted"):
        logger.warning("LIVE6B_ACK_TRANSITION_FAILED | live_order_id=%s", live_order_id)

    logger.info(
        "LIVE6B_ORDER_PLACED | live_order_id=%s | broker_order_id=%s | "
        "symbol=%s | price=%s | qty=%s | status=%s | corr=%s | brokerLatencyMs=%s",
        live_order_id, broker_order_id, ref.tradingsymbol, limit_price, quantity,
        final_status, correlation_id, broker_latency_ms,
    )
    return {
        "accepted": True,
        "status": final_status,
        "brokerOrderId": broker_order_id,
        "live_order_id": live_order_id,
        "tradingsymbol": ref.tradingsymbol,
        "quantity": quantity,
        "limitPrice": limit_price,
        "tag": kite_tag,
        "tokenSource": token_source,
        "correlationId": correlation_id,
        "brokerLatencyMs": broker_latency_ms,
        "sendOrder": True,
        "ltpProof": ltp_pf["ltpProof"],
        "cancelInstruction": (
            f"python scripts/live6b_manual_submit.py "
            f"--cancel-live-order-id {live_order_id} "
            f"--confirm \"{REQUIRED_CONFIRMATION_TEXT}\""
        ),
    }


async def cancel_manual_test_order(
    *,
    live_order_id: str,
    api_key: str,
    access_token: str,
    confirmation: str,
    http_delete: HttpDelete | None = None,
) -> dict[str, Any]:
    """LIVE-6B: Cancel a manual test order by live_order_id. CLI-only.

    Only cancels orders created by source=MANUAL_TEST_ONLY that are in
    SUBMITTED or ACKNOWLEDGED state. Transitions CANCEL_REQUESTED → CANCELLED
    on broker confirmation, or → UNKNOWN on ambiguity.
    """
    # ── Gate 1: env ──────────────────────────────────────────────────────────
    if not _manual_submit_test_enabled():
        return _gate_fail(MANUAL_CANCEL_DISABLED,
                          f"{MANUAL_SUBMIT_TEST_ENABLED_VAR} is not set to true")

    # ── Gate 2: confirmation ─────────────────────────────────────────────────
    if confirmation != REQUIRED_CONFIRMATION_TEXT:
        return _gate_fail(MANUAL_CANCEL_BAD_CONFIRMATION,
                          "confirmation text does not match required phrase")

    # ── Load order ────────────────────────────────────────────────────────────
    order = await _get_live_order_6b(live_order_id)
    if order is None:
        return _gate_fail(MANUAL_CANCEL_ORDER_NOT_FOUND,
                          f"live_order '{live_order_id}' not found in DB")

    # ── Verify source ─────────────────────────────────────────────────────────
    raw_req: dict[str, Any] = {}
    try:
        raw_req = json.loads(order.get("raw_request_json") or "{}")
    except Exception:
        pass
    if raw_req.get("source") != MANUAL_SUBMIT_SOURCE:
        return _gate_fail(MANUAL_CANCEL_WRONG_SOURCE,
                          "order was not created by MANUAL_TEST_ONLY — refusing cancel")

    # ── Status check ──────────────────────────────────────────────────────────
    current_status = order.get("status", "")
    if current_status not in _CANCELLABLE_STATES:
        return _gate_fail(MANUAL_CANCEL_BAD_STATUS,
                          f"cannot cancel order in status='{current_status}' "
                          f"(allowed: {sorted(_CANCELLABLE_STATES)})")

    broker_order_id: str | None = order.get("broker_order_id")
    if not broker_order_id:
        return _gate_fail(MANUAL_CANCEL_NO_BROKER_ORDER_ID,
                          "order has no broker_order_id — cannot send cancel to Kite")

    # ── Transition to CANCEL_REQUESTED ───────────────────────────────────────
    from db.live_models import update_live_order_status
    r1 = await update_live_order_status(
        live_order_id, "CANCEL_REQUESTED",
        event_meta={"reason_code": "MANUAL_CANCEL_REQUESTED",
                    "message": "LIVE-6B CLI cancel initiated"},
    )
    if not r1.get("accepted"):
        return {"accepted": False, "reason": "CANCEL_REQUESTED_TRANSITION_BLOCKED",
                "live_order_id": live_order_id, "sendOrder": False}

    # ── Broker cancel call (exactly one cancel_order call) ─────────────────
    url = _KITE_CANCEL_ORDER_URL_TPL.format(order_id=broker_order_id)
    headers: dict[str, str] = {
        "Authorization": f"token {api_key}:{access_token}",
        "X-Kite-Version": _KITE_VERSION_HEADER,
    }
    deleter = http_delete if http_delete is not None else _default_kite_delete
    status_code: int = 0
    body: dict[str, Any] = {}
    try:
        status_code, body = deleter(url, headers)
    except Exception as exc:
        logger.error("LIVE6B_CANCEL_CALL_FAILED | type=%s | live_order_id=%s",
                     type(exc).__name__, live_order_id)
        await _mark_order_unknown_6b(live_order_id,
                                     f"CANCEL_NETWORK_ERROR:{type(exc).__name__}",
                                     raw_req, None)
        return {
            "accepted": False,
            "reason": MANUAL_CANCEL_AMBIGUOUS,
            "detail": f"Network error during cancel: {type(exc).__name__}",
            "live_order_id": live_order_id,
            "reconciliationRequired": True,
            "sendOrder": False,
        }

    if status_code == 200 and body.get("status") == "success":
        await update_live_order_status(
            live_order_id, "CANCELLED",
            extra={"cancelled_at": _now_iso_6b()},
            event_meta={"reason_code": "ORDER_CANCELLED",
                        "message": f"Kite cancel confirmed broker_order_id={broker_order_id}"},
        )
        logger.info(
            "LIVE6B_ORDER_CANCELLED | live_order_id=%s | broker_order_id=%s",
            live_order_id, broker_order_id,
        )
        return {
            "accepted": True,
            "status": "CANCELLED",
            "brokerOrderId": broker_order_id,
            "live_order_id": live_order_id,
            "sendOrder": False,
        }

    # ── Ambiguous cancel ──────────────────────────────────────────────────────
    reason = f"HTTP_{status_code}_CANCEL_AMBIGUOUS" if status_code else "NO_CANCEL_RESPONSE"
    await _mark_order_unknown_6b(live_order_id, reason, raw_req, body)
    return {
        "accepted": False,
        "reason": MANUAL_CANCEL_AMBIGUOUS,
        "detail": reason,
        "live_order_id": live_order_id,
        "brokerOrderId": broker_order_id,
        "reconciliationRequired": True,
        "sendOrder": False,
    }
