"""LIVE-7A T2C — Two-leg submit-gate certification.

Question: can a valid two-leg straddle submit both legs, or does leg-1 self-block
leg-2 via the single-submit gate? READ-ONLY certification — no production change,
LIVE stays disabled (we monkeypatch kill/capability IN-PROCESS only to exercise the
dormant gate; nothing real is sent).

Original finding: the submit gate blocked whenever ANY active order existed
(`other_active > 0`), so leg-1 ACKNOWLEDGED → leg-2 blocked with
ACTIVE_ORDER_PRESENT → two-leg NOT supported. T2D then carved out same-group legs.

Current behaviour (proven below): clean-active orders do not gate a new submit at
all. Only UNKNOWN and reconciliation-required do. Two-leg is supported, and so are
concurrent straddles on different strikes — the concurrency block was what made
multi-strike market-open entry structurally impossible (prod 2026-09-02).
"""
from __future__ import annotations

import pathlib
import sys
from types import SimpleNamespace

import pytest
import pytest_asyncio

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.execution_service import ExecutionService  # noqa: E402
from app.services.live_lifecycle_runtime import is_new_live_submit_blocked  # noqa: E402
from app.adapters import zerodha_live_adapter as zla  # noqa: E402
from app.adapters import live_kill_switch as ks  # noqa: E402
from app.adapters import broker_rate_limit as rl  # noqa: E402
from app.adapters import zerodha_resolver as zr  # noqa: E402

_FIXTURE = ROOT / "tests" / "fixtures" / "zerodha_instruments_min.csv"


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "t2c.db")
    await dbase.init_db()
    from app.adapters.live_reconciliation import mark_reconciliation_clean
    await mark_reconciliation_clean()
    # LIVE-9A: safe risk limits so the runtime risk gate passes for ENTRY submits.
    # Isolate the persisted store to an absent temp file so these env limits are the
    # authority (store > env would otherwise let a developer-machine config block).
    from app.services import live_risk_config as _lrc
    monkeypatch.setattr(_lrc, "_store_path", lambda: tmp_path / "live_risk_config.json")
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


async def _seed(status="ACKNOWLEDGED", recon=None, corr="C-OTHER", oid="O1"):
    import db.live_models as lm
    row = {"id": oid, "status": "CREATED", "execution_broker": "ZERODHA",
           "broker_symbol": "NIFTY2662324000CE", "order_side": "SELL",
           "transaction_type": "SELL", "correlation_id": corr, "requested_qty": 130}
    if recon:
        row["reconciliation_status"] = recon
    await lm.insert_live_order(row)
    await lm.update_live_order_status(oid, status, enforce_transition=False,
                                      extra={"reconciliation_status": recon} if recon else None)


# ── B/C/D/clean: direct gate behaviour (what leg-2 faces after leg-1) ─────────
@pytest.mark.asyncio
async def test_gate_clean_allows(db_ready):
    g = await is_new_live_submit_blocked()
    assert g["blocked"] is False


@pytest.mark.asyncio
async def test_gate_allows_on_acknowledged_active(db_ready):
    """B (SUPERSEDED): leg-1 ACKNOWLEDGED no longer blocks leg-2 or any other send.

    An ACKNOWLEDGED order is known, unsettled exposure — not ambiguous exposure.
    Ambiguity still blocks absolutely; see C (UNKNOWN) and D (recon-required) below.
    """
    await _seed(status="ACKNOWLEDGED")
    g = await is_new_live_submit_blocked()
    assert g["blocked"] is False, g["reasons"]
    assert not any("ACTIVE_ORDER_PRESENT" in r for r in g["reasons"])


@pytest.mark.asyncio
async def test_gate_blocks_on_unknown(db_ready):
    """C: leg-1 UNKNOWN → leg-2 blocked (UNKNOWN_ORDER_PRESENT)."""
    await _seed(status="UNKNOWN")
    g = await is_new_live_submit_blocked()
    assert g["blocked"] is True
    assert any("UNKNOWN_ORDER_PRESENT" in r for r in g["reasons"])


