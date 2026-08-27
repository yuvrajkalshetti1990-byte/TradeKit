"""A broker fill must never outlive its local trade record (2026-08-27 P0).

INCIDENT. At 09:33:07 the engine placed a SHORT straddle on S3, BOTH broker legs filled,
and then the trades row could not be persisted:

    ENTRY_DISPATCH_FAILED | side=SHORT | strike=S3 | time=09:30:00 IST
    IntegrityError: UNIQUE constraint failed: trades.trade_id

The position stayed untracked at the broker for 108 minutes — no SL, no target, no
trailing, no MTM — and ended only because a human squared it off by hand in Zerodha.

PROVEN ROOT CAUSE (not assumed). `record_trade_entry` appended the trade to
`state.active_trades` BEFORE persisting it, while the 1 Hz tick loop
(tick_processor.py:737 -> update_floating_pnl) persists EVERY active trade, and
`save_trade` is SELECT-then-INSERT with no atomicity. Both callers land in that window,
both SELECT nothing, both INSERT, one raises. Reproduced 12/12 with the loser
scheduling-dependent (6 entry-path, 6 tick-path, never clean). Production's entry path
lost, so the exception escaped `open_strategy_trade`, the row was left behind by the TICK
loop's INSERT — which is exactly why the surviving row had ZERO legs.

TWO INDEPENDENT DEFECTS, TWO FIXES:
  1. trade_state.record_trade_entry now PERSISTS BEFORE PUBLISHING -> race closed.
  2. execution_service._live_entry now routes an EXCEPTION through the same recovery as a
     returned rejection, and that recovery SQUARES OFF filled legs instead of trying to
     cancel them (entry legs are MARKET and fill instantly; a filled order cannot be
     cancelled, so the old cancel-only handler could not have flattened anything even if
     it had run), then HALTS LIVE.

INVARIANT PINNED HERE:
  broker fill -> DB persistence failure -> detect exception -> verify broker fills ->
  square off filled exposure -> halt LIVE -> require reconciliation
"""
from __future__ import annotations

import asyncio
import pathlib
import tempfile
from datetime import datetime

import pytest

from app.services.execution_service import ExecutionService
from app.strategy.types import (
    IndexType, OptionType, StrategyState, StrikeLabel, TradeDirection, TradeState,
    TradeSource,
)


# ── Part 1: the proven race, and that it is closed ───────────────────────────
@pytest.mark.asyncio
@pytest.mark.parametrize("trial", range(6))
async def test_concurrent_entry_and_floating_pnl_no_longer_collide(trial, monkeypatch):
    """The exact production interleave: the candle loop inside record_trade_entry while
    the 1 Hz tick loop runs update_floating_pnl over the same active_trades list.

    Before the fix this raised UNIQUE constraint failed in 12/12 trials."""
    import db.database as dbase
    from app.strategy.trade_state import record_trade_entry, update_floating_pnl

    monkeypatch.setattr(dbase, "DB_PATH", pathlib.Path(tempfile.mkdtemp()) / "race.db")
    await dbase.init_db()

    state = StrategyState(index=IndexType.NIFTY)
    trade = TradeState(
        trade_id="NIFTY_SHORT_e24e3340", index=IndexType.NIFTY,
        strike_label=StrikeLabel.S3, strike_price=24300.0, option_type=OptionType.STR,
        direction=TradeDirection.SHORT, entry_price=212.55,
        entry_time=datetime(2026, 8, 27, 9, 33, 7), lots=1, lot_size=65,
        source=TradeSource.LIVE)
    trade.current_price = 212.55

    results = await asyncio.gather(
        record_trade_entry(state, trade, "2026-08-27"),
        update_floating_pnl(state, 65, "2026-08-27"),
        return_exceptions=True)

    raised = [r for r in results if isinstance(r, Exception)]
    assert not raised, f"race regressed: {raised!r}"

    async with dbase.get_db_connection() as c:
        async with c.execute("SELECT count(*) FROM trades") as cur:
            assert (await cur.fetchone())[0] == 1


