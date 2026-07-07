"""Phase 3 (architecture modernization) — runtime registry.

app.runtime.registry is the single runtime-state authority for engine instances
(invariant I10) and must remain a LEAF module — importing it must never pull in
strategy_runner or any services. strategy_runner keeps compatibility delegates
and injects the lifecycle at import time (dependency inversion).
"""
from __future__ import annotations

import sys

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
