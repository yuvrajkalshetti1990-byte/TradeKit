"""
LIVE-5B — Zerodha dry-run order builder.

Accepts a STRATEGY order intent, resolves the canonical option to Zerodha's
executable identity (LIVE-2), validates lot/qty/tick/side/product/order-type,
builds the EXACT Zerodha order payload that would be sent later, and persists a
dry-run `live_orders` row + `live_order_events` audit trail (LIVE-3).

HARD GUARANTEES:
  - NEVER sends an order. No kite send / cancel / modify / order-book / trade-book
    / position call is made or imported. Every result carries sendOrder=False.
  - broker_order_id is always null; the order is stored as CREATED, never
    SUBMITTED/FILLED.
  - No secrets in payloads, events, or responses.
  - LIVE stays blocked regardless of dry-run success.
  - Does not import or touch StrategyRunner.
"""

from __future__ import annotations

import json
import logging
from datetime import date
from typing import Any
from uuid import uuid4

from app.adapters.instruments import CanonicalInstrument, Segment
from app.adapters.zerodha_resolver import (
    EXPECTED_NIFTY_LOT_SIZE,
    ZerodhaResolutionError,
    resolve_zerodha_instrument,
)

logger = logging.getLogger(__name__)

# Error / warning codes
LIVE_DRY_RUN_SOURCE_NOT_SUPPORTED = "LIVE_DRY_RUN_SOURCE_NOT_SUPPORTED"
UNSUPPORTED_UNDERLYING = "UNSUPPORTED_UNDERLYING"
INVALID_OPTION_TYPE = "INVALID_OPTION_TYPE"
INVALID_EXPIRY = "INVALID_EXPIRY"
INVALID_STRIKE = "INVALID_STRIKE"
INVALID_LOTS = "INVALID_LOTS"
INVALID_SIDE = "INVALID_SIDE"
INVALID_ORDER_TYPE = "INVALID_ORDER_TYPE"
INVALID_PRODUCT_TYPE = "INVALID_PRODUCT_TYPE"
INVALID_VALIDITY = "INVALID_VALIDITY"
INVALID_LOT_SIZE = "INVALID_LOT_SIZE"
ZERODHA_LOT_SIZE_UNEXPECTED = "ZERODHA_LOT_SIZE_UNEXPECTED"
LIMIT_PRICE_REQUIRED = "LIMIT_PRICE_REQUIRED"
PRICE_TICK_MISMATCH = "PRICE_TICK_MISMATCH"
ZERODHA_TOKEN_NOT_VALIDATED = "ZERODHA_TOKEN_NOT_VALIDATED"
# LIVE-5C strategy-intent codes
INVALID_STRATEGY_ACTION = "INVALID_STRATEGY_ACTION"
INVALID_STRATEGY_SIDE = "INVALID_STRATEGY_SIDE"
STRATEGY_INTENT_TRANSACTION_MISMATCH = "STRATEGY_INTENT_TRANSACTION_MISMATCH"

_VALID_ACTIONS = {"ENTRY", "EXIT"}
_VALID_STRATEGY_SIDES = {"SHORT", "LONG"}
# Expected option-leg transaction per (action, side). Inverted input is rejected,
# never silently corrected — this guards the future StrategyRunner integration.
_EXPECTED_TXN = {
    ("ENTRY", "SHORT"): "SELL",
    ("ENTRY", "LONG"): "BUY",
    ("EXIT", "SHORT"): "BUY",
    ("EXIT", "LONG"): "SELL",
}

# This phase: STRATEGY source + NIFTY underlying only.
_SUPPORTED_SOURCES = {"STRATEGY"}
_SUPPORTED_UNDERLYINGS = {"NIFTY"}
_VALID_SIDES = {"BUY", "SELL"}
_VALID_ORDER_TYPES = {"MARKET", "LIMIT"}
_VALID_PRODUCTS = {"MIS", "NRML"}   # CNC not used for options
_VALID_VALIDITIES = {"DAY", "IOC"}
_TICK_TOLERANCE = 1e-6
# Expected lot size per supported underlying (sanity guard against stale masters).
_EXPECTED_LOT = {"NIFTY": EXPECTED_NIFTY_LOT_SIZE}


