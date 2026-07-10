"""LIVE-23 — immediate day-open persistence + restart recovery.

Persistence timing bug: a confirmed day_open acquired at ~09:15 lived only in
runtime StrikeState until the first bar persistence (~09:18). A restart inside
the 09:15–09:18 window lost it, and readiness showed "Waiting for Day Open".

Ownership under test:
  - DayOpenService._apply_confirmed_day_open is the SINGLE owner of
    (a) confirmed day_open* runtime writes, (b) day_open_confirmed=True,
    (c) immediate save_strike_state persistence.
  - Every confirmed acquisition path flows through it exactly once.
  - Provisional values are NEVER persisted.
  - RecoveryService restores the persisted anchor on EVERY startup
    (CLEAN_START + CRASH_RECOVERY) — restart before 09:18 recovers day_open.
"""
from __future__ import annotations

import inspect
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.models.fyers_model as fyers_model  # noqa: E402
from app.strategy.day_open_service import DayOpenService  # noqa: E402
from app.strategy.strategy_runner import StrategyRunner, MARKET_TZ  # noqa: E402
from app.strategy.strike_state import StrikeState  # noqa: E402
from app.strategy.types import StrikeLabel  # noqa: E402
from app.strategy.data_engine import build_fyers_symbol  # noqa: E402

_EXP = dict(yy=26, mm=6, dd=23)
_K = 23900.0


def _syms() -> tuple[str, str]:
    ce = build_fyers_symbol("NIFTY", _K, "CE", _EXP["yy"], _EXP["mm"], _EXP["dd"])
    pe = build_fyers_symbol("NIFTY", _K, "PE", _EXP["yy"], _EXP["mm"], _EXP["dd"])
    return ce, pe


def _bare_runner() -> StrategyRunner:
    """Runner with only the attributes the day-open acquisition paths touch."""
    r = StrategyRunner.__new__(StrategyRunner)
    r._index_config = SimpleNamespace(lot_size=75)
    r.config = SimpleNamespace(
        index=SimpleNamespace(value="NIFTY"),
        expiry_yy=_EXP["yy"], expiry_mm=_EXP["mm"], expiry_dd=_EXP["dd"],
    )
    strike = StrikeState(StrikeLabel.S3)
    strike.strike_price = _K
    r.strikes = {StrikeLabel.S3: strike}
    r._get_strike_config = lambda label: SimpleNamespace(enabled=True, price=_K)
    r._finalized_ohlc = {}
    return r


@pytest.fixture()
def save_recorder(monkeypatch):
    """Recorder stub for db.models.save_strike_state (no real DB)."""
    import db.models as db_models
    calls: list[tuple[float, dict, str]] = []

    async def _rec(strike_price, state_dict, date_str=""):
        calls.append((strike_price, state_dict, date_str))
    monkeypatch.setattr(db_models, "save_strike_state", _rec)
    return calls


def _mock_quotes(monkeypatch, ce_open: float, pe_open: float):
    ce_sym, pe_sym = _syms()

    def _fake(symbols, use_cache):
        return {"s": "ok", "d": [
            {"n": ce_sym, "v": {"open_price": ce_open, "volume": 5000}},
            {"n": pe_sym, "v": {"open_price": pe_open, "volume": 5000}},
        ]}
    monkeypatch.setattr(fyers_model, "fetch_quotes", _fake)


def _set_finalized(r: StrategyRunner, open_val: float, ce_open: float, pe_open: float):
    iso = datetime.now(MARKET_TZ).strftime("%Y-%m-%d") + "T09:15:00+05:30"
    r._finalized_ohlc[(StrikeLabel.S3, iso)] = {"open": open_val, "ce_open": ce_open, "pe_open": pe_open}


def _served_1min(ce: float, pe: float):
    async def _mock(sym, resolution="1", range_from=None, range_to=None):
        leg = ce if "CE" in sym else pe
        return [{"date": f"{range_from}T09:15:00+05:30", "open": leg,
                 "high": leg, "low": leg, "close": leg, "volume": 1000}]
    return _mock