@pytest.mark.asyncio
async def test_gate_blocks_on_recon_required(db_ready):
    """D: leg-1 RECONCILIATION_REQUIRED → leg-2 blocked."""
    await _seed(status="SUBMITTED", recon="RECONCILIATION_REQUIRED")
    g = await is_new_live_submit_blocked()
    assert g["blocked"] is True
    assert any("RECONCILIATION_REQUIRED" in r for r in g["reasons"])


# ── A: integration — does a real two-leg entry get both legs to the adapter? ──
class _PaperOk:
    """LIVE-13 — strategy trade-row persistence stub (LIVE reuses PAPER persistence)."""
    async def open_strategy_trade(self, **kw):
        return SimpleNamespace(accepted=True, order_id="TID", raw={"trade_id": "TID"})


def _runner():
    strike = SimpleNamespace(strike_price=24000.0, ce_close=210.0, pe_close=190.0, is_long=False)
    cfg = SimpleNamespace(
        execution_mode="LIVE", index=SimpleNamespace(value="NIFTY"),
        expiry_yy=26, expiry_mm=6, expiry_dd=23,
        short=SimpleNamespace(lots=2), long=SimpleNamespace(lots=6),
        index_config=SimpleNamespace(lot_size=65))
    return SimpleNamespace(config=cfg, strikes={"S3": strike}, paper_execution_adapter=_PaperOk())


class _AckAdapter:
    """Fake send adapter — every place_order ACKNOWLEDGES (no real broker)."""
    def __init__(self): self.calls = []
    async def place_order(self, order):
        self.calls.append(order["broker_symbol"])
        return {"accepted": True, "status": "ACKNOWLEDGED",
                "brokerOrderId": f"Z-{order['leg']}", "filled": False}
    async def cancel_order(self, boid):
        self.calls.append(("cancel", boid))
        return {"accepted": True, "status": "CANCEL_REQUESTED"}


@pytest.mark.asyncio
async def test_two_leg_entry_both_legs_pass_after_t2d(db_ready, monkeypatch):
    """A (post-T2D): SHORT ENTRY — leg-1 (CE) ACKNOWLEDGES and becomes active;
    leg-2 (PE) shares the same straddle_group_id, so the group-aware gate no longer
    blocks it. BOTH legs reach the adapter → straddle succeeds. (Before T2D this
    self-blocked into the partial path — see git history of this test.)"""
    async def _ready(**kw): return {"strategyRunnerLiveAllowed": True, "blockers": []}
    monkeypatch.setattr("app.services.live_readiness.evaluate_live_readiness", _ready)
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    monkeypatch.setattr(zla, "live_send_allowed", lambda: True)
    # LIVE-11B — operator capability is now a submit-boundary gate; enable in mock.
    monkeypatch.setattr("app.services.live_capability.is_capability_enabled", lambda: True)
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", _FIXTURE)

    adapter = _AckAdapter()
    svc = ExecutionService(_runner(), live_send_adapter=adapter)
    res = await svc._live_entry(label="S3", current_time="2026-06-23T09:20:00")

    place_calls = [c for c in adapter.calls if not isinstance(c, tuple)]
    # BOTH legs reach the send adapter — group-aware gate allows the sibling leg.
    # Order-independent: the two legs are submitted concurrently (asyncio.gather), so their
    # arrival order at the adapter is non-deterministic (independent instruments).
    assert set(place_calls) == {"NIFTY2662324000CE", "NIFTY2662324000PE"}, adapter.calls
    # New contract: after both legs ACK, the strategy trade row is created → accepted.
    assert res.accepted is True and res.order_id == "TID"


# ── E: duplicate prevention still works (same correlation id) ────────────────
@pytest.mark.asyncio
async def test_duplicate_guard_still_blocks(db_ready):
    from app.adapters.live_duplicate_guard import (
        assert_no_duplicate_live_order, DuplicateLiveOrder)
    await _seed(status="FILLED", corr="SR-ENTRY-S3-CE-2026-06-23T09:20:00", oid="DUP")
    with pytest.raises(DuplicateLiveOrder):
        await assert_no_duplicate_live_order(
            execution_broker="ZERODHA", broker_symbol="NIFTY2662324000CE",
            side="SELL", correlation_id="SR-ENTRY-S3-CE-2026-06-23T09:20:00",
            execution_account_id=None)