def test_record_trade_entry_persists_before_publishing():
    """Structural: the INSERT must precede the append, or the race returns."""
    import ast
    import inspect
    from app.strategy import trade_state

    fn = next(n for n in ast.walk(ast.parse(inspect.getsource(trade_state)))
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "record_trade_entry")
    save_line = next(n.lineno for n in ast.walk(fn) if isinstance(n, ast.Call)
                     and getattr(n.func, "id", None) == "save_trade")
    append_line = next(n.lineno for n in ast.walk(fn) if isinstance(n, ast.Call)
                       and getattr(n.func, "attr", None) == "append")
    assert save_line < append_line, "save_trade must run BEFORE active_trades.append"


# ── Part 2: the safety invariant ─────────────────────────────────────────────
class _Adapter:
    def __init__(self, exc=None, accepted=True):
        self.exc, self.accepted = exc, accepted
        self.calls = 0

    async def open_strategy_trade(self, **kw):
        self.calls += 1
        if self.exc:
            raise self.exc
        return type("R", (), {"accepted": self.accepted, "order_id": "T1",
                              "error_code": None if self.accepted else "TRADE_ROW_REJECTED",
                              "raw": {}})()


class _Runner:
    def __init__(self, adapter):
        self.paper_execution_adapter = adapter
        self.strikes = {}
        self.state = type("S", (), {"active_trades": []})()


def _leg(name, side="SELL", filled=65, qty=65):
    """A leg result as _submit_leg returns it — including the original order."""
    return {"leg": name, "sent": True, "status": "ACKNOWLEDGED",
            "liveOrderId": f"lo_{name}", "result": {"brokerOrderId": f"bo_{name}"},
            "_order": {"leg": name, "side": side, "qty": qty, "order_type": "MARKET",
                       "broker_symbol": f"NIFTY26AUG24300{name}",
                       "correlation_id": f"grp_{name}", "intent": "ENTRY"},
            "_filled": filled}


def _svc(*, legs, adapter):
    svc = ExecutionService.__new__(ExecutionService)
    svc._runner = _Runner(adapter)
    svc._live_send_adapter = None
    svc._is_live = lambda: True
    svc._emergency_stopped = lambda: False

    async def _two_leg(**kw):
        return type("R", (), {"accepted": True, "raw": {"legs": legs}})()

    svc._live_two_leg = _two_leg
    return svc


def _seams(legs, submitted, halted, *, sync_raises=False):
    by_id = {l["liveOrderId"]: l for l in legs}

    async def sync_fn(loid):
        if sync_raises:
            raise RuntimeError("broker unreachable")
        return {"filled_qty": by_id[loid]["_filled"]}

    async def submit_fn(order):
        submitted.append(order)
        return {"sent": True, "leg": order.get("leg")}

    def halt_fn(reason):
        halted.append(reason)

    return sync_fn, submit_fn, halt_fn


async def _run_flatten(svc, legs, *, reason="IntegrityError", sync_raises=False):
    submitted, halted = [], []
    sync_fn, submit_fn, halt_fn = _seams(legs, submitted, halted, sync_raises=sync_raises)
    res = await svc._flatten_after_trade_row_failure(
        intent="ENTRY", legs=legs, reason=reason,
        sync_fn=sync_fn, submit_fn=submit_fn, halt_fn=halt_fn)
    return res, submitted, halted


# --- filled legs are SQUARED OFF, not cancelled ---
@pytest.mark.asyncio
@pytest.mark.parametrize("shape,legnames", [
    ("STR", ["CE", "PE"]), ("CE_ONLY", ["CE"]), ("PE_ONLY", ["PE"])])
