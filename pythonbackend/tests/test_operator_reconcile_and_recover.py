"""On-demand operator "Reconcile & Clear" — broker-truth convergence, fail-closed.

Contract (approved constraints):
  * State convergence from FRESH broker truth, not a "clear blocker" button.
  * execution_truth_recovery stays DB-only; the RUNNER owns runtime active_trades sync.
  * After recovery + runtime sync, a SECOND reconciliation against fresh broker truth is
    the ONLY step that may persist CLEAN and unblock entries.
  * Fail closed (stay BLOCKED) on: broker fetch failure, a real broker position (adopted),
    or DB/runtime sync failure.
  * Operator-triggered only; truth recovery never globally enabled.

The mandatory test: DB recovery succeeds but runtime sync FAILS → stays BLOCKED and the
second reconciliation is never reached (so no CLEAN can be persisted → next entry stays
rejected).
"""
from __future__ import annotations

import types

import pytest

import app.services.live_lifecycle_runtime as llr


def _wire(monkeypatch, *, recon1, recon2=None, runner=..., enabled=True):
    """Patch the collaborators of operator_reconcile_and_recover. run_position_reconciliation
    returns recon1 when force_recovery=True (call #1) and recon2 otherwise (call #2). Records
    how many times recon runs so we can prove recon #2 is/ isn't reached."""
    monkeypatch.setattr(llr, "is_runtime_reconciliation_enabled", lambda: enabled)
    calls = {"recon": 0}

    async def _run(**kw):
        calls["recon"] += 1
        return recon1 if kw.get("force_recovery") else (recon2 or {"ok": True, "blocked": True})
    monkeypatch.setattr(llr, "run_position_reconciliation", _run)

    if runner is not ...:
        monkeypatch.setattr("app.runtime.registry.get_runner", lambda idx: runner)
    return calls


def _runner(sync_ok=True, recorder=None):
    async def _resolve(trade_ids):
        if recorder is not None:
            recorder["synced"] = set(trade_ids)
        return sync_ok
    return types.SimpleNamespace(resolve_orphaned_runtime_trades=_resolve)


# ── Happy path: local orphan (broker flat) → resolved → recon #2 clean → unblock ──
@pytest.mark.asyncio
async def test_local_orphan_broker_flat_resolves_and_unblocks(monkeypatch):
    rec = {}
    calls = _wire(
        monkeypatch,
        recon1={"ok": True, "blocked": True,
                "recovery": {"broker_orphans": 0, "orphaned_trades": ["T1"]}},
        recon2={"ok": True, "blocked": False, "overallStatus": "OK", "blockingReasons": []},
        runner=_runner(sync_ok=True, recorder=rec))
    out = await llr.operator_reconcile_and_recover(index="NIFTY")
    assert out["clean"] is True and out["blocked"] is False
    assert out["resolvedOrphans"] == ["T1"]
    assert rec["synced"] == {"T1"}          # runtime sync happened
    assert calls["recon"] == 2              # recon #1 and the final recon #2


# ── The button never unblocks — ONLY recon #2's broker-truth convergence does ──
@pytest.mark.asyncio
async def test_final_recon_still_blocked_means_stay_blocked(monkeypatch):
    """Recovery + runtime sync succeed, but recon #2 (fresh broker truth) still blocks →
    stays BLOCKED. Proves the action itself cannot unblock; only broker truth can."""
    _wire(monkeypatch,
          recon1={"ok": True, "blocked": True,
                  "recovery": {"broker_orphans": 0, "orphaned_trades": ["T1"]}},
          recon2={"ok": True, "blocked": True, "overallStatus": "RECONCILIATION_REQUIRED",
                  "blockingReasons": ["FILL_MISMATCH"]},
          runner=_runner(sync_ok=True))
    out = await llr.operator_reconcile_and_recover(index="NIFTY")
    assert out["clean"] is False and out["blocked"] is True


# ── Fail-closed: a real broker position is adopted → stay BLOCKED, no unblock ──
@pytest.mark.asyncio
async def test_broker_position_adopted_stays_blocked(monkeypatch):
    calls = _wire(monkeypatch,
                  recon1={"ok": True, "blocked": True,
                          "recovery": {"broker_orphans": 1, "orphaned_trades": []}},
                  runner=_runner())
    out = await llr.operator_reconcile_and_recover(index="NIFTY")
    assert out["clean"] is False and out["blocked"] is True
    assert out["reason"] == "BROKER_POSITION_ADOPTED"
    assert calls["recon"] == 1              # recon #2 NEVER reached