class DryRunError(Exception):
    def __init__(self, code: str, message: str | None = None):
        self.code = code
        super().__init__(message or code)


def _err(code: str, message: str | None = None) -> dict[str, Any]:
    return {"status": "error", "errorCode": code, "message": message or code,
            "sendOrder": False}


def _validate_intent(req: dict[str, Any]) -> str | None:
    source = (req.get("source") or "").upper()
    if source not in _SUPPORTED_SOURCES:
        return LIVE_DRY_RUN_SOURCE_NOT_SUPPORTED
    if (req.get("underlying") or req.get("index") or "").upper() not in _SUPPORTED_UNDERLYINGS:
        return UNSUPPORTED_UNDERLYING
    if (req.get("optionType") or "").upper() not in ("CE", "PE"):
        return INVALID_OPTION_TYPE
    if (req.get("side") or "").upper() not in _VALID_SIDES:
        return INVALID_SIDE
    if (req.get("orderType") or "").upper() not in _VALID_ORDER_TYPES:
        return INVALID_ORDER_TYPE
    if (req.get("productType") or "").upper() not in _VALID_PRODUCTS:
        return INVALID_PRODUCT_TYPE
    if (req.get("validity") or "DAY").upper() not in _VALID_VALIDITIES:
        return INVALID_VALIDITY
    try:
        date.fromisoformat(str(req.get("expiry")))
    except (TypeError, ValueError):
        return INVALID_EXPIRY
    try:
        if float(req.get("strike")) <= 0:
            return INVALID_STRIKE
    except (TypeError, ValueError):
        return INVALID_STRIKE
    try:
        if int(req.get("lots")) <= 0:
            return INVALID_LOTS
    except (TypeError, ValueError):
        return INVALID_LOTS
    return None


def _strategy_account() -> tuple[str | None, str, list[str]]:
    """Return (account_id, token_status, warnings) from the broker registry, read-only."""
    warnings: list[str] = []
    account_id, token_status = None, "MISSING"
    try:
        import app.services.broker_registry as reg
        own = reg.ownership_for_role("STRATEGY")
        account_id = own.get("execution_account_id")
        # token status from the resolved strategy account (public/masked view)
        for a in reg.list_accounts():
            if a.get("id") == account_id:
                token_status = a.get("tokenStatus", "UNKNOWN")
                break
    except Exception as exc:  # registry optional for pure payload build
        logger.warning("DRY_RUN_REGISTRY_LOOKUP_FAILED %s", exc)
    if token_status != "VALID":
        warnings.append(ZERODHA_TOKEN_NOT_VALIDATED)
    return account_id, token_status, warnings


