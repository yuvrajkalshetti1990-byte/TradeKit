"""A CANCELLED, zero-fill exit leg closed NOTHING — it must not block adoption.

Production 2026-09-02, NIFTY S2 LIVE:

    09:15:08  entry     CE SELL 65 @175.85 FILLED   PE SELL 65 @103.70 FILLED
    09:15:14  exit      CE BUY  65 @179.60 FILLED   PE BUY  65        rested
    09:15:28  kill switch engages mid-exit and REFUSES the PE cancel
    09:17:56  operator closes the naked PE by hand:  PE BUY 65 @106.80
    09:18:29  the engine's own PE exit finally goes CANCELLED, filled_qty=0

Reconcile & Recover then refused the operator's real close with
ADOPT_CONFLICT_EXISTING_EXIT, pointing at that CANCELLED placeholder. The trade kept
a CE-only realized P&L (-243.75 instead of -445.25) and reconciliation could not be
cleared by the button at all — every attempt hit the same phantom conflict.

The guard's intent is "do not auto-book across a leg that already closed something".
A terminal order with zero fills closed nothing.

Pinned here:
  * CANCELLED / REJECTED with zero fills  -> superseded, adoption proceeds
  * FILLED, or PARTIALLY_FILLED-then-cancelled -> still a real exit, still refuses
  * non-terminal (working / UNKNOWN) with zero fills -> may still fill, still refuses
"""
from __future__ import annotations

import pytest

from app.services import live_lifecycle_runtime as rt


def _exit_leg(status, filled_qty, *, leg="PE", oid="X1"):
    """An EXIT-intent order row shaped the way _intent_of / _leg_of read it."""
    group = f"SR_SHORT_EXIT_S2_2026-09-02T09:15:14"
    return {
        "broker_order_id": oid,
        "broker_symbol": f"NIFTY2690823800{leg}",
        "straddle_group_id": group,
        "correlation_id": f"{group}_{leg}",
        "status": status,
        "filled_qty": filled_qty,
        "trade_id": "NIFTY_SHORT_c0aafb98",
    }


def _closed_something(order):
    """Mirror of the step-4 predicate, exercised through the real module constant."""
    try:
        if float(order.get("filled_qty") or 0) > 0:
            return True
    except (TypeError, ValueError):
        return True
    return str(order.get("status") or "").upper() not in rt._SUPERSEDED_EXIT_STATES


# ── the production shape ─────────────────────────────────────────────────────

def test_cancelled_zero_fill_exit_is_superseded():
    """The exact 0db558bd row that blocked the 2026-09-02 recovery."""
    assert _closed_something(_exit_leg("CANCELLED", 0)) is False


def test_rejected_zero_fill_exit_is_superseded():
    assert _closed_something(_exit_leg("REJECTED", 0)) is False


# ── everything that must STILL refuse ────────────────────────────────────────

def test_filled_exit_still_conflicts():
    """cb294417 — the CE leg that genuinely closed. Adopting over it double-books."""
    assert _closed_something(_exit_leg("FILLED", 65, leg="CE")) is True


def test_partially_filled_then_cancelled_still_conflicts():
    """A cancel does not undo the quantity that already traded."""
    assert _closed_something(_exit_leg("CANCELLED", 30)) is True


@pytest.mark.parametrize("status", ["ACKNOWLEDGED", "SUBMITTED", "OPEN",
                                    "CANCEL_REQUESTED", "UNKNOWN"])
def test_non_terminal_zero_fill_still_conflicts(status):
    """Not terminal — it may still fill, so exposure is ambiguous. Fail closed."""
    assert _closed_something(_exit_leg(status, 0)) is True


def test_unparseable_fill_qty_fails_closed():
    assert _closed_something(_exit_leg("CANCELLED", "not-a-number")) is True


def test_missing_status_fails_closed():
    o = _exit_leg("CANCELLED", 0)
    o["status"] = None
    assert _closed_something(o) is True


# ── the constant itself ──────────────────────────────────────────────────────

def test_superseded_states_are_terminal_only():
    """A state that is still active must never be treated as superseded."""
    assert rt._SUPERSEDED_EXIT_STATES == frozenset({"CANCELLED", "REJECTED"})
    assert not (rt._SUPERSEDED_EXIT_STATES & rt._ACTIVE_STATES), \
        "a non-terminal state must never count as a superseded exit"


# ── end-to-end through the real adoption impl ────────────────────────────────
# The predicate tests above mirror the logic; these prove the impl actually uses it.

import types  # noqa: E402

import app.services.live_lifecycle_runtime as llr  # noqa: E402

_SYM = "NIFTY2690823800PE"
_ORDER = {"order_id": "260902220093693", "tradingsymbol": _SYM,
          "transaction_type": "BUY", "status": "COMPLETE", "filled_quantity": 65,
          "quantity": 65, "average_price": 106.80, "pending_quantity": 0}
