"""Phase C — server-side IST scheduler. Offline; no broker call; no real engine
start (boundaries mocked); no LIVE enablement. Covers IST time gating,
once-per-day idempotency, restart reconstruction, stale/manual fail-closed, and
the active-trade hot-reload guard.
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from app.services import auto_schedule as sch
from app.services import strike_selection_master as sm
from app.runtime import registry

IST = ZoneInfo("Asia/Kolkata")

_SETTINGS = {
    "autoStartEngineEnabled": True,
    "autoStartEngineTimeIst": "09:01",
    "autoStrikeSelectionEnabled": True,
    "autoStrikeSelectionTimeIst": "09:08",
    "autoStrikeSelectionSource": "LIVE_QUOTE",
    "autoStrikeManualOverrideAllowed": True,
    "defaultIndex": "NIFTY",
}

_PREVIEW_FRESH = {"status": "success", "data": {
    "validation": {"status": "PASS"},
    "reference": {"price": 24048.5, "referenceFresh": True, "source": "FYERS_QUOTE:X",
                  "quoteTime": "T", "ageSeconds": 1.0},
    "resolvedStrikes": [{"label": "S3", "strike": 24050}], "expiry": "2026-06-23"}}

_PREVIEW_STALE = {"status": "success", "data": {
    "validation": {"status": "PASS"},
    "reference": {"price": 24048.5, "referenceFresh": False},
    "resolvedStrikes": [{"label": "S3", "strike": 24050}], "expiry": "2026-06-23"}}

_S1_S5_SELECTION = [
    {"label": "S1", "strike": 23900},
    {"label": "S2", "strike": 24000},
    {"label": "S3", "strike": 24050},
    {"label": "S4", "strike": 24100},
    {"label": "S5", "strike": 24200},
]

_PREVIEW_FRESH_S1_S5 = {"status": "success", "data": {
    "validation": {"status": "PASS"},
    "reference": {"price": 24048.5, "referenceFresh": True, "source": "FYERS_QUOTE:X",
                  "quoteTime": "T", "ageSeconds": 1.0},
    "resolvedStrikes": list(_S1_S5_SELECTION), "expiry": "2026-06-23"}}


@pytest_asyncio.fixture
async def db_ready(tmp_path, monkeypatch):
    import db.database as dbase
    monkeypatch.setattr(dbase, "DB_PATH", tmp_path / "sched.db")
    await dbase.init_db()
    return dbase


@pytest.fixture
def temp_strategy_config_paths(tmp_path, monkeypatch):
    from app.strategy.config import StrategyConfig

    paths = {
        "NIFTY": tmp_path / "strategy_config_nifty.json",
        "BANKNIFTY": tmp_path / "strategy_config_banknifty.json",
    }

    def _path(index):
        key = index.value if hasattr(index, "value") else str(index)
        return str(paths[key])

    monkeypatch.setattr(StrategyConfig, "_get_path", staticmethod(_path))
    return paths


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    sch._state = sch._SchedulerState()
    monkeypatch.setattr(sch.au, "load_settings", lambda: dict(_SETTINGS))
    monkeypatch.setattr(sch, "_is_market_day", lambda idx, now: True)
    yield


def _at(h, m, s=0):
    return datetime(2026, 6, 18, h, m, s, tzinfo=IST)


# ── time gating / IST ─────────────────────────────────────────────────────────

def test_hhmm_to_min():
    assert sch._hhmm_to_min("09:08") == 9 * 60 + 8


@pytest.mark.asyncio
async def test_before_times_no_actions(db_ready, monkeypatch):
    monkeypatch.setattr(sch, "_apply_and_start", _noop_apply())
    monkeypatch.setattr(sm, "run_auto_strike_preview", _aresult(_PREVIEW_FRESH))
    r = await sch.run_tick(_at(8, 59))
    assert r["actions"] == []


@pytest.mark.asyncio
async def test_prepare_fires_once(db_ready, monkeypatch):
    monkeypatch.setattr(sch, "_apply_and_start", _noop_apply())
    monkeypatch.setattr(sm, "run_auto_strike_preview", _aresult(_PREVIEW_FRESH))
    r1 = await sch.run_tick(_at(9, 1))
    assert "prepare" in r1["actions"]
    r2 = await sch.run_tick(_at(9, 2))
    assert "prepare" not in r2["actions"]  # idempotent


@pytest.mark.asyncio
async def test_select_fires_once_and_saves(db_ready, monkeypatch):
    applied = _recorder()
    monkeypatch.setattr(sch, "_apply_and_start", applied.fn)
    monkeypatch.setattr(sm, "run_auto_strike_preview", _aresult(_PREVIEW_FRESH))
    r1 = await sch.run_tick(_at(9, 8))
    assert "select" in r1["actions"]
    assert applied.calls == 1
    # master saved as AUTO
    assert (await sm.get_status("NIFTY", "2026-06-18"))["source"] == sm.SOURCE_AUTO
    r2 = await sch.run_tick(_at(9, 9))
    assert "select" not in r2["actions"]  # idempotent


# ── fail-closed ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_stale_quote_fails_closed(db_ready, monkeypatch):
    applied = _recorder()
    monkeypatch.setattr(sch, "_apply_and_start", applied.fn)
    monkeypatch.setattr(sm, "run_auto_strike_preview", _aresult(_PREVIEW_STALE))
    await sch.run_tick(_at(9, 8))
    assert applied.calls == 0  # engine NOT started
    assert await sm.get_current("NIFTY", "2026-06-18") is None  # nothing saved
    assert sch._state.warmup_status == "FAILED"


@pytest.mark.asyncio
async def test_manual_override_not_overwritten(db_ready, monkeypatch):
    await sm.save_manual_selection("NIFTY", "2026-06-18", [{"label": "S3", "strike": 24000}], "2026-06-23")
    applied = _recorder()
    monkeypatch.setattr(sch, "_apply_and_start", applied.fn)
    monkeypatch.setattr(sm, "run_auto_strike_preview", _aresult(_PREVIEW_FRESH))
    await sch.run_tick(_at(9, 8))
    cur = await sm.get_current("NIFTY", "2026-06-18")
    assert cur["source"] == sm.SOURCE_MANUAL and cur["strikes"][0]["strike"] == 24000
    assert applied.calls == 1  # still applies/starts using MANUAL strikes


# ── config apply proof ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_manual_selection_applies_s1_s5_to_strategy_config_and_trade_settings_api(
    db_ready, temp_strategy_config_paths, monkeypatch
):
    """MANUAL save alone is not enough: the 09:08 scheduler select trigger must
    apply the master row into strategy_config_<index>.json before Trade Settings
    can show the new S1-S5 values.
    """
    from app.routes.strategy_routes import get_config
    from app.strategy.config import StrategyConfig
    from app.strategy.types import IndexType
    import app.strategy.strategy_runner as sr

    cfg = StrategyConfig(index=IndexType.NIFTY)
    cfg.execution_mode = "LIVE"  # apply must force PAPER
    cfg.initial_capital = 987654.0
    for i, strike in enumerate(cfg.strikes):
        strike.price = 10000 + i
    cfg.save_to_disk()

    await sm.save_manual_selection("NIFTY", "2026-06-18", list(_S1_S5_SELECTION), "2026-06-23")

    monkeypatch.setattr(sm, "run_auto_strike_preview", _raises("manual row must bypass AUTO preview"))
    monkeypatch.setattr(registry, "get_runner", lambda idx: None)
    monkeypatch.setattr(registry, "start_runner", _start_runner_ready())

    result = await sch.run_tick(_at(9, 8))
    assert "select" in result["actions"]

    current = await sm.get_current("NIFTY", "2026-06-18")
    assert current["source"] == sm.SOURCE_MANUAL
    assert current["applied_to_strategy_config"] is True

    saved = StrategyConfig.load_from_disk(IndexType.NIFTY)
    assert [int(s.price) for s in saved.strikes] == [s["strike"] for s in _S1_S5_SELECTION]
    assert saved.execution_mode == "PAPER"
    assert saved.initial_capital == 987654.0

    api = await get_config("NIFTY")
    assert [int(s["price"]) for s in api["data"]["strikes"]] == [s["strike"] for s in _S1_S5_SELECTION]


@pytest.mark.asyncio
async def test_auto_selection_applies_s1_s5_to_strategy_config(
    db_ready, temp_strategy_config_paths, monkeypatch
):
    from app.strategy.config import StrategyConfig
    from app.strategy.types import IndexType
    import app.strategy.strategy_runner as sr

    cfg = StrategyConfig(index=IndexType.NIFTY)
    cfg.execution_mode = "LIVE"
    cfg.short.lots = 11
    cfg.save_to_disk()

    monkeypatch.setattr(sm, "run_auto_strike_preview", _aresult(_PREVIEW_FRESH_S1_S5))
    monkeypatch.setattr(registry, "get_runner", lambda idx: None)
    monkeypatch.setattr(registry, "start_runner", _start_runner_ready())

    result = await sch.run_tick(_at(9, 8))
    assert "select" in result["actions"]

    current = await sm.get_current("NIFTY", "2026-06-18")
    assert current["source"] == sm.SOURCE_AUTO
    assert current["applied_to_strategy_config"] is True

    saved = StrategyConfig.load_from_disk(IndexType.NIFTY)
    assert [int(s.price) for s in saved.strikes] == [s["strike"] for s in _S1_S5_SELECTION]
    assert saved.execution_mode == "PAPER"
    assert saved.short.lots == 11


# ── Auto Strike Selection / Auto Start Engine independence (2026-07-23) ──────

@pytest.mark.asyncio
async def test_auto_start_disabled_still_applies_strikes_to_config(
    db_ready, temp_strategy_config_paths, monkeypatch
):
    """A successful auto selection must apply strikes/expiry to StrategyConfig
    even when Auto Start Engine is off -- that toggle only governs starting a
    STOPPED engine, it must never suppress the config application itself."""
    from app.strategy.config import StrategyConfig
    from app.strategy.types import IndexType

    cfg = StrategyConfig(index=IndexType.NIFTY)
    cfg.execution_mode = "LIVE"
    cfg.short.lots = 11
    cfg.save_to_disk()

    monkeypatch.setattr(sch.au, "load_settings", lambda: {
        **_SETTINGS, "autoStartEngineEnabled": False})
    monkeypatch.setattr(sm, "run_auto_strike_preview", _aresult(_PREVIEW_FRESH_S1_S5))
    monkeypatch.setattr(registry, "get_runner", lambda idx: None)

    def _boom(*a, **k):
        raise AssertionError("start_runner must NOT be called when autoStartEngineEnabled=False")
    monkeypatch.setattr(registry, "start_runner", _boom)

    result = await sch.run_tick(_at(9, 8))
    assert "select" in result["actions"]

    current = await sm.get_current("NIFTY", "2026-06-18")
    assert current["source"] == sm.SOURCE_AUTO
    assert current["applied_to_strategy_config"] is True  # config WAS applied

    saved = StrategyConfig.load_from_disk(IndexType.NIFTY)
    assert [int(s.price) for s in saved.strikes] == [s["strike"] for s in _S1_S5_SELECTION]
    assert saved.execution_mode == "PAPER"
    assert saved.short.lots == 11
    assert sch._state.warmup_status == "APPLIED_NO_ENGINE"


@pytest.mark.asyncio
async def test_auto_start_disabled_still_hot_reloads_already_running_engine(
    db_ready, temp_strategy_config_paths, monkeypatch
):
    """An already-running engine must stay synchronized with the freshly
    auto-selected strikes even when Auto Start Engine is off, so the running
    engine and the persisted config can never silently diverge."""
    from app.strategy.config import StrategyConfig
    from app.strategy.types import IndexType

    cfg = StrategyConfig(index=IndexType.NIFTY)
    cfg.save_to_disk()

    fake_runner = _FakeRunningRunner()
    monkeypatch.setattr(sch.au, "load_settings", lambda: {
        **_SETTINGS, "autoStartEngineEnabled": False})
    monkeypatch.setattr(sm, "run_auto_strike_preview", _aresult(_PREVIEW_FRESH_S1_S5))
    monkeypatch.setattr(registry, "get_runner", lambda idx: fake_runner)

    def _boom(*a, **k):
        raise AssertionError("start_runner must NOT be called for an already-running engine")
    monkeypatch.setattr(registry, "start_runner", _boom)

    result = await sch.run_tick(_at(9, 8))
    assert "select" in result["actions"]

    assert len(fake_runner.hot_reload_calls) == 1
    reloaded_config, reason = fake_runner.hot_reload_calls[0]
    assert reason == "AUTO_0908_STRIKE_APPLY"
    assert [int(s.price) for s in reloaded_config.strikes] == [s["strike"] for s in _S1_S5_SELECTION]

    saved = StrategyConfig.load_from_disk(reloaded_config.index)
    assert [int(s.price) for s in saved.strikes] == [s["strike"] for s in _S1_S5_SELECTION]


@pytest.mark.asyncio
async def test_apply_updates_only_requested_index(db_ready, temp_strategy_config_paths, monkeypatch):
    from app.strategy.config import StrategyConfig
    from app.strategy.types import IndexType
    import app.strategy.strategy_runner as sr

    nifty = StrategyConfig(index=IndexType.NIFTY)
    banknifty = StrategyConfig(index=IndexType.BANKNIFTY)
    for i, strike in enumerate(nifty.strikes):
        strike.price = 11000 + i
    for i, strike in enumerate(banknifty.strikes):
        strike.price = 44000 + i
    nifty.save_to_disk()
    banknifty.save_to_disk()

    monkeypatch.setattr(registry, "get_runner", lambda idx: None)
    monkeypatch.setattr(registry, "start_runner", _start_runner_ready())

    await sch._apply_and_start("NIFTY", {"strikes": list(_S1_S5_SELECTION)}, "2026-06-18")

    assert [int(s.price) for s in StrategyConfig.load_from_disk(IndexType.NIFTY).strikes] == [
        s["strike"] for s in _S1_S5_SELECTION
    ]
    assert [int(s.price) for s in StrategyConfig.load_from_disk(IndexType.BANKNIFTY).strikes] == [
        44000, 44001, 44002, 44003, 44004
    ]


@pytest.mark.asyncio
async def test_active_trade_blocks_config_save_and_applied_flag(
    db_ready, temp_strategy_config_paths, monkeypatch
):
    from app.strategy.config import StrategyConfig
    from app.strategy.types import IndexType
    import app.strategy.strategy_runner as sr

    cfg = StrategyConfig(index=IndexType.NIFTY)
    for i, strike in enumerate(cfg.strikes):
        strike.price = 12000 + i
    cfg.save_to_disk()

    await sm.save_manual_selection("NIFTY", "2026-06-18", list(_S1_S5_SELECTION), "2026-06-23")

    fake_runner = SimpleNamespace(state=SimpleNamespace(
        engine_running=True, active_trades=[SimpleNamespace(is_active=True)], is_warming_up=False))
    monkeypatch.setattr(registry, "get_runner", lambda idx: fake_runner)

    def _boom(*a, **k):
        raise AssertionError("start_runner must NOT be called with an active trade")
    monkeypatch.setattr(registry, "start_runner", _boom)

    await sch._apply_and_start("NIFTY", {"strikes": list(_S1_S5_SELECTION)}, "2026-06-18")

    saved = StrategyConfig.load_from_disk(IndexType.NIFTY)
    assert [int(s.price) for s in saved.strikes] == [12000, 12001, 12002, 12003, 12004]
    current = await sm.get_current("NIFTY", "2026-06-18")
    assert current["applied_to_strategy_config"] is False


# ── market-day / disabled gating ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_not_market_day_skips(db_ready, monkeypatch):
    monkeypatch.setattr(sch, "_is_market_day", lambda idx, now: False)
    monkeypatch.setattr(sch, "_apply_and_start", _noop_apply())
    r = await sch.run_tick(_at(9, 8))
    assert r["reason"] == "not_market_day" and r["actions"] == []


@pytest.mark.asyncio
async def test_automation_disabled_skips(db_ready, monkeypatch):
    monkeypatch.setattr(sch.au, "load_settings", lambda: {
        **_SETTINGS, "autoStartEngineEnabled": False, "autoStrikeSelectionEnabled": False})
    r = await sch.run_tick(_at(9, 8))
    assert r["reason"] == "automation_disabled"


# ── restart-safe reconstruction ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_restart_no_duplicate_select(db_ready, monkeypatch):
    # Simulate: master already has today's AUTO row (prior process ran 09:08).
    await sm.save_auto_selection("NIFTY", "2026-06-18", {
        "strikes": [{"label": "S3", "strike": 24050}], "expiry": "2026-06-23",
        "quote_value": 24048.5, "fresh": True})
    applied = _recorder()
    monkeypatch.setattr(sch, "_apply_and_start", applied.fn)
    monkeypatch.setattr(sm, "run_auto_strike_preview", _aresult(_PREVIEW_FRESH))
    r = await sch.run_tick(_at(9, 9))  # fresh process state, but master row exists
    assert "select" not in r["actions"]  # reconstructed as done
    assert applied.calls == 0


# ── active-trade guard in _apply_and_start ────────────────────────────────────

@pytest.mark.asyncio
async def test_active_trade_blocks_apply(monkeypatch):
    import app.strategy.strategy_runner as sr
    fake_runner = SimpleNamespace(state=SimpleNamespace(
        engine_running=True, active_trades=[SimpleNamespace(is_active=True)], is_warming_up=False))
    monkeypatch.setattr(registry, "get_runner", lambda idx: fake_runner)

    def _boom(*a, **k):
        raise AssertionError("start_runner must NOT be called with an active trade")
    monkeypatch.setattr(registry, "start_runner", _boom)

    await sch._apply_and_start("NIFTY", {"strikes": [{"label": "S3", "strike": 24050}]}, "2026-06-18")
    assert sch._state.warmup_status == "SKIPPED"


# ── LIVE gate unchanged ───────────────────────────────────────────────────────

def test_capability_unchanged():
    from app.adapters import zerodha_live_adapter as zla
    assert zla.live_send_allowed() is False


# ── helpers ───────────────────────────────────────────────────────────────────

def _aresult(value):
    async def _f(*a, **k):
        return value
    return _f


def _noop_apply():
    async def _f(*a, **k):
        return None
    return _f


def _start_runner_ready():
    async def _f(config):
        return SimpleNamespace(
            config=config,
            state=SimpleNamespace(engine_running=True, active_trades=[], is_warming_up=False),
        )
    return _f


def _raises(message: str):
    async def _f(*a, **k):
        raise AssertionError(message)
    return _f


class _FakeRunningRunner:
    """A minimal already-running runner: engine_running=True, no active
    trades, is_warming_up=False, and a hot_reload_config that records calls
    instead of touching a real StrategyRunner."""

    def __init__(self):
        self.state = SimpleNamespace(engine_running=True, active_trades=[], is_warming_up=False)
        self.hot_reload_calls: list[tuple[Any, str]] = []

    async def hot_reload_config(self, config: Any, reason: str) -> dict[str, Any]:
        self.hot_reload_calls.append((config, reason))
        return {"ok": True}


class _recorder:
    def __init__(self):
        self.calls = 0

    @property
    def fn(self):
        async def _f(*a, **k):
            self.calls += 1
        return _f
