"""Bounded automatic exit lifecycle (2026-07-17 S3 RC — layer 2). A stuck LIVE exit leg is
cancelled → broker-confirmed terminal → the REMAINING qty is replaced at a wider marketable
buffer, bounded by _EXIT_MAX_REPRICE, else fail-closed to RECONCILIATION_REQUIRED.

CORE INVARIANT under test: never submit a replacement until the prior order is broker-
confirmed terminal with a known filled_qty; replace only (requested − filled). Any UNKNOWN /
unconfirmed cancel / refused cancel / readiness block / exhausted attempts → escalate, never
resubmit. Fully offline via the cancel_fn/sync_fn/readiness_fn/submit_fn injection seams +
patched DB helpers.
"""
from __future__ import annotations

import types

import pytest

import app.services.execution_service as es
from app.services.execution_service import ExecutionService, _EXIT_MAX_REPRICE

_SYM = "NIFTY2672124150CE"


class _Strike:
    ce_close = 200.0
    pe_close = 100.0


def _svc():
    runner = types.SimpleNamespace(strikes={"S3": _Strike()})
    return ExecutionService(runner)


def _trade():
    return types.SimpleNamespace(trade_id="T1", strike_label="S3")


def _leg(**over):
    base = {"id": "LO1", "broker_order_id": "Z9", "broker_symbol": _SYM,
            "order_side": "BUY", "requested_qty": 65, "status": "ACKNOWLEDGED"}
    base.update(over)
    return base


@pytest.fixture(autouse=True)
def _fast_and_db(monkeypatch):
    # no real sleeps in the confirm loop
    async def _nosleep(*_a, **_k):
        return None
    monkeypatch.setattr(es.asyncio, "sleep", _nosleep)
    # LIVE-24 + trade DB helpers (overridable per test)
    monkeypatch.setattr("db.live_models.get_trade_execution_id",
                        _afn(lambda tid: "EID"))
    emitted = []
    async def _emit(eid, etype, meta, unique=True):
        emitted.append({"event_type": etype, "meta": meta})
    monkeypatch.setattr("db.live_models.emit_execution_event", _emit)
    # get_execution_events returns the PERSISTED (committed) view — what a fresh process
    # sees after a restart. Making it reflect `emitted` lets the restart-bound tests prove
    # attempts accumulate across calls and hard-stop at the budget.
    monkeypatch.setattr("db.live_models.get_execution_events", _afn(lambda eid: list(emitted)))
    # escalation persistence — record, no broker/DB
    marks = []
    async def _mark(reason, **kw):
        marks.append(reason)
    monkeypatch.setattr("app.adapters.live_reconciliation.mark_manual_intervention_required", _mark)
    return {"emitted": emitted, "marks": marks}


def _afn(fn):
    async def _inner(*a, **k):
        return fn(*a, **k)
    return _inner


def _confirm_returns(monkeypatch, status, filled):
    """Patch get_live_orders_for_trade so _confirm_cancel_terminal reads back this state."""
    monkeypatch.setattr("db.live_models.get_live_orders_for_trade",
                        _afn(lambda tid: [{"id": "LO1", "status": status, "filled_qty": filled}]))


def _ok_ready():
    return _afn(lambda: (True, []))


def _submit_ok():
    calls = []
    async def _s(leg):
        calls.append(leg)
        return {"sent": True, "status": "ACKNOWLEDGED"}
    _s.calls = calls
    return _s


def _cancel_ok():
    return _afn(lambda *, broker_order_id: {"sent": True, "reason": "SENT"})


# ── B1 happy reprice ─────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_b1_happy_reprice(monkeypatch, _fast_and_db):
    _confirm_returns(monkeypatch, "CANCELLED", 0)
    submit = _submit_ok()
    out = await _svc().resolve_stuck_exit_leg(
        _trade(), _leg(), cancel_fn=_cancel_ok(), sync_fn=_afn(lambda x: {}),
        readiness_fn=_ok_ready(), submit_fn=submit)
    assert out["action"] == "repriced" and out["attempt"] == 1
    assert out["remainingQty"] == 65
    assert submit.calls[0]["qty"] == 65 and submit.calls[0]["intent"] == "EXIT"
    assert submit.calls[0]["limit_price"] > 200.0          # marketable BUY above LTP
    assert any(e["event_type"] == "EXIT_REPRICE_ATTEMPT" for e in _fast_and_db["emitted"])


