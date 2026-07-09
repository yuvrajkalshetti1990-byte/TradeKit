"""Actual 09:15 Day Open ACQUISITION behavior (not just the reliability flag).

Session 20 scope ("day_open determinism fix"): the live 09:15 first-session tick is
non-deterministic across environments (each env receives a different first print),
so it is DEMOTED to provisional/display-only and is never authoritative. The Fyers
exchange-published open_price (BROKER_OPTION_OPEN_0915) is deterministic across all
subscribers and becomes the trusted PRIMARY anchor at ~09:15:00. These tests drive
the REAL acquisition methods on the runner — they prove VALUE/source/confirmation
behavior, not only serialization.

Companion: tests/test_day_open_reliability.py (serialization-only, still valid).

Authority order proven here (highest first):
  1. BROKER_OPTION_OPEN_0915      — deterministic exchange open_price; confirmed at
                                    ~09:15:00 (no finalized candle yet), or when it
                                    corroborates the finalized candle within tolerance
  2. FINALIZED_CANDLE_0915        — validates/corrects broker open (>1.0 divergence)
  3. REST_CANDLE_0915             — fallback that confirms a provisional tick value
  4. LIVE_TICK_0915_PROVISIONAL   — shown immediately, confirmed=False, NEVER authoritative
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.models.fyers_model as fyers_model  # noqa: E402
import app.strategy.strategy_runner as runner_mod  # noqa: E402
from app.strategy.strategy_runner import StrategyRunner, MARKET_TZ  # noqa: E402
from app.strategy.strike_state import StrikeState  # noqa: E402
from app.strategy.types import StrikeLabel  # noqa: E402
from app.strategy.data_engine import build_fyers_symbol  # noqa: E402

_IST = ZoneInfo("Asia/Kolkata")
_EXP = dict(yy=26, mm=6, dd=23)            # weekly NIFTY expiry used for symbol keys
_K = 23900.0


@pytest.fixture(autouse=True)
def _stub_save_strike_state(monkeypatch):
    """LIVE-23: confirmed acquisitions now persist immediately via
    db.models.save_strike_state. Stub it — these tests assert acquisition/authority
    behavior only; persistence ownership is proven in
    tests/test_live23_day_open_persistence.py."""
    import db.models as db_models

    async def _noop_save(strike_price, state_dict, date_str=""):
        return None
    monkeypatch.setattr(db_models, "save_strike_state", _noop_save)


def _syms() -> tuple[str, str]:
    ce = build_fyers_symbol("NIFTY", _K, "CE", _EXP["yy"], _EXP["mm"], _EXP["dd"])
    pe = build_fyers_symbol("NIFTY", _K, "PE", _EXP["yy"], _EXP["mm"], _EXP["dd"])
    return ce, pe


def _bare_runner(monkeypatch) -> StrategyRunner:
    """A runner with only the attributes the acquisition paths touch (no __init__,
    no broker adapters, no network)."""
    # Tick tail persists floating P&L (DB write) — neutralize it (no active trades).
    async def _noop_pnl(*a, **k):
        return None
    monkeypatch.setattr(runner_mod, "update_floating_pnl", _noop_pnl)
    import app.strategy.tick_processor as _tp_mod
    monkeypatch.setattr(_tp_mod, "update_floating_pnl", _noop_pnl)  # Phase 7: tick path consumes it here
    r = StrategyRunner.__new__(StrategyRunner)
    r._index_config = SimpleNamespace(lot_size=75)
    r.config = SimpleNamespace(
        index=SimpleNamespace(value="NIFTY"),
        expiry_yy=_EXP["yy"], expiry_mm=_EXP["mm"], expiry_dd=_EXP["dd"],
        short=SimpleNamespace(start_time="09:20"),
        long=SimpleNamespace(start_time="09:20"),
        mtm=SimpleNamespace(
            account=SimpleNamespace(enabled=False),
            strategy=SimpleNamespace(enabled=False),
            manual=SimpleNamespace(enabled=False),
        ),
    )
    strike = StrikeState(StrikeLabel.S3)
    strike.strike_price = _K
    r.strikes = {StrikeLabel.S3: strike}
    r._get_strike_config = lambda label: SimpleNamespace(enabled=True)
    r._ltp_cache, r._ltt_cache, r._vol_cache = {}, {}, {}
    r._tick_received_at_cache = {}
    r._prov_anchor_logged = set()
    # Phase 1 tick-freshness gate needs these; _ws=None + empty subs → all_stale=False
    # so _global_trading_blocked() returns False (no subs → nothing can be stale).
    r._ws_subscribed_symbols = []
    r._ws = None
    r._ws_last_error = None
    r._finalized_ohlc = {}
    r._market_data_armed = True
    r._mtm_halted = {}
    r.state = SimpleNamespace(
        daily=SimpleNamespace(date=datetime.now(MARKET_TZ).strftime("%Y-%m-%d")),
        active_trades=[],
    )
    # Tail of _tick_update calls _build_bar_data + exit/entry; keep the strike FLAT and
    # forced_entry_used=True so exits + entry are skipped, and stub the bar builder.
    strike.forced_entry_used = True
    r._build_bar_data = lambda strike, label: SimpleNamespace(ema=0.0, vwap=0.0, vwma=0.0)

    # Post-loop tail (after the day_open capture under test): per-row PAPER risk eval
    # reads the DB — stub it. MTM eval is gated off via config.mtm (all disabled).
    async def _noop_row_risk(now):
        return None
    r._evaluate_row_risk_controls = _noop_row_risk
    return r


def _seed_tick(r: StrategyRunner, *, ce_off: float, pe_off: float,
               ce_ltp: float = 223.4, pe_ltp: float = 109.95) -> None:
    """Seed CE/PE LTP+ltt+vol caches. Offsets are seconds after today's 09:15:00 IST."""
    ce_sym, pe_sym = _syms()
    so = datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=0, microsecond=0).timestamp()
    r._ltp_cache[ce_sym] = ce_ltp
    r._ltp_cache[pe_sym] = pe_ltp
    r._ltt_cache[ce_sym] = int(so + ce_off)
    r._ltt_cache[pe_sym] = int(so + pe_off)
    r._vol_cache[ce_sym] = 1000
    r._vol_cache[pe_sym] = 1000


