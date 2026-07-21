"""Runner registry — single runtime-state authority for engine instances.

Phase 3 of the architecture modernization program (invariant I10). Owns the
per-index StrategyRunner registry that previously lived as module globals at the
bottom of strategy_runner.py. Being a LEAF module (no app.* imports), it breaks
the 12-module import cycle: services read/start/stop runners through this module
without importing strategy_runner.

Lifecycle inversion: start/stop need the StrategyRunner class, which this leaf
must not import. strategy_runner.py injects its implementations at import time
via set_lifecycle(). strategy_routes imports strategy_runner during app boot, so
the lifecycle is always injected before any service can call start/stop; if not,
these raise a loud RuntimeError instead of silently doing nothing.

Semantics are verbatim from the pre-Phase-3 strategy_runner implementations —
do not add behavior here.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

# index key (e.g. "NIFTY") -> StrategyRunner (typed Any: leaf must not import it)
_active_runners: dict[str, Any] = {}

# 2026-07-21 P0 (issue #106) — per-index lifecycle lock. Without this, two
# concurrent start_runner() callers for the same index (observed in production:
# auto_schedule.py's pre-market job racing the token-triggered auto-start, both
# firing the moment a fresh Fyers token landed) can each read the same
# "existing" runner, each stop it, each construct a NEW StrategyRunner, and
# each register+start it — the loser's register() call is silently overwritten,
# leaving its fully-started runner (own WS, own tick loop, own fresh
# StrikeState objects) as an invisible ORPHAN never reachable via get_runner()
# or /strategy/stop. That ghost independently armed and fired
# MarketOpenEntryService, producing a second forced-entry ENTER decision at
# market open. One lock per index key serializes the whole
# read-existing/stop/create/register/start sequence so only one lifecycle
# transition can be in flight at a time.
_locks: dict[str, asyncio.Lock] = {}

_start_impl: Callable[..., Awaitable[Any]] | None = None
_stop_impl: Callable[..., Awaitable[None]] | None = None


def _index_key(index: Any) -> str:
    """Accept an IndexType enum or a plain string key."""
    return getattr(index, "value", index)


def get_lock(index: Any) -> asyncio.Lock:
    """Per-index lifecycle lock — created on first use. Callers must hold this
    for the full read-existing/stop/create/register/start (or stop) sequence."""
    key = _index_key(index)
    lock = _locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _locks[key] = lock
    return lock


def get_runner(index: Any) -> Any | None:
    return _active_runners.get(_index_key(index))


def get_all_runners() -> dict[str, Any]:
    return dict(_active_runners)


def register(index_key: str, runner: Any) -> None:
    _active_runners[index_key] = runner


def pop(index: Any) -> Any | None:
    return _active_runners.pop(_index_key(index), None)


def remove_if_current(index_key: str, runner: Any) -> bool:
    """Idempotent cleanup primitive: pop only if the registered runner IS this
    runner, so it can never clobber a fresh runner that already replaced it.
    Returns True if removed."""
    if _active_runners.get(index_key) is runner:
        _active_runners.pop(index_key, None)
        return True
    return False


def set_lifecycle(start: Callable[..., Awaitable[Any]],
                  stop: Callable[..., Awaitable[None]]) -> None:
    """Called once by strategy_runner at import time (dependency inversion)."""
    global _start_impl, _stop_impl
    _start_impl = start
    _stop_impl = stop


async def start_runner(config: Any) -> Any:
    if _start_impl is None:
        raise RuntimeError(
            "runner lifecycle not initialized — app.strategy.strategy_runner "
            "must be imported before start_runner() is called")
    return await _start_impl(config)


async def stop_runner(index: Any, square_off: bool = True,
                      shutdown_reason: str = "CLEAN_STOP") -> None:
    if _stop_impl is None:
        raise RuntimeError(
            "runner lifecycle not initialized — app.strategy.strategy_runner "
            "must be imported before stop_runner() is called")
    await _stop_impl(index, square_off=square_off, shutdown_reason=shutdown_reason)