# ── B2 partial fill → replace only the remainder ─────────────────────────────
@pytest.mark.asyncio
async def test_b2_partial_replaces_remainder(monkeypatch, _fast_and_db):
    _confirm_returns(monkeypatch, "CANCELLED", 30)
    submit = _submit_ok()
    out = await _svc().resolve_stuck_exit_leg(
        _trade(), _leg(), cancel_fn=_cancel_ok(), sync_fn=_afn(lambda x: {}),
        readiness_fn=_ok_ready(), submit_fn=submit)
    assert out["remainingQty"] == 35
    assert submit.calls[0]["qty"] == 35                    # NEVER the full 65


# ── B3 cancel-race lost (order FILLED) → no replacement ──────────────────────
@pytest.mark.asyncio
async def test_b3_filled_during_cancel_no_replace(monkeypatch, _fast_and_db):
    _confirm_returns(monkeypatch, "FILLED", 65)
    submit = _submit_ok()
    out = await _svc().resolve_stuck_exit_leg(
        _trade(), _leg(), cancel_fn=_cancel_ok(), sync_fn=_afn(lambda x: {}),
        readiness_fn=_ok_ready(), submit_fn=submit)
    assert out["action"] == "filled_during_cancel"
    assert submit.calls == []                              # INVARIANT: no submit


# ── B4 UNKNOWN / unconfirmed cancel → escalate, no replacement ───────────────
@pytest.mark.asyncio
async def test_b4_unconfirmed_cancel_escalates(monkeypatch, _fast_and_db):
    _confirm_returns(monkeypatch, "ACKNOWLEDGED", 0)      # never reaches terminal
    submit = _submit_ok()
    out = await _svc().resolve_stuck_exit_leg(
        _trade(), _leg(), cancel_fn=_cancel_ok(), sync_fn=_afn(lambda x: {}),
        readiness_fn=_ok_ready(), submit_fn=submit)
    assert out["action"] == "escalated" and out["reason"].startswith("CANCEL_UNCONFIRMED")
    assert submit.calls == []                              # INVARIANT: no submit
    assert _fast_and_db["marks"]                           # RECONCILIATION_REQUIRED persisted


# ── B5 cancel refused (kill switch) → escalate, no confirm/replace ───────────
@pytest.mark.asyncio
async def test_b5_cancel_refused_escalates(monkeypatch, _fast_and_db):
    submit = _submit_ok()
    cancel_no = _afn(lambda *, broker_order_id: {"sent": False, "reason": "KILL_SWITCH:X"})
    out = await _svc().resolve_stuck_exit_leg(
        _trade(), _leg(), cancel_fn=cancel_no, readiness_fn=_ok_ready(), submit_fn=submit)
    assert out["action"] == "escalated" and "CANCEL_REFUSED" in out["reason"]
    assert submit.calls == []


# ── B6 readiness blocked (genuine broker/session) → escalate, no replace ─────
@pytest.mark.asyncio
async def test_b6_readiness_block_escalates(monkeypatch, _fast_and_db):
    _confirm_returns(monkeypatch, "CANCELLED", 0)
    submit = _submit_ok()
    ready_no = _afn(lambda: (False, ["EXIT_BROKER_SESSION_INVALID"]))
    out = await _svc().resolve_stuck_exit_leg(
        _trade(), _leg(), cancel_fn=_cancel_ok(), sync_fn=_afn(lambda x: {}),
        readiness_fn=ready_no, submit_fn=submit)
    assert out["action"] == "escalated" and "EXIT_NOT_READY" in out["reason"]
    assert submit.calls == []


# ── B7 max attempts exhausted → escalate immediately, no cancel/replace ──────
@pytest.mark.asyncio
async def test_b7_max_attempts_escalates(monkeypatch, _fast_and_db):
    prior = [{"event_type": "EXIT_REPRICE_ATTEMPT", "meta": {"brokerSymbol": _SYM}}
             for _ in range(_EXIT_MAX_REPRICE)]
    monkeypatch.setattr("db.live_models.get_execution_events", _afn(lambda eid: prior))
    submit = _submit_ok()
    cancel = _cancel_ok()
    out = await _svc().resolve_stuck_exit_leg(
        _trade(), _leg(), cancel_fn=cancel, readiness_fn=_ok_ready(), submit_fn=submit)
    assert out["action"] == "escalated" and out["reason"] == "MAX_REPRICE_EXHAUSTED"
    assert submit.calls == []