# ── Scenario A: REST 09:15 1-min candle → persisted exactly once ─────────────

@pytest.mark.asyncio
async def test_candle_0915_confirm_persists_exactly_once(monkeypatch, save_recorder):
    r = _bare_runner()
    monkeypatch.setattr("app.models.fyers_model.fetch_symbol_history",
                        _served_1min(ce=182.0, pe=155.0))
    now = datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=5, microsecond=0)
    await r._acquire_candle_0915_open(now)
    s = r.strikes[StrikeLabel.S3]
    assert s.day_open == 337.0 and s.day_open_confirmed is True
    assert len(save_recorder) == 1
    price, saved, date_str = save_recorder[0]
    assert price == _K
    assert date_str == now.strftime("%Y-%m-%d")
    assert saved["dayOpen"] == 337.0
    assert saved["dayOpenSource"] == "REST_CANDLE_0915"
    assert saved["dayOpenConfirmed"] is True


# ── Scenario B: corroborated broker open → persisted exactly once ────────────

@pytest.mark.asyncio
async def test_broker_corroborated_confirm_persists_exactly_once(monkeypatch, save_recorder):
    r = _bare_runner()
    _set_finalized(r, open_val=333.35, ce_open=223.4, pe_open=109.95)
    _mock_quotes(monkeypatch, ce_open=223.4, pe_open=109.95)
    now = datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=30, microsecond=0)
    await r._acquire_broker_option_open(now)
    s = r.strikes[StrikeLabel.S3]
    assert s.day_open_confirmed is True
    assert s.day_open_source == "BROKER_OPTION_OPEN_0915"
    assert len(save_recorder) == 1
    _, saved, _ = save_recorder[0]
    assert saved["dayOpenSource"] == "BROKER_OPTION_OPEN_0915"
    assert saved["dayOpenConfirmed"] is True


@pytest.mark.asyncio
async def test_broker_provisional_is_never_persisted(monkeypatch, save_recorder):
    """No finalized candle yet → broker open is PROVISIONAL (confirmed=False) →
    zero persistence. Provisional anchors must never reach the DB."""
    r = _bare_runner()
    _mock_quotes(monkeypatch, ce_open=223.4, pe_open=109.95)
    now = datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=30, microsecond=0)
    await r._acquire_broker_option_open(now)
    s = r.strikes[StrikeLabel.S3]
    assert s.day_open_source == "BROKER_OPTION_OPEN_0915_PROVISIONAL"
    assert s.day_open_confirmed is False
    assert save_recorder == []


# ── Scenario C: session anchor → persisted exactly once ──────────────────────

@pytest.mark.asyncio
async def test_session_anchor_confirm_persists_exactly_once(monkeypatch, save_recorder):
    # _acquire_session_open_anchor indexes ALL of STRIKE_ORDER — provide every
    # label, enable only S3.
    from app.strategy.types import STRIKE_ORDER
    r = _bare_runner()
    for lbl in STRIKE_ORDER:
        if lbl not in r.strikes:
            r.strikes[lbl] = StrikeState(lbl)
    r._get_strike_config = lambda label: SimpleNamespace(
        enabled=(label is StrikeLabel.S3), price=_K)
    now = datetime.now(MARKET_TZ).replace(hour=9, minute=30, second=0, microsecond=0)
    session_open_iso = now.replace(hour=9, minute=15).isoformat()

    async def _fake_fetch(config, price, label, start, end, use_snapshots=False):
        return SimpleNamespace(straddle_candles=[
            {"date": session_open_iso, "open": 337.0, "ce_open": 182.0, "pe_open": 155.0},
        ])
    monkeypatch.setattr("app.strategy.data_engine.fetch_strike_candles", _fake_fetch)
    await r._acquire_session_open_anchor(now)
    s = r.strikes[StrikeLabel.S3]
    assert s.day_open == 337.0 and s.day_open_confirmed is True
    assert s.day_open_source == "REST_CANDLE_0915"
    assert len(save_recorder) == 1
    _, saved, _ = save_recorder[0]
    assert saved["dayOpenConfirmed"] is True