# ── LIVE TICK acquisition (req 1, 2, 3) ──────────────────────────────────────

@pytest.mark.asyncio
async def test_live_tick_both_legs_in_window_provisional_only(monkeypatch):
    """Session 20 (day_open determinism fix): a live first-session tick is PROVISIONAL /
    display-only and is NEVER authoritative — even with both legs inside the 60s window.
    Each environment receives a different first tick, so a confirmed tick anchor made
    day_open non-deterministic across environments. The tick now only seeds a SHOWN
    value (confirmed=False) until the deterministic BROKER_OPTION_OPEN_0915 (or
    REST/finalized) confirms it."""
    r = _bare_runner(monkeypatch)
    _seed_tick(r, ce_off=2, pe_off=8)
    await r._tick_update(r._ltp_cache)
    s = r.strikes[StrikeLabel.S3]
    assert s.day_open == round(223.4 + 109.95, 2)            # value shown immediately
    assert s.day_open_source == "LIVE_TICK_0915_PROVISIONAL"  # never authoritative
    assert s.day_open_confirmed is False
    assert s.ce_day_open == 223.4 and s.pe_day_open == 109.95


@pytest.mark.asyncio
async def test_live_tick_ce_set_independently_when_pe_late(monkeypatch):
    """PE first trade is at +90s (outside window). CE (@2s) day_open is still set
    per-leg; combined day_open stays None (not fabricated) — honest unavailable."""
    r = _bare_runner(monkeypatch)
    _seed_tick(r, ce_off=2, pe_off=90)
    await r._tick_update(r._ltp_cache)
    s = r.strikes[StrikeLabel.S3]
    assert s.ce_day_open == 223.4          # valid CE leg captured
    assert s.pe_day_open is None            # late PE not captured
    assert s.day_open is None               # combined not fabricated
    assert s.day_open_confirmed is False


@pytest.mark.asyncio
async def test_live_tick_pe_set_independently_when_ce_late(monkeypatch):
    """Symmetric: PE (@3s) captured, late CE (@120s) blocked, combined withheld."""
    r = _bare_runner(monkeypatch)
    _seed_tick(r, ce_off=120, pe_off=3)
    await r._tick_update(r._ltp_cache)
    s = r.strikes[StrikeLabel.S3]
    assert s.pe_day_open == 109.95
    assert s.ce_day_open is None
    assert s.day_open is None
    assert s.day_open_confirmed is False


@pytest.mark.asyncio
async def test_mid_session_restart_does_not_fabricate_0915_open(monkeypatch):
    """RESTART SAFETY (the #8 revert cause): on a mid-session restart the first
    session ticks carry an ltt far past 09:15 (e.g. 14:56). The bounded window must
    REJECT them — never stamp a late price as the 09:15 open."""
    r = _bare_runner(monkeypatch)
    _seed_tick(r, ce_off=20000, pe_off=20000)   # ~05:33 after open ≈ 14:48 IST
    await r._tick_update(r._ltp_cache)
    s = r.strikes[StrikeLabel.S3]
    assert s.day_open is None
    assert s.ce_day_open is None and s.pe_day_open is None
    assert s.day_open_confirmed is False


