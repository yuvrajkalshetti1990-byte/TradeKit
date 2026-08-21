"""Stale quotes must NEVER define an intra-bar extreme (2026-08-21 production RCA).

WHAT HAPPENED (S3 24300 CE, LIVE, 1 lot):

    09:15:00  TICK_FIRST_QUOTE_RECEIVED | S3 | ltp=185.65   <- seeded the extremes
    09:15:00  TICK_GATE_BLOCK | S3 | ce_age=299.36 | pe_age=299.36 | block_sec=60
                                                            <- that quote was 5 MIN STALE
    09:15:02  TICK_GATE_CLEAR — fresh ticks; ENTER at epLong=100.25
    09:15:08  EXIT reason=FIXED_SL      (stop 20 pts -> trigger 80.25)
    09:15:09  filled 98.95              (the real market was ~99, never ~80)

The running-extreme block sat ABOVE the tick-freshness gate, so a quote the gate was
about to REJECT still latched into ce_tick_low. The gate then froze that tick and
`continue`d — but the poisoned low was already stored, and extremes reset only on a new
bar. The next fresh tick evaluated `r_low <= epLong - fixed_sl` against a price this
session never printed. The exit priced off the REAL LTP, which is why the fill (98.95)
contradicts the trigger (<=80.25).

Blast radius was NOT single-leg: the combined STR pair is latched by the same block, and
a stale HIGH trips fixed targets the same way. Worst exposure is the 09:15 market-open
forced entry, which opens inside the first bar.

FIX: the block moved BELOW the gate. Only quotes that pass freshness may define an
extreme. Display LTP still updates from stale quotes (flagged tick_stale for the UI).
"""
from __future__ import annotations

import ast
import pathlib
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.strategy.leg_pricing import resolve_risk_ohlc
from app.strategy.strike_state import StrikeState
from app.strategy.tick_processor import TickProcessor
from app.strategy.types import StrikeLabel

_IST = ZoneInfo("Asia/Kolkata")

# Production numbers from the incident.
STALE_CE, STALE_PE = 79.00, 106.65      # 5-minute-old pre-market snapshot (sum 185.65)
FRESH_CE, FRESH_PE = 100.25, 71.00      # the real 09:15 session ticks
EP_LONG, FIXED_SL = 100.25, 20.0        # -> stop triggers at 80.25; STALE_CE is below it


def _syms(price: float) -> tuple[str, str]:
    from app.strategy.data_engine import build_fyers_symbol
    return (build_fyers_symbol("NIFTY", price, "CE", 26, 8, 26),
            build_fyers_symbol("NIFTY", price, "PE", 26, 8, 26))


def _runner(*, fresh: bool, price: float = 24300.0):
    """Minimal runner stub. The strike is FLAT, so the exit engines are skipped and
    _tick_update exercises exactly the gate -> extremes region under test."""
    ce, pe = _syms(price)
    now = datetime.now(_IST)
    age = timedelta(seconds=2 if fresh else 299)   # 299s = the observed staleness
    strike = StrikeState(StrikeLabel.S3)
    strike.strike_price = price

    r = SimpleNamespace()
    r.strikes = {StrikeLabel.S3: strike}
    r.config = SimpleNamespace(
        index=SimpleNamespace(value="NIFTY"), expiry_yy=26, expiry_mm=8, expiry_dd=26,
        short=SimpleNamespace(fixed_sl=0.0, fixed_target=0.0),
        long=SimpleNamespace(fixed_sl=FIXED_SL, fixed_target=0.0),
        mtm=SimpleNamespace(**{k: SimpleNamespace(enabled=False)
                               for k in ("account", "strategy", "manual")}),
    )
    r._market_data_armed = True
    r._ws = None
    r._ws_last_error = None
    r._ws_subscribed_symbols = [ce, pe]
    r._tick_received_at_cache = {ce: now - age, pe: now - age}
    r._ltt_cache, r._vol_cache = {}, {}
    r._strike_buffers = {StrikeLabel.S3: []}
    r._prov_anchor_logged = set()
    r._tick_gate_state = {}
    r._time_exit_latencies = {}
    r._index_config = SimpleNamespace(lot_size=65)
    r.mtm_trusted = True
    r._mtm_halted = {}
    r._moe_runtime = None
    r._time_exit_fired = set()
    r.index_name = "NIFTY"
    r.day_reset = False
    r.state = SimpleNamespace(
        active_trades=[],
        daily=SimpleNamespace(date=None, floating_pnl=0.0),
        account=SimpleNamespace(floating_pnl=0.0))
    r._get_strike_config = lambda lbl: SimpleNamespace(enabled=True)
    r._build_bar_data = lambda s, l: SimpleNamespace(ema=0.0, vwma=0.0, vwap=0.0, adx=0.0)

    async def _noop(*a, **k):
        return None
    r._evaluate_mtm = _noop
    r._evaluate_row_risk_controls = _noop
    r._execute_exit = _noop

    from app.strategy.strategy_runner import StrategyRunner
    for name in ("_tick_age", "_sym_tick_fresh", "_global_trading_blocked",
                 "tick_feed_status", "_strike_tick_fresh", "_trading_frozen_for"):
        setattr(r, name, getattr(StrategyRunner, name).__get__(r))
    return r, strike, {ce: 0.0, pe: 0.0}