async def test_filled_legs_are_squared_off_for_every_shape(shape, legnames):
    legs = [_leg(n) for n in legnames]
    svc = _svc(legs=legs, adapter=_Adapter())
    res, submitted, halted = await _run_flatten(svc, legs)

    assert [o["leg"] for o in submitted] == legnames, f"{shape}: every filled leg must square off"
    for o in submitted:
        assert o["side"] == "BUY", "a SELL entry must be closed with a BUY"
        assert o["order_type"] == "MARKET"
        assert o["qty"] == 65, "square off exactly the FILLED quantity"
        assert o["intent"] == "EXIT"
    assert res.raw["squaredOff"] == legnames
    assert res.raw["cancelled"] == []
    assert halted, "LIVE must be halted"
    assert res.raw["reconciliationRequired"] is True and res.raw["halted"] is True


@pytest.mark.asyncio
async def test_long_entry_is_closed_with_a_sell():
    legs = [_leg("CE", side="BUY")]
    svc = _svc(legs=legs, adapter=_Adapter())
    _, submitted, _ = await _run_flatten(svc, legs)
    assert submitted[0]["side"] == "SELL"


@pytest.mark.asyncio
async def test_one_leg_filled_one_rejected():
    """Only the filled leg is squared off; the unfilled one is cancelled."""
    legs = [_leg("CE", filled=65), _leg("PE", filled=0)]
    svc = _svc(legs=legs, adapter=_Adapter())
    res, submitted, halted = await _run_flatten(svc, legs)
    assert [o["leg"] for o in submitted] == ["CE"]
    assert res.raw["squaredOff"] == ["CE"] and res.raw["cancelled"] == ["PE"]
    assert halted


@pytest.mark.asyncio
async def test_partial_fill_squares_off_only_what_filled():
    legs = [_leg("CE", filled=30, qty=65)]
    svc = _svc(legs=legs, adapter=_Adapter())
    _, submitted, _ = await _run_flatten(svc, legs)
    assert submitted[0]["qty"] == 30


@pytest.mark.asyncio
async def test_unknown_fill_status_cancels_and_never_trades_blind():
    """Squaring off a position we may not hold would OPEN an opposite one. A blind closing
    MARKET order is not a safe default; a cancel is harmless either way, and the halt plus
    reconciliation block is the real containment."""
    legs = [_leg("CE")]
    svc = _svc(legs=legs, adapter=_Adapter())
    res, submitted, halted = await _run_flatten(svc, legs, sync_raises=True)
    assert submitted == [], "must NOT fire a closing order on unverified fill status"
    assert res.raw["unresolvedFills"] == ["CE"]
    assert res.raw["cancelled"] == ["CE"]
    assert halted and res.raw["reconciliationRequired"] is True


# --- the exception path, which is what actually failed in production ---
@pytest.mark.asyncio
async def test_integrity_error_triggers_flatten_and_never_propagates(monkeypatch):
    """THE INCIDENT. Before the fix this exception flew past the accepted-check and the
    flatten path never ran."""
    import sqlite3
    legs = [_leg("CE"), _leg("PE")]
    exc = sqlite3.IntegrityError("UNIQUE constraint failed: trades.trade_id")
    svc = _svc(legs=legs, adapter=_Adapter(exc=exc))

    submitted, halted = [], []
    sync_fn, submit_fn, halt_fn = _seams(legs, submitted, halted)
    orig = svc._flatten_after_trade_row_failure

    async def _flatten(**kw):
        return await orig(**kw, sync_fn=sync_fn, submit_fn=submit_fn, halt_fn=halt_fn)

    svc._flatten_after_trade_row_failure = _flatten

    res = await svc._live_entry(label=StrikeLabel.S3)          # must NOT raise
    assert res.accepted is False and res.error_code == "LIVE_TRADE_ROW_FAILED"
    assert [o["leg"] for o in submitted] == ["CE", "PE"], "both filled legs squared off"
    assert halted and res.raw["reconciliationRequired"] is True


@pytest.mark.asyncio
async def test_returned_rejection_still_flattens(monkeypatch):
    """The pre-existing accepted=False path must keep working."""
    legs = [_leg("CE")]
    svc = _svc(legs=legs, adapter=_Adapter(accepted=False))
    submitted, halted = [], []
    sync_fn, submit_fn, halt_fn = _seams(legs, submitted, halted)
    orig = svc._flatten_after_trade_row_failure

    async def _flatten(**kw):
        return await orig(**kw, sync_fn=sync_fn, submit_fn=submit_fn, halt_fn=halt_fn)

    svc._flatten_after_trade_row_failure = _flatten
    res = await svc._live_entry(label=StrikeLabel.S3)
    assert res.error_code == "LIVE_TRADE_ROW_FAILED" and submitted and halted