@pytest.mark.asyncio
async def test_confirmed_live_tick_not_reacquired(monkeypatch):
    """Once a live tick anchor is confirmed, the tick block (gated on day_open is
    None) is a no-op even if later ticks arrive."""
    r = _bare_runner(monkeypatch)
    s = r.strikes[StrikeLabel.S3]
    s.day_open, s.ce_day_open, s.pe_day_open = 333.35, 223.4, 109.95
    s.day_open_source, s.day_open_confirmed = "LIVE_TICK_0915_CONFIRMED", True
    _seed_tick(r, ce_off=2, pe_off=2, ce_ltp=999.0, pe_ltp=999.0)  # different prices
    await r._tick_update(r._ltp_cache)
    assert s.day_open == 333.35            # untouched
    assert s.day_open_source == "LIVE_TICK_0915_CONFIRMED"


# ── BROKER OPEN corroboration (req 4, 5, 6) ──────────────────────────────────

def _mock_quotes(monkeypatch, ce_open: float, pe_open: float):
    ce_sym, pe_sym = _syms()

    def _fake(symbols, use_cache):  # signature: fetch_quotes(symbols, use_cache)
        return {"s": "ok", "d": [
            {"n": ce_sym, "v": {"open_price": ce_open, "volume": 5000}},
            {"n": pe_sym, "v": {"open_price": pe_open, "volume": 5000}},
        ]}
    monkeypatch.setattr(fyers_model, "fetch_quotes", _fake)


def _set_finalized(r: StrategyRunner, open_val: float, ce_open: float, pe_open: float):
    iso = datetime.now(MARKET_TZ).strftime("%Y-%m-%d") + "T09:15:00+05:30"
    r._finalized_ohlc[(StrikeLabel.S3, iso)] = {"open": open_val, "ce_open": ce_open, "pe_open": pe_open}


@pytest.mark.asyncio
async def test_broker_open_no_finalized_candle_yet_provisional(monkeypatch):
    """LIVE-13 follow-up (reverses Session-20 broker-primary): with NO finalized 09:15
    candle yet — the normal ~09:15:00 case — the broker exchange open_price is shown for
    observability ONLY and is NOT trusted as confirmed. The 09:15 1-min candle is the
    single source allowed to CONFIRM during the acquisition window; it overwrites this
    provisional value as soon as Fyers serves the bar. confirmed=True is reached only via
    the candle path or the existing finalized-candle recovery (corroboration)."""
    r = _bare_runner(monkeypatch)
    _mock_quotes(monkeypatch, ce_open=223.4, pe_open=109.95)
    now = datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=30)
    await r._acquire_broker_option_open(now)
    s = r.strikes[StrikeLabel.S3]
    assert s.day_open == round(223.4 + 109.95, 2)      # VALUE present (display only)
    assert s.day_open_source == "BROKER_OPTION_OPEN_0915_PROVISIONAL"
    assert s.day_open_confirmed is False


@pytest.mark.asyncio
async def test_broker_open_corroborated_by_finalized_candle_confirmed(monkeypatch):
    """Today's real case: broker open == finalized 09:15 candle open → confirmed=True."""
    r = _bare_runner(monkeypatch)
    _set_finalized(r, open_val=333.35, ce_open=223.4, pe_open=109.95)
    _mock_quotes(monkeypatch, ce_open=223.4, pe_open=109.95)
    now = datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=30)
    await r._acquire_broker_option_open(now)
    s = r.strikes[StrikeLabel.S3]
    assert s.day_open == 333.35
    assert s.day_open_source == "BROKER_OPTION_OPEN_0915"
    assert s.day_open_confirmed is True


@pytest.mark.asyncio
async def test_broker_open_divergent_from_candle_not_confirmed(monkeypatch):
    """Broker open diverges from the independent finalized candle (>1.0) → broker
    value is suspect → confirmed=False (req 5/6: not final truth uncorroborated)."""
    r = _bare_runner(monkeypatch)
    _set_finalized(r, open_val=333.35, ce_open=223.4, pe_open=109.95)
    _mock_quotes(monkeypatch, ce_open=250.0, pe_open=120.0)  # 370.0 vs 333.35
    now = datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=30)
    await r._acquire_broker_option_open(now)
    s = r.strikes[StrikeLabel.S3]
    assert s.day_open == 370.0
    assert s.day_open_confirmed is False


