"""M2 LIFECYCLE PROOF — PLACE → ACK → FILL → RECONCILE (LIVE-7C Phase 4).

Produces the missing order-lifecycle proof artifact WITHOUT a real-money order
and WITHOUT changing production capability/kill-switch state.

It drives the EXISTING guarded order path (`submit_live_order`) end to end against
a TEMP database, using:
  - an injected FAKE send adapter (the existing ``send_adapter`` seam — the same
    double the certified test suite uses), so no broker is ever contacted;
  - in-process doubles for the kill-switch + capability gates, including the
    LIVE-11B operator capability switch (localized to this process only — the
    persistent kill switch, the persisted operator capability store, and the
    LIVE_SEND_CAPABILITY flag are NOT modified; nothing here can enable production LIVE).

Stages proven, each against existing architecture:
  1. PLACE   — submit_live_order runs the full gate chain and reaches the fake send.
  2. ACK     — live_orders row persists status=ACKNOWLEDGED, broker_order_id stored,
               and NO broker_fill exists (ACK ≠ FILL).
  3. FILL    — a broker fill is recorded via insert_broker_fill (BROKER source).
  4. RECONCILE — reconcile_live_state (positions_checked=True) matches the broker
               net position against the fills-derived local net → OK → persist CLEAN
               → the hardened gate now ALLOWS for that broker/account this session.

Output artifact: data/m2_lifecycle_proof.json  (no secrets; SIMULATED flag set).
CLI-only — not imported by StrategyRunner/routes/runtime.

Usage:
  python3 scripts/m2_lifecycle_proof.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND_ROOT = os.path.dirname(_HERE)
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)

SYM = "NIFTY2660223450CE"
QTY = 65
BOID = "M2PROOF1"


class _FakeSendAdapter:
    """In-process double — returns ACKNOWLEDGED. Never contacts a broker."""
    def __init__(self) -> None:
        self.calls: list = []

    async def place_order(self, order):
        self.calls.append(order)
        return {"accepted": True, "status": "ACKNOWLEDGED",
                "brokerOrderId": BOID, "filled": False}


async def _run() -> dict:
    import db.database as dbase
    tmp = Path(tempfile.mkdtemp(prefix="m2proof_")) / "m2.db"
    dbase.DB_PATH = tmp
    await dbase.init_db()

    # LIVE-9A: the runtime risk gate now runs before any send. Configure safe limits
    # so this lifecycle proof passes the risk gate (no running runner → MTM/loss 0,
    # open orders 0). This does NOT enable LIVE (capability/kill-switch unchanged).
    for _v, _x in (("LIVE_DAILY_MTM_LIMIT", "100000"), ("LIVE_DAILY_LOSS_LIMIT", "100000"),
                   ("LIVE_MAX_LOTS_PER_ORDER", "10"), ("LIVE_MAX_OPEN_LIVE_ORDERS", "10")):
        os.environ.setdefault(_v, _x)

    from app.services.live_execution_service import submit_live_order
    from app.adapters import live_kill_switch as ks
    from app.adapters import zerodha_live_adapter as zla
    from app.adapters import broker_rate_limit as rl
    from db.live_models import get_all_live_orders, get_all_broker_fills
    from app.adapters.live_order_ownership import record_simulated_broker_fill
    from app.adapters.live_reconciliation import (
        reconcile_live_state, persist_reconciliation_state,
        is_live_entry_blocked_by_reconciliation,
        SimulatedBrokerPosition, SimulatedBrokerOrder, SimulatedBrokerFill,
    )
    rl.reset_all_limiters()
    stages: dict = {}

    order = {"broker_symbol": SYM, "side": "SELL", "qty": QTY, "product": "MIS",
             "order_type": "LIMIT", "limit_price": 100.0,
             "straddle_group_id": "M2_GROUP", "correlation_id": "M2_CORR_CE"}

    # ── 0) SESSION-START RECONCILE ── broker flat + local flat → CLEAN so the
    # hardened gate permits the first submit this session (proves the gate is the
    # required precondition, not a blocker of normal flow). ──────────────────────
    pre = await reconcile_live_state([], [], [], positions_checked=True)
    pre_state = await persist_reconciliation_state(pre, broker="ZERODHA",
                                                   source="M2_LIFECYCLE_PROOF", mode="PROOF")
    pre_allowed = (await is_live_entry_blocked_by_reconciliation(broker="ZERODHA")) is False
    stages["0_SESSION_RECONCILE"] = {"ok": pre.overallStatus == "OK"
                                     and pre_state.get("status") == "CLEAN" and pre_allowed,
                                     "overallStatus": pre.overallStatus,
                                     "persistedStatus": pre_state.get("status"),
                                     "gateAllowsFirstSubmit": pre_allowed}

    # ── 1) PLACE + 2) ACK ── localized gate doubles + fake send adapter ────────
    fake = _FakeSendAdapter()
    with mock.patch.object(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None), \
         mock.patch("app.services.live_capability.is_capability_enabled", lambda: True), \
         mock.patch.object(zla, "live_send_allowed", lambda: True):
        res = await submit_live_order(order=order, correlation_id="M2_CORR_CE",
                                      send_adapter=fake)
    placed = bool(fake.calls)
    stages["1_PLACE"] = {"ok": placed, "reachedSendAdapter": placed,
                         "sendCalls": len(fake.calls)}
    orders = await get_all_live_orders()
    o = next((x for x in orders if x.get("correlation_id") == "M2_CORR_CE"), None)
    fills_after_ack = await get_all_broker_fills()
    ack_ok = bool(res.get("sent") and res.get("status") == "ACKNOWLEDGED"
                  and o and o.get("status") == "ACKNOWLEDGED"
                  and o.get("broker_order_id") == BOID and len(fills_after_ack) == 0)
    stages["2_ACK"] = {"ok": ack_ok, "liveOrderStatus": o.get("status") if o else None,
                       "brokerOrderId": o.get("broker_order_id") if o else None,
                       "fillsPresent": len(fills_after_ack), "ackIsNotFill": len(fills_after_ack) == 0}

    # ── 3) FILL ── existing guarded fill path: insert broker fill + transition
    # the ACKNOWLEDGED order → FILLED via the LIVE-3 status guard. ────────────────
    fill_res = await record_simulated_broker_fill(
        o.get("id"), "M2FILL1", QTY, 100.5)
    orders_after_fill = await get_all_live_orders()
    of = next((x for x in orders_after_fill if x.get("correlation_id") == "M2_CORR_CE"), None)
    fills_now = await get_all_broker_fills()
    fill_ok = (fill_res.get("accepted") and of and of.get("status") == "FILLED"
               and int(of.get("filled_qty") or 0) == QTY
               and len(fills_now) == 1 and fills_now[0].get("source") == "BROKER")
    stages["3_FILL"] = {"ok": fill_ok, "orderStatus": of.get("status") if of else None,
                        "filledQty": of.get("filled_qty") if of else None,
                        "fillCount": len(fills_now),
                        "source": fills_now[0].get("source") if fills_now else None}

    # ── 4) RECONCILE ── full broker snapshot (orderbook FILLED + tradebook fill +
    # net position -65) vs DB truth → all agree → OK → persist CLEAN. ─────────────
    sim_orders = [SimulatedBrokerOrder(
        broker_order_id=BOID, broker_symbol=SYM, transaction_type="SELL",
        status="FILLED", requested_qty=QTY, filled_qty=QTY, pending_qty=0,
        avg_fill_price=100.5)]
    sim_fills = [SimulatedBrokerFill(
        broker_order_id=BOID, broker_fill_id="M2FILL1", broker_symbol=SYM,
        transaction_type="SELL", fill_qty=QTY, fill_price=100.5)]
    sim_pos = [SimulatedBrokerPosition(broker_symbol=SYM, net_qty=-QTY,
                                       avg_price=100.5, product_type="MIS")]
    report = await reconcile_live_state(sim_orders, sim_fills, sim_pos,
                                        positions_checked=True)
    state = await persist_reconciliation_state(report, broker="ZERODHA",
                                               source="M2_LIFECYCLE_PROOF", mode="PROOF")
    blocked_after = await is_live_entry_blocked_by_reconciliation(broker="ZERODHA")
    recon_ok = (report.overallStatus == "OK"
                and any(m["type"] == "MATCHED_POSITION" for m in report.matches)
                and state.get("status") == "CLEAN" and blocked_after is False)
    stages["4_RECONCILE"] = {"ok": recon_ok, "overallStatus": report.overallStatus,
                             "persistedStatus": state.get("status"),
                             "positionMatched": any(m["type"] == "MATCHED_POSITION"
                                                    for m in report.matches),
                             "gateAllowsAfterCleanRecon": not blocked_after}

    all_ok = all(s["ok"] for s in stages.values())
    return {"proof": "M2_LIFECYCLE", "simulated": True, "realOrder": False,
            "capabilityChanged": False, "killSwitchChanged": False,
            "result": "PASS" if all_ok else "FAIL",
            "stages": stages,
            "proofTimestamp": datetime.now(timezone.utc).isoformat(),
            "note": "PLACE→ACK→FILL→RECONCILE proven via existing guarded path with an "
                    "injected fake send adapter and temp DB. No broker contacted; "
                    "production LIVE capability and kill switch are unchanged."}


def _artifact_path() -> Path:
    from app.config import DATA_DIR  # type: ignore
    base = Path(DATA_DIR) if DATA_DIR else Path(_BACKEND_ROOT) / "data"
    return base / "m2_lifecycle_proof.json"


def main() -> int:
    proof = asyncio.run(_run())
    p = _artifact_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(proof, indent=2), encoding="utf-8")
    print(json.dumps(proof, indent=2))
    print(f"\n  artifact written: {p}")
    return 0 if proof["result"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
