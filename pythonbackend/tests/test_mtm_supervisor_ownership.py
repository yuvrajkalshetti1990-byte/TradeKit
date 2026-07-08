"""Phase 4 (architecture modernization) — MtmSupervisor single ownership.

The runner's MTM methods must be thin delegates; the only implementation of
each MTM rule lives in app/strategy/mtm_supervisor.py (invariant I7 progress).
"""
from __future__ import annotations

import inspect

from app.strategy.strategy_runner import StrategyRunner
from app.strategy.mtm_supervisor import MtmSupervisor

MOVED = ["_refresh_mtm_manual_cache", "_compute_manual_floating",
         "_check_price_reliable", "_mtm_squareoff_strategy_single",
         "_mtm_squareoff_scope", "_evaluate_mtm"]


def test_runner_mtm_methods_are_delegates():
    for name in MOVED:
        src = inspect.getsource(getattr(StrategyRunner, name))
        assert "MtmSupervisor(self)" in src, name
        # a delegate has no business logic: def + docstring + one call
        assert len([l for l in src.splitlines() if l.strip()
                    and not l.strip().startswith(('"""', "#"))]) <= 3, name


def test_supervisor_owns_all_moved_methods():
    for name in MOVED:
        assert hasattr(MtmSupervisor, name), name
        src = inspect.getsource(getattr(MtmSupervisor, name))
        assert "MtmSupervisor(self)" not in src, f"{name} must not self-delegate"
