"""Phase 10 — Global broker-mutation kill switch (single chokepoint).

ONE helper decides whether a broker MUTATION (submit / cancel / modify) may
proceed. Every future live mutation path MUST call ``assert_broker_mutation_allowed``
immediately before the broker call. Read-only calls (status / orderbook /
tradebook / reconciliation) are NEVER gated by this switch.

POSTURE (fail-safe):
  - The switch defaults to ACTIVE (mutations BLOCKED). A mutation is allowed
    ONLY when ALL of these hold:
      1. the switch has been explicitly disengaged by an operator
         (``disengage_kill_switch``) for this process, AND
      2. the env kill flag ``LIVE_KILL_SWITCH_ENGAGED`` is not "true", AND
      3. runtime Technical Capability is available
         (``is_live_execution_available()`` — the execution pipeline is healthy).
  - This layer only answers "is a broker mutation permitted?"; arming + the full
    submit gate chain still apply before any real order is sent.

This module performs NO broker calls and is not wired into StrategyRunner or any
route. It only answers "is a mutation allowed?" and records the decision.
"""
from __future__ import annotations

import logging
import os
import threading

logger = logging.getLogger(__name__)

KILL_SWITCH_ENV_VAR = "LIVE_KILL_SWITCH_ENGAGED"

# Reasons a mutation is blocked.
BLOCK_SWITCH_ENGAGED = "KILL_SWITCH_ENGAGED"
BLOCK_NOT_DISENGAGED = "KILL_SWITCH_NOT_DISENGAGED"          # default-safe state
BLOCK_ENV_ENGAGED = "KILL_SWITCH_ENV_ENGAGED"
BLOCK_CAPABILITY_OFF = "LIVE_SEND_CAPABILITY_NOT_IMPLEMENTED"

_lock = threading.Lock()
# Default-safe: engaged (blocking) until an operator explicitly disengages.
_engaged: bool = True
_last_reason: str | None = "DEFAULT_SAFE_ENGAGED"


def engage_kill_switch(reason: str = "MANUAL") -> None:
    """Engage the kill switch — block ALL broker mutations. Always allowed."""
    global _engaged, _last_reason
    with _lock:
        _engaged = True
        _last_reason = reason
    logger.warning("KILL_SWITCH_ENGAGED | reason=%s", reason)


def disengage_kill_switch(*, operator: str, reason: str) -> None:
    """Disengage the in-process switch. This is necessary but NOT sufficient to
    allow a mutation — the env flag and capability constant are still checked."""
    global _engaged, _last_reason
    if not operator:
        raise ValueError("disengage requires an operator identity")
    with _lock:
        _engaged = False
        _last_reason = f"DISENGAGED_BY={operator}:{reason}"
    logger.warning("KILL_SWITCH_DISENGAGED | operator=%s | reason=%s", operator, reason)


def is_engaged() -> bool:
    with _lock:
        return _engaged


def is_broker_mutation_allowed() -> tuple[bool, str]:
    """Return (allowed, reason). Fail-closed: any uncertainty → blocked."""
    if os.getenv(KILL_SWITCH_ENV_VAR, "").strip().lower() == "true":
        return False, BLOCK_ENV_ENGAGED
    with _lock:
        if _engaged:
            return False, BLOCK_NOT_DISENGAGED
    # Even when disengaged, runtime Technical Capability must be available (LIVE-12).
    try:
        from app.adapters.zerodha_live_adapter import is_live_execution_available
    except Exception:
        return False, BLOCK_CAPABILITY_OFF
    if not is_live_execution_available():
        return False, BLOCK_CAPABILITY_OFF
    return True, "ALLOWED"


class KillSwitchBlocked(RuntimeError):
    """Raised by assert_broker_mutation_allowed when a mutation is blocked."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def assert_broker_mutation_allowed(action: str = "MUTATION") -> None:
    """Guard to call immediately before ANY broker submit/cancel/modify.
    Raises KillSwitchBlocked when not allowed (logged, no secrets)."""
    allowed, reason = is_broker_mutation_allowed()
    if not allowed:
        logger.warning("KILL_SWITCH_BLOCKED_MUTATION | action=%s | reason=%s", action, reason)
        raise KillSwitchBlocked(reason)
    logger.info("KILL_SWITCH_MUTATION_ALLOWED | action=%s", action)


def reset_for_tests() -> None:
    """Restore the default-safe engaged state (test helper)."""
    global _engaged, _last_reason
    with _lock:
        _engaged = True
        _last_reason = "DEFAULT_SAFE_ENGAGED"
