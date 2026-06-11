"""
LIVE-10 — Simulated kill-switch / square-off ownership (NO-SEND).

Generates square-off intents FROM SIMULATED BROKER POSITIONS (never DB assumptions),
optionally persists them as no-send CREATED live_orders, and proves that only a
SIMULATED broker fill (LIVE-7 submit + LIVE-8 fill) can move them to FILLED.

HARD GUARANTEES:
  - No broker call: positions are caller-supplied; no Kite/HTTP/place_order/cancel/
    modify/order-book/trade-book/position call is made or imported.
  - No real square-off, no order send (every plan order carries sendOrder=False).
  - Persisted intents are CREATED with broker_order_id=null; they reach FILLED ONLY
    through the LIVE-7/LIVE-8 simulated submit+fill helpers.
  - No strategy trade is closed here (live_order-level ownership only — strategy
    trade close mapping is a future phase).
  - Not wired into StrategyRunner / Paper / Manual-QTP / routes / readiness.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

# Reuse the shared simulated position model from LIVE-9.
from app.adapters.live_reconciliation import SimulatedBrokerPosition, _g


@dataclass
class SquareOffOrder:
    broker_symbol: str
    transaction_type: str          # BUY (close short) / SELL (close long)
    quantity: int
    product_type: str | None = None
    order_type: str = "MARKET"
    validity: str = "DAY"
    reason: str | None = None
    sendOrder: bool = False        # never sent


@dataclass
class SquareOffPlan:
    overallStatus: str = "READY"   # READY | NO_POSITIONS | BLOCKED
    generatedAt: str = ""
    source: str = "KILL_SWITCH"
    reason: str | None = None
    orders: list[dict[str, Any]] = field(default_factory=list)
    sendOrder: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def build_simulated_squareoff_plan(
    broker_positions: list[Any],
    reason: str,
    source: str = "KILL_SWITCH",
) -> SquareOffPlan:
    """Pure planning: one MARKET square-off order per non-zero SIMULATED broker
    position. net_qty<0 (short) → BUY abs(qty); net_qty>0 (long) → SELL abs(qty);
    net_qty==0 ignored. No DB write, no broker call."""
    plan = SquareOffPlan(generatedAt=_now_iso(), source=source, reason=reason, sendOrder=False)
    broker_positions = broker_positions or []

    for p in broker_positions:
        sym = _g(p, "broker_symbol")
        net = _g(p, "net_qty")
        # Malformed position → block the whole plan (fail closed).
        if not sym or net is None:
            plan.overallStatus = "BLOCKED"
            plan.reason = f"{reason} (malformed position: symbol={sym}, net_qty={net})"
            plan.orders = []
            return plan
        net = int(net)
        if net == 0:
            continue  # flat — nothing to square off
        txn = "BUY" if net < 0 else "SELL"
        plan.orders.append(asdict(SquareOffOrder(
            broker_symbol=str(sym),
            transaction_type=txn,
            quantity=abs(net),
            product_type=_g(p, "product_type"),
            order_type="MARKET",
            validity="DAY",
            reason=reason,
            sendOrder=False,
        )))

    if not plan.orders and plan.overallStatus != "BLOCKED":
        plan.overallStatus = "NO_POSITIONS"
    return plan


async def create_simulated_squareoff_intents(
    plan: SquareOffPlan,
    execution_broker: str = "ZERODHA",
    execution_account_id: str | None = None,
    trade_id: str | None = None,
) -> dict[str, Any]:
    """Persist plan orders as no-send CREATED live_orders + a SQUARE_OFF_DRY_RUN_CREATED
    event each. broker_order_id stays null; nothing is submitted/filled here."""
    from db.live_models import insert_live_order, append_live_order_event

    if plan.overallStatus != "READY" or not plan.orders:
        return {"accepted": False, "reason": plan.overallStatus,
                "liveOrderIds": [], "sendOrder": False}

    created: list[str] = []
    for o in plan.orders:
        client_order_id = "SQOFF-" + uuid4().hex[:16]
        raw_request = {
            "source": plan.source, "squareOff": True, "sendOrder": False,
            "reason": plan.reason, "brokerSymbol": o["broker_symbol"],
            "transactionType": o["transaction_type"], "quantity": o["quantity"],
        }
        lid = await insert_live_order({
            "trade_id": trade_id,
            "execution_broker": execution_broker,
            "execution_account_id": execution_account_id,
            "broker_symbol": o["broker_symbol"],
            "broker_order_id": None,                 # never set at intent time
            "client_order_id": client_order_id,
            "order_side": o["transaction_type"],
            "transaction_type": o["transaction_type"],
            "order_type": o["order_type"],
            "product_type": o["product_type"],
            "validity": o["validity"],
            "requested_qty": o["quantity"],
            "filled_qty": 0,
            "pending_qty": o["quantity"],
            "status": "CREATED",                     # never SUBMITTING/FILLED here
            "raw_request_json": json.dumps(raw_request, default=str),
        })
        await append_live_order_event({
            "trade_id": trade_id, "live_order_id": lid, "broker_order_id": None,
            "broker": execution_broker, "execution_account_id": execution_account_id,
            "client_order_id": client_order_id, "new_status": "CREATED",
            "event_type": "SQUARE_OFF_DRY_RUN_CREATED", "severity": "INFO",
            "reason_code": plan.source,
            "message": f"Square-off intent created (no broker order sent): {plan.reason}",
            "payload_json": json.dumps(raw_request, default=str),
        })
        created.append(lid)

    return {"accepted": True, "liveOrderIds": created, "count": len(created),
            "source": plan.source, "sendOrder": False}