async def build_dry_run_order(
    req: dict[str, Any], *,
    request_event_type: str = "DRY_RUN_REQUESTED",
    strategy_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build + validate + store a Zerodha dry-run order. Never sends. Returns a
    response dict (success or error) always carrying sendOrder=False.

    `request_event_type` overrides the first audit event name (the LIVE-5C harness
    uses STRATEGY_INTENT_DRY_RUN_REQUESTED). `strategy_meta` (action/side/trade_id/
    label) is recorded on the order/events and echoed in the response — it does NOT
    change payload logic (single source of truth)."""
    strategy_meta = strategy_meta or {}
    # 1) Intent validation (pre-resolution; response-only on failure).
    code = _validate_intent(req)
    if code:
        return _err(code)

    underlying = (req.get("underlying") or req.get("index")).upper()
    option_type = req["optionType"].upper()
    side = req["side"].upper()
    order_type = req["orderType"].upper()
    product = req["productType"].upper()
    validity = (req.get("validity") or "DAY").upper()
    lots = int(req["lots"])

    canonical = CanonicalInstrument(
        exchange="NSE", underlying=underlying, segment=Segment.OPTIDX.value,
        expiry=date.fromisoformat(str(req["expiry"])), strike=float(req["strike"]),
        option_type=option_type,
    )

    # 2) Zerodha resolution (response-only error; no live_order row created).
    try:
        ref = resolve_zerodha_instrument(canonical)
    except ZerodhaResolutionError as exc:
        return _err(exc.code, str(exc))

    # 3) Lot/qty validation + stale-lot guard.
    lot_size = ref.lot_size
    if not lot_size or lot_size <= 0:
        return _err(INVALID_LOT_SIZE, "Resolved lot size missing/invalid.")
    expected_lot = _EXPECTED_LOT.get(underlying)
    if expected_lot is not None and lot_size != expected_lot:
        return _err(
            ZERODHA_LOT_SIZE_UNEXPECTED,
            f"{underlying} lot size {lot_size} != expected {expected_lot} (stale master?).",
        )
    quantity = lots * lot_size  # always a multiple of lot_size

    # 4) Price/tick validation for LIMIT.
    limit_price = req.get("price", req.get("limitPrice"))
    if order_type == "LIMIT":
        if limit_price is None:
            return _err(LIMIT_PRICE_REQUIRED)
        try:
            limit_price = float(limit_price)
        except (TypeError, ValueError):
            return _err(LIMIT_PRICE_REQUIRED)
        tick = ref.tick_size or 0.05
        ratio = limit_price / tick
        if abs(ratio - round(ratio)) > _TICK_TOLERANCE:
            return _err(PRICE_TICK_MISMATCH,
                        f"price {limit_price} not aligned to tick {tick}")

    # 5) Build the exact Zerodha payload (NOT sent; no secrets).
    payload: dict[str, Any] = {
        "exchange": ref.exchange_segment,
        "tradingsymbol": ref.tradingsymbol,
        "transaction_type": side,
        "quantity": quantity,
        "order_type": order_type,
        "product": product,
        "validity": validity,
    }
    if order_type == "LIMIT":
        payload["price"] = limit_price

    # 6) Readiness/account context (read-only; warnings only — never blocks build).
    account_id, _token_status, warnings = _strategy_account()
    client_order_id = "DRYRUN-" + uuid4().hex[:16]
    correlation_id = req.get("correlationId") or ("CORR-" + uuid4().hex[:16])

    # 7) Persist dry-run live_orders row + audit events (LIVE-3 storage).
    from db.live_models import insert_live_order, append_live_order_event

    strategy_trade_id = strategy_meta.get("strategyTradeId")
    # Strategy metadata is stored inside raw_request_json (no dedicated columns).
    raw_request = {**req, **({"_strategyMeta": strategy_meta} if strategy_meta else {})}

    live_order_id = await insert_live_order({
        "trade_id": strategy_trade_id,
        "execution_broker": "ZERODHA",
        "execution_account_id": account_id,
        "canonical_instrument_json": json.dumps(canonical.to_dict()),
        "broker_symbol": ref.tradingsymbol,
        "broker_instrument_token": ref.instrument_token,
        "broker_order_id": None,                 # NEVER set in dry-run
        "client_order_id": client_order_id,
        "correlation_id": correlation_id,
        "order_side": side,
        "transaction_type": side,
        "order_type": order_type,
        "product_type": product,
        "validity": validity,
        "requested_qty": quantity,
        "filled_qty": 0,
        "pending_qty": quantity,
        "status": "CREATED",                     # never SUBMITTED/FILLED
        "raw_request_json": json.dumps(raw_request, default=str),
        "raw_response_json": json.dumps(payload),
    })

    common = {
        "trade_id": strategy_trade_id, "live_order_id": live_order_id, "broker_order_id": None,
        "broker": "ZERODHA", "execution_account_id": account_id,
        "client_order_id": client_order_id, "correlation_id": correlation_id,
        "severity": "INFO", "new_status": "CREATED",
    }
    await append_live_order_event({
        **common, "event_type": request_event_type, "reason_code": "STRATEGY",
        "message": "Strategy dry-run order requested",
        "payload_json": json.dumps({"request": raw_request}, default=str),
    })
    await append_live_order_event({
        **common, "event_type": "DRY_RUN_PAYLOAD_BUILT", "reason_code": "STRATEGY",
        "message": "Zerodha dry-run payload built; sendOrder=false",
        "payload_json": json.dumps({"orderPayload": payload}),
    })

    data: dict[str, Any] = {
        "dryRun": True,
        "sendOrder": False,
        "source": "STRATEGY",
        "liveOrderId": live_order_id,
        "clientOrderId": client_order_id,
        "correlationId": correlation_id,
        "brokerOrderId": None,
        "canonical": canonical.to_dict(),
        "zerodha": {
            "tradingsymbol": ref.tradingsymbol,
            "instrumentToken": ref.instrument_token,
            "exchange": ref.exchange_segment,
            "lotSize": ref.lot_size,
            "tickSize": ref.tick_size,
        },
        "orderPayload": payload,
        "warnings": warnings,
        "liveAllowed": False,
    }
    # Echo strategy metadata when provided by the LIVE-5C harness.
    if strategy_meta:
        data["strategyAction"] = strategy_meta.get("strategyAction")
        data["strategySide"] = strategy_meta.get("strategySide")
        data["strategyTradeId"] = strategy_meta.get("strategyTradeId")
        data["label"] = strategy_meta.get("label")
    return {"status": "success", "data": data}


async def build_strategy_intent_dry_run(intent: dict[str, Any]) -> dict[str, Any]:
    """LIVE-5C: convert a StrategyRunner-shaped ENTRY/EXIT intent into the LIVE-5B
    dry-run builder request and run it (no-send).

    Validates action/side/transaction consistency BEFORE building so an inverted
    leg can never be stored. Reuses build_dry_run_order for all payload/storage —
    no duplicated payload logic. Always returns sendOrder=False; LIVE stays blocked.
    """
    action = (intent.get("strategyAction") or "").upper()
    side = (intent.get("strategySide") or "").upper()
    txn = (intent.get("transactionType") or "").upper()

    if action not in _VALID_ACTIONS:
        return _err(INVALID_STRATEGY_ACTION)
    if side not in _VALID_STRATEGY_SIDES:
        return _err(INVALID_STRATEGY_SIDE)
    if txn not in _VALID_SIDES:
        return _err(INVALID_SIDE)
    # Consistency guard — reject inverted intent (do NOT auto-correct).
    if _EXPECTED_TXN[(action, side)] != txn:
        return _err(
            STRATEGY_INTENT_TRANSACTION_MISMATCH,
            f"{action} {side} expects {_EXPECTED_TXN[(action, side)]}, got {txn}",
        )

    # Map strategy intent → LIVE-5B builder request (extra keys are ignored by the
    # builder's validation and captured in raw_request_json).
    builder_req = {
        "source": "STRATEGY",
        "index": intent.get("index"),
        "underlying": intent.get("index"),
        "expiry": intent.get("expiry"),
        "strike": intent.get("strike"),
        "optionType": intent.get("optionType"),
        "side": txn,
        "lots": intent.get("lots"),
        "orderType": intent.get("orderType", "MARKET"),
        "productType": intent.get("productType", "MIS"),
        "validity": intent.get("validity", "DAY"),
        "price": intent.get("price", intent.get("limitPrice")),
        "correlationId": intent.get("correlationId"),
        # strategy passthrough (stored in raw_request_json):
        "strategyAction": action,
        "strategySide": side,
        "label": intent.get("label"),
        "strategyTradeId": intent.get("strategyTradeId"),
        "sourcePath": intent.get("sourcePath"),
        "shadowMode": intent.get("shadowMode"),
    }
    strategy_meta = {
        "strategyAction": action,
        "strategySide": side,
        "strategyTradeId": intent.get("strategyTradeId"),
        "label": intent.get("label"),
        "source": "STRATEGY",
        "sourcePath": intent.get("sourcePath"),
        "shadowMode": intent.get("shadowMode"),
    }
    return await build_dry_run_order(
        builder_req,
        request_event_type="STRATEGY_INTENT_DRY_RUN_REQUESTED",
        strategy_meta=strategy_meta,
    )
