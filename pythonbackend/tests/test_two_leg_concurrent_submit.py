"""PLAN-position-integrity-hardening Part A — concurrent CE+PE leg submission.

Was sequential (PE awaited CE's full broker round-trip → a slow leg-1 ack widened the
naked-leg window). Now both legs are fired with asyncio.gather. Safe because the
submit/in-flight gate is straddle-group-aware and PROVEN race-safe
(tests/test_live7a_t2d_group_gate.py::test_same_group_acknowledged_does_not_block).

These tests prove: the two legs actually overlap (not sequential); both-ACK succeeds with
order preserved; a partial (one leg fails) still routes to the flatten guard; a raised
exception in one leg becomes a FAILED leg, never a crash.
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from app.services.execution_service import ExecutionService


def _svc(monkeypatch):
    svc = ExecutionService(SimpleNamespace(), live_send_adapter=None)

    async def _ready(is_forced_entry: bool = False):
        return True, []
    monkeypatch.setattr(svc, "_readiness_ok", _ready)
    monkeypatch.setattr(svc, "_exit_readiness_ok", lambda: _ready())
    monkeypatch.setattr(svc, "_build_live_legs",
                        lambda **k: [{"leg": "CE", "execution_id": None},
                                     {"leg": "PE", "execution_id": None}])

    async def _emit(*a, **k):
        return None
    monkeypatch.setattr(svc, "_emit", _emit)
    return svc


async def _run_entry(svc):
    return await svc._live_two_leg(label=SimpleNamespace(value="S3"), is_long=False,
                                   intent="ENTRY", time_tag="t")


@pytest.mark.asyncio
async def test_legs_are_submitted_concurrently(monkeypatch):
    """The two submits must OVERLAP — the second starts before the first finishes."""
    svc = _svc(monkeypatch)
    events = []

    async def _submit(leg):
        events.append(("start", leg["leg"], time.monotonic()))
        await asyncio.sleep(0.1)          # hold the leg "in flight"
        events.append(("finish", leg["leg"], time.monotonic()))
        return {"sent": True, "status": "ACKNOWLEDGED", "leg": leg["leg"]}
    monkeypatch.setattr(svc, "_submit_leg", _submit)

    await _run_entry(svc)

    starts = [e for e in events if e[0] == "start"]
    first_finish = min(e[2] for e in events if e[0] == "finish")
    assert len(starts) == 2
    assert starts[1][2] < first_finish, "legs ran sequentially, not concurrently"


@pytest.mark.asyncio
async def test_both_ack_success_order_preserved(monkeypatch):
    svc = _svc(monkeypatch)
    seen = []

    async def _submit(leg):
        seen.append(leg["leg"])
        return {"sent": True, "status": "ACKNOWLEDGED", "leg": leg["leg"]}
    monkeypatch.setattr(svc, "_submit_leg", _submit)

    async def _paper_ok(**kw):
        return SimpleNamespace(accepted=True, order_id="T1", raw={})
    # both-ACK entry path creates the trade row via the paper adapter; stub the runner.
    svc._runner = SimpleNamespace(
        paper_execution_adapter=SimpleNamespace(open_strategy_trade=_paper_ok),
        strikes={})
    monkeypatch.setattr(svc, "_stamp_trade_execution_id",
                        staticmethod(lambda *a, **k: asyncio.sleep(0)))

    res = await _run_entry(svc)
    assert getattr(res, "accepted", False) is True
    assert seen == ["CE", "PE"]  # gather preserves order


@pytest.mark.asyncio
async def test_partial_failure_routes_to_flatten(monkeypatch):
    """One leg ACK, the other not → the existing partial-flatten guard is invoked."""
    svc = _svc(monkeypatch)
    flatten = {"called": False}

    async def _submit(leg):
        if leg["leg"] == "CE":
            return {"sent": True, "status": "ACKNOWLEDGED", "leg": "CE"}
        return {"sent": False, "status": "REJECTED", "leg": "PE", "reason": "X"}
    monkeypatch.setattr(svc, "_submit_leg", _submit)

    async def _pfc(*, intent, succeeded, failed):
        flatten["called"] = True
        flatten["succeeded"] = succeeded["leg"]
        flatten["failed"] = failed["leg"]
        return svc._result(False, "LIVE_PARTIAL_ENTRY_FLATTENED", "flattened")
    monkeypatch.setattr(svc, "_partial_fail_closed", _pfc)

    await _run_entry(svc)
    assert flatten["called"] is True
    assert flatten["succeeded"] == "CE" and flatten["failed"] == "PE"


@pytest.mark.asyncio
async def test_leg_exception_becomes_failed_leg_not_crash(monkeypatch):
    """A raise in one leg must not crash the flow or cancel the sibling — it becomes a
    FAILED leg and (with the other ACK) routes to the flatten guard."""
    svc = _svc(monkeypatch)
    flatten = {"called": False}

    async def _submit(leg):
        if leg["leg"] == "CE":
            return {"sent": True, "status": "ACKNOWLEDGED", "leg": "CE"}
        raise RuntimeError("broker timeout")
    monkeypatch.setattr(svc, "_submit_leg", _submit)

    async def _pfc(*, intent, succeeded, failed):
        flatten["called"] = True
        flatten["failed"] = failed["leg"]
        return svc._result(False, "LIVE_PARTIAL_ENTRY_FLATTENED", "flattened")
    monkeypatch.setattr(svc, "_partial_fail_closed", _pfc)

    res = await _run_entry(svc)          # must NOT raise
    assert flatten["called"] is True
    assert flatten["failed"] == "PE"
    assert getattr(res, "accepted", True) is False
