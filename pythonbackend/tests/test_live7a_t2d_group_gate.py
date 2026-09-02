"""LIVE-7A T2D — Straddle-group-aware submit-gate certification.

Proves the gate now treats a straddle's two legs (shared straddle_group_id) as ONE
action, while preserving every other protection. READ-ONLY of production posture:
LIVE stays disabled; kill/capability monkeypatched IN-PROCESS only to exercise the
dormant path. No commits, no broker orders.

A. Same-group CE+PE both reach adapter.place_order().
B. A second UNRELATED action is still blocked (ACTIVE_ORDER_PRESENT).
C. UNKNOWN still blocks (even same group).
D. reconciliationRequired still blocks (even same group).
E. Duplicate guard still blocks.
F. Partial-fill policy still fires when one leg genuinely fails.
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
_GROUP = "SR_SHORT_ENTRY_S3_2026-06-23T09:20:00"


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "t2d.db")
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


async def _seed(*, status="ACKNOWLEDGED", group=None, recon=None, corr="C", oid="O1"):
    import db.live_models as lm
    row = {"id": oid, "status": "CREATED", "execution_broker": "ZERODHA",
           "broker_symbol": "NIFTY2662324000CE", "order_side": "SELL",
           "transaction_type": "SELL", "correlation_id": corr, "requested_qty": 130,
           "straddle_group_id": group}
    await lm.insert_live_order(row)
    await lm.update_live_order_status(
        oid, status, enforce_transition=False,
        extra={"reconciliation_status": recon} if recon else None)


# ── Gate-level proofs (direct) ───────────────────────────────────────────────
@pytest.mark.asyncio
async def test_same_group_acknowledged_does_not_block(db_ready):
    """Sibling leg active (same group) → NOT blocked for the same group."""
    await _seed(status="ACKNOWLEDGED", group=_GROUP, oid="CE")
    g = await is_new_live_submit_blocked(straddle_group_id=_GROUP)
    assert g["blocked"] is False, g["reasons"]


@pytest.mark.asyncio
async def test_b_unrelated_clean_active_no_longer_blocks(db_ready):
    """B (SUPERSEDED): a different group's CLEAN-ACTIVE order no longer blocks.

    T2D originally asserted the opposite — one straddle action in flight,
    account-wide. That made multi-strike market-open entry structurally impossible:
    the strikes are entered sequentially inside one tick pass, so the first strike's
    own un-settled legs blocked every sibling. Prod 2026-09-02, S2 entered 09:15:07
    and S3 (09:15:08) + S4 (09:15:14) were both refused DB_ACTIVE_ORDERS:2 after
    deciding ENTER, with the one-shot forced_entry flag already burned.

    A clean-active order is KNOWN exposure, not ambiguous exposure. Ambiguity — the
    property this gate actually protects — is still absolute; see tests C and D,
    which are unchanged.
    """
    await _seed(status="ACKNOWLEDGED", group="SR_OTHER_GROUP", oid="X")
    g = await is_new_live_submit_blocked(straddle_group_id=_GROUP)
    assert g["blocked"] is False, g["reasons"]
    assert not any("ACTIVE_ORDER_PRESENT" in r for r in g["reasons"])


@pytest.mark.asyncio
async def test_b2_unrelated_clean_active_does_not_block_without_a_group(db_ready):
    """A caller with no straddle_group_id (cancel/modify) is not blocked either."""
    await _seed(status="ACKNOWLEDGED", group="SR_OTHER_GROUP", oid="X")
    g = await is_new_live_submit_blocked()
    assert g["blocked"] is False, g["reasons"]


@pytest.mark.asyncio
async def test_c_unknown_blocks_even_same_group(db_ready):
    """C: an UNKNOWN order blocks even when it shares the group (ambiguity wins)."""
    await _seed(status="UNKNOWN", group=_GROUP, oid="CE")
    g = await is_new_live_submit_blocked(straddle_group_id=_GROUP)
    assert g["blocked"] is True
    assert any("UNKNOWN_ORDER_PRESENT" in r for r in g["reasons"])


@pytest.mark.asyncio
async def test_d_recon_required_blocks_even_same_group(db_ready):
    """D: reconciliationRequired blocks even same group."""
    await _seed(status="SUBMITTED", group=_GROUP, recon="RECONCILIATION_REQUIRED", oid="CE")
    g = await is_new_live_submit_blocked(straddle_group_id=_GROUP)
    assert g["blocked"] is True
    assert any("RECONCILIATION_REQUIRED" in r for r in g["reasons"])


@pytest.mark.asyncio
async def test_e_duplicate_guard_still_blocks(db_ready):
    from app.adapters.live_duplicate_guard import (
        assert_no_duplicate_live_order, DuplicateLiveOrder)
    await _seed(status="FILLED", group=_GROUP, corr=f"{_GROUP}_CE", oid="DUP")
    with pytest.raises(DuplicateLiveOrder):
        await assert_no_duplicate_live_order(
            execution_broker="ZERODHA", broker_symbol="NIFTY2662324000CE",
            side="SELL", correlation_id=f"{_GROUP}_CE", execution_account_id=None)


# ── Integration proofs (full two-leg flow) ───────────────────────────────────
class _PaperOk:
    """LIVE-13 — minimal strategy trade-row persistence stub (the LIVE path reuses the
    PAPER adapter to create the execution-agnostic trades row after both legs ACK)."""
    async def open_strategy_trade(self, **kw):
        return SimpleNamespace(accepted=True, order_id="TID", raw={"trade_id": "TID"})


def _runner(is_long=False):
    strike = SimpleNamespace(strike_price=24000.0, ce_close=210.0, pe_close=190.0, is_long=is_long)
    cfg = SimpleNamespace(
        execution_mode="LIVE", index=SimpleNamespace(value="NIFTY"),
        expiry_yy=26, expiry_mm=6, expiry_dd=23,
        short=SimpleNamespace(lots=2), long=SimpleNamespace(lots=6),
        index_config=SimpleNamespace(lot_size=65))
    return SimpleNamespace(config=cfg, strikes={"S3": strike}, paper_execution_adapter=_PaperOk())


class _AckAdapter:
    def __init__(self): self.calls = []
    async def place_order(self, order):
        self.calls.append(order["broker_symbol"]); self.last_group = order.get("straddle_group_id")
        return {"accepted": True, "status": "ACKNOWLEDGED",
                "brokerOrderId": f"Z-{order['leg']}", "filled": False}
    async def cancel_order(self, boid):
        self.calls.append(("cancel", boid)); return {"accepted": True, "status": "CANCEL_REQUESTED"}


class _CeOkPeRejectAdapter:
    def __init__(self): self.calls = []
    async def place_order(self, order):
        self.calls.append(order["broker_symbol"])
        if order["leg"] == "CE":
            return {"accepted": True, "status": "ACKNOWLEDGED", "brokerOrderId": "Z-CE"}
        return {"accepted": False, "status": "REJECTED", "brokerOrderId": None,
                "reason": "BROKER_REJECT:margin"}
    async def cancel_order(self, boid):
        self.calls.append(("cancel", boid)); return {"accepted": True, "status": "CANCEL_REQUESTED"}


def _green(monkeypatch):
    async def _ready(**kw): return {"strategyRunnerLiveAllowed": True, "blockers": []}
    monkeypatch.setattr("app.services.live_readiness.evaluate_live_readiness", _ready)
    monkeypatch.setattr(ks, "assert_broker_mutation_allowed", lambda action="MUTATION": None)
    monkeypatch.setattr(zla, "live_send_allowed", lambda: True)
    # LIVE-11B — operator capability is now a submit-boundary gate; enable in mock.
    monkeypatch.setattr("app.services.live_capability.is_capability_enabled", lambda: True)
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", _FIXTURE)


@pytest.mark.asyncio
async def test_a_both_legs_reach_adapter(db_ready, monkeypatch):
    """A: same-group CE+PE BOTH reach adapter.place_order(). Order-independent — the two
    legs are now submitted concurrently (Part A), so their arrival order at the adapter is
    not deterministic (and does not matter: independent instruments; the results list keeps
    input order for the accepted/failed split)."""
    _green(monkeypatch)
    adapter = _AckAdapter()
    svc = ExecutionService(_runner(), live_send_adapter=adapter)
    res = await svc._live_entry(label="S3", current_time="2026-06-23T09:20:00")
    assert set(adapter.calls) == {"NIFTY2662324000CE", "NIFTY2662324000PE"}
    # New contract: both legs reached the send adapter (above), then the strategy trade
    # row was created → _live_entry returns the accepted trade result.
    assert res.accepted is True and res.order_id == "TID"
    # both legs carried the SAME straddle_group_id
    assert adapter.last_group == "SR_SHORT_ENTRY_S3_2026-06-23T09:20:00"


@pytest.mark.asyncio
async def test_f_partial_fill_still_fires(db_ready, monkeypatch):
    """F: when one leg genuinely fails (PE REJECTED), the partial policy still
    fires (flatten + halt + reconciliationRequired) — group-awareness does not
    waive a real leg failure."""
    _green(monkeypatch)
    adapter = _CeOkPeRejectAdapter()
    svc = ExecutionService(_runner(), live_send_adapter=adapter)
    res = await svc._live_entry(label="S3", current_time="2026-06-23T09:20:00")
    assert res.accepted is False
    assert res.error_code == "LIVE_PARTIAL_ENTRY_FLATTENED"
    assert res.raw.get("reconciliationRequired") is True
    assert res.raw.get("halted") is True