# ── Persistence failure is fail-safe (never breaks the tick loop) ────────────

@pytest.mark.asyncio
async def test_persist_failure_keeps_runtime_state(monkeypatch):
    import db.models as db_models

    async def _boom(*a, **k):
        raise RuntimeError("db locked")
    monkeypatch.setattr(db_models, "save_strike_state", _boom)
    r = _bare_runner()
    monkeypatch.setattr("app.models.fyers_model.fetch_symbol_history",
                        _served_1min(ce=182.0, pe=155.0))
    now = datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=5, microsecond=0)
    await r._acquire_candle_0915_open(now)   # must not raise
    s = r.strikes[StrikeLabel.S3]
    assert s.day_open == 337.0 and s.day_open_confirmed is True   # runtime intact


# ── Scenario D/G/H: real sqlite round-trip — restart before 09:18 ────────────

@pytest_asyncio.fixture()
async def tmp_db(tmp_path, monkeypatch):
    import db.database as _db_mod
    monkeypatch.setattr(_db_mod, "DB_PATH", tmp_path / "live23_test.db")
    await _db_mod.init_db()
    yield tmp_path / "live23_test.db"


def _recovery_runner(strike: StrikeState) -> SimpleNamespace:
    """Minimal runner for the pre-guard portion of _sync_strike_state_from_db
    (CLEAN_START path: P&L seed → banked seed → MTM restore → LIVE-23 day_open
    restore → counters → early return)."""
    return SimpleNamespace(
        index_name="NIFTY",
        config=SimpleNamespace(
            index=SimpleNamespace(value="NIFTY"),
            short=SimpleNamespace(ignore_logic=False),
            long=SimpleNamespace(ignore_logic=False),
        ),
        _index_config=SimpleNamespace(lot_size=75),
        strikes={StrikeLabel.S3: strike},
        state=SimpleNamespace(
            daily=SimpleNamespace(realized_pnl=0.0, date="", short_trades=0, long_trades=0),
            account=SimpleNamespace(realized_pnl=0.0),
            active_trades=[],
        ),
        _mtm_state={},
        _mtm_halted={},
        startup_classification="CLEAN_START",
    )


@pytest.mark.asyncio
async def test_restart_before_0918_restores_confirmed_day_open(monkeypatch, tmp_db):
    """Scenario D: acquire+persist at 09:15:05 → 'restart' (fresh StrikeState) →
    CLEAN_START recovery restores the confirmed anchor. No 'Waiting for Day Open'."""
    # 1) Acquisition persists immediately (REAL save_strike_state → tmp sqlite).
    r = _bare_runner()
    monkeypatch.setattr("app.models.fyers_model.fetch_symbol_history",
                        _served_1min(ce=182.0, pe=155.0))
    now = datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=5, microsecond=0)
    await r._acquire_candle_0915_open(now)
    assert r.strikes[StrikeLabel.S3].day_open_confirmed is True

    # 2) Restart: brand-new runtime state, nothing carried over.
    fresh = StrikeState(StrikeLabel.S3)
    fresh.strike_price = _K
    assert fresh.day_open is None and fresh.day_open_confirmed is False

    # 3) Recovery (CLEAN_START — the stricter path; CRASH_RECOVERY shares the block).
    import db.manual_models as manual_models

    async def _no_mtm(index_name):
        return {"scopes": {}}
    monkeypatch.setattr(manual_models, "load_mtm_state", _no_mtm)
    from app.strategy.recovery_service import RecoveryService
    await RecoveryService(_recovery_runner(fresh))._sync_strike_state_from_db()

    assert fresh.day_open == 337.0
    assert fresh.ce_day_open == 182.0 and fresh.pe_day_open == 155.0
    assert fresh.day_open_source == "REST_CANDLE_0915"
    assert fresh.day_open_confirmed is True          # readiness will NOT wait for day open
    assert fresh.day_open_mismatch is False


