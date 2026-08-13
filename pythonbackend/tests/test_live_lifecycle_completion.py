"""LIVE lifecycle completion — entry persistence (submit_live_order → live_orders),
opposite-side exit, readiness exit/fill evidence. Offline; no real broker call.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio

from app.services import live_execution_service as les
from app.services import live_readiness as rd
from app.services.execution_service import ExecutionService
from app.adapters import zerodha_live_adapter as zla
from app.adapters import zerodha_resolver as zr
from app.adapters import live_kill_switch as ks
from app.adapters import broker_rate_limit as rl

# Same resolver fixture + shape as test_live7a_t2b_order_builder.py (do not invent
# a second mock contract): NIFTY/BANKNIFTY CE+PE, strike 24000, expiry 2026-06-23.
FIXTURE = Path(__file__).parent / "fixtures" / "zerodha_instruments_min.csv"


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "llc.db")
    await dbase.init_db()
    from app.adapters.live_reconciliation import mark_reconciliation_clean
    await mark_reconciliation_clean()
    # LIVE-9A: safe risk limits so the runtime risk gate passes for ENTRY submits.
    for _v, _x in (("LIVE_DAILY_MTM_LIMIT", "100000"), ("LIVE_DAILY_LOSS_LIMIT", "100000"),
                   ("LIVE_MAX_LOTS_PER_ORDER", "10"), ("LIVE_MAX_OPEN_LIVE_ORDERS", "10")):
        monkeypatch.setenv(_v, _x)
    return dbase


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.delenv(ks.KILL_SWITCH_ENV_VAR, raising=False)
    ks.reset_for_tests()
    rl.reset_all_limiters()
    yield
    ks.reset_for_tests()
    rl.reset_all_limiters()


# LIVE-13: EXIT readiness reads transmit-evidence; an all-green readiness mock must
# include it so evaluate_exit_readiness sees the send gates + broker session satisfied.
_ALL_GREEN_EVIDENCE = {"mutationAllowed": True, "operatorCapabilityEnabled": True,
                       "executionArmed": True, "tokenValid": True, "brokerSessionReady": True}


def _open(monkeypatch):
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    monkeypatch.setattr(zla, "live_send_allowed", lambda: True)
    # LIVE-11B — operator capability is now a submit-boundary gate; enable in mock.
    monkeypatch.setattr("app.services.live_capability.is_capability_enabled", lambda: True)
    # Point the resolver at the shared fixture master so the two-leg builder can
    # resolve CE/PE tradingsymbols (same wiring as t2b's _svc).
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", FIXTURE)
    if hasattr(zr, "_MASTER_CACHE"):
        zr._MASTER_CACHE.clear()


class _Adapter:
    def __init__(self, status="ACKNOWLEDGED", boid="Z1"):
        self._status, self._boid = status, boid
        self.calls = []
    async def place_order(self, order):
        self.calls.append(order)
        if self._status == "ACKNOWLEDGED":
            return {"accepted": True, "status": "ACKNOWLEDGED", "brokerOrderId": self._boid, "filled": False}
        if self._status == "UNKNOWN":
            return {"accepted": False, "status": "UNKNOWN", "reason": "NO_ORDER_ID", "brokerOrderId": None}
        return {"accepted": False, "status": "REJECTED", "reason": "BROKER_REJECT:bad", "brokerOrderId": None}


_ORDER = {"broker_symbol": "NIFTY2660923300CE", "side": "BUY", "qty": 65,
          "product": "MIS", "order_type": "LIMIT", "limit_price": 70.0}


async def _fills_count(dbase):
    async with dbase.get_db_connection() as c:
        async with c.execute("SELECT COUNT(*) FROM broker_fills") as cur:
            return (await cur.fetchone())[0]


async def _order_row(dbase, lid):
    async with dbase.get_db_connection() as c:
        async with c.execute("SELECT status, broker_order_id, reconciliation_status FROM live_orders WHERE id=?", (lid,)) as cur:
            return await cur.fetchone()


# ── Phase 1 entry persistence ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_ack_persists_no_fill(db_ready, monkeypatch):
    _open(monkeypatch)
    a = _Adapter("ACKNOWLEDGED", "ZB1")
    r = await les.submit_live_order(order=_ORDER, correlation_id="c-ack", send_adapter=a)
    assert r["sent"] is True and r["status"] == "ACKNOWLEDGED"
    row = await _order_row(db_ready, r["liveOrderId"])
    assert row[0] == "ACKNOWLEDGED" and row[1] == "ZB1"
    assert await _fills_count(db_ready) == 0


@pytest.mark.asyncio
async def test_unknown_persists_recon_required(db_ready, monkeypatch):
    _open(monkeypatch)
    a = _Adapter("UNKNOWN")
    r = await les.submit_live_order(order=_ORDER, correlation_id="c-unk", send_adapter=a)
    assert r["status"] == "UNKNOWN"
    row = await _order_row(db_ready, r["liveOrderId"])
    assert row[0] == "UNKNOWN" and row[2] == "RECONCILIATION_REQUIRED"
    assert await _fills_count(db_ready) == 0


@pytest.mark.asyncio
async def test_unknown_blocks_next_submit(db_ready, monkeypatch):
    _open(monkeypatch)
    await les.submit_live_order(order=_ORDER, correlation_id="c1", send_adapter=_Adapter("UNKNOWN"))
    # next submit blocked by the in-flight UNKNOWN order (submit-gate)
    a2 = _Adapter("ACKNOWLEDGED")
    r2 = await les.submit_live_order(order=dict(_ORDER, broker_symbol="OTHER"), correlation_id="c2", send_adapter=a2)
    assert r2["sent"] is False and "UNKNOWN" in r2["reason"] and a2.calls == []


@pytest.mark.asyncio
async def test_rejected_persists_no_fill(db_ready, monkeypatch):
    _open(monkeypatch)
    a = _Adapter("REJECTED")
    r = await les.submit_live_order(order=_ORDER, correlation_id="c-rej", send_adapter=a)
    assert r["status"] == "REJECTED"
    row = await _order_row(db_ready, r["liveOrderId"])
    assert row[0] == "REJECTED"
    assert await _fills_count(db_ready) == 0


@pytest.mark.asyncio
async def test_duplicate_correlation_blocks(db_ready, monkeypatch):
    _open(monkeypatch)
    await les.submit_live_order(order=_ORDER, correlation_id="dup", send_adapter=_Adapter("ACKNOWLEDGED"))
    # second with same correlation_id → duplicate guard (or in-flight gate) blocks
    a2 = _Adapter("ACKNOWLEDGED")
    r2 = await les.submit_live_order(order=dict(_ORDER, broker_symbol="X2"), correlation_id="dup", send_adapter=a2)
    assert r2["sent"] is False and a2.calls == []


# ── Phase 3 opposite-side exit ───────────────────────────────────────────────

class _LiveSend:
    def __init__(self): self.calls = []
    async def place_order(self, order): self.calls.append(order); return {"accepted": True, "status": "ACKNOWLEDGED", "brokerOrderId": "EX1", "filled": False}
    async def cancel_order(self, boid): self.calls.append(("cancel", boid)); return {"cancelled": True}


@pytest.fixture
def force_live(monkeypatch):
    """Routing follows the operator's SELECTED mode (single execution authority). Force
    SELECTED LIVE (and clear Emergency Stop) so the LIVE exit branch is exercised."""
    monkeypatch.setattr("app.services.execution_orchestrator.get_selected_mode", lambda: "LIVE")
    monkeypatch.setattr("app.services.execution_orchestrator.is_emergency_stopped", lambda: False)


def _runner(is_long):
    # Current two-leg builder contract (matches test_live7a_t2b_order_builder._make_runner):
    # strike needs strike_price + ce_close + pe_close + is_long; cfg needs index.value,
    # expiry_yy/mm/dd, short.lots, long.lots, index_config.lot_size.
    cfg = SimpleNamespace(
        execution_mode="LIVE",
        index=SimpleNamespace(value="NIFTY"),
        expiry_yy=26, expiry_mm=6, expiry_dd=23,          # → 2026-06-23 (fixture)
        short=SimpleNamespace(lots=2),
        long=SimpleNamespace(lots=6),
        index_config=SimpleNamespace(lot_size=65),
    )
    strike = SimpleNamespace(strike_price=24000.0, ce_close=210.0, pe_close=190.0,
                             is_long=is_long)
    return SimpleNamespace(config=cfg, strikes={"S3": strike})


_EXIT = dict(trade_id="T1", label="S3", exit_price=72.0, exit_time="2026-06-18T10:05", exit_reason="SIGNAL", source=None)


@pytest.mark.asyncio
async def test_exit_blocked_by_readiness_default(db_ready, force_live):
    live = _LiveSend()
    svc = ExecutionService(_runner(False), live_send_adapter=live)
    r = await svc.execute_exit(**_EXIT)
    assert r.accepted is False and r.error_code == "LIVE_NOT_READY" and live.calls == []


@pytest.mark.asyncio
async def test_exit_short_entry_uses_buy(db_ready, monkeypatch, force_live):
    async def _ready(): return {"strategyRunnerLiveAllowed": True, "blockers": [], "evidence": _ALL_GREEN_EVIDENCE}
    monkeypatch.setattr("app.services.live_readiness.evaluate_live_readiness", _ready)
    _open(monkeypatch)
    # 2026-07-14 P0 — seed the entry this exit closes (phantom-exit guard).
    from tests.live_entry_seed import seed_live_entry
    await seed_live_entry("NIFTY2662324000CE", exit_side="BUY", trade_id="T1")
    await seed_live_entry("NIFTY2662324000PE", exit_side="BUY", trade_id="T1")
    live = _LiveSend()
    svc = ExecutionService(_runner(is_long=False), live_send_adapter=live)   # short entry
    r = await svc.execute_exit(**_EXIT)
    assert r.accepted is True and live.calls and live.calls[0]["side"] == "BUY"


@pytest.mark.asyncio
async def test_exit_long_entry_uses_sell(db_ready, monkeypatch, force_live):
    async def _ready(): return {"strategyRunnerLiveAllowed": True, "blockers": [], "evidence": _ALL_GREEN_EVIDENCE}
    monkeypatch.setattr("app.services.live_readiness.evaluate_live_readiness", _ready)
    _open(monkeypatch)
    # 2026-07-14 P0 — seed the entry this exit closes (phantom-exit guard).
    from tests.live_entry_seed import seed_live_entry
    await seed_live_entry("NIFTY2662324000CE", exit_side="SELL", trade_id="T1")
    await seed_live_entry("NIFTY2662324000PE", exit_side="SELL", trade_id="T1")
    live = _LiveSend()
    svc = ExecutionService(_runner(is_long=True), live_send_adapter=live)    # long entry
    r = await svc.execute_exit(**_EXIT)
    assert r.accepted is True and live.calls[0]["side"] == "SELL"


@pytest.mark.asyncio
async def test_exit_ack_no_fill(db_ready, monkeypatch, force_live):
    async def _ready(): return {"strategyRunnerLiveAllowed": True, "blockers": []}
    monkeypatch.setattr("app.services.live_readiness.evaluate_live_readiness", _ready)
    _open(monkeypatch)
    svc = ExecutionService(_runner(False), live_send_adapter=_LiveSend())
    await svc.execute_exit(**_EXIT)
    assert await _fills_count(db_ready) == 0   # exit ACK does not create a fill


# ── Phase 6 readiness evidence ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_readiness_exposes_exit_and_fill_evidence(db_ready):
    r = await rd.evaluate_live_readiness()
    assert r["evidence"]["exitPathImplemented"] is True
    assert r["evidence"]["brokerFillIngestion"] is True


# ── Phase 8 capability not flipped ───────────────────────────────────────────

def test_capability_still_false():
    import importlib
    importlib.reload(zla)
    assert zla.live_send_allowed() is False
