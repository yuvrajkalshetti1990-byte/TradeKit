"""Phase 3 (architecture modernization) — runtime registry.

app.runtime.registry is the single runtime-state authority for engine instances
(invariant I10) and must remain a LEAF module — importing it must never pull in
strategy_runner or any services. strategy_runner keeps compatibility delegates
and injects the lifecycle at import time (dependency inversion).
"""
from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import pytest


def test_registry_is_a_leaf_module():
    """Importing the registry alone must not import strategy/services/adapters."""
    saved = {m: sys.modules.pop(m) for m in list(sys.modules)
             if m.startswith(("app.", "db.")) or m == "app"}
    try:
        import app.runtime.registry  # noqa: F401
        forbidden = [m for m in sys.modules
                     if m.startswith(("app.strategy", "app.services",
                                      "app.adapters", "app.routes", "app.models"))]
        assert forbidden == [], f"registry pulled in: {forbidden}"
    finally:
        sys.modules.update(saved)


def test_register_get_and_idempotent_cleanup():
    from app.runtime import registry

    class FakeRunner:
        pass

    r1, r2 = FakeRunner(), FakeRunner()
    registry.register("TESTIDX", r1)
    try:
        assert registry.get_runner("TESTIDX") is r1
        assert registry.get_all_runners()["TESTIDX"] is r1

        # remove_if_current never clobbers a replacement runner
        registry.register("TESTIDX", r2)
        assert registry.remove_if_current("TESTIDX", r1) is False
        assert registry.get_runner("TESTIDX") is r2
        assert registry.remove_if_current("TESTIDX", r2) is True
        assert registry.get_runner("TESTIDX") is None
        # idempotent
        assert registry.remove_if_current("TESTIDX", r2) is False
    finally:
        registry.pop("TESTIDX")


def test_get_runner_accepts_enum_and_string():
    from app.runtime import registry

    class FakeIndex:
        value = "TESTIDX2"

    sentinel = object()
    registry.register("TESTIDX2", sentinel)
    try:
        assert registry.get_runner(FakeIndex()) is sentinel
        assert registry.get_runner("TESTIDX2") is sentinel
    finally:
        registry.pop("TESTIDX2")


@pytest.mark.asyncio
async def test_lifecycle_injected_by_strategy_runner_import():
    """Importing strategy_runner must wire the registry lifecycle, and the
    module-level compat delegates must read the same registry state."""
    import app.strategy.strategy_runner as sr
    from app.runtime import registry

    assert registry._start_impl is sr._start_runner_impl
    assert registry._stop_impl is sr._stop_runner_impl

    sentinel = object()
    registry.register("TESTIDX3", sentinel)
    try:
        class FakeIndex:
            value = "TESTIDX3"
        assert sr.get_runner(FakeIndex()) is sentinel
        assert sr.get_all_runners()["TESTIDX3"] is sentinel
    finally:
        registry.pop("TESTIDX3")


def test_get_lock_is_per_index_and_stable():
    """Same index key must always return the SAME Lock object (so concurrent
    callers actually serialize against each other); different keys must not
    share a lock (so one index's lifecycle never blocks another's)."""
    from app.runtime import registry

    lock_a1 = registry.get_lock("NIFTY")
    lock_a2 = registry.get_lock("NIFTY")
    lock_b = registry.get_lock("BANKNIFTY")
    assert lock_a1 is lock_a2
    assert lock_a1 is not lock_b
    assert isinstance(lock_a1, asyncio.Lock)


@pytest.mark.asyncio
async def test_concurrent_start_no_orphaned_runner():
    """2026-07-21 P0 (issue #106) — reproduces the exact production race: two
    callers invoke start_runner() for the SAME index at (almost) the same
    time while a runner is ALREADY registered (e.g. a runner left over from
    an earlier degraded start while the Fyers token was expired — auto_schedule
    .py's pre-market job then races the token-triggered auto-start the moment a
    fresh token lands, both seeing that same stale runner as `existing`).

    Before the fix, _start_runner_impl had no lock around read-existing/stop/
    create/register/start. `await existing.stop()` is the yield point: both
    callers read the SAME existing runner, both await its .stop(), and then
    each independently constructs + registers + starts their OWN new
    StrategyRunner — the loser's registration is silently overwritten,
    leaving its fully-started runner (own WS, own tick loop, own fresh
    StrikeState objects incl. forced_entry_used=False for every strike) as an
    orphan that get_runner()/stop_runner() can never reach again. That orphan
    is exactly what independently armed MarketOpenEntryService and fired a
    second forced-entry ENTER at market open on 2026-07-21.

    After the fix, the per-index lock in app.runtime.registry serializes the
    whole sequence: the second call only proceeds once the first has fully
    registered + started its runner, sees THAT as `existing`, and stops it
    before starting its own. Either way the invariant must hold: every
    runner that was ever registered and is not the final survivor must have
    had .stop() called on it — i.e. no orphans."""
    import app.strategy.strategy_runner as sr
    from app.runtime import registry

    created: list["FakeRunner"] = []
    key = "RACEIDX"

    class FakeRunner:
        def __init__(self, config):
            self.config = config
            self.started = False
            self.stopped = False
            created.append(self)

        async def start(self):
            # Widen the race window artificially — without the lock this is
            # exactly the gap the second caller would slip through.
            await asyncio.sleep(0.01)
            self.started = True

        async def stop(self, square_off: bool = True, shutdown_reason: str = "CLEAN_STOP"):
            await asyncio.sleep(0.01)
            self.stopped = True

    class FakeConfig:
        index = SimpleNamespace(value=key)

    import app.runtime.registry as registry_module
    original_start_impl = registry_module._start_impl
    monkey_target = sr.StrategyRunner
    sr.StrategyRunner = FakeRunner  # type: ignore[assignment]
    try:
        # Seed a stale "already registered" runner — the realistic pre-condition
        # both racing callers observe as `existing`.
        stale = FakeRunner(FakeConfig())
        stale.started = True
        registry.register(key, stale)

        await asyncio.gather(
            sr._start_runner_impl(FakeConfig()),
            sr._start_runner_impl(FakeConfig()),
        )

        assert len(created) == 3, "stale seed + both racing callers must each construct a runner"
        survivor = registry.get_runner(key)
        assert survivor is not None
        assert survivor in created

        for r in created:
            if r is survivor:
                assert r.started is True
                assert r.stopped is False, "the surviving runner must not have been stopped"
            else:
                assert r.stopped is True, (
                    "every non-surviving runner (incl. the stale seed) must have "
                    "been stopped — an unstopped non-survivor that was STARTED is "
                    "exactly the orphan that caused #106"
                )
    finally:
        sr.StrategyRunner = monkey_target  # type: ignore[assignment]
        registry.pop(key)
        registry_module._locks.pop(key, None)
        assert registry_module._start_impl is original_start_impl
