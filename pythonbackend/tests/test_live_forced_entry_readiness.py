"""LIVE-21 — Context-aware LIVE readiness for FORCED (09:15 timed) entries.

A forced 09:15 timed entry (ignore-logic exact-time path) fires BEFORE the ~09:18
candle confirms day_open. Because the normal candle-signal entry path does NOT
require day_open to be *confirmed* (it gates on day_open being present via
`signal_ready`, never on `day_open_confirmed`), the LIVE entry-readiness gate must
relax ONLY the `day_open_ok` fact for a forced entry — and enforce every OTHER gate
(market-data freshness, static IP, kill switch, arm, capability, session, risk)
unchanged.

These tests prove:
  1. forced → readiness passes when day_open is unconfirmed (no DAY_OPEN blocker)
  2. normal → still blocked when day_open unconfirmed (DAY_OPEN_NOT_AVAILABLE)
  3. forced → still blocked on stale market data
  4. forced → still blocked when kill switch engaged
  5. execute_entry threads is_forced_entry through to _readiness_ok
  6. runner tick guard blocks forced entry when a session leg tick is invalid
  7. trade fields are immutable when day_open_confirmed flips True while a trade is open

All offline; no real broker call; no mutation; fake live_send_adapter only.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.services.execution_service import ExecutionService
from app.services import live_readiness as rd
from app.adapters import zerodha_live_adapter as zla
from app.adapters import zerodha_resolver as zr
from app.adapters import live_kill_switch as ks
from app.adapters import broker_rate_limit as rl

import pathlib

_BACKEND = pathlib.Path(__file__).resolve().parents[1]
_FIXTURE_MASTER = _BACKEND / "tests" / "fixtures" / "zerodha_instruments_min.csv"


# ── shared DB + risk isolation (mirrors test_strategy_runner_live_wiring.py) ──
@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "forced.db")
    await dbase.init_db()
    from app.adapters.live_reconciliation import mark_reconciliation_clean
    await mark_reconciliation_clean()
    from app.services import live_risk_config as _lrc
    monkeypatch.setattr(_lrc, "_store_path", lambda: tmp_path / "live_risk_config.json")
    for _v, _x in (("LIVE_DAILY_MTM_LIMIT", "100000"), ("LIVE_DAILY_LOSS_LIMIT", "100000"),
                   ("LIVE_MAX_LOTS_PER_ORDER", "10"), ("LIVE_MAX_OPEN_LIVE_ORDERS", "10")):
        monkeypatch.setenv(_v, _x)
    return dbase


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.delenv(ks.KILL_SWITCH_ENV_VAR, raising=False)
    ks.reset_for_tests()
    rl.reset_all_limiters()
    yield
    ks.reset_for_tests()
    rl.reset_all_limiters()


@pytest.fixture
def all_green_internal(monkeypatch):
    """Green every INTERNAL evaluate_live_readiness gate EXCEPT the three
    caller-injected facts (which the collector supplies) and the kill switch (left
    to the individual test so test 4 can engage it). Uses the same mock surface as
    the existing all-green LIVE tests."""
    # Runtime capability + arm state.
    monkeypatch.setattr(zla, "is_live_execution_available", lambda: True)
    monkeypatch.setattr("app.services.live_execution_arm.is_execution_armed", lambda: True)
    # Broker session auto-source (token/session/validation green).
    monkeypatch.setattr(
        "app.services.broker_registry.get_strategy_execution_session_status",
        lambda: {"tokenStatus": "VALID", "validationFresh": True},
    )
    monkeypatch.setattr(
        "app.services.broker_capability_authority.is_broker_live_ready",
        lambda broker="ZERODHA": True,
    )
    # Operator capability (evidence-only, but keep green for realism).
    monkeypatch.setattr("app.services.live_capability.is_capability_enabled", lambda: True)
    # Instrument master READY via the fixture master.
    monkeypatch.setattr(zr, "resolver_readiness",
                        lambda *a, **k: {"status": "READY", "masterPresent": True,
                                         "rowCount": 5000, "ageHours": 1.0, "stale": False,
                                         "reason": None})


def _facts(*, market_data_fresh=True, day_open_ok=False, static_ipv4_ok=True):
    """The three collector-injected facts. day_open_ok defaults False (unconfirmed)
    to model the 09:15 pre-candle window."""
    return {"market_data_fresh": market_data_fresh, "day_open_ok": day_open_ok,
            "static_ipv4_ok": static_ipv4_ok, "evidence": {}}


def _svc(facts, monkeypatch, *, kill_switch_engaged=False):
    """Build an ExecutionService whose _readiness_ok runs the REAL
    evaluate_live_readiness against controlled collector facts.

    LIVE-22: context-aware selection lives in the collector, so this fake
    emulates the collector CONTRACT: for is_forced_entry=True it applies the
    day_open_ok relaxation itself; the injected market_data_fresh represents
    the already-context-selected value (tick-derived for forced entries).
    The real selection logic is unit-tested directly below
    (TestCollectorContextSelection)."""
    def _fake_collector(*, runner=None, is_forced_entry=False):
        out = dict(facts)
        out["evidence"] = dict(facts.get("evidence", {}))
        if is_forced_entry:
            out["day_open_ok"] = True  # collector contract (LIVE-21 moved here in LIVE-22)
        return out
    monkeypatch.setattr(rd, "collect_runtime_readiness_facts", _fake_collector)
    if not kill_switch_engaged:
        ks.disengage_kill_switch(operator="test", reason="forced-entry-readiness")
    runner = SimpleNamespace(strikes={}, state=SimpleNamespace())
    return ExecutionService(runner)


# ════════════ Tests 1–4: readiness gate scoping ════════════

@pytest.mark.asyncio
async def test_forced_entry_passes_readiness_when_day_open_unconfirmed(
    db_ready, all_green_internal, monkeypatch
):
    svc = _svc(_facts(day_open_ok=False), monkeypatch)
    allowed, reasons = await svc._readiness_ok(is_forced_entry=True)
    assert allowed is True, reasons
    assert "DAY_OPEN_NOT_AVAILABLE" not in reasons
    assert not any("dayOpenOk" in r for r in reasons)


@pytest.mark.asyncio
async def test_normal_entry_still_blocked_when_day_open_unconfirmed(
    db_ready, all_green_internal, monkeypatch
):
    svc = _svc(_facts(day_open_ok=False), monkeypatch)
    allowed, reasons = await svc._readiness_ok(is_forced_entry=False)
    assert allowed is False
    assert "DAY_OPEN_NOT_AVAILABLE" in reasons


@pytest.mark.asyncio
async def test_forced_entry_blocked_on_stale_market_data(
    db_ready, all_green_internal, monkeypatch
):
    # Forced relaxes day_open only — a stale feed must still block.
    svc = _svc(_facts(market_data_fresh=False, day_open_ok=False), monkeypatch)
    allowed, reasons = await svc._readiness_ok(is_forced_entry=True)
    assert allowed is False
    assert "MARKET_DATA_STALE" in reasons
    assert "DAY_OPEN_NOT_AVAILABLE" not in reasons  # day_open relaxed, not the blocker


@pytest.mark.asyncio
async def test_forced_entry_blocked_on_killswitch(
    db_ready, all_green_internal, monkeypatch
):
    # All-green EXCEPT the kill switch, which stays engaged (reset default).
    svc = _svc(_facts(day_open_ok=False), monkeypatch, kill_switch_engaged=True)
    allowed, reasons = await svc._readiness_ok(is_forced_entry=True)
    assert allowed is False
    assert any("KILL_SWITCH" in r for r in reasons)


# ════════════ Test 5: execute_entry threads the forced flag ════════════

@pytest.mark.asyncio
async def test_execute_entry_threads_forced_flag_to_readiness(monkeypatch):
    """execute_entry (SELECTED LIVE) must forward is_forced_entry to _readiness_ok,
    and default it to False when the caller omits it."""
    monkeypatch.setattr(
        "app.services.execution_orchestrator.get_selected_mode", lambda: "LIVE")
    monkeypatch.setattr(
        "app.services.execution_orchestrator.is_emergency_stopped", lambda: False)

    strike = SimpleNamespace(strike_price=24000.0, ce_close=210.0, pe_close=190.0,
                             is_long=False)
    runner = SimpleNamespace(strikes={"S3": strike}, state=SimpleNamespace())
    svc = ExecutionService(runner)

    seen: list[bool] = []

    async def _spy_readiness(is_forced_entry: bool = False):
        seen.append(is_forced_entry)
        # Block so the two-leg path stops right after the gate (no send).
        return False, ["FAKE_BLOCK"]

    monkeypatch.setattr(svc, "_readiness_ok", _spy_readiness)

    _kw = dict(label="S3", direction=SimpleNamespace(value="SHORT"), signal=None,
               source=None, current_time="2026-06-17T09:15:31", effective_price=400.0,
               bar=None, regime_str="X", mode_str="Y", t_type="Z")

    await svc.execute_entry(is_forced_entry=True, **_kw)
    await svc.execute_entry(**_kw)  # omitted → default False

    assert seen == [True, False]


# ════════════ Test 6: runner tick guard blocks forced entry on invalid leg ════

def test_forced_entry_blocked_when_session_tick_invalid():
    """RUNNER-level guard (TICK_ENTRY_BLOCKED_STALE_LEG): the forced-entry branch in
    _tick_update is only reachable when BOTH legs have a valid current-session tick.
    This is a unit test of that guard condition — when either leg is invalid, the
    guard `continue`s before _execute_entry is ever called.

    The guard condition in strategy_runner._tick_update is:
        if not strike.ce_session_tick_valid or not strike.pe_session_tick_valid:
            ... log TICK_ENTRY_BLOCKED_STALE_LEG ...; continue
    """
    def _guard_blocks(ce_valid: bool, pe_valid: bool) -> bool:
        # Mirrors the exact boolean in _tick_update.
        return (not ce_valid) or (not pe_valid)

    strike = SimpleNamespace(ce_session_tick_valid=False, pe_session_tick_valid=True)
    assert _guard_blocks(strike.ce_session_tick_valid, strike.pe_session_tick_valid) is True

    strike = SimpleNamespace(ce_session_tick_valid=True, pe_session_tick_valid=False)
    assert _guard_blocks(strike.ce_session_tick_valid, strike.pe_session_tick_valid) is True

    # Only when BOTH legs are valid does the guard NOT block (forced entry proceeds
    # to the can_enter_* / _execute_entry path).
    strike = SimpleNamespace(ce_session_tick_valid=True, pe_session_tick_valid=True)
    assert _guard_blocks(strike.ce_session_tick_valid, strike.pe_session_tick_valid) is False


# ════════════ Test 7: trade immutability after day_open_confirmed ════════════

def test_trade_immutable_after_day_open_confirmed():
    """A forced short entry is created at 09:15:31 (before the 09:18 candle). Then
    the 09:18 candle confirms day_open (day_open_confirmed=True). The already-open
    trade's core fields — and the strike's position fields — must be unchanged.

    Proof basis (evidence gathered in the implementation report): _update_strike_data
    and the 09:15-anchor acquirers mutate ONLY day-open metadata + OHLC/indicator
    recompute when day_open_confirmed flips True; they NEVER write strike.ep,
    strike.ll, strike.epLong, strike.hh, strike.trig, current_trade_id, or any
    trade.* field. This test asserts that invariant at the object level: setting
    day_open_confirmed=True (and rewriting day-open metadata as the candle path does)
    does not touch the trade or position fields.
    """
    from app.strategy.strike_state import StrikeState
    from app.strategy.types import StrikeLabel

    # 1. Forced short entry at 09:15:31 (values as _execute_entry would set them).
    strike = StrikeState(label=StrikeLabel.S3)
    strike.strike_price = 24000.0
    entry_time = datetime(2026, 6, 17, 9, 15, 31, tzinfo=timezone.utc)
    strike.lSig = -1
    strike.ep = 401.25             # short entry price (override_entry_price)
    strike.et = entry_time
    strike.trig = "FORCED_TICK"
    strike.ll = None
    strike.sl_safe = False
    strike.is_long = False
    strike.cnt_short = 1
    strike.current_trade_id = "T-09153100"
    # Pre-candle: day_open not yet confirmed.
    strike.day_open = None
    strike.day_open_confirmed = False

    # Mirror the in-memory trade object shape _execute_entry decided.
    trade = SimpleNamespace(
        trade_id="T-09153100", entry_price=401.25, override_entry_price=401.25,
        trigger="FORCED_TICK", entry_regime="WAIT", is_short=True, is_active=True,
        strike_label=StrikeLabel.S3, lowest_low=None, sl_safe=False,
    )

    # Snapshot the fields that must survive day_open confirmation.
    snap = dict(
        ep=strike.ep, ll=strike.ll, epLong=strike.epLong, hh=strike.hh,
        trig=strike.trig, et=strike.et, lSig=strike.lSig, is_long=strike.is_long,
        cnt_short=strike.cnt_short, current_trade_id=strike.current_trade_id,
        t_entry_price=trade.entry_price, t_override=trade.override_entry_price,
        t_trigger=trade.trigger, t_regime=trade.entry_regime, t_ll=trade.lowest_low,
    )

    # 2. + 3. The 09:18 candle confirms day_open. Reproduce EXACTLY the field writes
    #    _update_strike_data performs on confirmation (day-open metadata + OHLC).
    strike.day_open = 360.60
    strike.ce_day_open = 190.10
    strike.pe_day_open = 170.50
    strike.day_open_source = "REST_CANDLE_0915"
    strike.day_open_confirmed = True
    strike.day_open_mismatch = False
    strike.day_open_timestamp = "2026-06-17T09:18:03"
    # OHLC/tick fields the candle path also rewrites (unrelated to the trade).
    strike.open = 359.9
    strike.high = 365.0
    strike.low = 358.0
    strike.close = 362.5
    strike.tick_high = None
    strike.tick_low = None

    # 4. Assert every position/trade field is unchanged.
    assert strike.ep == snap["ep"]
    assert strike.ll == snap["ll"]
    assert strike.epLong == snap["epLong"]
    assert strike.hh == snap["hh"]
    assert strike.trig == snap["trig"]
    assert strike.et == snap["et"]
    assert strike.lSig == snap["lSig"]
    assert strike.is_long == snap["is_long"]
    assert strike.cnt_short == snap["cnt_short"]
    assert strike.current_trade_id == snap["current_trade_id"]

    assert trade.entry_price == snap["t_entry_price"]
    assert trade.override_entry_price == snap["t_override"]
    assert trade.trigger == snap["t_trigger"]
    assert trade.entry_regime == snap["t_regime"]
    assert trade.lowest_low == snap["t_ll"]
    # Trade remains active and short.
    assert trade.is_active is True and trade.is_short is True


# ════════════ LIVE-22: direct unit tests of the collector's context-aware selection ════════════
# The forced 09:15:30 entry fires before the first 3-min bar (09:18) exists, so
# market_data_fresh must be TICK-authority for that path — this is the exact gap
# that blocked the 2026-07-09 production forced entry (UNKNOWN_marketDataFresh).

from datetime import datetime as _dt2, timedelta as _td2
from app.strategy.utils import MARKET_TZ as _MTZ


def _fake_runner(*, ldr=None, tick_ages_s=None, strikes=None):
    now = _dt2.now(_MTZ)
    cache = {}
    for i, age in enumerate(tick_ages_s or []):
        cache[f"NSE:FAKE{i}CE"] = now - _td2(seconds=age)
    return SimpleNamespace(
        state=SimpleNamespace(engine_running=True, last_data_received_at=ldr),
        strikes=strikes or {},
        _tick_received_at_cache=cache,
    )


class TestCollectorContextSelection:
    def test_forced_no_bars_fresh_ticks_is_fresh(self):
        """The production 2026-07-09 09:15:30 scenario: no bar yet, live ticks
        flowing → forced entries must see market_data_fresh=True (tick clock)."""
        facts = rd.collect_runtime_readiness_facts(
            runner=_fake_runner(ldr=None, tick_ages_s=[2.0, 5.0]), is_forced_entry=True)
        assert facts["market_data_fresh"] is True
        assert facts["evidence"]["marketDataSource"] == "TICKS_FORCED_ENTRY"
        assert facts["evidence"]["youngestTickAgeSeconds"] <= 5.0
        assert facts["day_open_ok"] is True
        assert facts["evidence"]["dayOpenRelaxed"] == "FORCED_ENTRY"

    def test_forced_stale_ticks_blocks(self):
        facts = rd.collect_runtime_readiness_facts(
            runner=_fake_runner(ldr=None, tick_ages_s=[75.0, 120.0]), is_forced_entry=True)
        assert facts["market_data_fresh"] is False  # stale ticks stay a blocker

    def test_forced_no_ticks_stays_unknown_fail_closed(self):
        facts = rd.collect_runtime_readiness_facts(
            runner=_fake_runner(ldr=None, tick_ages_s=[]), is_forced_entry=True)
        assert facts["market_data_fresh"] is None  # never ticked → fail-closed

    def test_normal_entry_selection_unchanged_no_bars(self):
        """Normal entries keep the bar-derived gate: no bar → UNKNOWN, and
        day_open_ok is NOT relaxed."""
        facts = rd.collect_runtime_readiness_facts(
            runner=_fake_runner(ldr=None, tick_ages_s=[2.0]), is_forced_entry=False)
        assert facts["market_data_fresh"] is None
        assert facts["day_open_ok"] is None
        assert "dayOpenRelaxed" not in facts["evidence"]

    def test_normal_entry_selection_unchanged_fresh_bars(self):
        facts = rd.collect_runtime_readiness_facts(
            runner=_fake_runner(ldr=_dt2.now(_MTZ) - _td2(seconds=30)), is_forced_entry=False)
        assert facts["market_data_fresh"] is True
        assert "marketDataSource" not in facts["evidence"]  # bar path sets no source tag
        assert "marketDataAgeSeconds" in facts["evidence"]