@pytest.mark.asyncio
async def test_broker_fetch_failure_stays_blocked(monkeypatch):
    calls = _wire(monkeypatch, recon1={"ok": False, "error": "FETCH_FAILED"}, runner=_runner())
    out = await llr.operator_reconcile_and_recover(index="NIFTY")
    assert out["clean"] is False and out["blocked"] is True
    assert "FETCH_FAILED" in out["reason"]
    assert calls["recon"] == 1


# ── MANDATORY: DB recovery OK but RUNTIME sync FAILS → stay BLOCKED, recon #2 never runs ──
@pytest.mark.asyncio
async def test_runtime_sync_failure_stays_blocked(monkeypatch):
    calls = _wire(monkeypatch,
                  recon1={"ok": True, "blocked": True,
                          "recovery": {"broker_orphans": 0, "orphaned_trades": ["T1"]}},
                  recon2={"ok": True, "blocked": False},   # would be clean IF reached
                  runner=_runner(sync_ok=False))
    out = await llr.operator_reconcile_and_recover(index="NIFTY")
    assert out["clean"] is False and out["blocked"] is True
    assert out["reason"] == "RUNTIME_SYNC_FAILED"
    assert calls["recon"] == 1, "recon #2 must NOT run when runtime sync fails (no CLEAN persisted)"


@pytest.mark.asyncio
async def test_no_runner_stays_blocked(monkeypatch):
    calls = _wire(monkeypatch,
                  recon1={"ok": True, "blocked": True,
                          "recovery": {"broker_orphans": 0, "orphaned_trades": ["T1"]}},
                  runner=None)
    out = await llr.operator_reconcile_and_recover(index="NIFTY")
    assert out["blocked"] is True and out["reason"] == "RUNTIME_SYNC_NO_RUNNER"
    assert calls["recon"] == 1


@pytest.mark.asyncio
async def test_disabled_stays_blocked(monkeypatch):
    calls = _wire(monkeypatch, recon1={}, enabled=False, runner=_runner())
    out = await llr.operator_reconcile_and_recover(index="NIFTY")
    assert out["clean"] is False and out["ran"] is False and out["blocked"] is True
    assert calls["recon"] == 0


# ── The runner method itself: flatten + remove, owned by the runtime owner ──
@pytest.mark.asyncio
async def test_runner_resolve_flattens_and_removes(monkeypatch):
    from app.strategy.strategy_runner import StrategyRunner
    from app.strategy.types import StrikeLabel

    trade = types.SimpleNamespace(trade_id="T1", strike_label=StrikeLabel.S3,
                                  resolution_type=None, resolved_session_id=None)
    strike = types.SimpleNamespace(lSig=-1, lSigLong=0, current_trade_id="T1",
                                   xt=None, sl_safe=True)
    fake = types.SimpleNamespace(
        state=types.SimpleNamespace(active_trades=[trade], closed_trades=[]),
        strikes={StrikeLabel.S3: strike}, session_id="S")

    ok = await StrategyRunner.resolve_orphaned_runtime_trades(fake, {"T1"})
    assert ok is True
    assert fake.state.active_trades == []              # removed from active
    assert trade in fake.state.closed_trades
    assert strike.lSig == 0 and strike.lSigLong == 0   # strike flattened
    assert strike.current_trade_id is None             # freed for a new entry
    assert strike.sl_safe is False


@pytest.mark.asyncio
async def test_runner_resolve_empty_is_noop_true():
    from app.strategy.strategy_runner import StrategyRunner
    fake = types.SimpleNamespace()
    assert await StrategyRunner.resolve_orphaned_runtime_trades(fake, set()) is True


