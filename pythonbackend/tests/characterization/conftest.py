"""Characterization test fixtures — Task 1 (revised: Addendum A).

Provides:
  - runner_for_scenario(name)  -> ScenarioRunner (thin wrapper around StrategyRunner
                                   bound to a temp-path SQLite DB)

Construction pattern mirrors:
  - tests/test_last_session_date_bootstrap.py (DB isolation via monkeypatch + tmp_path,
    lines 36-41)
  - tests/test_strategy_row_risk_controls.py (DB init + aiosqlite isolation, lines 37-44)

The real StrategyRunner is constructed as StrategyRunner(config) (no further
broker/WS setup — same as tests/test_mtm_scope_isolation.py which uses SimpleNamespace
runner stubs to avoid the async start() lifecycle).

Per-bar capture hooks, replay_to_end(), and closed_trades_for() are harness-layer
additions in ScenarioRunner — no production code is touched.

build_table_snapshot() was a misleading stub in the original Task 1 scaffolding.
It has been removed.  Snapshot rows and API contracts are captured via FastAPI
TestClient(app) against strategy_routes.py:get_table_snapshot() in Tasks 3/13 —
do NOT reimplement the route's dict-builder here.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, Callable

import pytest

# ---------------------------------------------------------------------------
# Ensure pythonbackend/ is on sys.path
# ---------------------------------------------------------------------------
_CHAR_DIR = Path(__file__).resolve().parent          # tests/characterization/
_BACKEND_DIR = _CHAR_DIR.parent.parent               # pythonbackend/
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from tests.characterization._harness import load_scenario  # noqa: E402


# ---------------------------------------------------------------------------
# ScenarioRunner — harness-layer wrapper around StrategyRunner
#
# Wraps the real StrategyRunner and exposes characterization-test helpers:
#   .strikes          -> forwarded from real runner (dict[StrikeLabel, StrikeState])
#   .state            -> forwarded from real runner (StrategyState)
#   .lot_size         -> int  (from runner._index_config.lot_size)
#   .replay_to_end()  -> drives offline replay via _backfill_strikes() with a
#                         monkeypatched fetch_all_strikes that serves golden candles
#   .closed_trades_for(label) -> list[dict] of closed DB trades for a strike label
#   .load_trade_history()     -> async version; safe inside any async context
#   .add_bar_hook(fn) -> register a callback called after each bar is processed
#
# NOTE: build_table_snapshot() has been removed.  See module docstring.
# ---------------------------------------------------------------------------
class ScenarioRunner:
    """Thin harness wrapper around StrategyRunner for characterization tests.

    Constructed with a temp-path SQLite DB so every test is isolated.
    No production code is modified.
    """

    def __init__(
        self,
        runner: Any,           # StrategyRunner instance
        scenario: dict,        # golden scenario dict from load_scenario()
        db_path: Path,         # temp DB path (for closed_trades_for queries)
        monkeypatch: Any,      # pytest monkeypatch — kept for replay patching
    ) -> None:
        self._runner = runner
        self._scenario = scenario
        self._db_path = db_path
        self._monkeypatch = monkeypatch
        self._bar_hooks: list[Callable[[int, dict], None]] = []

    # ------------------------------------------------------------------
    # Forwarded attributes
    # ------------------------------------------------------------------
    @property
    def strikes(self):
        return self._runner.strikes

    @property
    def state(self):
        return self._runner.state

    @property
    def lot_size(self) -> int:
        return self._runner._index_config.lot_size

    # ------------------------------------------------------------------
    # Per-bar hook registration (used by Tasks 9/10 for capture)
    # ------------------------------------------------------------------
    def add_bar_hook(self, fn: Callable[[int, dict], None]) -> None:
        """Register a hook called after each bar: fn(bar_index, candle_dict)."""
        self._bar_hooks.append(fn)

    # ------------------------------------------------------------------
    # replay_to_end — offline replay via _backfill_strikes()
    #
    # Strategy:
    #   1. Build a StrikeCandleSet from the golden scenario candles.
    #   2. Monkeypatch `fetch_all_strikes` in strategy_runner's namespace so
    #      _backfill_strikes() receives our golden candles instead of making
    #      Fyers REST calls.
    #   3. Call _backfill_strikes() inside asyncio.run() — it is the only
    #      real entry point that runs bootstrap_from_series() + the full
    #      incremental replay loop, exactly as production does.
    #   4. Fire registered bar hooks once per candle (for Tasks 9/10 capture).
    #
    # Patch target: app.strategy.strategy_runner.fetch_all_strikes  (line 38
    #   of strategy_runner.py — the name as bound in that module's namespace,
    #   NOT app.strategy.data_engine.fetch_all_strikes).
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # replay_session — drives the FULL candle-loop decision path offline
    #
    # Unlike replay_to_end() which only seeds indicators via backfill's
    # warmup-only path, replay_session() drives can_enter_* → _execute_entry
    # and the exit path so trades actually fire.
    #
    # Strategy:
    #   1. Set trading_mode="replay" so _backfill_strikes() enters the
    #      decision loop for today's bars (line 2911 guard bypassed).
    #   2. Patch datetime.now in strategy_runner's module namespace so
    #      the `now` at line 2668 returns the scenario date (as "today"),
    #      making is_today=True for every scenario bar.
    #   3. Serve the same fake candle set as replay_to_end().
    #   4. Restore original trading_mode and datetime after replay.
    #   5. Fire bar hooks on on-grid bars (same as replay_to_end).
    #
    # Clock patch: strategy_runner does `from datetime import datetime`
    # so we must patch `app.strategy.strategy_runner.datetime` (the name
    # as bound in that module), NOT `datetime.datetime` globally.
    # ------------------------------------------------------------------
    def replay_to_end(self) -> None:
        """Replay all candles in the scenario through the runner offline.

        Drives _backfill_strikes() with a monkeypatched fetch_all_strikes
        that returns golden scenario candles — no network calls.
        """
        from app.strategy.data_engine import StrikeCandleSet, align_and_build_straddle
        from app.strategy.types import StrikeLabel
        import app.strategy.strategy_runner as _sr_mod

        candles_by_label = self._scenario.get("strikes", {})

        # Build StrikeCandleSet objects for every label present in the scenario.
        # Golden scenarios store pre-built straddle candles directly — no CE/PE
        # split is needed; we set ce_candles/pe_candles to empty lists and pass
        # the straddle candles straight through.
        label_map = {
            "S1": StrikeLabel.S1, "S2": StrikeLabel.S2, "S3": StrikeLabel.S3,
            "S4": StrikeLabel.S4, "S5": StrikeLabel.S5,
        }

        fake_result: dict[StrikeLabel, StrikeCandleSet] = {}
        for label_str, candles in candles_by_label.items():
            lbl = label_map.get(label_str)
            if lbl is None:
                continue
            # Finding 1 fix: scenario candles already carry correct straddle-level
            # open/high/low/close (with real intra-bar range).  Using them directly
            # (the `else` path below) preserves that range.  The old CE/PE
            # reconstruction path set high=open=low on each leg, collapsing the
            # range through align_and_build_straddle() to max(open,close) —
            # exactly the degraded formula CLAUDE.md forbids ("breaks TR, DMI/ADX,
            # ATR, SuperTrend, CHOP").  ce_open/ce_close/pe_open/pe_close remain
            # present as fields on each straddle candle dict for any consumer that
            # needs the CE/PE split; no information is lost.
            straddle = candles  # already straddle-shaped with correct H/L
            ce_candles: list[dict] = []
            pe_candles: list[dict] = []

            # Strike price: use first candle close / 2 as a placeholder if not set
            strike_price = self._runner.strikes[lbl].strike_price
            if strike_price <= 0 and straddle:
                strike_price = straddle[0]["close"] / 2

            cset = StrikeCandleSet(
                label=lbl,
                strike_price=strike_price,
                ce_candles=ce_candles,
                pe_candles=pe_candles,
                straddle_candles=straddle,
            )
            if straddle:
                cset.str_day_open = straddle[0]["open"]

            fake_result[lbl] = cset

        # Patch fetch_all_strikes in strategy_runner's namespace so _backfill_strikes
        # uses our golden data.  The coroutine must be async.
        async def _fake_fetch_all(config, from_dt, to_dt, use_snapshots=False):
            return fake_result

        self._monkeypatch.setattr(_sr_mod, "fetch_all_strikes", _fake_fetch_all)
        # Phase 7: _backfill_strikes lives in bar_processor now — patch its
        # namespace too (same seam, new home).
        import app.strategy.bar_processor as _bp_mod
        self._monkeypatch.setattr(_bp_mod, "fetch_all_strikes", _fake_fetch_all)

        # Run _backfill_strikes() — this calls bootstrap_from_series() and the
        # full incremental replay loop, advancing strike.indicators and state.
        asyncio.run(self._runner._backfill_strikes())

        # Finding 2 fix: iterate the actual on-grid bars that _backfill_strikes()
        # processed, NOT the raw 375 1-min candles.  After _backfill_strikes()
        # runs, candle_set.straddle_candles has already been filtered to the 125
        # on-grid 3-min bars by Fix B in strategy_runner.py.  We derive the
        # on-grid list from fake_result (populated above) so hook bar_index values
        # are 0–124, matching the real processed bar indices.
        from app.strategy.data_engine import _is_on_grid as _grid_check
        _tf = self._runner._index_config.timeframe_minutes
        reference_raw = next(iter(candles_by_label.values()), [])
        on_grid_candles = [c for c in reference_raw if _grid_check(c["date"], _tf)]
        for idx, candle in enumerate(on_grid_candles):
            for hook in self._bar_hooks:
                hook(idx, candle)

    def replay_session(self) -> None:
        """Drive the FULL candle-loop decision path offline so trades actually fire.

        Unlike replay_to_end() (indicator-only), this method sets trading_mode="replay"
        and patches the clock so _backfill_strikes() treats scenario bars as today's
        bars, bypassing the is_warming_up guard at line 2911 of strategy_runner.py and
        entering can_enter_short/long → _execute_entry and the exit path per bar.

        All mocking lives here — no production code is changed.
        """
        import datetime as _dt_mod  # stdlib datetime module
        from zoneinfo import ZoneInfo
        import app.strategy.strategy_runner as _sr_mod
        from app.strategy.data_engine import StrikeCandleSet
        from app.strategy.types import StrikeLabel
        from app.strategy.data_engine import _is_on_grid

        MARKET_TZ = ZoneInfo("Asia/Kolkata")

        # ------------------------------------------------------------------
        # 1. Parse scenario date → use end-of-session as "now" for the clock
        #    patch. Using 15:30 IST means the scenario day IS "today" and
        #    bar_time <= now for all intraday bars.
        # ------------------------------------------------------------------
        scenario_date_str: str = self._scenario.get("date", "2026-05-11")
        scenario_date = _dt_mod.date.fromisoformat(str(scenario_date_str)[:10])
        fake_now = _dt_mod.datetime(
            scenario_date.year, scenario_date.month, scenario_date.day,
            15, 30, 0, tzinfo=MARKET_TZ
        )

        # ------------------------------------------------------------------
        # 2. Patch datetime in strategy_runner's namespace.
        #    strategy_runner does `from datetime import datetime` so the name
        #    `datetime` in its module refers to the class, not the module.
        #    We replace it with a subclass that overrides now() to return fake_now.
        # ------------------------------------------------------------------
        _real_datetime_cls = _sr_mod.datetime  # the class, as bound at import time

        class _FakeDatetime(_real_datetime_cls):
            @classmethod
            def now(cls, tz=None):  # type: ignore[override]
                if tz is not None:
                    return fake_now.astimezone(tz)
                return fake_now

        self._monkeypatch.setattr(_sr_mod, "datetime", _FakeDatetime)
        # Phase 4-7: runner code moved into collaborator modules — freeze their
        # clocks with the same FakeDatetime so replay time semantics are
        # identical to the pre-decomposition single-module behavior.
        import app.strategy.bar_processor as _bp_mod
        import app.strategy.tick_processor as _tp_mod
        import app.strategy.entry_coordinator as _ec_mod
        import app.strategy.exit_coordinator as _xc_mod
        import app.strategy.day_open_service as _do_mod
        import app.strategy.recovery_service as _rc_mod
        import app.strategy.mtm_supervisor as _mt_mod
        for _m in (_bp_mod, _tp_mod, _ec_mod, _xc_mod, _do_mod, _rc_mod, _mt_mod):
            if hasattr(_m, "datetime"):
                self._monkeypatch.setattr(_m, "datetime", _FakeDatetime)

        # ------------------------------------------------------------------
        # 3. Set trading_mode="replay" so the decision loop runs for today's
        #    bars (bypasses the is_warming_up guard at line 2911).
        # ------------------------------------------------------------------
        original_trading_mode = self._runner.config.trading_mode
        self._runner.config.trading_mode = "replay"

        # ------------------------------------------------------------------
        # 4. Build fake candle set (same as replay_to_end).
        # ------------------------------------------------------------------
        candles_by_label = self._scenario.get("strikes", {})
        label_map = {
            "S1": StrikeLabel.S1, "S2": StrikeLabel.S2, "S3": StrikeLabel.S3,
            "S4": StrikeLabel.S4, "S5": StrikeLabel.S5,
        }

        fake_result: dict[StrikeLabel, StrikeCandleSet] = {}
        for label_str, candles in candles_by_label.items():
            lbl = label_map.get(label_str)
            if lbl is None:
                continue
            straddle = candles
            strike_price = self._runner.strikes[lbl].strike_price
            if strike_price <= 0 and straddle:
                strike_price = straddle[0]["close"] / 2

            cset = StrikeCandleSet(
                label=lbl,
                strike_price=strike_price,
                ce_candles=[],
                pe_candles=[],
                straddle_candles=straddle,
            )
            if straddle:
                cset.str_day_open = straddle[0]["open"]
            fake_result[lbl] = cset

        async def _fake_fetch_all(config, from_dt, to_dt, use_snapshots=False):
            return fake_result

        self._monkeypatch.setattr(_sr_mod, "fetch_all_strikes", _fake_fetch_all)
        # Phase 7: _backfill_strikes lives in bar_processor now — patch its
        # namespace too (same seam, new home).
        import app.strategy.bar_processor as _bp_mod
        self._monkeypatch.setattr(_bp_mod, "fetch_all_strikes", _fake_fetch_all)

        # ------------------------------------------------------------------
        # 5. Mock fetch_quotes so _tick_loop and any quote calls stay offline.
        #    (fetch_quotes is in fyers_model; patch it in strategy_runner's
        #    module namespace if imported there, otherwise no-op — the backfill
        #    path doesn't call it directly.)
        # ------------------------------------------------------------------
        # fetch_quotes is not imported at module level in strategy_runner —
        # it is used only in _tick_loop/_tick_update which don't run in backfill.
        # No patch needed here; the backfill path is network-free already.

        # ------------------------------------------------------------------
        # 6. Set is_warming_up=True so _backfill_strikes sees the right state.
        #    (It sets it False at the end — that's fine, we don't reset it.)
        # ------------------------------------------------------------------
        self._runner.state.is_warming_up = True

        try:
            asyncio.run(self._runner._backfill_strikes())
        finally:
            # Restore original trading_mode (datetime is already restored by monkeypatch)
            self._runner.config.trading_mode = original_trading_mode

        # ------------------------------------------------------------------
        # 7. Fire bar hooks on on-grid bars (same as replay_to_end).
        # ------------------------------------------------------------------
        _tf = self._runner._index_config.timeframe_minutes
        reference_raw = next(iter(candles_by_label.values()), [])
        on_grid_candles = [c for c in reference_raw if _is_on_grid(c["date"], _tf)]
        for idx, candle in enumerate(on_grid_candles):
            for hook in self._bar_hooks:
                hook(idx, candle)

    # ------------------------------------------------------------------
    # Async trade history accessor — safe in any async context.
    # ------------------------------------------------------------------
    async def load_trade_history(self, label: str | None = None) -> list[dict]:
        """Async: return trade history rows from the temp DB.

        If label is given, filters to rows where strike_label == label.
        Safe to call from @pytest.mark.asyncio tests.
        """
        from db.models import load_trade_history as _lth
        rows = await _lth()
        if label is not None:
            rows = [r for r in rows if r.get("strike_label") == label]
        return rows

    # ------------------------------------------------------------------
    # closed_trades_for — sync convenience wrapper (guard against nested loop)
    # ------------------------------------------------------------------
    def closed_trades_for(self, label: str) -> list[dict]:
        """Return closed trades from the temp DB for the given strike label.

        Sync convenience wrapper.  Raises RuntimeError if called from inside
        a running event loop — use `await self.load_trade_history(label)` instead.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None and loop.is_running():
            raise RuntimeError(
                "closed_trades_for() cannot be called from inside a running event loop. "
                "Use `await runner.load_trade_history(label)` instead."
            )

        async def _query() -> list[dict]:
            rows = await self.load_trade_history(label)
            return [r for r in rows if r.get("status") == "CLOSED"]

        return asyncio.run(_query())


