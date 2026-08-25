"""A terminal broker order that filled NOTHING must never block reconciliation.

PRODUCTION INCIDENT 2026-08-25: a manually-placed Zerodha order —
NIFTY26AUG24100CE BUY SL, product MIS, qty 130, filled 0, CANCELLED — was not in our
live_orders. Reconciliation flagged it BROKER_ORDER_DB_MISSING (BLOCKING), and the
operator "Reconcile & Recover" adopt loop correctly refused it:

    OPERATOR_RECON_ADOPT_LOOP | adopted=[] |
      skipped=[{brokerOrderId: 260825220305580, reason: ORDER_NOT_FILLED:CANCELLED}]

You cannot adopt an order that never filled, so the block could not clear by ANY
operator action — a deadlock. LIVE entries stayed blocked on an order that moved zero
quantity and therefore said nothing whatsoever about position truth.

CONTRACT PINNED HERE:
  * terminal (REJECTED/CANCELLED/EXPIRED) + filled_qty == 0  -> ignored, never blocking
  * terminal + filled_qty  > 0                               -> blocks exactly as before
  * non-terminal, any fill                                   -> blocks exactly as before
  * straddle and CE/PE reconciliation behavior unchanged
"""
from __future__ import annotations

import pytest

from app.adapters.live_reconciliation import reconcile_live_state


class _O:
    """A broker order as the reconciler consumes it (SimulatedBrokerOrder shape)."""
    def __init__(self, oid, sym, status, filled=0, req=130, txn="BUY"):
        self.broker_order_id, self.broker_symbol = oid, sym
        self.status, self.filled_qty, self.requested_qty = status, filled, req
        self.transaction_type, self.pending_qty, self.avg_fill_price = txn, req - filled, None


async def _run(sim_orders, monkeypatch, db_orders=None):
    async def _db_orders():
        return db_orders or []
    async def _db_fills():
        return []
    # NB: reconcile_live_state imports get_current_session_live_orders ALIASED to
    # get_all_live_orders — patch the real name, or the patch silently no-ops.
    monkeypatch.setattr("db.live_models.get_current_session_live_orders", _db_orders)
    monkeypatch.setattr("db.live_models.get_current_session_broker_fills", _db_fills)
    return await reconcile_live_state(simulated_orders=sim_orders,
                                      simulated_fills=[], simulated_positions=[])


# ── the incident ─────────────────────────────────────────────────────────────
@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["CANCELLED", "REJECTED", "EXPIRED"])
async def test_terminal_zero_fill_order_does_not_block(status, monkeypatch):
    rep = await _run([_O("260825220305580", "NIFTY26AUG24100CE", status, filled=0)],
                     monkeypatch)
    assert "BROKER_ORDER_DB_MISSING" not in rep.blockingReasons, \
        f"a {status} order with zero fills moved no quantity and must not block"
    assert any(m.get("type") == "TERMINAL_ZERO_FILL_IGNORED" for m in rep.matches)


@pytest.mark.asyncio
async def test_the_exact_incident_order_is_no_longer_a_deadlock(monkeypatch):
    """Zero fill => unadoptable => it could never stop blocking. That is the deadlock."""
    rep = await _run([_O("260825220305580", "NIFTY26AUG24100CE", "CANCELLED",
                         filled=0, req=130)], monkeypatch)
    assert rep.blockingReasons == [], f"unexpected blockers: {rep.blockingReasons}"


# ── the exemption must be exactly this narrow ────────────────────────────────
@pytest.mark.asyncio
@pytest.mark.parametrize("status,filled", [
    ("CANCELLED", 65), ("REJECTED", 130), ("FILLED", 130),
])
async def test_terminal_with_fills_still_blocks(status, filled, monkeypatch):
    """A partially-cancelled order that DID fill moved real quantity — still blocking."""
    rep = await _run([_O("X1", "NIFTY26AUG24300PE", status, filled=filled)], monkeypatch)
    assert "BROKER_ORDER_DB_MISSING" in rep.blockingReasons


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ACKNOWLEDGED", "SUBMITTED", "PARTIALLY_FILLED"])
async def test_non_terminal_zero_fill_still_blocks(status, monkeypatch):
    """A working order can still fill. Unknown-to-us and live is exactly what must block."""
    rep = await _run([_O("X2", "NIFTY26AUG24300CE", status, filled=0)], monkeypatch)
    assert "BROKER_ORDER_DB_MISSING" in rep.blockingReasons


@pytest.mark.asyncio
async def test_a_real_unknown_order_still_blocks_alongside_an_ignored_one(monkeypatch):
    """The exemption must not mask a genuine unknown live order in the same book."""
    rep = await _run([
        _O("IGNORED", "NIFTY26AUG24100CE", "CANCELLED", filled=0),
        _O("REAL", "NIFTY26AUG24300PE", "ACKNOWLEDGED", filled=0),
    ], monkeypatch)
    assert "BROKER_ORDER_DB_MISSING" in rep.blockingReasons
    flagged = [m["brokerOrderId"] for m in rep.mismatches
               if m["type"] == "BROKER_ORDER_DB_MISSING"]
    assert flagged == ["REAL"], f"wrong order flagged: {flagged}"


# ── unchanged behavior ───────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_empty_broker_book_is_clean(monkeypatch):
    rep = await _run([], monkeypatch)
    assert rep.blockingReasons == []


@pytest.mark.asyncio
async def test_straddle_both_legs_known_is_unaffected(monkeypatch):
    """CE+PE both present in DB reconcile as before — the straddle path is untouched."""
    db = [
        {"id": "l1", "status": "FILLED", "broker_order_id": "CE1",
         "broker_symbol": "NIFTY26AUG24300CE", "filled_qty": 130, "requested_qty": 130,
         "avg_fill_price": None},
        {"id": "l2", "status": "FILLED", "broker_order_id": "PE1",
         "broker_symbol": "NIFTY26AUG24300PE", "filled_qty": 130, "requested_qty": 130,
         "avg_fill_price": None},
    ]
    sim = [_O("CE1", "NIFTY26AUG24300CE", "FILLED", filled=130, txn="SELL"),
           _O("PE1", "NIFTY26AUG24300PE", "FILLED", filled=130, txn="SELL")]
    rep = await _run(sim, monkeypatch, db_orders=db)
    assert "BROKER_ORDER_DB_MISSING" not in rep.blockingReasons
    assert not any(m.get("type") == "TERMINAL_ZERO_FILL_IGNORED" for m in rep.matches)
