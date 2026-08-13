"""Phase 6 (architecture modernization) — RecoveryService single ownership."""
from __future__ import annotations

import inspect

from app.strategy.recovery_service import RecoveryService
from app.strategy.strategy_runner import StrategyRunner

MOVED = ["_sync_strike_state_from_db", "_reconcile_paper_active_trades_on_recovery"]


def test_runner_recovery_methods_are_delegates():
    for name in MOVED:
        src = inspect.getsource(getattr(StrategyRunner, name))
        assert "RecoveryService(self)" in src, name
        assert len([l for l in src.splitlines() if l.strip()
                    and not l.strip().startswith(('"""', "#"))]) <= 3, name


def test_recovery_service_owns_frozen_block_markers():
    """The frozen position-rehydration block (CLAUDE.md §16a) must live in the
    service, verbatim — spot-check its signature log lines are present."""
    src = inspect.getsource(RecoveryService)
    # PER_STRIKE_SESSION_SEEDED superseded PER_STRIKE_BANKED_SEEDED (RCA 2026-08-11):
    # the same seeding pass now owns counters + forced_entry_used, not just banked.
    for marker in ("CLEAN_START", "CRASH_RECOVERY", "PER_STRIKE_SESSION_SEEDED"):
        assert marker in src, marker
