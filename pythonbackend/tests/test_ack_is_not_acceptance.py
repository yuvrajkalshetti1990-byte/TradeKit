"""A broker ACK is not a broker acceptance.

PRODUCTION INCIDENT 2026-08-25 (S4, NIFTY 24300, SHORT straddle, 2 lots):

  09:30:09  both legs ACKNOWLEDGED -> trades row created as STR
            EXECUTION_CONSISTENCY_OK | optionType=STR | legs=2
  09:30:10  LIVE_SYNC | ACKNOWLEDGED -> REJECTED | kite=REJECTED | fills+0
            "Insufficient funds. Margin required 1630132.11, available 1537435.63"

Only the PE ever existed. The row still claimed STR, so:
  * risk controls measured a COMBINED price that was never held
  * the exit tried to close a CE leg that was never opened
    (EXIT_REJECTED_NO_LIVE_POSITION / LIVE_PARTIAL_LEG_FAILURE)
  * shape reconciliation reported SHAPE_MISSING_EXPECTED_LEG against a correct broker
  * the trade sat ACTIVE as a phantom straddle with fictional floating P&L

WHY THE ROW IS STILL CREATED ON ACK: an acknowledged order can still fill. Refusing to
record it would produce an untracked live position — the naked-leg failure in reverse.
The defect was never that the row was created; it is that NOTHING REACTED when the ACK
became a rejection. This reconciles the record to what the broker actually opened.

CONTRACT PINNED HERE:
  * terminal + zero-fill ENTRY leg, others filled -> shape narrowed to the filled legs
  * NO leg filled                                 -> loud, reconciliation-required, no guess
  * no rejected legs                              -> untouched (the overwhelming case)
  * shape is only ever NARROWED, never widened or invented
  * PAPER unaffected; idempotent; never raises
"""
from __future__ import annotations

import logging

import pytest

from app.services import live_fill_bridge as bridge
from app.strategy.types import OptionType, TradeSource


class _Trade:
    def __init__(self, shape=OptionType.STR):
        self.trade_id = "NIFTY_SHORT_99dbb438"
        self.option_type = shape
        self.source = TradeSource.LIVE
        self.strike_label = "S4"
        self._live_shape_reconciled = False


class _Strike:
    active_option_type = "STR"


class _Runner:
    def __init__(self):
        self.strikes = {"S4": _Strike()}
        self.state = type("S", (), {"active_trades": []})()


def _leg(sym, filled, status="FILLED", reason=None):
    return {"id": sym, "broker_symbol": f"NIFTY26AUG24300{sym}", "correlation_id": f"c_{sym}",
            "status": status, "filled_qty": filled, "requested_qty": 130,
            "avg_fill_price": 112.45 if filled else None,
            "broker_rejection_reason": reason}


@pytest.fixture
def persisted(monkeypatch):
    calls: list = []
    async def _set(trade_id, option_type):
        calls.append((trade_id, option_type)); return True
    monkeypatch.setattr("db.live_models.set_trade_option_type", _set)
    return calls


# ── the incident ─────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_rejected_ce_narrows_a_straddle_to_pe(persisted):
    """The exact S4 sequence: CE ACKed then REJECTED with zero fill, PE filled."""
    r, t, acts = _Runner(), _Trade(), []
    entry = [_leg("CE", 0, "REJECTED", "Insufficient funds. Margin required: 1630132.11"),
             _leg("PE", 130)]
    await bridge._reconcile_rejected_entry_legs(r, t, entry, acts)

    assert persisted == [("NIFTY_SHORT_99dbb438", "PE")]
    assert t.option_type is OptionType.PE
    assert r.strikes["S4"].active_option_type == "PE"
    assert "entry_shape_corrected" in acts


@pytest.mark.asyncio
async def test_rejected_pe_narrows_a_straddle_to_ce(persisted):
    r, t, acts = _Runner(), _Trade(), []
    await bridge._reconcile_rejected_entry_legs(
        r, t, [_leg("CE", 130), _leg("PE", 0, "REJECTED")], acts)
    assert persisted == [("NIFTY_SHORT_99dbb438", "CE")]
    assert t.option_type is OptionType.CE


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["REJECTED", "CANCELLED", "EXPIRED"])
async def test_every_terminal_zero_fill_status_triggers_correction(status, persisted):
    r, t, acts = _Runner(), _Trade(), []
    await bridge._reconcile_rejected_entry_legs(
        r, t, [_leg("CE", 0, status), _leg("PE", 130)], acts)
    assert persisted == [("NIFTY_SHORT_99dbb438", "PE")]


# ── no phantom position when nothing opened ──────────────────────────────────
@pytest.mark.asyncio
async def test_all_legs_rejected_is_flagged_and_never_guessed(persisted, caplog):
    r, t, acts = _Runner(), _Trade(), []
    with caplog.at_level(logging.CRITICAL):
        await bridge._reconcile_rejected_entry_legs(
            r, t, [_leg("CE", 0, "REJECTED"), _leg("PE", 0, "REJECTED")], acts)
    assert persisted == [], "no leg filled — the shape must NOT be guessed"
    assert t.option_type is OptionType.STR
    assert "entry_all_legs_rejected" in acts
    assert "LIVE_ENTRY_ALL_LEGS_REJECTED" in caplog.text
    assert "reconciliationRequired=True" in caplog.text