# ---------------------------------------------------------------------------
# DB isolation helper — mirrors test_last_session_date_bootstrap.py (lines 36-41)
# and test_strategy_row_risk_controls.py (lines 37-44).
#
# Pattern:
#   1. monkeypatch db.database.DB_PATH -> tmp_path / <name>.db
#   2. asyncio.run(init_db()) to create schema
# ---------------------------------------------------------------------------
def _init_temp_db(tmp_path: Path, monkeypatch: Any, db_name: str = "chartest.db") -> Path:
    """Point db.database.DB_PATH at a fresh temp DB and initialise the schema.

    Returns the Path to the temp DB file.

    Reference: test_last_session_date_bootstrap.py lines 36-41 (_isolate_db fixture)
               test_strategy_row_risk_controls.py lines 37-44 (_isolate_db fixture)
    """
    import db.database as _db_mod
    tmp_db = tmp_path / db_name
    monkeypatch.setattr(_db_mod, "DB_PATH", tmp_db)
    asyncio.run(_db_mod.init_db())
    return tmp_db


# ---------------------------------------------------------------------------
# runner_for_scenario fixture factory
#
# Usage in characterization tests:
#
#   def test_something(runner_for_scenario):
#       runner = runner_for_scenario("gap_up_day")
#       assert runner.lot_size == 65
#
# The fixture is a function (not a direct pytest fixture) so tests can
# request a specific scenario by name.  The underlying DB isolation uses
# pytest's tmp_path and monkeypatch.
# ---------------------------------------------------------------------------
@pytest.fixture
def runner_for_scenario(tmp_path, monkeypatch):
    """Fixture factory: runner_for_scenario(name) -> ScenarioRunner.

    Returns a callable that constructs a ScenarioRunner for the named
    golden scenario, bound to a fresh temp-path SQLite DB.

    DB isolation pattern:
      Reference: test_last_session_date_bootstrap.py:36-41
      Reference: test_strategy_row_risk_controls.py:37-44
    Runner construction:
      Reference: test_mtm_scope_isolation.py:57-58 (StrategyRunner minimal build)
    """
    from app.strategy.config import StrategyConfig
    from app.strategy.types import IndexType
    from app.strategy.strategy_runner import StrategyRunner

    def _make(name: str) -> ScenarioRunner:
        scenario = load_scenario(name)

        # Isolate DB: monkeypatch DB_PATH and init schema
        # (mirrors test_last_session_date_bootstrap.py:36-41)
        db_path = _init_temp_db(tmp_path, monkeypatch, db_name=f"{name}.db")

        # Resolve index from scenario (default NIFTY)
        index_str = scenario.get("index", "NIFTY").upper()
        try:
            index_type = IndexType[index_str]
        except KeyError:
            index_type = IndexType.NIFTY

        # Construct StrategyRunner with default config for the given index.
        # This mirrors test_mtm_scope_isolation.py:57-58 which builds a
        # minimal runner stub; here we use the real constructor so .strikes,
        # .state, and ._index_config are all live production objects.
        cfg = StrategyConfig(index=index_type)
        runner = StrategyRunner(cfg)

        return ScenarioRunner(
            runner=runner,
            scenario=scenario,
            db_path=db_path,
            monkeypatch=monkeypatch,
        )

    return _make