@pytest.mark.asyncio
async def test_broker_skips_confirmed_live_tick(monkeypatch):
    """Broker acquirer must NEVER overwrite a confirmed live-tick anchor."""
    r = _bare_runner(monkeypatch)
    s = r.strikes[StrikeLabel.S3]
    s.day_open, s.ce_day_open, s.pe_day_open = 333.35, 223.4, 109.95
    s.day_open_source, s.day_open_confirmed = "LIVE_TICK_0915_CONFIRMED", True
    _mock_quotes(monkeypatch, ce_open=999.0, pe_open=999.0)
    now = datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=30)
    await r._acquire_broker_option_open(now)
    assert s.day_open == 333.35
    assert s.day_open_source == "LIVE_TICK_0915_CONFIRMED"


# ── Session-21: early 09:15 1-min candle-open acquisition (PRIMARY) ──────────
@pytest.mark.asyncio
async def test_candle_0915_open_seeds_confirmed(monkeypatch):
    """The 1-min 09:15 candle OPEN (CE+PE) seeds day_open as REST_CANDLE_0915,
    confirmed=True, within the early window — the correct + deterministic source."""
    r = _bare_runner(monkeypatch)

    async def _mock_hist(sym, resolution="1", range_from=None, range_to=None):
        leg = 182.0 if "CE" in sym else 155.0     # CE=182, PE=155 → straddle 337.0
        return [{"date": f"{range_from}T09:15:00+05:30", "open": leg,
                 "high": leg, "low": leg, "close": leg, "volume": 1000}]
    monkeypatch.setattr("app.models.fyers_model.fetch_symbol_history", _mock_hist)

    now = datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=5, microsecond=0)
    await r._acquire_candle_0915_open(now)
    s = r.strikes[StrikeLabel.S3]
    assert s.ce_day_open == 182.0 and s.pe_day_open == 155.0
    assert s.day_open == 337.0
    assert s.day_open_source == "REST_CANDLE_0915"
    assert s.day_open_confirmed is True
    assert s.day_open_mismatch is False


@pytest.mark.asyncio
async def test_candle_0915_open_pending_when_bar_not_served(monkeypatch):
    """If Fyers has not served the 09:15 bar yet (no 09:15:00 row), day_open stays
    unconfirmed — fail-closed, retry next sweep (never seeds a wrong value)."""
    r = _bare_runner(monkeypatch)

    async def _mock_empty(sym, resolution="1", range_from=None, range_to=None):
        return []   # bar not served yet
    monkeypatch.setattr("app.models.fyers_model.fetch_symbol_history", _mock_empty)

    now = datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=5, microsecond=0)
    await r._acquire_candle_0915_open(now)
    s = r.strikes[StrikeLabel.S3]
    assert s.day_open_confirmed is False
    assert s.day_open is None or s.day_open_source != "REST_CANDLE_0915"


@pytest.mark.asyncio
async def test_candle_0915_open_polls_from_0915_00(monkeypatch):
    """LIVE-13 follow-up: acquisition is DATA-DRIVEN, not clock-driven — the old
    `now.second < 3` head-start delay is removed. The candle is polled from 09:15:00
    onward (CE+PE fetched) so it can CONFIRM before the broker open_price locks the
    strike. (The bar simply may not be served yet this early — fail-closed retry.)"""
    r = _bare_runner(monkeypatch)
    called = {"n": 0}

    async def _mock_hist(sym, resolution="1", range_from=None, range_to=None):
        called["n"] += 1
        return []
    monkeypatch.setattr("app.models.fyers_model.fetch_symbol_history", _mock_hist)

    now = datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=1, microsecond=0)
    await r._acquire_candle_0915_open(now)
    assert called["n"] == 2          # CE + PE polled immediately (no 3s delay)
    s = r.strikes[StrikeLabel.S3]
    assert s.day_open_confirmed is False   # bar not served yet → fail-closed, retry next sweep


# ── LIVE-13 follow-up: deterministic acquisition scenarios A–D ────────────────
def _served_1min(ce: float, pe: float):
    """fetch_symbol_history mock that serves the 09:15 1-min bar (CE/PE by symbol)."""
    async def _mock(sym, resolution="1", range_from=None, range_to=None):
        leg = ce if "CE" in sym else pe
        return [{"date": f"{range_from}T09:15:00+05:30", "open": leg,
                 "high": leg, "low": leg, "close": leg, "volume": 1000}]
    return _mock