_FILL = {"order_id": "260902220093693", "trade_id": "F-1", "tradingsymbol": _SYM,
         "transaction_type": "BUY", "quantity": 65, "average_price": 106.80,
         "fill_timestamp": "2026-09-02 09:17:56"}


def _harness(monkeypatch, trade_orders):
    monkeypatch.setattr(llr, "is_runtime_reconciliation_enabled", lambda: True)
    monkeypatch.setattr("app.adapters.zerodha_readonly.get_readonly_zerodha_creds",
                        lambda: ("k", "t"))

    async def _recon(**kw):
        return {"ok": True, "blocked": False, "overallStatus": "OK",
                "report": {"mismatches": []}}
    monkeypatch.setattr(llr, "run_position_reconciliation", _recon)

    async def _find(sym):
        return [{"broker_order_id": "ENTRY_PE", "trade_id": "TID"}]

    async def _for_trade(tid):
        return list(trade_orders)

    async def _noop_lo(order):
        return "LO1"

    async def _noop_fill(fill):
        return "F1"

    async def _true(*a):
        return True

    async def _eid(tid):
        return "EID"

    async def _dir(tid):
        return "SHORT"

    monkeypatch.setattr("db.live_models.find_live_orders_by_symbol", _find)
    monkeypatch.setattr("db.live_models.get_live_orders_for_trade", _for_trade)
    monkeypatch.setattr("db.live_models.insert_live_order", _noop_lo)
    monkeypatch.setattr("db.live_models.insert_broker_fill", _noop_fill)
    monkeypatch.setattr("db.live_models.set_live_order_trade_id", _true)
    monkeypatch.setattr("db.live_models.get_trade_execution_id", _eid)
    monkeypatch.setattr("db.live_models.get_trade_direction", _dir)


async def _adopt(monkeypatch, trade_orders):
    _harness(monkeypatch, trade_orders)

    async def _rc(runner, trade):
        return {"action": "reconciled", "did": ["exit_booked"]}

    return await llr.operator_adopt_broker_order(
        broker_order_id="260902220093693", index="NIFTY",
        fetch_orderbook=lambda **k: {"ok": True, "data": [_ORDER]},
        fetch_tradebook=lambda **k: {"ok": True, "data": [_FILL]},
        get_runner_fn=lambda: types.SimpleNamespace(
            state=types.SimpleNamespace(
                active_trades=[types.SimpleNamespace(trade_id="TID")])),
        reconcile_trade_fn=_rc)


_ENTRY_LEGS = [
    {"correlation_id": "g_ENTRY_CE", "straddle_group_id": "SR_x_ENTRY_y"},
    {"correlation_id": "g_ENTRY_PE", "straddle_group_id": "SR_x_ENTRY_y"},
]


@pytest.mark.asyncio
async def test_impl_adopts_over_a_cancelled_zero_fill_pe_exit(monkeypatch):
    """The 2026-09-02 case end-to-end: the manual PE close is now adoptable."""
    out = await _adopt(monkeypatch, _ENTRY_LEGS + [
        {"correlation_id": "g_EXIT_PE", "straddle_group_id": "SR_x_EXIT_y",
         "status": "CANCELLED", "filled_qty": 0},          # 0db558bd — closed nothing
    ])
    assert out["adopted"] is True, out
    assert out["tradeId"] == "TID" and out["leg"] == "PE"


@pytest.mark.asyncio
async def test_impl_still_refuses_over_a_filled_pe_exit(monkeypatch):
    """A real exit still refuses — this is the guard's original purpose."""
    out = await _adopt(monkeypatch, _ENTRY_LEGS + [
        {"correlation_id": "g_EXIT_PE", "straddle_group_id": "SR_x_EXIT_y",
         "status": "FILLED", "filled_qty": 65},
    ])
    assert out["adopted"] is False
    assert out["reason"] == "ADOPT_CONFLICT_EXISTING_EXIT"


@pytest.mark.asyncio
async def test_impl_still_refuses_over_a_working_pe_exit(monkeypatch):
    """Non-terminal: it may still fill, so exposure is ambiguous. Fail closed."""
    out = await _adopt(monkeypatch, _ENTRY_LEGS + [
        {"correlation_id": "g_EXIT_PE", "straddle_group_id": "SR_x_EXIT_y",
         "status": "ACKNOWLEDGED", "filled_qty": 0},
    ])
    assert out["adopted"] is False
    assert out["reason"] == "ADOPT_CONFLICT_EXISTING_EXIT"


@pytest.mark.asyncio
async def test_impl_fails_closed_when_leg_status_is_absent(monkeypatch):
    """Legacy rows carry no status/filled_qty — must NOT be read as superseded."""
    out = await _adopt(monkeypatch, _ENTRY_LEGS + [
        {"correlation_id": "g_EXIT_PE", "straddle_group_id": "SR_x_EXIT_y"},
    ])
    assert out["adopted"] is False
    assert out["reason"] == "ADOPT_CONFLICT_EXISTING_EXIT"
