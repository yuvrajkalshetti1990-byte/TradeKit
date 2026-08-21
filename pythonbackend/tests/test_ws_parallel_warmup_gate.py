"""WS-parallel-with-backfill warmup gate (TickProcessor).

During warmup (is_ready_for_market=False) the WS runs for FAST PRICE DISPLAY ONLY: the
tick loop must update the live-price fields (close/ce_close/pe_close) but must NOT write
the daily_reset-managed state (session-tick validity, tick_high/low) or evaluate any
entry/exit — so the late daily_reset inside the backfill can never wipe fresh tick state
and no trading runs before indicators are ready. Once is_ready_for_market flips True, full
tick-authority processing resumes.
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.strategy.strategy_runner as runner_mod  # noqa: E402
import app.strategy.tick_processor as tp_mod  # noqa: E402
from app.strategy.strategy_runner import StrategyRunner  # noqa: E402
from app.strategy.data_engine import build_fyers_symbol  # noqa: E402
from app.strategy.strike_state import StrikeState  # noqa: E402
from app.strategy.types import StrikeLabel  # noqa: E402

MARKET_TZ = ZoneInfo("Asia/Kolkata")
_K = 24000.0
_EXP = {"yy": 26, "mm": 6, "dd": 26}


def _syms():
    return (build_fyers_symbol("NIFTY", _K, "CE", _EXP["yy"], _EXP["mm"], _EXP["dd"]),
            build_fyers_symbol("NIFTY", _K, "PE", _EXP["yy"], _EXP["mm"], _EXP["dd"]))


def _runner(monkeypatch, *, is_ready: bool) -> StrategyRunner:
    async def _noop(*a, **k):
        return None
    monkeypatch.setattr(runner_mod, "update_floating_pnl", _noop)
    monkeypatch.setattr(tp_mod, "update_floating_pnl", _noop)
    r = StrategyRunner.__new__(StrategyRunner)
    r._index_config = SimpleNamespace(lot_size=75)
    r.config = SimpleNamespace(
        index=SimpleNamespace(value="NIFTY"),
        expiry_yy=_EXP["yy"], expiry_mm=_EXP["mm"], expiry_dd=_EXP["dd"],
        short=SimpleNamespace(start_time="09:20"), long=SimpleNamespace(start_time="09:20"),
        mtm=SimpleNamespace(account=SimpleNamespace(enabled=False),
                            strategy=SimpleNamespace(enabled=False),
                            manual=SimpleNamespace(enabled=False)))
    strike = StrikeState(StrikeLabel.S3)
    strike.strike_price = _K
    strike.forced_entry_used = True
    r.strikes = {StrikeLabel.S3: strike}
    r._get_strike_config = lambda label: SimpleNamespace(enabled=True)
    r._ltp_cache, r._ltt_cache, r._vol_cache = {}, {}, {}
    r._tick_received_at_cache = {}
    r._prov_anchor_logged = set()
    r._ws_subscribed_symbols = []
    r._ws = None
    r._ws_last_error = None
    r._finalized_ohlc = {}
    r._strike_buffers = {StrikeLabel.S3: []}
    r._time_exit_latencies = {}
    r._time_exit_fired = set()
    r._market_data_armed = True
    r._mtm_halted = {}
    r._build_bar_data = lambda strike, label: SimpleNamespace(ema=0.0, vwap=0.0, vwma=0.0)

    async def _noop_row_risk(now):
        return None
    r._evaluate_row_risk_controls = _noop_row_risk
    r.state = SimpleNamespace(
        daily=SimpleNamespace(date=datetime.now(MARKET_TZ).strftime("%Y-%m-%d")),
        active_trades=[], is_ready_for_market=is_ready)
    # Seed a VALID today-session CE+PE tick (would set session-tick valid if not gated).
    ce, pe = _syms()
    so = datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=0, microsecond=0).timestamp()
    r._ltp_cache[ce] = 200.0
    r._ltp_cache[pe] = 100.0
    r._ltt_cache[ce] = int(so + 30)
    r._ltt_cache[pe] = int(so + 30)
    r._vol_cache[ce] = 1000
    r._vol_cache[pe] = 1000
    # Tick-ARRIVAL timestamps. These tests are about the WARMUP gate (is_ready), not the
    # tick-freshness gate — but since the 2026-08-21 fix the intra-bar extremes are
    # written BELOW the freshness gate, so a harness with no arrival times reads as
    # stale and legitimately writes no extremes. Seeding fresh arrivals keeps these
    # tests asserting what they mean (warmup gating) instead of depending on a stale
    # quote reaching the risk series.
    _recv = datetime.now(MARKET_TZ)
    r._tick_received_at_cache[ce] = _recv
    r._tick_received_at_cache[pe] = _recv
    r._ws_subscribed_symbols = [ce, pe]
    return r, strike


@pytest.mark.asyncio
async def test_warmup_updates_live_prices_but_gates_session_and_tick_hl(monkeypatch):
    """is_ready=False: live prices update; session-tick + tick_high/low are NOT written."""
    r, strike = _runner(monkeypatch, is_ready=False)
    await r._tick_update(r._ltp_cache)
    # Live prices populated (fast display).
    assert strike.ce_close == 200.0 and strike.pe_close == 100.0 and strike.close == 300.0
    # daily_reset-managed / tick-authority state NOT touched during warmup.
    assert strike.ce_session_tick_valid is False
    assert strike.pe_session_tick_valid is False
    assert strike.tick_high is None and strike.tick_low is None
    assert strike.ce_first_session_ltp is None


@pytest.mark.asyncio
async def test_ready_runs_full_tick_authority(monkeypatch):
    """is_ready=True: same tick now also sets session-tick validity + tick_high/low."""
    r, strike = _runner(monkeypatch, is_ready=True)
    await r._tick_update(r._ltp_cache)
    assert strike.ce_close == 200.0 and strike.close == 300.0        # prices too
    assert strike.ce_session_tick_valid is True                     # gate open now
    assert strike.pe_session_tick_valid is True
    assert strike.tick_high == 300.0 and strike.tick_low == 300.0   # tick H/L written


@pytest.mark.asyncio
async def test_missing_is_ready_defaults_to_ready(monkeypatch):
    """A state stub without is_ready_for_market is treated as ready (getattr default True)
    — preserves existing tick-path tests / behavior."""
    r, strike = _runner(monkeypatch, is_ready=True)
    delattr(r.state, "is_ready_for_market")
    await r._tick_update(r._ltp_cache)
    assert strike.ce_session_tick_valid is True   # full processing, not gated