@pytest.mark.asyncio
async def test_scenarioA_broker_before_candle_provisional_then_candle_confirms(monkeypatch):
    """A. Broker quote arrives before the candle → PROVISIONAL only (confirmed=False);
    the 09:15 1-min candle later CONFIRMS and overwrites (req 1–4)."""
    r = _bare_runner(monkeypatch)
    s = r.strikes[StrikeLabel.S3]
    # 1) Broker open arrives first, no finalized candle yet → provisional/display-only.
    _mock_quotes(monkeypatch, ce_open=223.4, pe_open=109.95)
    await r._acquire_broker_option_open(
        datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=1, microsecond=0))
    assert s.day_open == round(223.4 + 109.95, 2)
    assert s.day_open_source == "BROKER_OPTION_OPEN_0915_PROVISIONAL"
    assert s.day_open_confirmed is False           # broker open never promoted on its own
    # 2) Candle becomes available → it is the confirming authority and overwrites.
    monkeypatch.setattr("app.models.fyers_model.fetch_symbol_history",
                        _served_1min(ce=182.0, pe=155.0))
    await r._acquire_candle_0915_open(
        datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=5, microsecond=0))
    assert s.day_open == 337.0                      # candle value, not the broker value
    assert s.day_open_source == "REST_CANDLE_0915"
    assert s.day_open_confirmed is True


@pytest.mark.asyncio
async def test_scenarioB_candle_immediate_confirms_and_broker_is_noop(monkeypatch):
    """B. Candle available immediately → confirmed immediately; a later broker sweep is a
    no-op (never downgrades or overwrites the confirmed candle)."""
    r = _bare_runner(monkeypatch)
    s = r.strikes[StrikeLabel.S3]
    monkeypatch.setattr("app.models.fyers_model.fetch_symbol_history",
                        _served_1min(ce=182.0, pe=155.0))
    await r._acquire_candle_0915_open(
        datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=2, microsecond=0))
    assert s.day_open == 337.0 and s.day_open_confirmed is True
    assert s.day_open_source == "REST_CANDLE_0915"
    # Broker acquirer must skip an already-confirmed strike.
    _mock_quotes(monkeypatch, ce_open=999.0, pe_open=999.0)
    await r._acquire_broker_option_open(
        datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=6, microsecond=0))
    assert s.day_open == 337.0                      # untouched
    assert s.day_open_source == "REST_CANDLE_0915"


@pytest.mark.asyncio
async def test_scenarioC_candle_delayed_retries_then_confirms(monkeypatch):
    """C. Candle delayed → polling retries; confirmation occurs immediately when the bar
    becomes available (data-driven retry, no fixed wait)."""
    r = _bare_runner(monkeypatch)
    s = r.strikes[StrikeLabel.S3]
    # Sweep 1 @ 09:15:01 — bar not served yet → unconfirmed, retry.
    async def _empty(sym, resolution="1", range_from=None, range_to=None):
        return []
    monkeypatch.setattr("app.models.fyers_model.fetch_symbol_history", _empty)
    await r._acquire_candle_0915_open(
        datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=1, microsecond=0))
    assert s.day_open_confirmed is False
    # Sweep 2 @ 09:15:06 (>2s later, past the fetch throttle) — bar served → confirms.
    monkeypatch.setattr("app.models.fyers_model.fetch_symbol_history",
                        _served_1min(ce=182.0, pe=155.0))
    await r._acquire_candle_0915_open(
        datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=6, microsecond=0))
    assert s.day_open == 337.0
    assert s.day_open_source == "REST_CANDLE_0915"
    assert s.day_open_confirmed is True


@pytest.mark.asyncio
async def test_scenarioD_candle_never_finalized_recovery_confirms_unchanged(monkeypatch):
    """D. Candle never served via the 1-min path → the EXISTING finalized-candle recovery
    confirms exactly as today (broker open corroborated by the finalized 09:15 candle).
    Proves the fallback chain is preserved — no new fallback introduced."""
    r = _bare_runner(monkeypatch)
    s = r.strikes[StrikeLabel.S3]
    # 1-min candle never served.
    async def _empty(sym, resolution="1", range_from=None, range_to=None):
        return []
    monkeypatch.setattr("app.models.fyers_model.fetch_symbol_history", _empty)
    await r._acquire_candle_0915_open(
        datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=5, microsecond=0))
    assert s.day_open_confirmed is False
    # Finalized 09:15 candle now exists AND corroborates the broker open → confirmed
    # (unchanged finalized-candle recovery / corroboration branch).
    _set_finalized(r, open_val=333.35, ce_open=223.4, pe_open=109.95)
    _mock_quotes(monkeypatch, ce_open=223.4, pe_open=109.95)
    await r._acquire_broker_option_open(
        datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=30, microsecond=0))
    assert s.day_open == 333.35
    assert s.day_open_source == "BROKER_OPTION_OPEN_0915"
    assert s.day_open_confirmed is True