# ── Stage 2 (2026-07-17 RC2): cancel OUR working orders before the final recon ──
def _wire_cancel(monkeypatch, *, open_orders, cancel_results=None):
    """Patch get_open_live_orders + cancel_live_order. cancel_results maps a
    broker_order_id → the cancel_live_order return (default sent=True)."""
    cancel_results = cancel_results or {}
    recorded = {"cancelled": []}

    async def _open():
        return list(open_orders)

    async def _cancel(*, broker_order_id, broker="ZERODHA", execution_account_id=None):
        recorded["cancelled"].append(broker_order_id)
        return cancel_results.get(broker_order_id, {"sent": True, "reason": "SENT"})

    monkeypatch.setattr("db.live_models.get_open_live_orders", _open)
    monkeypatch.setattr("app.services.live_execution_service.cancel_live_order", _cancel)
    return recorded


@pytest.mark.asyncio
async def test_working_orders_cancelled_before_final_recon(monkeypatch):
    """A resting exit LIMIT (the 2026-07-17 phantom source) is cancelled during recover
    so it cannot fill late; recon #2 then converges clean and unblocks."""
    _wire(monkeypatch,
          recon1={"ok": True, "blocked": True,
                  "recovery": {"broker_orphans": 0, "orphaned_trades": ["T1"]}},
          recon2={"ok": True, "blocked": False, "overallStatus": "OK", "blockingReasons": []},
          runner=_runner(sync_ok=True))
    ccalls = _wire_cancel(monkeypatch, open_orders=[
        {"id": "L1", "broker_order_id": "Z1"}, {"id": "L2", "broker_order_id": "Z2"}])
    out = await llr.operator_reconcile_and_recover(index="NIFTY")
    assert out["clean"] is True and out["blocked"] is False
    assert set(ccalls["cancelled"]) == {"Z1", "Z2"}      # both working orders cancelled
    assert set(out["cancelledOrders"]) == {"Z1", "Z2"}


@pytest.mark.asyncio
async def test_cancel_failure_stays_blocked_and_skips_final_recon(monkeypatch):
    """A refused cancel (e.g. kill switch) means the book is not settled → stay BLOCKED,
    and recon #2 (the only step that can persist CLEAN) is never reached."""
    calls = _wire(monkeypatch,
                  recon1={"ok": True, "blocked": True,
                          "recovery": {"broker_orphans": 0, "orphaned_trades": []}},
                  recon2={"ok": True, "blocked": False},   # would be clean IF reached
                  runner=_runner(sync_ok=True))
    _wire_cancel(monkeypatch, open_orders=[{"id": "L1", "broker_order_id": "Z1"}],
                 cancel_results={"Z1": {"sent": False, "reason": "KILL_SWITCH:ENGAGED"}})
    out = await llr.operator_reconcile_and_recover(index="NIFTY")
    assert out["clean"] is False and out["blocked"] is True
    assert out["reason"] == "WORKING_ORDER_CANCEL_FAILED"
    assert out["cancelFailed"][0]["brokerOrderId"] == "Z1"
    assert calls["recon"] == 1, "recon #2 must NOT run when a cancel fails"


# ── Stage 3A: actionable per-order mismatch detail in the BLOCKED response ──
@pytest.mark.asyncio
async def test_actionable_mismatches_surfaced_when_blocked(monkeypatch):
    _wire(monkeypatch,
          recon1={"ok": True, "blocked": True,
                  "recovery": {"broker_orphans": 0, "orphaned_trades": []}},
          recon2={"ok": True, "blocked": True, "overallStatus": "RECONCILIATION_REQUIRED",
                  "blockingReasons": ["BROKER_ORDER_DB_MISSING"],
                  "report": {"mismatches": [
                      {"type": "BROKER_ORDER_DB_MISSING", "severity": "BLOCKING",
                       "brokerOrderId": "Z9", "brokerSymbol": "NIFTY2672124150CE",
                       "reason": "Broker order exists with no matching DB live_order",
                       "recommendedAction": "Manual: adopt into DB or flatten"},
                      {"type": "POSITION_QTY_MISMATCH", "severity": "WARN",
                       "brokerSymbol": "X", "brokerOrderId": None}]}},
          runner=_runner(sync_ok=True))
    _wire_cancel(monkeypatch, open_orders=[])
    out = await llr.operator_reconcile_and_recover(index="NIFTY")
    assert out["blocked"] is True
    ms = out["mismatches"]
    assert len(ms) == 1                                  # only the BLOCKING one
    assert ms[0]["brokerOrderId"] == "Z9"
    assert ms[0]["adoptable"] is True                    # unknown order → operator can adopt