# --- the happy path is untouched ---
@pytest.mark.asyncio
async def test_successful_entry_is_unchanged():
    legs = [_leg("CE"), _leg("PE")]
    adapter = _Adapter()
    svc = _svc(legs=legs, adapter=adapter)
    svc._stamp_trade_execution_id = lambda *a, **k: asyncio.sleep(0)
    svc._emit = lambda *a, **k: asyncio.sleep(0)
    svc._link_legs_to_trade = lambda *a, **k: asyncio.sleep(0)
    svc._run_entry_validator = lambda *a, **k: asyncio.sleep(0)

    res = await svc._live_entry(label=StrikeLabel.S3)
    assert getattr(res, "accepted", False) is True
    assert adapter.calls == 1


def test_flatten_no_longer_cancel_only():
    """Structural: a filled MARKET order cannot be cancelled — the handler must submit."""
    import inspect
    src = inspect.getsource(ExecutionService._flatten_after_trade_row_failure)
    assert "submit_fn" in src and "SQUAREOFF" in src
    assert "_MARKET_PROTECTION_AUTO" in src


def test_halt_freezes_entries_but_never_blocks_exits():
    """The halt must NOT be the kill switch. live_execution_service gate #1
    (assert_broker_mutation_allowed) gates every broker mutation including exits and
    cancels, so a kill switch here would strand healthy positions on OTHER strikes —
    recreating the unmanageable-live-position class this recovery prevents."""
    import inspect
    from app.services import execution_service as es

    src = inspect.getsource(es._default_halt_live)
    assert "set_emergency_stop" in src, "halt must freeze ENTRIES via Emergency Stop"
    assert "engage_kill_switch" not in src, \
        "the kill switch also blocks EXITS — it must not be the halt used here"

    from app.services.execution_orchestrator import set_emergency_stop
    assert "exits transmittable" in (set_emergency_stop.__doc__ or ""), \
        "relying on E-Stop leaving exits transmittable — re-verify if this changes"


# ── The invariant, end to end ────────────────────────────────────────────────
# "There must never be a state where the broker has a live position but TradeKit
#  continues operating without a valid local trade record."
#
# Asserted as a whole chain, not as separate properties, because the 2026-08-27 incident
# was not any single step failing — every step behaved as written. It was the chain
# having a gap: the exception skipped the recovery, so nothing downstream ever ran.