# ── the untouched majority ───────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_a_clean_straddle_is_untouched(persisted):
    r, t, acts = _Runner(), _Trade(), []
    await bridge._reconcile_rejected_entry_legs(
        r, t, [_leg("CE", 130), _leg("PE", 130)], acts)
    assert persisted == [] and acts == [] and t.option_type is OptionType.STR


@pytest.mark.asyncio
async def test_a_clean_single_leg_entry_is_untouched(persisted):
    r, t, acts = _Runner(), _Trade(OptionType.PE), []
    await bridge._reconcile_rejected_entry_legs(r, t, [_leg("PE", 130)], acts)
    assert persisted == [] and acts == []


@pytest.mark.asyncio
async def test_a_partially_filled_leg_is_not_a_rejection(persisted):
    """Partial fill = real quantity opened. The leg exists; shape must not narrow."""
    r, t, acts = _Runner(), _Trade(), []
    await bridge._reconcile_rejected_entry_legs(
        r, t, [_leg("CE", 65, "PARTIALLY_FILLED"), _leg("PE", 130)], acts)
    assert persisted == [] and acts == []
    assert t.option_type is OptionType.STR


@pytest.mark.asyncio
async def test_terminal_leg_that_DID_fill_is_not_a_rejection(persisted):
    """A CANCELLED order that filled part of its qty still opened a position."""
    r, t, acts = _Runner(), _Trade(), []
    await bridge._reconcile_rejected_entry_legs(
        r, t, [_leg("CE", 65, "CANCELLED"), _leg("PE", 130)], acts)
    assert persisted == [] and acts == []


# ── safety properties ────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_correction_is_idempotent(persisted):
    r, t, acts = _Runner(), _Trade(), []
    entry = [_leg("CE", 0, "REJECTED"), _leg("PE", 130)]
    await bridge._reconcile_rejected_entry_legs(r, t, entry, acts)
    await bridge._reconcile_rejected_entry_legs(r, t, entry, acts)
    assert len(persisted) == 1, "must not re-persist on every poller pass"


@pytest.mark.asyncio
async def test_shape_is_only_ever_narrowed(persisted):
    """A PE-only trade whose (nonexistent) CE is 'rejected' must never become STR."""
    r, t, acts = _Runner(), _Trade(OptionType.PE), []
    await bridge._reconcile_rejected_entry_legs(
        r, t, [_leg("CE", 0, "REJECTED"), _leg("PE", 130)], acts)
    assert t.option_type is OptionType.PE
    assert persisted == [], "already PE — no write needed"


@pytest.mark.asyncio
async def test_never_raises_on_a_broken_runner(persisted):
    acts: list = []
    await bridge._reconcile_rejected_entry_legs(
        None, _Trade(), [_leg("CE", 0, "REJECTED"), _leg("PE", 130)], acts)  # runner=None


@pytest.mark.asyncio
async def test_paper_trades_never_reach_this_path(monkeypatch):
    """reconcile_trade short-circuits on source; a PAPER trade has no live_orders."""
    t = _Trade(); t.source = TradeSource.REPLAY
    res = await bridge.reconcile_trade(_Runner(), t)
    assert res == {"action": "skip", "reason": "not_live"}


@pytest.mark.asyncio
async def test_a_failed_persist_is_retried_not_latched(monkeypatch):
    """Latching before the write would lose the correction forever on a transient DB
    fault, leaving the trade claiming a shape the broker never held."""
    attempts: list = []

    async def _flaky(trade_id, option_type):
        attempts.append(option_type)
        return len(attempts) > 1          # fail the first write, succeed the second

    monkeypatch.setattr("db.live_models.set_trade_option_type", _flaky)
    r, t, acts = _Runner(), _Trade(), []
    entry = [_leg("CE", 0, "REJECTED"), _leg("PE", 130)]

    await bridge._reconcile_rejected_entry_legs(r, t, entry, acts)
    assert attempts == ["PE"] and t._live_shape_reconciled is False

    await bridge._reconcile_rejected_entry_legs(r, t, entry, acts)
    assert attempts == ["PE", "PE"], "a failed persist must be retried on the next pass"
    assert t._live_shape_reconciled is True, "a successful persist must latch"


@pytest.mark.asyncio
async def test_already_correct_shape_latches_without_writing(persisted):
    """PE trade, CE rejected: nothing to change, but stop re-checking every pass."""
    r, t, acts = _Runner(), _Trade(OptionType.PE), []
    await bridge._reconcile_rejected_entry_legs(
        r, t, [_leg("CE", 0, "REJECTED"), _leg("PE", 130)], acts)
    assert persisted == [] and t._live_shape_reconciled is True