@pytest.mark.asyncio
async def test_multiple_restarts_same_day_are_deterministic(monkeypatch, tmp_db):
    """Scenario G: acquire once, recover twice — identical state both times."""
    r = _bare_runner()
    monkeypatch.setattr("app.models.fyers_model.fetch_symbol_history",
                        _served_1min(ce=182.0, pe=155.0))
    now = datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=5, microsecond=0)
    await r._acquire_candle_0915_open(now)

    import db.manual_models as manual_models

    async def _no_mtm(index_name):
        return {"scopes": {}}
    monkeypatch.setattr(manual_models, "load_mtm_state", _no_mtm)
    from app.strategy.recovery_service import RecoveryService

    results = []
    for _ in range(2):
        fresh = StrikeState(StrikeLabel.S3)
        fresh.strike_price = _K
        await RecoveryService(_recovery_runner(fresh))._sync_strike_state_from_db()
        results.append((fresh.day_open, fresh.ce_day_open, fresh.pe_day_open,
                        fresh.day_open_source, fresh.day_open_confirmed))
    assert results[0] == results[1] == (337.0, 182.0, 155.0, "REST_CANDLE_0915", True)


@pytest.mark.asyncio
async def test_immediate_persist_then_bar_persist_single_identical_row(monkeypatch, tmp_db):
    """Scenario H: the later bar-processor save_strike_state of the same strike is a
    harmless INSERT OR REPLACE — one row, day_open content unchanged."""
    from db.models import save_strike_state, load_strike_state_json
    from db.database import get_db_connection

    r = _bare_runner()
    monkeypatch.setattr("app.models.fyers_model.fetch_symbol_history",
                        _served_1min(ce=182.0, pe=155.0))
    now = datetime.now(MARKET_TZ).replace(hour=9, minute=15, second=5, microsecond=0)
    await r._acquire_candle_0915_open(now)          # LIVE-23 immediate persist
    s = r.strikes[StrikeLabel.S3]
    date_str = now.strftime("%Y-%m-%d")
    first = await load_strike_state_json(_K, date_str)

    # Simulate the ~09:18 bar-processor persistence (bar_processor.py:443).
    await save_strike_state(s.strike_price, s.to_dict(), date_str)
    second = await load_strike_state_json(_K, date_str)

    for f in ("dayOpen", "ceDayOpen", "peDayOpen", "dayOpenSource", "dayOpenConfirmed"):
        assert first[f] == second[f]
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT COUNT(*) FROM strike_state WHERE strike_price = ? AND date = ?",
            (_K, date_str),
        ) as cur:
            assert (await cur.fetchone())[0] == 1    # INSERT OR REPLACE — single row


# ── Structural ownership guards ───────────────────────────────────────────────

def test_confirmation_single_owner_structural():
    """day_open_confirmed=True and save_strike_state exist ONLY inside
    _apply_confirmed_day_open — no duplicated confirmation/persistence logic."""
    src = inspect.getsource(DayOpenService)
    assert src.count("day_open_confirmed = True") == 1
    assert src.count("save_strike_state(") == 1      # exactly one persistence call
    assert src.count("import save_strike_state") == 1
    helper_src = inspect.getsource(DayOpenService._apply_confirmed_day_open)
    assert "day_open_confirmed = True" in helper_src
    assert "save_strike_state(" in helper_src


def test_every_acquirer_flows_through_confirmation_helper():
    for name in ("_acquire_candle_0915_open", "_acquire_broker_option_open",
                 "_acquire_session_open_anchor"):
        src = inspect.getsource(getattr(DayOpenService, name))
        assert "_apply_confirmed_day_open" in src, name
        assert "day_open_confirmed = True" not in src, name
