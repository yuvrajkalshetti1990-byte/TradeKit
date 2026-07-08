"""Phase 7 (architecture modernization) — StrategyRunner decomposition guards.

The runner is an orchestrator: tick/bar/entry/exit logic lives in the four
collaborators; runner methods are thin delegates. If a delegate grows a body,
ownership has regressed.
"""
from __future__ import annotations

import inspect

from app.strategy.bar_processor import BarProcessor
from app.strategy.entry_coordinator import EntryCoordinator
from app.strategy.exit_coordinator import ExitCoordinator
from app.strategy.strategy_runner import StrategyRunner
from app.strategy.tick_processor import TickProcessor

OWNERS = {
    TickProcessor: ["_tick_loop", "_tick_update", "_evaluate_row_risk_controls",
                    "tick_feed_status", "_tick_feed_watchdog"],
    BarProcessor: ["_process_bar", "_build_bar_data", "_update_strike_data",
                   "_backfill_strikes", "_persist_bootstrap_strike_state"],
    EntryCoordinator: ["_execute_entry", "_entry_blocked_by_time_exit"],
    ExitCoordinator: ["_execute_exit", "_square_off_all",
                      "_live_square_off_all", "_live_squareoff_row"],
}


def test_runner_methods_are_delegates():
    import ast
    import textwrap
    for owner, names in OWNERS.items():
        for name in names:
            src = inspect.getsource(getattr(StrategyRunner, name))
            assert owner.__name__ in src, (owner.__name__, name)
            fn = ast.parse(textwrap.dedent(src)).body[0]
            stmts = [s2 for s2 in fn.body
                     if not (isinstance(s2, ast.Expr) and isinstance(s2.value, ast.Constant))]
            assert len(stmts) == 1, (name, [type(s2).__name__ for s2 in stmts])
            assert isinstance(stmts[0], (ast.Return, ast.Expr)), name


def test_collaborators_own_the_logic():
    for owner, names in OWNERS.items():
        for name in names:
            assert hasattr(owner, name), (owner.__name__, name)


def test_runner_is_an_orchestrator_now():
    src = inspect.getsource(StrategyRunner)
    assert len(src.splitlines()) < 2000, "runner grew back toward a monolith"