@pytest.mark.asyncio
@pytest.mark.parametrize("shape,legnames,entry_side,close_side", [
    ("STR",     ["CE", "PE"], "SELL", "BUY"),
    ("CE_ONLY", ["CE"],       "SELL", "BUY"),
    ("PE_ONLY", ["PE"],       "SELL", "BUY"),
    ("STR_LONG", ["CE", "PE"], "BUY",  "SELL"),
])
async def test_persistence_failure_after_fills_cannot_leave_an_untracked_position(
        shape, legnames, entry_side, close_side):
    """broker fill -> DB persistence failure -> detect exception -> verify fills ->
    square off filled exposure -> halt LIVE -> require reconciliation."""
    import sqlite3

    legs = [_leg(n, side=entry_side, filled=65) for n in legnames]
    exc = sqlite3.IntegrityError("UNIQUE constraint failed: trades.trade_id")
    svc = _svc(legs=legs, adapter=_Adapter(exc=exc))

    submitted, halted = [], []
    verified: list = []
    by_id = {l["liveOrderId"]: l for l in legs}

    async def sync_fn(loid):
        verified.append(loid)                       # the fill WAS checked at the broker
        return {"filled_qty": by_id[loid]["_filled"]}

    async def submit_fn(order):
        submitted.append(order)
        return {"sent": True, "leg": order.get("leg")}

    orig = svc._flatten_after_trade_row_failure

    async def _flatten(**kw):
        return await orig(**kw, sync_fn=sync_fn, submit_fn=submit_fn,
                          halt_fn=lambda r: halted.append(r))

    svc._flatten_after_trade_row_failure = _flatten

    res = await svc._live_entry(label=StrikeLabel.S3)

    # 1. the exception is DETECTED, never propagated to the caller
    assert res.accepted is False
    assert res.error_code == "LIVE_TRADE_ROW_FAILED"

    # 2. fills are VERIFIED at the broker — never assumed
    assert sorted(verified) == sorted(l["liveOrderId"] for l in legs)

    # 3. every filled leg is CLOSED, at exactly the filled quantity, in the right direction
    assert [o["leg"] for o in submitted] == legnames
    for o in submitted:
        assert o["side"] == close_side
        assert o["order_type"] == "MARKET"
        assert o["qty"] == 65
        assert o["intent"] == "EXIT"

    # 4. LIVE is HALTED
    assert halted, f"{shape}: LIVE must be halted"

    # 5. reconciliation is REQUIRED — the engine cannot silently carry on
    assert res.raw["reconciliationRequired"] is True
    assert res.raw["halted"] is True
    assert res.raw["flattenFailed"] == []

    # 6. and no trade row is claimed as usable
    assert getattr(res, "order_id", None) in (None, "")


@pytest.mark.asyncio
async def test_square_off_for_confirmed_fills_cancel_for_unfilled_and_unknown():
    """The discrimination that makes the recovery correct rather than merely loud.

    A filled MARKET order cannot be cancelled — it must be closed. An unfilled order must
    be cancelled, never 'closed', because closing a position you do not hold OPENS an
    opposite one. An unverifiable order is treated as the unfilled case: cancel is
    harmless either way, and the halt is the containment."""
    legs = [
        _leg("CE", filled=65),   # confirmed filled  -> SQUARE OFF
        _leg("PE", filled=0),    # confirmed unfilled -> CANCEL
    ]
    svc = _svc(legs=legs, adapter=_Adapter())

    cancelled_ids, submitted, halted = [], [], []
    by_id = {l["liveOrderId"]: l for l in legs}

    async def sync_fn(loid):
        return {"filled_qty": by_id[loid]["_filled"]}

    async def submit_fn(order):
        submitted.append(order)
        return {"sent": True, "leg": order.get("leg")}

    import app.services.live_execution_service as les

    async def fake_cancel(*, broker_order_id, send_adapter=None):
        cancelled_ids.append(broker_order_id)
        return {"sent": True}

    orig_cancel = getattr(les, "cancel_live_order", None)
    les.cancel_live_order = fake_cancel
    try:
        res = await svc._flatten_after_trade_row_failure(
            intent="ENTRY", legs=legs, reason="test",
            sync_fn=sync_fn, submit_fn=submit_fn, halt_fn=lambda r: halted.append(r))
    finally:
        if orig_cancel is not None:
            les.cancel_live_order = orig_cancel

    # filled -> squared off, and NOT cancelled
    assert [o["leg"] for o in submitted] == ["CE"]
    assert res.raw["squaredOff"] == ["CE"]
    assert "bo_CE" not in cancelled_ids, "a filled order must never be sent to cancel"

    # unfilled -> cancelled, and NOT squared off
    assert res.raw["cancelled"] == ["PE"]
    assert "bo_PE" in cancelled_ids
    assert "PE" not in [o["leg"] for o in submitted], \
        "an unfilled leg must never be 'squared off' — that would OPEN a position"

    assert halted


@pytest.mark.asyncio
async def test_unknown_fill_is_never_squared_off():
    """Unverifiable status takes the cancel path, and is reported so an operator sees it."""
    legs = [_leg("CE")]
    svc = _svc(legs=legs, adapter=_Adapter())
    res, submitted, halted = await _run_flatten(svc, legs, sync_raises=True)
    assert submitted == []
    assert res.raw["unresolvedFills"] == ["CE"]
    assert halted