def _ltp_map(price, ce_v, pe_v):
    ce, pe = _syms(price)
    return {ce: ce_v, pe: pe_v}


def _extremes(s: StrikeState) -> dict:
    return {"tick_high": s.tick_high, "tick_low": s.tick_low,
            "ce_tick_high": s.ce_tick_high, "ce_tick_low": s.ce_tick_low,
            "pe_tick_high": s.pe_tick_high, "pe_tick_low": s.pe_tick_low}


# ── The stale tick must leave every extreme untouched ────────────────────────
@pytest.mark.asyncio
async def test_a_stale_quote_sets_no_extreme_at_all():
    r, strike, _ = _runner(fresh=False)
    await TickProcessor(r)._tick_update(_ltp_map(24300.0, STALE_CE, STALE_PE))

    assert _extremes(strike) == {k: None for k in _extremes(strike)}, \
        "a quote the freshness gate rejects must never define an intra-bar extreme"
    assert strike.tick_stale is True


@pytest.mark.asyncio
async def test_stale_then_fresh_the_extremes_hold_only_the_fresh_prices():
    """The exact production sequence: stale seed, then the real session tick."""
    r, strike, _ = _runner(fresh=False)
    tp = TickProcessor(r)
    await tp._tick_update(_ltp_map(24300.0, STALE_CE, STALE_PE))
    assert strike.ce_tick_low is None, "stale tick leaked into ce_tick_low"

    ce, pe = _syms(24300.0)
    fresh_now = datetime.now(_IST) - timedelta(seconds=2)
    r._tick_received_at_cache = {ce: fresh_now, pe: fresh_now}
    await tp._tick_update(_ltp_map(24300.0, FRESH_CE, FRESH_PE))

    assert strike.ce_tick_low == FRESH_CE and strike.ce_tick_high == FRESH_CE
    assert strike.pe_tick_low == FRESH_PE and strike.pe_tick_high == FRESH_PE
    assert strike.tick_low == round(FRESH_CE + FRESH_PE, 2)
    assert strike.tick_high == round(FRESH_CE + FRESH_PE, 2)
    assert strike.ce_tick_low > EP_LONG - FIXED_SL, \
        "the stale low was BELOW the stop trigger — this is the incident"


# ── The risk series the exit engine reads, per shape ─────────────────────────
@pytest.mark.asyncio
@pytest.mark.parametrize("shape,expect_low", [
    ("STR", round(FRESH_CE + FRESH_PE, 2)), ("CE", FRESH_CE), ("PE", FRESH_PE)])
