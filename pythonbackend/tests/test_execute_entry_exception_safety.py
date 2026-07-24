"""Project A3 — `_execute_entry` exception-safety (atomic-or-rolled-back).

Pins the A3 invariant that `EntryCoordinator._execute_entry` never leaves partially
mutated in-memory StrikeState when the region it OWNS (before ownership transfers to
the execution adapter) raises. The owned region = the StrikeState mutation + the
entry-metadata calc, up to (but NOT including) the adapter call
`execution_service.execute_entry(...)` — the ownership-transfer line. On an exception
there the strike must be reset to flat (via the SAME rollback used for adapter
rejection) and the exception re-raised, and the adapter must never be reached.

This is what lets the bar_processor dispatch loop safely do call / log / continue:
a failed dispatch cannot leave phantom state affecting later dispatches on the bar.

Fakes only (no runner/DB/broker). No replay/restart/reconciliation here (that is A4).
"""

import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.strategy.entry_coordinator as ec  # noqa: E402
from app.strategy.entry_coordinator import EntryCoordinator  # noqa: E402
from app.strategy.signal_engine import SignalResult  # noqa: E402
from app.strategy.types import StrikeLabel, TradeSource  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 7, 27, 9, 20, tzinfo=IST)


class _Strike:
    def __init__(self):
        self.label = StrikeLabel.S3
        self.strike_price = 100.0
        self.close = 50.0
        self.ce_close = 25.0
        self.pe_close = 25.0
        self.ce_day_open = 0.0
        self.pe_day_open = 0.0
        self.day_open = 0.0
        self.indicators = None
        self.lSig = 0
        self.lSigLong = 0
        self.ep = None
        self.epLong = None
        self.et = None
        self.trig = "—"
        self.hh = None
        self.ll = None
        self.is_long = False
        self.sl_safe = False
        self.cnt_short = 0
        self.cnt_long = 0

    def to_dict(self):
        return {}


class _ExecSvc:
    def __init__(self):
        self.called = False

    async def execute_entry(self, **kwargs):
        self.called = True
        raise AssertionError("adapter must NOT be reached when the owned region raises")


class _Runner:
    def __init__(self, *, raise_in_metadata: bool):
        self._runtime_config_scope_valid = True
        self.index_name = "NIFTY"
        self.strikes = {StrikeLabel.S3: _Strike()}
        self.execution_service = _ExecSvc()
        self._raise = raise_in_metadata
        # Only needs to EXIST — is_label_allowed_for_direction is monkeypatched to
        # ignore it (this fake is not exercising real scope logic).
        self.config = object()

    def _calc_mode_str(self, indicators):
        if self._raise:
            raise RuntimeError("boom in metadata calc")
        return "MODE"

    def _get_strike_config(self, label):
        return type("C", (), {"price": 100.0, "enabled": True})()


@pytest.fixture
def patched(monkeypatch):
    """Force the pre-mutation guards to pass so the test reaches the owned region."""
    monkeypatch.setattr(ec, "is_label_allowed_for_direction", lambda label, is_long, config: (True, ["S3"]))
    monkeypatch.setattr(ec, "is_trading_session", lambda t: True)


@pytest.mark.asyncio
async def test_owned_region_exception_rolls_back_and_reraises(patched):
    """A raise in the entry-metadata calc (owned region) → strike reset to flat, the
    original exception re-raised, and the adapter never reached."""
    runner = _Runner(raise_in_metadata=True)
    strike = runner.strikes[StrikeLabel.S3]
    coord = EntryCoordinator(runner)
    sig = SignalResult(buy=False, sell=True, trig="X")

    with pytest.raises(RuntimeError, match="boom in metadata calc"):
        await coord._execute_entry(StrikeLabel.S3, sig, TradeSource.LIVE, NOW, None)

    # Atomic: the short mutation (lSig=-1, ep set, cnt_short=1) was fully rolled back.
    assert strike.lSig == 0
    assert strike.ep is None
    assert strike.cnt_short == 0
    # Ownership never transferred — the adapter must not have been called.
    assert runner.execution_service.called is False


@pytest.mark.asyncio
async def test_rollback_helper_resets_both_sides():
    """The reused rollback helper resets either side back to flat and decrements the
    side's counter (short and long)."""
    coord = EntryCoordinator(_Runner(raise_in_metadata=False))
    s = _Strike()
    s.lSig = -1
    s.ep = 12.5
    s.cnt_short = 1
    await coord._rollback_entry_strike(StrikeLabel.S3, s, is_long=False)
    assert (s.lSig, s.ep, s.cnt_short) == (0, None, 0)

    ll = _Strike()
    ll.lSigLong = 2
    ll.epLong = 30.0
    ll.cnt_long = 1
    await coord._rollback_entry_strike(StrikeLabel.S3, ll, is_long=True)
    assert (ll.lSigLong, ll.epLong, ll.cnt_long) == (0, None, 0)