# ── B8 fully filled before cancel → already_flat, no replace ─────────────────
@pytest.mark.asyncio
async def test_b8_remaining_zero_no_replace(monkeypatch, _fast_and_db):
    _confirm_returns(monkeypatch, "CANCELLED", 65)        # filled == requested
    submit = _submit_ok()
    out = await _svc().resolve_stuck_exit_leg(
        _trade(), _leg(), cancel_fn=_cancel_ok(), sync_fn=_afn(lambda x: {}),
        readiness_fn=_ok_ready(), submit_fn=submit)
    assert out["action"] == "already_flat"
    assert submit.calls == []


# ── C attempt count drives the widening buffer ladder ────────────────────────
@pytest.mark.asyncio
async def test_c_second_attempt_uses_wider_buffer(monkeypatch, _fast_and_db):
    one_prior = [{"event_type": "EXIT_REPRICE_ATTEMPT", "meta": {"brokerSymbol": _SYM}}]
    monkeypatch.setattr("db.live_models.get_execution_events", _afn(lambda eid: one_prior))
    _confirm_returns(monkeypatch, "CANCELLED", 0)
    submit = _submit_ok()
    out = await _svc().resolve_stuck_exit_leg(
        _trade(), _leg(), cancel_fn=_cancel_ok(), sync_fn=_afn(lambda x: {}),
        readiness_fn=_ok_ready(), submit_fn=submit)
    assert out["attempt"] == 2
    # attempt 2 buffer (6%) → price further above LTP than attempt 1 (3%) would be
    assert submit.calls[0]["limit_price"] >= 200.0 * 1.06


# ── RESTART BOUND: the count survives restart and hard-stops at the budget ────
@pytest.mark.asyncio
async def test_restart_attempts_accumulate_and_bound(monkeypatch, _fast_and_db):
    """Each resolve call is a fresh detection — exactly what a restart produces (the leg is
    still stuck, the count is reconstructed from PERSISTED events). Attempts accumulate and
    hard-stop at _EXIT_MAX_REPRICE; a restart can neither reset the count nor exceed it."""
    _confirm_returns(monkeypatch, "CANCELLED", 0)
    svc, trade, leg = _svc(), _trade(), _leg()
    kw = dict(sync_fn=_afn(lambda x: {}), readiness_fn=_ok_ready())
    r1 = await svc.resolve_stuck_exit_leg(trade, leg, cancel_fn=_cancel_ok(), submit_fn=_submit_ok(), **kw)
    r2 = await svc.resolve_stuck_exit_leg(trade, leg, cancel_fn=_cancel_ok(), submit_fn=_submit_ok(), **kw)
    r3 = await svc.resolve_stuck_exit_leg(trade, leg, cancel_fn=_cancel_ok(), submit_fn=_submit_ok(), **kw)
    assert (r1["action"], r1["attempt"]) == ("repriced", 1)
    assert (r2["action"], r2["attempt"]) == ("repriced", 2)
    assert r3["action"] == "escalated" and r3["reason"] == "MAX_REPRICE_EXHAUSTED"
    n = sum(1 for e in _fast_and_db["emitted"] if e["event_type"] == "EXIT_REPRICE_ATTEMPT")
    assert n == _EXIT_MAX_REPRICE                         # never more than the budget


@pytest.mark.asyncio
async def test_attempt_recorded_before_broker_mutation(monkeypatch, _fast_and_db):
    """The attempt is persisted BEFORE the broker cancel, so an attempt a restart interrupts
    (here a refused cancel) is still counted — the budget cannot be circumvented by timing."""
    submit = _submit_ok()
    cancel_no = _afn(lambda *, broker_order_id: {"sent": False, "reason": "KILL_SWITCH"})
    out = await _svc().resolve_stuck_exit_leg(
        _trade(), _leg(), cancel_fn=cancel_no, readiness_fn=_ok_ready(), submit_fn=submit)
    assert out["action"] == "escalated"
    assert any(e["event_type"] == "EXIT_REPRICE_ATTEMPT" for e in _fast_and_db["emitted"])
    assert submit.calls == []                             # no replacement submitted