async def test_risk_ohlc_never_sees_the_stale_price(shape, expect_low):
    r, strike, _ = _runner(fresh=False)
    tp = TickProcessor(r)
    await tp._tick_update(_ltp_map(24300.0, STALE_CE, STALE_PE))
    ce, pe = _syms(24300.0)
    fresh_now = datetime.now(_IST) - timedelta(seconds=2)
    r._tick_received_at_cache = {ce: fresh_now, pe: fresh_now}
    await tp._tick_update(_ltp_map(24300.0, FRESH_CE, FRESH_PE))

    combined = round(FRESH_CE + FRESH_PE, 2)
    _, r_high, r_low = resolve_risk_ohlc(
        shape,
        combined=(combined, strike.tick_high or combined, strike.tick_low or combined),
        ce=(FRESH_CE, strike.ce_tick_high or FRESH_CE, strike.ce_tick_low or FRESH_CE),
        pe=(FRESH_PE, strike.pe_tick_high or FRESH_PE, strike.pe_tick_low or FRESH_PE))
    assert r_low == expect_low and r_high == expect_low
    assert r_low != STALE_CE and r_low != STALE_PE


@pytest.mark.asyncio
async def test_the_incident_stop_no_longer_fires():
    """End to end on the failing condition: cond_sl = r_low <= epLong - fixed_sl."""
    r, strike, _ = _runner(fresh=False)
    tp = TickProcessor(r)
    await tp._tick_update(_ltp_map(24300.0, STALE_CE, STALE_PE))
    ce, pe = _syms(24300.0)
    fresh_now = datetime.now(_IST) - timedelta(seconds=2)
    r._tick_received_at_cache = {ce: fresh_now, pe: fresh_now}
    await tp._tick_update(_ltp_map(24300.0, FRESH_CE, FRESH_PE))

    _, _, r_low = resolve_risk_ohlc(
        "CE",
        combined=(0.0, 0.0, 0.0),
        ce=(FRESH_CE, strike.ce_tick_high, strike.ce_tick_low),
        pe=(FRESH_PE, strike.pe_tick_high, strike.pe_tick_low))
    assert not (r_low <= EP_LONG - FIXED_SL), \
        f"FIXED_SL would fire on r_low={r_low} vs trigger {EP_LONG - FIXED_SL}"
    # ... and the poisoned value WOULD have fired it — proving the test has teeth.
    assert STALE_CE <= EP_LONG - FIXED_SL


# ── Display vs risk: stale still updates the shown price ─────────────────────
@pytest.mark.asyncio
async def test_display_ltp_still_updates_on_a_stale_tick():
    """Only the RISK series is protected. The UI keeps showing a price, flagged stale."""
    r, strike, _ = _runner(fresh=False)
    await TickProcessor(r)._tick_update(_ltp_map(24300.0, STALE_CE, STALE_PE))
    assert strike.ce_close == STALE_CE and strike.pe_close == STALE_PE
    assert strike.tick_stale is True
    assert strike.ce_tick_low is None


# ── Structural invariant — this is what actually regressed ───────────────────
def test_extreme_updates_are_structurally_below_the_freshness_gate():
    """AST: every intra-bar extreme assignment must live AFTER the gate's `continue`,
    so no future edit can reintroduce a stale-seeded extreme."""
    src = pathlib.Path("app/strategy/tick_processor.py").read_text(encoding="utf-8")
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "_tick_update")

    gate = next(n for n in ast.walk(fn) if isinstance(n, ast.If)
                and "TICK_GATE_BLOCK" in ast.dump(n))
    gate_end = max(getattr(x, "lineno", 0) for x in ast.walk(gate))

    fields = {"tick_high", "tick_low", "ce_tick_high", "ce_tick_low",
              "pe_tick_high", "pe_tick_low"}
    writes = [t.lineno for n in ast.walk(fn) if isinstance(n, ast.Assign)
              for t in n.targets
              if isinstance(t, ast.Attribute) and t.attr in fields
              and isinstance(t.value, ast.Name) and t.value.id == "strike"]
    assert writes, "no extreme assignments found — re-verify this guard"
    assert min(writes) > gate_end, (
        f"an extreme is assigned at line {min(writes)}, at/above the freshness gate "
        f"ending {gate_end} — stale quotes can poison the risk series again")
