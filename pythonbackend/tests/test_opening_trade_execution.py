"""Opening Trade Mode — EntryCoordinator + forced-entry pricing (Phase 2).

Coordinator-level tests with a minimal fake runner (no broker, no DB, no ticks):
the fake ExecutionService records the kwargs the coordinator sends, so we can
assert the trade INSTRUMENT (option_type) and trade ENTRY PRICE, and — the
Option-A invariant (audit v2.1 §9) — that the Pine decision anchors
(strike.ep / epLong) ALWAYS stay on the combined synthetic price.

I1 golden gate: BOTH / no opening_mode ⇒ byte-identical kwargs to pre-feature
behavior (option_type=STR, price=strike.close, anchors=strike.close).
"""

import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.strategy.entry_coordinator import EntryCoordinator  # noqa: E402
from app.strategy.config import StrategyConfig  # noqa: E402
from app.strategy.signal_engine import SignalResult  # noqa: E402
from app.strategy.strike_state import StrikeState  # noqa: E402
from app.strategy.types import (  # noqa: E402
    IndexType,
    OptionType,
    StrikeLabel,
    TradeSource,
)

IST = ZoneInfo("Asia/Kolkata")
# A valid trading-session moment (Wednesday 10:00 IST).
SESSION_TIME = datetime(2026, 7, 22, 10, 0, 0, tzinfo=IST)


class _FakeExecutionService:
    def __init__(self):
        self.calls: list[dict] = []

    async def execute_entry(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(accepted=True, order_id="T1", raw={})


def _fake_runner(strike: StrikeState, config: StrategyConfig):
    return SimpleNamespace(
        _runtime_config_scope_valid=True,
        strikes={StrikeLabel.S3: strike},
        config=config,
        execution_service=_FakeExecutionService(),
        index_name="NIFTY",
        _calc_mode_str=lambda indicators: "TREND",
        _calc_regime_str=lambda close, day_open, ce_gain, pe_gain: "BULL",
        _calc_trade_type=lambda close, day_open, ce_gain, pe_gain, mode, chop: "Sell Str",
    )


def _strike(close=380.0, ce=200.0, pe=180.0) -> StrikeState:
    # StrikeState defines a custom __init__(label) (strike_state.py L188) that
    # overrides the dataclass constructor — construct then assign.
    s = StrikeState(StrikeLabel.S3)
    s.strike_price = 24450.0
    s.close = close
    s.ce_close = ce
    s.pe_close = pe
    return s


def _config() -> StrategyConfig:
    cfg = StrategyConfig(index=IndexType.NIFTY)
    cfg.long.enabled = False
    return cfg


def _sell_signal() -> SignalResult:
    return SignalResult(buy=False, sell=True, trig="NEW")


async def _run_entry(runner, **kw):
    await EntryCoordinator(runner)._execute_entry(
        StrikeLabel.S3, _sell_signal(), TradeSource.LIVE, SESSION_TIME, None, **kw
    )
    return runner.execution_service.calls


# ── I1 golden gate ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_both_mode_golden():
    """BOTH mode: option_type STR, trade price == strike.close, anchor == strike.close."""
    strike = _strike()
    runner = _fake_runner(strike, _config())
    calls = await _run_entry(runner, opening_mode="BOTH")
    assert len(calls) == 1
    assert calls[0]["option_type"] is OptionType.STR
    assert calls[0]["effective_price"] == 380.0
    assert strike.ep == 380.0  # Pine anchor on the combined series


@pytest.mark.asyncio
async def test_normal_entry_no_mode_is_str():
    """Non-opening entries (opening_mode=None): STR at strike.close — I2."""
    strike = _strike()
    runner = _fake_runner(strike, _config())
    calls = await _run_entry(runner)  # no opening_mode at all
    assert calls[0]["option_type"] is OptionType.STR
    assert calls[0]["effective_price"] == 380.0
    assert strike.ep == 380.0


# ── Single-leg opening entry ───────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,opt,leg_px", [("CE_ONLY", OptionType.CE, 200.0), ("PE_ONLY", OptionType.PE, 180.0)]
)
async def test_opening_entry_instrument(mode, opt, leg_px):
    """CE/PE opening entry: trade priced at the leg; ep anchor stays combined."""
    strike = _strike()
    runner = _fake_runner(strike, _config())
    calls = await _run_entry(runner, opening_mode=mode)
    assert calls[0]["option_type"] is opt
    assert calls[0]["effective_price"] == leg_px
    # THE Option-A invariant: decision anchor untouched by leg selection.
    assert strike.ep == 380.0


@pytest.mark.asyncio
async def test_opening_trade_price_override():
    """Tick forced path passes the captured leg LTP explicitly — it wins."""
    strike = _strike()
    runner = _fake_runner(strike, _config())
    calls = await _run_entry(
        runner, opening_mode="CE_ONLY",
        opening_trade_price=201.35,
        override_entry_price=381.0,   # combined anchor from the tick path
        is_forced_entry=True,
    )
    assert calls[0]["option_type"] is OptionType.CE
    assert calls[0]["effective_price"] == 201.35
    assert strike.ep == 381.0  # anchor = combined override, not the leg price


@pytest.mark.asyncio
async def test_leg_price_unavailable_blocks():
    """Missing leg price → fail-closed: no adapter call, no state mutation."""
    strike = _strike(ce=None)
    runner = _fake_runner(strike, _config())
    calls = await _run_entry(runner, opening_mode="CE_ONLY")
    assert calls == []           # never reached the execution boundary
    assert strike.lSig == 0      # no strike-state mutation
    assert strike.ep is None


@pytest.mark.asyncio
async def test_ignore_logic_disabled_mode_inert():
    """openingTradeMode set but no opening context (mode not passed by caller):
    behavior is STR — callers only pass opening_mode on *_entry_ignore_logic."""
    cfg = _config()
    cfg.short.opening_trade_mode = "CE_ONLY"   # configured…
    strike = _strike()
    runner = _fake_runner(strike, cfg)
    calls = await _run_entry(runner)           # …but a normal signal entry
    assert calls[0]["option_type"] is OptionType.STR
    assert calls[0]["effective_price"] == 380.0


# ── select_leg_ltp integration shape used by the tick path ─────────────────


def test_forced_entry_price_selection():
    from app.strategy.config import opening_option_type
    from app.strategy.leg_pricing import select_leg_ltp

    ce_ltp, pe_ltp = 200.55, 180.45
    # BOTH: the service keeps its pre-feature inline sum — resolver must agree.
    assert select_leg_ltp(opening_option_type("BOTH"), ce_ltp, pe_ltp) == pytest.approx(381.0)
    assert select_leg_ltp(opening_option_type("CE_ONLY"), ce_ltp, pe_ltp) == 200.55
    assert select_leg_ltp(opening_option_type("PE_ONLY"), ce_ltp, pe_ltp) == 180.45
    # Missing leg → None (service converts to BLOCKED_LEG_PRICE_UNAVAILABLE).
    assert select_leg_ltp(opening_option_type("PE_ONLY"), ce_ltp, None) is None
